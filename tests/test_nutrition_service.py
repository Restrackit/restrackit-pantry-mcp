from datetime import date

import boto3
import pytest
from moto import mock_aws

from pantry_mcp.nutrition import service as s
from pantry_mcp.nutrition.store import NutritionStore

T = date(2026, 12, 4)
ID_RE = r"\d{4}-\d{2}-\d{2}_[0-9a-f]{32}"


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(k, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    with mock_aws():
        yield boto3.resource("dynamodb").create_table(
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
def st(table):
    return NutritionStore(table, "user-a")


async def _pasta(st, **kw):
    return await s.set_product_nutrition(
        st, "  Pasta   Integrale ", 350, 12, 70, 2, **kw
    )


async def test_product_roundtrip_and_unknown(st):
    out = await _pasta(st)
    assert out["name"] == "Pasta Integrale" and out["fiber_g"] is None
    assert "pk" not in out and isinstance(out["kcal"], float)
    got = await s.get_product_nutrition(st, "pasta integrale")
    assert got["kcal"] == 350.0
    with pytest.raises(ValueError, match="unknown product"):
        await s.get_product_nutrition(st, "nope")


async def test_product_validation(st):
    with pytest.raises(ValueError, match="source"):
        await _pasta(st, source="x")
    with pytest.raises(ValueError, match="barcode"):
        await _pasta(st, barcode="123")
    await _pasta(st, barcode="12345678", source="open_food_facts")


async def test_scaling_and_stored_at_write_time(st):
    await _pasta(st)
    m = await s.log_meal(
        st, "pranzo", product_name="pasta integrale", grams=150, today=T
    )
    assert (m["kcal"], m["protein_g"], m["carbs_g"], m["fat_g"]) == (
        525.0,
        18.0,
        105.0,
        3.0,
    )
    assert m["fiber_g"] is None and m["label"] == "Pasta Integrale"
    await s.set_product_nutrition(st, "pasta integrale", 100, 1, 1, 1)
    d = await s.get_daily_summary(st, today=T)
    assert d["meals"][0]["kcal"] == 525.0


async def test_rounding(st):
    await s.set_product_nutrition(st, "x", 333, 3.3, 10, 1, 1)
    m = await s.log_meal(st, "cena", product_name="x", grams=10, today=T)
    assert m["kcal"] == 33.3 and m["protein_g"] == 0.3 and m["fiber_g"] == 0.1


async def test_unknown_product_and_modes(st):
    with pytest.raises(ValueError, match="unknown product"):
        await s.log_meal(st, "pranzo", product_name="zzz", grams=10, today=T)
    await _pasta(st)
    with pytest.raises(ValueError, match="mutually exclusive"):
        await s.log_meal(
            st, "pranzo", product_name="pasta integrale", grams=10, kcal=5, today=T
        )
    with pytest.raises(ValueError, match="grams"):
        await s.log_meal(st, "pranzo", product_name="pasta integrale", today=T)
    with pytest.raises(ValueError):
        await s.log_meal(st, "pranzo", today=T)
    with pytest.raises(ValueError, match="required"):
        await s.log_meal(st, "pranzo", description="x", kcal=1, today=T)
    with pytest.raises(ValueError, match="slot"):
        await s.log_meal(
            st, "brunch", description="x", kcal=1, protein_g=1, carbs_g=1, fat_g=1
        )


async def test_free_text_and_error_no_echo(st):
    m = await s.log_meal(
        st,
        "spuntino",
        description="pizza",
        kcal=800,
        protein_g=30,
        carbs_g=100,
        fat_g=25,
        fiber_g=4,
        grams=300,
        today=T,
    )
    assert m["grams"] == 300.0 and m["fiber_g"] == 4.0
    with pytest.raises(ValueError) as e:
        await s.log_meal(
            st, "cena", description="x", kcal=987654, protein_g=1, carbs_g=1, fat_g=1
        )
    assert "987654" not in str(e.value)


async def test_idempotent_replay(st):
    kw = {
        "description": "p",
        "kcal": 100,
        "protein_g": 1,
        "carbs_g": 1,
        "fat_g": 1,
        "today": T,
    }
    a = await s.log_meal(st, "pranzo", request_id="r1", **kw)
    b = await s.log_meal(st, "pranzo", request_id="r1", **{**kw, "kcal": 999})
    assert a["meal_id"] == b["meal_id"] and b["kcal"] == 100.0
    c = await s.log_meal(st, "pranzo", **kw)
    d = await s.log_meal(st, "pranzo", **kw)
    assert c["meal_id"] != d["meal_id"]
    assert len((await s.get_daily_summary(st, today=T))["meals"]) == 3


async def test_delete(st):
    m = await s.log_meal(
        st, "cena", description="p", kcal=1, protein_g=1, carbs_g=1, fat_g=1, today=T
    )
    assert (await s.delete_meal(st, m["meal_id"])) == {"deleted": True}
    assert (await s.delete_meal(st, m["meal_id"])) == {"deleted": False}
    for bad in (
        "x",
        "2026-12-04_abc",
        "2026-13-40_" + "a" * 32,
        "2026-12-04_" + "A" * 32,
        "2026-12-04_" + "a" * 32 + "\n",
    ):
        with pytest.raises(ValueError, match="meal_id"):
            await s.delete_meal(st, bad)


async def test_delete_meal_of_another_owner_is_not_found(st, table):
    m = await s.log_meal(
        st, "cena", description="p", kcal=1, protein_g=1, carbs_g=1, fat_g=1, today=T
    )
    other = NutritionStore(table, "user-b")
    assert (await s.delete_meal(other, m["meal_id"])) == {"deleted": False}
    assert len((await s.get_daily_summary(st, today=T))["meals"]) == 1


async def test_unicode_digits_rejected(st):
    # \d di Python accetta cifre Unicode: barcode e meal_id devono accettare solo [0-9]
    with pytest.raises(ValueError, match="barcode"):
        await _pasta(st, barcode="١٢٣٤٥٦٧٨")
    m = await s.log_meal(
        st, "cena", description="p", kcal=1, protein_g=1, carbs_g=1, fat_g=1, today=T
    )
    day, h = m["meal_id"].split("_")
    # Cifre Unicode nell'hash: con [\da-f] il regex le accetterebbe e il delete
    # arriverebbe allo store; con [0-9a-f] il meal_id e' invalido prima.
    with pytest.raises(ValueError, match="meal_id"):
        await s.delete_meal(st, day + "_" + "٢" + h[1:])


async def test_daily_totals(st):
    for k in (100, 200):
        await s.log_meal(
            st,
            "pranzo",
            description="p",
            kcal=k,
            protein_g=10,
            carbs_g=1,
            fat_g=1,
            fiber_g=2 if k == 100 else None,
            today=T,
        )
    d = await s.get_daily_summary(st, today=T)
    assert d["totals"] == {
        "kcal": 300.0,
        "protein_g": 20.0,
        "carbs_g": 2.0,
        "fat_g": 2.0,
        "fiber_g": 2.0,
    }
    empty = await s.get_daily_summary(st, "2026-12-01", today=T)
    assert empty["meals"] == [] and empty["totals"]["kcal"] == 0.0


async def _meal(st, day, kcal, prot=10):
    await s.log_meal(
        st,
        "pranzo",
        day,
        description="p",
        kcal=kcal,
        protein_g=prot,
        carbs_g=1,
        fat_g=1,
        today=T,
    )


async def test_week_summary_gaps_goals_weight(st):
    await _meal(st, "2026-12-04", 2000, 100)
    await _meal(st, "2026-12-02", 1000, 50)
    await _meal(st, "2026-12-02", 500, 25)
    await _meal(st, "2026-11-20", 9999)  # fuori finestra
    await s.set_goals(st, kcal=1800)
    await s.log_weight(st, 80.0, "2026-11-30", today=T)
    await s.log_weight(st, 79.2, "2026-12-04", today=T)
    w = await s.get_week_summary(st, today=T)
    assert w["start_date"] == "2026-11-28" and len(w["days"]) == 7
    assert w["days_logged"] == 2
    by = {x["date"]: x for x in w["days"]}
    assert by["2026-12-03"]["logged"] is False and by["2026-12-03"]["kcal"] == 0.0
    assert by["2026-12-02"]["kcal"] == 1500.0
    assert w["average"]["kcal"] == 1750.0 and w["average"]["protein_g"] == 87.5
    assert w["goals_diff"] == {"kcal": -50.0}
    assert w["weight_change_kg"] == -0.8


async def test_week_summary_empty_and_weights_counts(st):
    w = await s.get_week_summary(st, today=T)
    assert w["days_logged"] == 0 and w["average"] is None and w["goals_diff"] == {}
    assert w["weight_change_kg"] is None
    await s.log_weight(st, 80, today=T)
    assert (await s.get_week_summary(st, today=T))["weight_change_kg"] is None


async def test_remaining(st):
    with pytest.raises(ValueError, match="set_goals"):
        await s.get_remaining_today(st, today=T)
    await s.set_goals(st, kcal=1000)
    await _meal(st, "2026-12-04", 1200)
    r = await s.get_remaining_today(st, today=T)
    assert r["remaining"] == {"kcal": -200.0} and r["consumed"] == {"kcal": 1200.0}
    await s.set_goals(st, protein_g=100)
    r = await s.get_remaining_today(st, today=T)
    assert r["remaining"] == {"kcal": -200.0, "protein_g": 90.0}


async def test_goals_merge(st):
    assert await s.get_goals(st) == {"kcal": None, "protein_g": None}
    await s.set_goals(st, kcal=2000)
    out = await s.set_goals(st, protein_g=120)
    assert out == {"kcal": 2000.0, "protein_g": 120.0}
    assert await s.set_goals(st, kcal=1900) == {"kcal": 1900.0, "protein_g": 120.0}
    with pytest.raises(ValueError):
        await s.set_goals(st)


async def test_weight_history(st):
    await s.log_weight(st, 80.04, "2026-12-01", today=T)
    await s.log_weight(st, 79.5, "2026-12-03", today=T)
    await s.log_weight(st, 90, "2026-10-01", today=T)
    h = await s.get_weight_history(st, 7, today=T)
    assert h["weights"] == [
        {"date": "2026-12-01", "kg": 80.0},
        {"date": "2026-12-03", "kg": 79.5},
    ]
    assert len((await s.get_weight_history(st, 365, today=T))["weights"]) == 3
    for bad in (0, 366, True, "7"):
        with pytest.raises(ValueError, match="days"):
            await s.get_weight_history(st, bad, today=T)
    with pytest.raises(ValueError, match="weight_kg"):
        await s.log_weight(st, 5, today=T)
