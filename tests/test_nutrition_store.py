from datetime import date
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

from pantry_mcp.nutrition.store import NutritionStore

D1, D2, D3 = date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(k, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    with mock_aws():
        ddb = boto3.resource("dynamodb")
        yield ddb.create_table(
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


@pytest.fixture
def a(table):
    return NutritionStore(table, "user-a")


@pytest.fixture
def b(table):
    return NutritionStore(table, "user-b")


def raw_items(table) -> list[dict]:
    # scan consentita solo nei test
    return sorted(table.scan()["Items"], key=lambda i: (i["pk"], i["sk"]))


class _SmallPages:
    """Proxy: forza Limit=1 su query per esercitare il ciclo di paginazione."""

    def __init__(self, table):
        self._t = table
        self.calls = 0

    def query(self, **kw):
        self.calls += 1
        return self._t.query(Limit=1, **kw)

    def __getattr__(self, n):
        return getattr(self._t, n)


@pytest.mark.parametrize("bad", ["", "  ", None, 5])
def test_owner_sub_required(table, bad):
    with pytest.raises(ValueError):
        NutritionStore(table, bad)


def test_product_roundtrip(a):
    assert a.get_product("pasta") is None
    a.put_product("pasta", {"kcal": Decimal("350.0")})
    got = a.get_product("pasta")
    assert got["kcal"] == Decimal("350.0") and got["sk"] == "PROD#pasta"
    a.put_product("pasta", {"kcal": Decimal("360.0")})
    assert a.get_product("pasta")["kcal"] == Decimal("360.0")


def test_caller_cannot_override_keys(a, table):
    a.put_product("x", {"pk": "USER#evil", "sk": "GOALS", "kcal": Decimal("1.0")})
    assert [i["pk"] for i in raw_items(table)] == ["USER#user-a"]
    assert a.get_product("x") is not None and a.get_goals() is None


def test_meal_put_and_replay_does_not_overwrite(a):
    item, created = a.put_meal(D1, "h1", {"kcal": Decimal("100.0")}, replay_safe=True)
    assert created and item["sk"] == "MEAL#2026-12-02#h1"
    again, created = a.put_meal(D1, "h1", {"kcal": Decimal("999.0")}, replay_safe=True)
    assert not created and again["kcal"] == Decimal("100.0")
    assert a.list_meals(D1, D1)[0]["kcal"] == Decimal("100.0")


def test_meal_without_replay_safe_overwrites(a):
    a.put_meal(D1, "h1", {"kcal": Decimal("1.0")}, replay_safe=False)
    _, created = a.put_meal(D1, "h1", {"kcal": Decimal("2.0")}, replay_safe=False)
    assert created and a.list_meals(D1, D1)[0]["kcal"] == Decimal("2.0")


def test_delete_meal(a):
    assert a.delete_meal(D1, "nope") is False
    a.put_meal(D1, "h1", {"kcal": Decimal("1.0")}, replay_safe=True)
    assert a.delete_meal(D1, "h1") is True
    assert a.delete_meal(D1, "h1") is False
    assert a.list_meals(D1, D1) == []


def test_list_meals_range_inclusive(a):
    for d, h in ((D1, "a"), (D1, "b"), (D2, "c"), (D3, "d"), (D3, "zz")):
        a.put_meal(d, h, {"n": h}, replay_safe=True)
    assert [m["n"] for m in a.list_meals(D1, D3)] == ["a", "b", "c", "d", "zz"]
    assert [m["n"] for m in a.list_meals(D2, D3)] == ["c", "d", "zz"]
    assert [m["n"] for m in a.list_meals(D1, D2)] == ["a", "b", "c"]
    assert [m["n"] for m in a.list_meals(D3, D3)] == ["d", "zz"]


def test_list_does_not_mix_item_types(a):
    a.put_meal(D1, "m", {"n": "m"}, replay_safe=True)
    a.put_weight(D1, Decimal("70.0"))
    a.put_goals({"kcal": Decimal("2000.0")})
    a.put_product("p", {"kcal": Decimal("1.0")})
    assert len(a.list_meals(D1, D3)) == 1
    assert len(a.list_weights(D1, D3)) == 1


def test_pagination_collects_all(a, table):
    for i in range(5):
        a.put_meal(D1, f"h{i}", {"n": i}, replay_safe=True)
    a.put_weight(D1, Decimal("70.0"))
    a.put_weight(D2, Decimal("71.0"))
    spy = _SmallPages(table)
    s = NutritionStore(spy, "user-a")
    assert len(s.list_meals(D1, D3)) == 5
    assert spy.calls >= 5
    assert len(s.list_weights(D1, D3)) == 2


def test_weight_roundtrip_and_overwrite(a):
    a.put_weight(D1, Decimal("70.5"))
    a.put_weight(D2, Decimal("70.0"))
    a.put_weight(D1, Decimal("69.9"))
    w = a.list_weights(D1, D2)
    assert [(i["sk"], i["kg"]) for i in w] == [
        ("WEIGHT#2026-12-02", Decimal("69.9")),
        ("WEIGHT#2026-12-03", Decimal("70.0")),
    ]
    assert a.list_weights(D3, D3) == []


def test_goals_roundtrip(a):
    assert a.get_goals() is None
    a.put_goals({"kcal": Decimal("2000.0")})
    a.put_goals({"kcal": Decimal("1900.0"), "protein_g": Decimal("120.0")})
    g = a.get_goals()
    assert g["kcal"] == Decimal("1900.0") and g["protein_g"] == Decimal("120.0")


# --- isolamento -----------------------------------------------------------
def _fill_a(a):
    a.put_product("pasta", {"kcal": Decimal("350.0")})
    a.put_meal(D1, "h1", {"kcal": Decimal("100.0")}, replay_safe=True)
    a.put_weight(D1, Decimal("70.0"))
    a.put_goals({"kcal": Decimal("2000.0")})


def test_b_reads_nothing_of_a(a, b):
    _fill_a(a)
    assert b.get_product("pasta") is None
    assert b.list_meals(D1, D3) == []
    assert b.list_weights(D1, D3) == []
    assert b.get_goals() is None


def test_b_cannot_delete_a_meal(a, b):
    _fill_a(a)
    assert b.delete_meal(D1, "h1") is False
    assert len(a.list_meals(D1, D1)) == 1


def test_same_ids_do_not_collide_or_alter(a, b, table):
    _fill_a(a)
    before = raw_items(table)
    # B scrive le stesse chiavi logiche: non deve toccare gli item di A
    b.put_product("pasta", {"kcal": Decimal("1.0")})
    _, created = b.put_meal(D1, "h1", {"kcal": Decimal("5.0")}, replay_safe=True)
    b.put_weight(D1, Decimal("50.0"))
    b.put_goals({"kcal": Decimal("900.0")})
    assert created
    a_items = [i for i in raw_items(table) if i["pk"] == "USER#user-a"]
    assert a_items == [i for i in before if i["pk"] == "USER#user-a"]
    assert len(raw_items(table)) == 2 * len(before)
    assert a.get_product("pasta")["kcal"] == Decimal("350.0")
    assert a.get_goals()["kcal"] == Decimal("2000.0")


def test_sub_prefix_is_not_a_leak(table):
    # "user" non deve vedere gli item di "user-a" (pk esatto, non prefisso);
    # nemmeno un sub che contiene '#': le chiavi restano nella sua partizione.
    a = NutritionStore(table, "user-a")
    _fill_a(a)
    for sub in ("user", "USER#user-a"):
        other = NutritionStore(table, sub)
        assert other.get_product("pasta") is None
        assert other.list_meals(D1, D3) == []
        assert other.list_weights(D1, D3) == []
        assert other.get_goals() is None
        assert other.delete_meal(D1, "h1") is False
    assert len(a.list_meals(D1, D1)) == 1

    hashy = NutritionStore(table, "USER#user-a")
    hashy.put_goals({"kcal": Decimal("1.0")})
    assert a.get_goals()["kcal"] == Decimal("2000.0")
    assert hashy.get_goals()["kcal"] == Decimal("1.0")
