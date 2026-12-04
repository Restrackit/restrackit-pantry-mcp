import json
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from pantry_mcp import context
from pantry_mcp.config import get_settings
from pantry_mcp.cookidoo import service, tools
from pantry_mcp.cookidoo.schemas import CustomRecipe, Step
from tests.test_server import _settings_env  # noqa: F401


@pytest.fixture
def configured(monkeypatch, _settings_env):  # noqa: F811
    monkeypatch.setenv("COOKIDOO_SECRET_NAME", "pantry-mcp/cookidoo")
    get_settings.cache_clear()
    accounts = {
        "sub-a": {"email": "a@example.com", "password": "pw"},
    }
    monkeypatch.setattr(tools, "_accounts", lambda name: accounts)
    token = context.current_user_sub.set("sub-a")
    yield accounts
    context.current_user_sub.reset(token)
    get_settings.cache_clear()


def _fake_client(api, seen=None):
    @asynccontextmanager
    async def cm(email, password, country, language):
        if seen is not None:
            seen.append((email, country, language))
        yield api

    return cm


async def test_not_configured_fails_closed(monkeypatch, _settings_env):  # noqa: F811
    monkeypatch.delenv("COOKIDOO_SECRET_NAME", raising=False)
    get_settings.cache_clear()
    with pytest.raises(ToolError, match="not configured"):
        await tools.cookidoo_list_custom_recipes()


async def test_search_requires_query_or_ingredients(configured):
    with pytest.raises(ToolError, match="query"):
        await tools.cookidoo_search_recipes()


async def test_search_formats_results_and_clamps_limit(configured, monkeypatch):
    seen, args = [], {}
    hit = SimpleNamespace(name="Risotto", id="r1", url="https://c/r1")

    async def fake_search(api, query, ingredients, max_total_time, max_results):
        args.update(ingredients=ingredients, max_results=max_results)
        return SimpleNamespace(recipes=[hit])

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(object(), seen))
    monkeypatch.setattr(service, "search_recipes", fake_search)
    out = await tools.cookidoo_search_recipes(
        ingredients="riso, funghi", max_results=999
    )
    assert "1. Risotto" in out and "ID: r1" in out
    assert args == {"ingredients": ["riso", "funghi"], "max_results": 30}
    assert seen == [("a@example.com", "it", "it-IT")]


async def test_errors_do_not_leak_details(configured, monkeypatch):
    class Boom:
        async def list_custom_recipes(self):
            raise RuntimeError("login failed for a@example.com pw")

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(Boom()))
    with pytest.raises(ToolError) as exc:
        await tools.cookidoo_list_custom_recipes()
    assert "a@example.com" not in str(exc.value) and "pw" not in str(exc.value)
    assert "RuntimeError" in str(exc.value)


async def test_get_recipe_formats_steps_without_markup(configured, monkeypatch):
    recipe = SimpleNamespace(
        name="Zuppa",
        id="r2",
        serving_size=4,
        active_time=600,
        total_time=1800,
        difficulty="easy",
        utensils=["TM6"],
        notes=["<b>Nota</b>"],
        url="https://c/r2",
        ingredients=[
            SimpleNamespace(description="1", name="cipolla", preparation="a pezzi")
        ],
        step_groups=[
            SimpleNamespace(
                title="",
                recipe_steps=[SimpleNamespace(formatted_text="Tritare <b>3 sec</b>")],
            )
        ],
    )

    class Api:
        async def get_recipe_details(self, rid):
            assert rid == "r2"
            return recipe

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(Api()))
    out = await tools.cookidoo_get_recipe("r2")
    assert (
        "1. Tritare 3 sec" in out
        and "- 1 cipolla, a pezzi" in out
        and "Nota" in out
        and "<b>" not in out
    )


def test_accounts_parsed_and_cached_with_ttl(monkeypatch):
    calls = []

    class Sm:
        def get_secret_value(self, SecretId):
            calls.append(SecretId)
            return {"SecretString": json.dumps({"s": {"email": "e", "password": "p"}})}

    now = [1000.0]
    monkeypatch.setattr(tools.boto3, "client", lambda name: Sm())
    monkeypatch.setattr(tools.time, "time", lambda: now[0])
    monkeypatch.setattr(tools, "_accounts_cache", None)
    assert tools._accounts("x")["s"]["email"] == "e"
    now[0] += 60
    tools._accounts("x")
    assert len(calls) == 1
    now[0] += 400
    tools._accounts("x")
    assert len(calls) == 2


async def test_user_gets_own_account_and_no_fallback(configured, monkeypatch):
    seen = []

    class Api:
        async def list_custom_recipes(self):
            return []

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(Api(), seen))
    await tools.cookidoo_list_custom_recipes()
    assert [e for e, _, _ in seen] == ["a@example.com"]
    context.current_user_sub.set("sub-b")  # non nella mappa: nessun fallback
    with pytest.raises(ToolError, match="No Cookidoo account"):
        await tools.cookidoo_list_custom_recipes()
    assert len(seen) == 1


async def test_missing_sub_fails_closed(configured):
    context.current_user_sub.set("")
    with pytest.raises(ToolError, match="identity"):
        await tools.cookidoo_list_custom_recipes()


async def test_create_converts_steps_and_uses_user_device(configured, monkeypatch):
    sent = {}

    class Api:
        async def create_custom_recipe(self, rec):
            sent["rec"] = rec
            return SimpleNamespace(name=rec.name, id="X1", url="https://c/X1")

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(Api()))
    recipe = CustomRecipe(
        name="Zuppa",
        ingredients=["1 cipolla"],
        steps=[
            "Pulire",
            Step(
                text="Cuocere {settings}.",
                settings=[{"time": 180, "temperature": "100", "speed": "1"}],
            ),
        ],
        servings=2,
        prep_time=10,
        total_time=30,
    )
    out = await tools.cookidoo_create_recipe(recipe)
    assert "created" in out and "ID: X1" in out
    rec = sent["rec"]
    assert rec.active_time == 600 and rec.total_time == 1800
    assert [t.value for t in rec.tools] == ["TM6"]
    assert rec.instructions[0] == "Pulire"
    assert (
        "{settings}" not in rec.instructions[1].text
    )  # sostituito dalle impostazioni scritte


async def test_update_targets_given_id_and_is_per_user(configured, monkeypatch):
    seen = {}

    class Api:
        async def update_custom_recipe(self, rid, rec):
            seen["id"] = rid
            return SimpleNamespace(name=rec.name, id=rid, url="u")

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(Api()))
    recipe = CustomRecipe(name="Z", ingredients=["a"], steps=["b"])
    assert "updated" in await tools.cookidoo_update_recipe("ID9", recipe)
    assert seen["id"] == "ID9"
    context.current_user_sub.set("sub-b")  # non collegato: nessuna scrittura
    with pytest.raises(ToolError, match="No Cookidoo account"):
        await tools.cookidoo_update_recipe("ID9", recipe)


async def test_get_custom_recipe_roundtrips_to_editable_json(configured, monkeypatch):
    r = SimpleNamespace(
        name="Z",
        ingredients=["1 uovo"],
        serving_size=2,
        active_time=300,
        total_time=900,
        hints=None,
        url="https://c/z",
    )

    async def fake_get(api, rid):
        return r, ["Sbattere"]

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(object()))
    monkeypatch.setattr(service, "get_custom_recipe", fake_get)
    out = await tools.cookidoo_get_custom_recipe("Z1")
    data = json.loads(out.split("\n\n", 1)[1])
    CustomRecipe.model_validate(
        data
    )  # il JSON restituito e' accettato da create/update
    assert data["steps"] == ["Sbattere"] and data["prep_time"] == 5


async def test_week_plan_lists_catalogue_and_custom(configured, monkeypatch):
    got = {}
    day = SimpleNamespace(
        id="2026-12-07",
        title="lunedi",
        recipes=[
            SimpleNamespace(name="Risotto", id="r1", total_time=1800, is_custom=False),
            SimpleNamespace(name="Mia", id="C1", total_time=600, is_custom=True),
        ],
    )

    class Api:
        async def get_recipes_in_calendar_week(self, when, resolve_custom_recipes):
            got.update(when=when, resolve=resolve_custom_recipes)
            return [day, SimpleNamespace(id="2026-12-08", title="martedi", recipes=[])]

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(Api()))
    out = await tools.cookidoo_get_week_plan("2026-12-07")
    assert got == {"when": date(2026, 12, 7), "resolve": True}
    assert (
        "- Risotto (ID: r1, 30 min)" in out and "- Mia (ID: C1, 10 min, custom)" in out
    )
    assert "2026-12-08 martedi\n  -" in out


async def test_plan_routes_custom_vs_catalogue_and_validates(configured, monkeypatch):
    calls = []

    class Api:
        async def add_recipes_to_calendar(self, when, ids):
            calls.append(("cat", when, ids))
            return SimpleNamespace(recipes=[SimpleNamespace(name="Risotto")])

        async def add_custom_recipes_to_calendar(self, when, ids):
            calls.append(("custom", when, ids))
            return SimpleNamespace(recipes=[])

        async def remove_custom_recipe_from_calendar(self, when, rid):
            calls.append(("rm-custom", when, rid))

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(Api()))
    assert "Risotto" in await tools.cookidoo_plan_recipes("2026-12-09", ["r1"])
    assert "C1" in await tools.cookidoo_plan_recipes("2026-12-09", ["C1"], custom=True)
    await tools.cookidoo_unplan_recipe("2026-12-09", "C1", custom=True)
    assert [c[0] for c in calls] == ["cat", "custom", "rm-custom"]
    assert calls[0][1] == date(2026, 12, 9)
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        await tools.cookidoo_plan_recipes("domani", ["r1"])
    with pytest.raises(ToolError, match="between 1 and 10"):
        await tools.cookidoo_plan_recipes("2026-12-09", [])
    with pytest.raises(ToolError, match="day is required"):
        await tools.cookidoo_unplan_recipe("", "r1")
    context.current_user_sub.set("sub-b")  # non collegato: nessuna scrittura
    with pytest.raises(ToolError, match="No Cookidoo account"):
        await tools.cookidoo_plan_recipes("2026-12-09", ["r1"])


async def test_unlinked_error_shows_caller_sub(configured):
    context.current_user_sub.set("sub-xyz")
    with pytest.raises(ToolError, match=r"\(id: sub-xyz\)"):
        await tools.cookidoo_list_custom_recipes()


async def test_log_line_has_outcome_and_hash_but_no_secrets(
    configured, monkeypatch, caplog
):
    class Api:
        async def list_custom_recipes(self):
            raise RuntimeError("boom a@example.com pw")

    monkeypatch.setattr(service, "cookidoo_client", _fake_client(Api()))
    with (
        caplog.at_level("INFO", logger="pantry_mcp.cookidoo.tools"),
        pytest.raises(ToolError),
    ):
        await tools.cookidoo_list_custom_recipes()
    text = caplog.text
    assert "tool=cookidoo_list_custom_recipes" in text and "outcome=ToolError" in text
    assert (
        "sub-a" not in text
        and "a@example.com" not in text
        and "pw" not in text.replace("pwd", "")
    )


async def test_session_has_total_timeout(monkeypatch):
    seen = {}

    class FakeSession:
        def __init__(self, **kw):
            seen.update(kw)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeCookidoo:
        def __init__(self, session, cfg):
            pass

        async def login(self):
            pass

    monkeypatch.setattr(service, "ClientSession", FakeSession)
    monkeypatch.setattr(service, "Cookidoo", FakeCookidoo)
    async with service.cookidoo_client("e", "p", "it", "it-IT"):
        pass
    assert seen["timeout"].total == service.HTTP_TIMEOUT_S == 12


def test_tool_set_is_exactly_the_expected_one():
    names = {t for t in dir(tools) if t.startswith("cookidoo_")}
    assert names == {
        "cookidoo_search_recipes",
        "cookidoo_get_recipe",
        "cookidoo_list_custom_recipes",
        "cookidoo_get_custom_recipe",
        "cookidoo_create_recipe",
        "cookidoo_update_recipe",
        "cookidoo_get_week_plan",
        "cookidoo_plan_recipes",
        "cookidoo_unplan_recipe",
    }
