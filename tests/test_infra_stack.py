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
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert props["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True}
    assert props["KeySchema"] == [
        {"AttributeName": "pk", "KeyType": "HASH"},
        {"AttributeName": "sk", "KeyType": "RANGE"},
    ]
    assert "GlobalSecondaryIndexes" not in props


def test_lambda_env_has_table_name(template):
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {"Environment": {"Variables": Match.object_like({"NUTRITION_TABLE_NAME": {"Ref": Match.any_value()}})}},
    )


def test_dynamodb_iam_is_least_privilege(template):
    table_id = next(iter(template.find_resources("AWS::DynamoDB::Table")))
    statements = [
        st
        for pol in template.find_resources("AWS::IAM::Policy").values()
        for st in pol["Properties"]["PolicyDocument"]["Statement"]
        if any(a.startswith("dynamodb:") for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"]))
    ]
    assert len(statements) == 1
    st = statements[0]
    assert st["Effect"] == "Allow"
    assert sorted(st["Action"]) == sorted(
        ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:Query"]
    )
    assert st["Resource"] == {"Fn::GetAtt": [table_id, "Arn"]}
