import json
import logging
import time

import boto3
import httpx
import pytest
import respx
from moto import mock_aws
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from pantry_mcp import context, server
from pantry_mcp.config import get_settings
from pantry_mcp.nutrition import tools as nutrition_tools
from tests.test_jwks import _sign_token
from tests.test_server import (  # noqa: F401
    _keypair_and_jwks,
    _settings_env,
    _user_token,
)

CERTS = "https://kc.example.com/realms/restrackit/protocol/openid-connect/certs"
TOKEN_URL = "https://kc.example.com/realms/restrackit/protocol/openid-connect/token"
FORBIDDEN = {
    "user",
    "sub",
    "store",
    "store_id",
    "owner",
    "owner_sub",
    "subject",
    "tenant",
}


@pytest.fixture
def table(monkeypatch, _settings_env):  # noqa: F811
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(k, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    monkeypatch.setenv("NUTRITION_TABLE_NAME", "nutrition")
    get_settings.cache_clear()
    nutrition_tools._get_nutrition_table.cache_clear()
    with mock_aws():
        boto3.resource("dynamodb").create_table(
            TableName="nutrition",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield
    get_settings.cache_clear()
    nutrition_tools._get_nutrition_table.cache_clear()


def _headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


def _rpc(client, token, method, params, request_id):
    r = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        },
        headers=_headers(token),
    )
    assert r.status_code == 200
    return r.json()["result"]


class _Session:
    def __init__(self, token):
        self.token = token
        self.client = TestClient(server.create_app())
        self._id = 0

    def __enter__(self):
        self.client.__enter__()
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        )
        return self

    def __exit__(self, *a):
        return self.client.__exit__(*a)

    def _rpc(self, method, params):
        self._id += 1
        return _rpc(self.client, self.token, method, params, self._id)

    def tools(self):
        return self._rpc("tools/list", {})["tools"]

    def call(self, tool, /, **arguments):
        """Return (is_error, parsed content text)."""
        res = self._rpc("tools/call", {"name": tool, "arguments": arguments})
        text = res["content"][0]["text"] if res.get("content") else ""
        if res.get("isError"):
            return True, text
        return False, json.loads(text) if text else None


def _tok(private_key, kid, sub):
    return _sign_token(
        private_key,
        kid,
        {
            "iss": "https://kc.example.com/realms/restrackit",
            "aud": "pantry-mcp-connector",
            **({"sub": sub} if sub is not None else {}),
            "store_id": ["1"],
            "exp": int(time.time()) + 300,
        },
    )


def _keys():
    pk, kid, jwks = _keypair_and_jwks()
    respx.get(CERTS).mock(return_value=httpx.Response(200, json=jwks))
    return pk, kid


@respx.mock
def test_schemas_have_no_identity_params(table):
    pk, kid = _keys()
    with _Session(_tok(pk, kid, "a")) as s:
        tools = s.tools()
    assert len(tools) == 8 + 12 + 9 + 3
    for t in tools:
        props = set(t["inputSchema"].get("properties", {}))
        assert not props & FORBIDDEN, t["name"]


@respx.mock
def test_two_users_are_isolated_and_no_token_exchange(table):
    pk, kid = _keys()
    exchange = respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "x", "expires_in": 300})
    )
    with _Session(_tok(pk, kid, "user-a")) as a:
        assert a.call(
            "set_product_nutrition", name="Pasta", kcal=350, protein_g=12, carbs_g=70, fat_g=2
        )[0] is False
        err, meal = a.call("log_meal", meal_slot="pranzo", product_name="pasta", grams=100)
        assert not err
        assert a.call("log_weight", kg=80.5)[0] is False
        assert a.call("set_goals", kcal=2000)[0] is False
        mid = meal["meal_id"]

    with _Session(_tok(pk, kid, "user-b")) as b:
        err, daily = b.call("get_daily_summary")
        assert not err and daily["meals"] == []
        err, w = b.call("get_weight_history")
        assert not err and w["weights"] == []
        err, g = b.call("get_goals")
        assert not err and g == {"kcal": None, "protein_g": None}
        assert b.call("get_product_nutrition", name="Pasta")[0] is True
        assert b.call("delete_meal", meal_id=mid) == (False, {"deleted": False})

    with _Session(_tok(pk, kid, "user-a")) as a:
        err, daily = a.call("get_daily_summary")
        assert len(daily["meals"]) == 1
        assert a.call("get_weight_history")[1]["weights"][0]["kg"] == 80.5
        assert a.call("get_goals")[1]["kcal"] == 2000
        assert a.call("get_product_nutrition", name="pasta")[0] is False
    assert not exchange.called


@respx.mock
def test_token_without_sub_pantry_still_works_nutrition_fails(table):
    pk, kid = _keys()
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "x", "expires_in": 300})
    )
    respx.get("https://api.example.com/v1/inventory/list").mock(
        return_value=httpx.Response(
            200, json={"status": "ok", "count": 0, "items": [], "next_cursor": None}
        )
    )
    with _Session(_tok(pk, kid, None)) as s:
        assert s.call("get_pantry_status") == (False, {})
        err, text = s.call("get_goals")
        assert err and "Missing user identity" in text


@respx.mock
def test_sub_is_not_leaked_to_a_later_request_without_sub(table):
    pk, kid = _keys()
    token_a = _tok(pk, kid, "user-a")
    token_no_sub = _tok(pk, kid, None)
    client = TestClient(server.create_app())
    with client:
        _rpc(
            client,
            token_a,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
            1,
        )
        first = _rpc(
            client, token_a, "tools/call",
            {"name": "get_goals", "arguments": {}}, 2,
        )
        assert not first.get("isError")
        # stessa app, token valido ma senza sub: il tool deve fallire, nessun sub nel contesto
        second = _rpc(
            client, token_no_sub, "tools/call",
            {"name": "get_goals", "arguments": {}}, 3,
        )
    assert second["isError"]
    assert "Missing user identity" in second["content"][0]["text"]


@respx.mock
def test_empty_sub_pantry_still_works_nutrition_fails(table):
    pk, kid = _keys()
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "x", "expires_in": 300})
    )
    respx.get("https://api.example.com/v1/inventory/list").mock(
        return_value=httpx.Response(
            200, json={"status": "ok", "count": 0, "items": [], "next_cursor": None}
        )
    )
    with _Session(_tok(pk, kid, "")) as s:
        assert s.call("get_pantry_status") == (False, {})
        err, text = s.call("get_goals")
    assert err and "Missing user identity" in text


@pytest.mark.parametrize("sub_claim", [None, "", 123])
async def test_invalid_sub_claim_leaves_context_var_unset(
    monkeypatch, _settings_env, sub_claim  # noqa: F811
):
    # Il middleware non fa 401 e non setta il ContextVar per sub non valido.
    # Nota: None e non-str sono gia' rifiutati da python-jose in validate_user_token
    # (401 uniforme), quindi qui si testa direttamente il guard del middleware.
    async def fake_validate(settings, token):
        return {"store_id": ["1"], "sub": sub_claim}

    monkeypatch.setattr(server, "validate_user_token", fake_validate)
    seen = {}

    async def call_next(request):
        seen["sub"] = context.current_user_sub.get(None)
        return JSONResponse({"ok": True})

    middleware = server._BearerAuthMiddleware(app=None)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "headers": [(b"authorization", b"Bearer any")],
            "query_string": b"",
        }
    )
    response = await middleware.dispatch(request, call_next)
    assert response.status_code == 200
    assert seen["sub"] is None


@respx.mock
def test_table_unset_means_not_configured_and_no_boto3(table, monkeypatch):
    monkeypatch.delenv("NUTRITION_TABLE_NAME")
    get_settings.cache_clear()
    calls = []
    monkeypatch.setattr(nutrition_tools.boto3, "resource", lambda *a, **k: calls.append(1))
    pk, kid = _keys()
    with _Session(_tok(pk, kid, "a")) as s:
        err, text = s.call("get_goals")
    assert err and "not configured" in text
    assert calls == []


@respx.mock
def test_no_health_values_in_any_log(table, caplog):
    pk, kid = _keys()
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "x", "expires_in": 300})
    )
    secrets = ["83.7", "137", "421", "Zuppa Segretissima"]
    with caplog.at_level(logging.DEBUG):
        logging.getLogger().setLevel(logging.DEBUG)
        with _Session(_tok(pk, kid, "a")) as s:
            s.call(
                "set_product_nutrition",
                name="Zuppa Segretissima", kcal=421, protein_g=10, carbs_g=50, fat_g=5,
            )
            s.call("log_meal", meal_slot="cena", product_name="Zuppa Segretissima", grams=137, request_id="r1")
            s.call("log_meal", meal_slot="cena", description="x", kcal=421, protein_g=1, carbs_g=1, fat_g=1)
            s.call("log_weight", kg=83.7)
            s.call("set_goals", kcal=2137, protein_g=100)
            s.call("get_daily_summary")
            s.call("get_week_summary")
            s.call("get_remaining_today")
            s.call("get_weight_history")
            err, _ = s.call("log_weight", kg=837.4)  # invalid
            assert err
            err, _ = s.call("log_meal", meal_slot="cena", product_name="Zuppa Segretissima", grams=9137)
            assert err
            err, _ = s.call("log_weight", kg="83.7abc")  # schema-level error
            assert err
    assert caplog.records, "caplog must capture something for the test to be meaningful"
    blob = "\n".join(
        f"{r.name} {r.getMessage()} {r.exc_text or ''} {r.__dict__.get('args')}"
        for r in caplog.records
    )
    for v in secrets + ["837.4", "9137"]:
        assert v not in blob, v
