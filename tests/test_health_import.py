"""Import peso/passi da Rapidi: token personale, endpoint, isolamento, rate limit, IAM-agnostico."""

import json
import logging
from datetime import UTC, datetime

import pytest
import respx
from starlette.testclient import TestClient

from pantry_mcp import server
from pantry_mcp.nutrition import health_import
from pantry_mcp.nutrition.validation import today_rome
from tests.test_nutrition_server import (  # noqa: F401
    _keys,
    _Session,
    _settings_env,
    _tok,
    table,
)

URL = "/health-import"


def _client():
    return TestClient(server.create_app())


def _post(client, token, body, **kw):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    content = body if isinstance(body, (bytes, str)) else json.dumps(body)
    return client.post(URL, content=content, headers={**headers, "Content-Type": "application/json"}, **kw)


def _new_token(pk, kid, sub):
    with _Session(_tok(pk, kid, sub)) as s:
        err, res = s.call("create_import_token")
    assert not err
    return res["token"]


@respx.mock
def test_create_shows_token_once_and_stores_only_hash(table):  # noqa: F811
    pk, kid = _keys()
    token = _new_token(pk, kid, "user-a")
    assert token.startswith("pmi_") and len(token) >= 43
    dump = json.dumps(table_items(), default=str)
    assert token not in dump
    assert health_import.hash_token(token) in dump
    with _Session(_tok(pk, kid, "user-a")) as s:
        _, res2 = s.call("create_import_token")
    assert res2["replaced_previous"] is True
    with _client() as c:
        assert _post(c, token, {"steps": 1}).status_code == 401  # il vecchio e' revocato
        assert _post(c, res2["token"], {"steps": 1}).status_code == 200


def table_items():
    import boto3

    return boto3.resource("dynamodb").Table("nutrition").scan()["Items"]


@respx.mock
def test_valid_wrong_and_revoked_token(table):  # noqa: F811
    pk, kid = _keys()
    token = _new_token(pk, kid, "user-a")
    with _client() as c:
        ok = _post(c, token, {"date": today_rome().isoformat(), "weight_kg": 80.46, "steps": 8432, "body_fat_pct": 21.5})
        assert ok.status_code == 200
        assert ok.json() == {
            "saved": {"date": today_rome().isoformat(), "weight_kg": 80.5, "steps": 8432, "body_fat_pct": 21.5}
        }
        assert _post(c, "pmi_" + "x" * 43, {"steps": 1}).status_code == 401
        assert _post(c, None, {"steps": 1}).status_code == 401
    with _Session(_tok(pk, kid, "user-a")) as s:
        assert s.call("revoke_import_token") == (False, {"revoked": True})
        assert s.call("revoke_import_token") == (False, {"revoked": False})
    with _client() as c:
        assert _post(c, token, {"steps": 1}).status_code == 401


@respx.mock
@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        {},
        {"date": "2026-13-45", "steps": 1},
        {"date": None, "steps": 1},
        {"date": "2999-01-01", "steps": 1},
        {"weight_kg": 19.9},
        {"weight_kg": 300.1},
        {"weight_kg": "abc"},
        {"weight_kg": True},
        {"steps": -1},
        {"steps": 100001},
        {"steps": 10.5},
        {"steps": "12"},
        {"steps": True},
        {"body_fat_pct": 0.9},
        {"body_fat_pct": 80.1},
        {"steps": 1, "sub": "user-b"},
    ],
)
def test_invalid_body_is_422_without_echoing_values(table, body):  # noqa: F811
    pk, kid = _keys()
    token = _new_token(pk, kid, "user-a")
    with _client() as c:
        r = _post(c, token, body)
    assert r.status_code == 422
    assert "user-b" not in r.text and "abc" not in r.text


@respx.mock
def test_boundaries_are_accepted(table):  # noqa: F811
    pk, kid = _keys()
    token = _new_token(pk, kid, "user-a")
    with _client() as c:
        for body in ({"weight_kg": 20}, {"weight_kg": 300}, {"steps": 0}, {"steps": 100000.0}, {"body_fat_pct": 1}, {"body_fat_pct": 80}):
            assert _post(c, token, body).status_code == 200, body


@respx.mock
def test_oversized_body_is_413(table):  # noqa: F811
    pk, kid = _keys()
    token = _new_token(pk, kid, "user-a")
    with _client() as c:
        r = _post(c, token, json.dumps({"steps": 1, "pad": "x" * 5000}))
    assert r.status_code == 413


@respx.mock
def test_upsert_is_idempotent_and_last_value_wins(table):  # noqa: F811
    pk, kid = _keys()
    token = _new_token(pk, kid, "user-a")
    today = today_rome().isoformat()
    with _client() as c:
        for steps, kg in ((3000, 80.0), (3000, 80.0), (9000, 79.4)):
            assert _post(c, token, {"steps": steps, "weight_kg": kg}).status_code == 200
    with _Session(_tok(pk, kid, "user-a")) as s:
        assert s.call("get_daily_steps", from_date=today, to_date=today) == (
            False,
            {"steps": [{"date": today, "steps": 9000}]},
        )
        assert s.call("get_weight_history")[1]["weights"] == [{"date": today, "kg": 79.4}]


@respx.mock
def test_two_users_are_isolated(table):  # noqa: F811
    pk, kid = _keys()
    ta, tb = _new_token(pk, kid, "user-a"), _new_token(pk, kid, "user-b")
    today = today_rome().isoformat()
    with _client() as c:
        _post(c, ta, {"steps": 111, "weight_kg": 70})
        _post(c, tb, {"steps": 222, "weight_kg": 90})
    for sub, steps, kg in (("user-a", 111, 70.0), ("user-b", 222, 90.0)):
        with _Session(_tok(pk, kid, sub)) as s:
            assert s.call("get_daily_steps", from_date=today, to_date=today)[1]["steps"] == [{"date": today, "steps": steps}]
            assert s.call("get_weight_history")[1]["weights"][0]["kg"] == kg
    # revocare il token di A non tocca quello di B
    with _Session(_tok(pk, kid, "user-a")) as s:
        s.call("revoke_import_token")
    with _client() as c:
        assert _post(c, tb, {"steps": 5}).status_code == 200


@respx.mock
def test_import_token_is_useless_on_other_endpoints_and_jwt_on_import(table):  # noqa: F811
    pk, kid = _keys()
    token = _new_token(pk, kid, "user-a")
    with _client() as c:
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"})
        assert r.status_code == 401
        assert _post(c, _tok(pk, kid, "user-a"), {"steps": 1}).status_code == 401  # un JWT non e' un token di import
        assert c.get(URL).status_code == 405


@respx.mock
@pytest.mark.asyncio
async def test_rate_limit_per_token_and_window(table):  # noqa: F811
    import boto3
    from starlette.requests import Request

    pk, kid = _keys()
    ta, tb = _new_token(pk, kid, "user-a"), _new_token(pk, kid, "user-b")
    tbl = boto3.resource("dynamodb").Table("nutrition")

    def req(token):
        body = b'{"steps": 1}'
        sent = False

        async def receive():
            nonlocal sent
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        return Request(
            {"type": "http", "method": "POST", "path": URL, "query_string": b"",
             "headers": [(b"authorization", f"Bearer {token}".encode())]},
            receive,
        )

    t0 = datetime(2026, 12, 5, 10, 30, 0, tzinfo=UTC)
    codes = [(await health_import.handle(req(ta), tbl, now=t0)).status_code for _ in range(61)]
    assert codes[:60] == [200] * 60 and codes[60] == 429
    limited = await health_import.handle(req(ta), tbl, now=t0)
    assert limited.headers["Retry-After"] == str(3600 - 30 * 60)
    assert (await health_import.handle(req(tb), tbl, now=t0)).status_code == 200  # altro token: contatore suo
    t1 = datetime(2026, 12, 5, 11, 0, 0, tzinfo=UTC)
    assert (await health_import.handle(req(ta), tbl, now=t1)).status_code == 200  # nuova finestra


@respx.mock
def test_no_health_data_or_token_in_logs(table, caplog):  # noqa: F811
    pk, kid = _keys()
    token = _new_token(pk, kid, "user-a")
    caplog.set_level(logging.DEBUG)
    with _client() as c:
        _post(c, token, {"weight_kg": 81.234, "steps": 7777, "body_fat_pct": 19.9})
        _post(c, token, {"weight_kg": "secret-weight"})
        _post(c, token + "x", {"steps": 1})
    log = caplog.text
    assert token not in log and "7777" not in log and "81.2" not in log and "secret-weight" not in log


@respx.mock
def test_unexpected_error_is_500_and_logs_only_the_type(table, caplog, monkeypatch):  # noqa: F811
    pk, kid = _keys()
    token = _new_token(pk, kid, "user-a")

    def boom(*a, **k):
        raise RuntimeError("weight 81.234 token " + token)

    monkeypatch.setattr(health_import, "save", boom)
    with _client() as c:
        r = _post(c, token, {"weight_kg": 81.234})
    assert r.status_code == 500 and r.json() == {"error": "internal_error"}
    assert token not in caplog.text and "81.234" not in caplog.text and "RuntimeError" in caplog.text


@respx.mock
def test_get_daily_steps_range_checks(table):  # noqa: F811
    pk, kid = _keys()
    with _Session(_tok(pk, kid, "user-a")) as s:
        assert s.call("get_daily_steps", from_date="2026-12-03", to_date="2026-12-01")[0] is True
        assert s.call("get_daily_steps", from_date="bad", to_date="2026-12-01")[0] is True
        assert s.call("get_daily_steps", from_date=today_rome().isoformat(), to_date=today_rome().isoformat()) == (False, {"steps": []})
