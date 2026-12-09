"""
Migra o Va'aFlow de uma conta AWS para outra: usuários do Cognito + dados do DynamoDB.

Pré-requisito: a stack já precisa estar criada na conta NOVA (sam deploy --profile ...).

O que faz:
  1. Cria na conta nova cada usuário da conta antiga (mesmo e-mail, nome e perfil),
     sem mandar e-mail nenhum. Senhas não podem ser copiadas: no primeiro acesso a
     pessoa usa "Esqueci minha senha" no app.
  2. Copia todos os itens da tabela (remadas, reservas, perfis), trocando o ID antigo
     de cada usuário (sub) pelo ID novo, para as reservas continuarem ligadas às pessoas.

Uso (PowerShell):
  pip install boto3
  python scripts/migrar_conta.py --origem default --destino cliente \
      --pool-origem us-east-1_XXXX --pool-destino us-east-1_YYYY            # simulação
  ... mesmo comando + --executar                                           # para valer

Pode rodar mais de uma vez: usuário que já existe na conta nova é reaproveitado
e itens da tabela são sobrescritos com o mesmo conteúdo.
"""

import argparse
import json
import secrets
import string
import sys

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

_deser, _ser = TypeDeserializer(), TypeSerializer()


def _attrs(user):
    return {a["Name"]: a["Value"] for a in user.get("Attributes", [])}


def listar_usuarios(cognito, pool_id):
    usuarios, token = [], None
    while True:
        kw = {"UserPoolId": pool_id, "Limit": 60}
        if token:
            kw["PaginationToken"] = token
        resp = cognito.list_users(**kw)
        usuarios.extend(resp.get("Users", []))
        token = resp.get("PaginationToken")
        if not token:
            return usuarios


def senha_aleatoria():
    # Atende qualquer política comum (maiúscula, minúscula, número, símbolo, 8+). Ninguém usa essa
    # senha: ela só deixa a conta CONFIRMED para o "Esqueci minha senha" funcionar.
    base = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(20))
    return "Aa1!" + base


def migrar_usuarios(cog_src, cog_dst, pool_src, pool_dst, executar):
    """Retorna {sub_antigo: sub_novo}."""
    mapa = {}
    existentes = {_attrs(u).get("email", "").lower(): _attrs(u)["sub"] for u in listar_usuarios(cog_dst, pool_dst)}

    for u in listar_usuarios(cog_src, pool_src):
        a = _attrs(u)
        email = (a.get("email") or "").lower()
        if not email:
            print(f"  ! usuário sem e-mail ignorado: {u.get('Username')}")
            continue
        sub_antigo = a["sub"]

        if email in existentes:
            mapa[sub_antigo] = existentes[email]
            print(f"  = {email} já existe na conta nova")
            continue

        novos_attrs = [{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}]
        for nome in ("name", "custom:role", "custom:accessibility_needs"):
            if a.get(nome):
                novos_attrs.append({"Name": nome, "Value": a[nome]})

        if not executar:
            print(f"  + {email} ({a.get('custom:role', 'ATHLETE')})  [simulação]")
            mapa[sub_antigo] = f"<novo-{sub_antigo[:8]}>"
            continue

        criado = cog_dst.admin_create_user(
            UserPoolId=pool_dst, Username=email, UserAttributes=novos_attrs, MessageAction="SUPPRESS"
        )["User"]
        cog_dst.admin_set_user_password(
            UserPoolId=pool_dst, Username=email, Password=senha_aleatoria(), Permanent=True
        )
        if not u.get("Enabled", True):
            cog_dst.admin_disable_user(UserPoolId=pool_dst, Username=email)
        mapa[sub_antigo] = _attrs(criado)["sub"]
        print(f"  + {email} ({a.get('custom:role', 'ATHLETE')})")
    return mapa


def trocar_ids(valor, mapa):
    if isinstance(valor, str):
        for antigo, novo in mapa.items():
            if antigo in valor:
                valor = valor.replace(antigo, novo)
        return valor
    if isinstance(valor, list):
        return [trocar_ids(v, mapa) for v in valor]
    if isinstance(valor, set):
        return {trocar_ids(v, mapa) for v in valor}
    if isinstance(valor, dict):
        return {k: trocar_ids(v, mapa) for k, v in valor.items()}
    return valor


def migrar_tabela(ddb_src, ddb_dst, tabela_src, tabela_dst, mapa, executar):
    total, kw = 0, {"TableName": tabela_src}
    lote = []
    while True:
        resp = ddb_src.scan(**kw)
        for item in resp.get("Items", []):
            py = {k: _deser.deserialize(v) for k, v in item.items()}
            py = trocar_ids(py, mapa)
            lote.append({"PutRequest": {"Item": {k: _ser.serialize(v) for k, v in py.items()}}})
            total += 1
            if len(lote) == 25:
                _gravar(ddb_dst, tabela_dst, lote, executar)
                lote = []
        if "LastEvaluatedKey" not in resp:
            break
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    if lote:
        _gravar(ddb_dst, tabela_dst, lote, executar)
    return total


def _gravar(ddb, tabela, lote, executar):
    if not executar:
        return
    pendentes = {tabela: lote}
    while pendentes:
        resp = ddb.batch_write_item(RequestItems=pendentes)
        pendentes = resp.get("UnprocessedItems") or {}


def main(argv=None):
    p = argparse.ArgumentParser(description="Migra usuários e dados do Va'aFlow entre contas AWS.")
    p.add_argument("--origem", default="default", help="perfil da AWS CLI da conta antiga")
    p.add_argument("--destino", required=True, help="perfil da AWS CLI da conta nova")
    p.add_argument("--pool-origem", required=True)
    p.add_argument("--pool-destino", required=True)
    p.add_argument("--tabela-origem", default="VaaFlow-dev")
    p.add_argument("--tabela-destino", default="VaaFlow-dev")
    p.add_argument("--regiao", default="us-east-1")
    p.add_argument("--executar", action="store_true", help="sem isso, só mostra o que faria")
    a = p.parse_args(argv)

    src = boto3.Session(profile_name=a.origem, region_name=a.regiao)
    dst = boto3.Session(profile_name=a.destino, region_name=a.regiao)
    conta_src = src.client("sts").get_caller_identity()["Account"]
    conta_dst = dst.client("sts").get_caller_identity()["Account"]
    if conta_src == conta_dst:
        sys.exit("As duas contas são a mesma. Confira os perfis --origem e --destino.")
    print(f"Origem: conta {conta_src}  ->  Destino: conta {conta_dst}")
    print("MODO:", "EXECUTANDO" if a.executar else "SIMULAÇÃO (nada é gravado; use --executar)")

    print("\n1) Usuários do Cognito")
    mapa = migrar_usuarios(src.client("cognito-idp"), dst.client("cognito-idp"), a.pool_origem, a.pool_destino, a.executar)
    print(f"   {len(mapa)} usuário(s)")

    print("\n2) Dados do DynamoDB")
    n = migrar_tabela(src.client("dynamodb"), dst.client("dynamodb"), a.tabela_origem, a.tabela_destino, mapa, a.executar)
    print(f"   {n} item(ns) {'copiados' if a.executar else 'a copiar'}")

    print("\nPronto." + ("" if a.executar else " Rode de novo com --executar para valer."))
    print(json.dumps({"usuarios": len(mapa), "itens": n}))


if __name__ == "__main__":
    main()
