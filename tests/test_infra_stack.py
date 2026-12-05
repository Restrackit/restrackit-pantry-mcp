import json
import os
import sys
from pathlib import Path

import pytest

INFRA_DIR = Path(__file__).resolve().parent.parent / "infra"
sys.path.insert(0, str(INFRA_DIR))

# Il CDK vive solo in infra/.venv, non tra le dipendenze del progetto: senza, il test viene saltato.
# Il processo jsii eredita la cwd all'import: l'entry ".." dello stack e' relativo a infra/
# (da dove gira `cdk`), quindi importiamo da li' e poi torniamo.
_cwd = os.getcwd()
os.chdir(INFRA_DIR)
try:
    cdk = pytest.importorskip("aws_cdk", reason="aws-cdk-lib non installato (solo in infra/.venv)")
    from aws_cdk.assertions import Match, Template
    from stacks.pantry_mcp_stack import PantryMcpStack
finally:
    os.chdir(_cwd)


@pytest.fixture(scope="module")
def template() -> Template:
    # "aws:cdk:bundling-stacks": [] salta il bundling Docker di PythonFunction;
    # il resto del template (risorse, IAM, env) e' quello reale.
    app = cdk.App(context={"aws:cdk:bundling-stacks": []})
    return Template.from_stack(PantryMcpStack(app, "TestStack"))


def test_nutrition_table(template):
    tables = template.find_resources("AWS::DynamoDB::Table")
    assert len(tables) == 1
    table = next(iter(tables.values()))
    props = table["Properties"]
    assert table["DeletionPolicy"] == "Retain"
    assert table["UpdateReplacePolicy"] == "Retain"
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert props["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True}
    assert props["KeySchema"] == [
        {"AttributeName": "pk", "KeyType": "HASH"},
        {"AttributeName": "sk", "KeyType": "RANGE"},
    ]
    assert "GlobalSecondaryIndexes" not in props


def test_lambda_env_has_table_name(template):
    table_id = next(iter(template.find_resources("AWS::DynamoDB::Table")))
    # Ref alla tabella, non una stringa letterale (il nome fisico lo decide CFN)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Environment": {
                "Variables": Match.object_like(
                    {"NUTRITION_TABLE_NAME": {"Ref": table_id}}
                )
            }
        },
    )


def test_dynamodb_iam_is_least_privilege(template):
    table_id = next(iter(template.find_resources("AWS::DynamoDB::Table")))
    statements = [
        st
        for pol in template.find_resources("AWS::IAM::Policy").values()
        for st in pol["Properties"]["PolicyDocument"]["Statement"]
        if any(a.startswith("dynamodb:") for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"]))
    ]
    assert len(statements) == 2
    main = next(st for st in statements if "dynamodb:GetItem" in st["Action"])
    assert main["Effect"] == "Allow"
    assert sorted(main["Action"]) == sorted(
        ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:Query"]
    )
    assert main["Resource"] == {"Fn::GetAtt": [table_id, "Arn"]}
    # UpdateItem solo per i contatori di rate limit, mai sulle partizioni utente/token
    upd = next(st for st in statements if st is not main)
    assert upd["Action"] == "dynamodb:UpdateItem"
    assert upd["Resource"] == {"Fn::GetAtt": [table_id, "Arn"]}
    assert upd["Condition"] == {
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["RATE#*"]}
    }


def test_table_has_ttl_for_rate_counters(template):
    props = next(iter(template.find_resources("AWS::DynamoDB::Table").values()))["Properties"]
    assert props["TimeToLiveSpecification"] == {"AttributeName": "expires_at", "Enabled": True}


def test_secrets_manager_statement_still_present(template):
    policies = [
        p
        for p in template.find_resources("AWS::IAM::Policy").values()
        if any(
            st.get("Action") == "secretsmanager:GetSecretValue"
            for st in p["Properties"]["PolicyDocument"]["Statement"]
        )
    ]
    assert len(policies) == 1
    statements = policies[0]["Properties"]["PolicyDocument"]["Statement"]
    dynamo = [
        st
        for st in statements
        if st.get("Action")
        == [
            "dynamodb:GetItem",
            "dynamodb:PutItem",
            "dynamodb:DeleteItem",
            "dynamodb:Query",
        ]
    ]
    secrets = [st for st in statements if st.get("Action") == "secretsmanager:GetSecretValue"]
    # la policy del ruolo ha ancora entrambe le grant, secret accanto a dynamodb
    assert len(dynamo) == 1 and len(secrets) == 1
    assert "pantry-mcp/token-exchange-client" in json.dumps(secrets[0]["Resource"])


def test_cookidoo_secret_is_read_only_and_wired(template):
    fn = next(iter(template.find_resources("AWS::Lambda::Function", {"Properties": {"Handler": Match.string_like_regexp(".*handler")}}).values()))
    assert fn["Properties"]["Environment"]["Variables"]["COOKIDOO_SECRET_NAME"] == "pantry-mcp/cookidoo"
    secrets = [
        st
        for pol in template.find_resources("AWS::IAM::Policy").values()
        for st in pol["Properties"]["PolicyDocument"]["Statement"]
        if st.get("Action") == "secretsmanager:GetSecretValue"
    ]
    assert "pantry-mcp/cookidoo" in json.dumps(secrets[0]["Resource"])
