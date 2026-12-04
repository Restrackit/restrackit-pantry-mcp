from datetime import date, timedelta
from decimal import Decimal

import pytest

from pantry_mcp.nutrition.validation import (
    ROME,
    clean_label,
    normalize_name,
    parse_date,
    to_decimal,
    today_rome,
    validate_goals,
    validate_grams,
    validate_per_100g,
    validate_slot,
    validate_totals,
    validate_weight,
)

TODAY = date(2026, 12, 4)


def err(fn, *a, **kw) -> str:
    with pytest.raises(ValueError) as e:
        fn(*a, **kw)
    return str(e.value)


# --- to_decimal / today ---------------------------------------------------


def test_to_decimal_rounds_half_up_to_one_decimal():
    assert to_decimal(1.25) == Decimal("1.3")
    assert to_decimal("2.05") == Decimal("2.1")
    assert to_decimal(3) == Decimal("3.0")


@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), -float("inf"), "x", None, [1]])
def test_to_decimal_rejects_non_numbers(bad):
    err(to_decimal, bad)


@pytest.mark.parametrize("big", [1e30, 10**40, "1e30", Decimal("1e30"), -1e30])
def test_to_decimal_rejects_out_of_range_magnitude(big):
    msg = err(to_decimal, big, "grams")
    assert "grams" in msg and "out of range" in msg
    assert "30" not in msg and "40" not in msg


def test_validate_grams_huge_is_value_error():
    assert "grams" in err(validate_grams, 1e30)


def test_range_checks_run_after_rounding():
    assert validate_grams(5000.04) == Decimal("5000.0")
    assert "grams" in err(validate_grams, 5000.06)


def test_today_rome_uses_rome_timezone():
    assert ROME.key == "Europe/Rome"
    assert isinstance(today_rome(), date)


# --- parse_date -----------------------------------------------------------


def test_parse_date_default_is_today():
    assert parse_date(None, today=TODAY) == TODAY


def test_parse_date_boundaries():
    assert parse_date("2026-12-04", today=TODAY) == TODAY
    assert parse_date((TODAY - timedelta(days=365)).isoformat(), today=TODAY)
    assert "365" in err(parse_date, (TODAY - timedelta(days=366)).isoformat(), today=TODAY)


def test_parse_date_rejects_future_midnight_edge():
    # a mezzanotte di Roma "oggi" cambia: domani rispetto a today= e' futuro
    assert "future" in err(parse_date, "2026-12-05", today=TODAY)
    assert parse_date("2026-12-05", today=date(2026, 12, 5)) == date(2026, 12, 5)


@pytest.mark.parametrize("bad", ["2026-13-01", "20261204", "2026-1-4", "not a date", "", "2026-12-04T10:00"])
def test_parse_date_rejects_bad_format(bad):
    assert "YYYY-MM-DD" in err(parse_date, bad, today=TODAY)


# --- labels / names -------------------------------------------------------


def test_normalize_name_collapses_and_casefolds():
    assert normalize_name("  Pasta   INTEGRALE ") == "pasta integrale"
    assert normalize_name("Straße") == "strasse"


def test_clean_label_trims_and_limits():
    assert clean_label("  pane  ", "description") == "pane"
    assert clean_label("a" * 100, "description") == "a" * 100
    assert "description" in err(clean_label, "a" * 101, "description")
    assert "description" in err(clean_label, "   ", "description")
    assert "control" in err(clean_label, "a\x00b", "description")
    assert "control" in err(clean_label, "a\nb", "description")
    assert "control" in err(clean_label, "a\u2028b", "description")
    assert "control" in err(clean_label, "a\u2029b", "description")


def test_normalize_name_validates_like_label():
    err(normalize_name, "   ")
    err(normalize_name, "x" * 101)


# --- slot -----------------------------------------------------------------


@pytest.mark.parametrize("s", ["colazione", "pranzo", "cena", "spuntino"])
def test_slot_valid(s):
    assert validate_slot(s) == s


@pytest.mark.parametrize("s", ["Pranzo", "lunch", "", None, " cena"])
def test_slot_invalid(s):
    assert "slot" in err(validate_slot, s)


# --- grams ----------------------------------------------------------------


def test_grams_boundaries():
    assert validate_grams(0.1) == Decimal("0.1")
    assert validate_grams(5000) == Decimal("5000.0")
    assert "grams" in err(validate_grams, 0)
    assert "grams" in err(validate_grams, -1)
    assert "grams" in err(validate_grams, 5000.1)


# --- per 100 g ------------------------------------------------------------


def test_per_100g_ok_and_fiber_optional():
    r = validate_per_100g(900, 100, 0, 0)
    assert r == {
        "kcal": Decimal("900.0"),
        "protein_g": Decimal("100.0"),
        "carbs_g": Decimal("0.0"),
        "fat_g": Decimal("0.0"),
        "fiber_g": None,
    }
    assert validate_per_100g(100, 10, 20, 5, 3)["fiber_g"] == Decimal("3.0")


@pytest.mark.parametrize(
    "args,field",
    [
        ((900.1, 0, 0, 0), "kcal"),
        ((-0.1, 0, 0, 0), "kcal"),
        ((0, 100.1, 0, 0), "protein_g"),
        ((0, -1, 0, 0), "protein_g"),
        ((0, 0, 100.1, 0), "carbs_g"),
        ((0, 0, 0, 100.1), "fat_g"),
        ((0, 0, 0, 0, 100.1), "fiber_g"),
        ((0, 0, 0, 0, -1), "fiber_g"),
    ],
)
def test_per_100g_out_of_range(args, field):
    assert field in err(validate_per_100g, *args)


def test_per_100g_macro_sum_limit():
    validate_per_100g(0, 40, 30, 20, 10)  # == 100
    assert "100" in err(validate_per_100g, 0, 40, 30, 20, 10.1)
    validate_per_100g(0, 50, 50, 0)  # fiber None conta 0


# --- totals ---------------------------------------------------------------


def test_totals_ranges():
    r = validate_totals(10000, 2000, 2000, 2000, 2000)
    assert r["kcal"] == Decimal("10000.0")
    assert validate_totals(0, 0, 0, 0)["fiber_g"] is None
    assert "kcal" in err(validate_totals, 10000.1, 0, 0, 0)
    assert "protein_g" in err(validate_totals, 0, 2000.1, 0, 0)
    assert "carbs_g" in err(validate_totals, 0, 0, -1, 0)
    assert "fiber_g" in err(validate_totals, 0, 0, 0, 0, 2000.1)


# --- weight ---------------------------------------------------------------


def test_weight_boundaries_and_rounding():
    assert validate_weight(20) == Decimal("20.0")
    assert validate_weight(400) == Decimal("400.0")
    assert validate_weight(72.46) == Decimal("72.5")
    assert "weight" in err(validate_weight, 19.9)
    assert "weight" in err(validate_weight, 400.1)


# --- goals ----------------------------------------------------------------


def test_goals_partial_and_full():
    assert validate_goals(kcal=500) == {"kcal": Decimal("500.0")}
    assert validate_goals(protein_g=0) == {"protein_g": Decimal("0.0")}
    assert validate_goals(10000, 500) == {"kcal": Decimal("10000.0"), "protein_g": Decimal("500.0")}


def test_goals_limits_and_requirement():
    assert "kcal" in err(validate_goals, kcal=499.9)
    assert "kcal" in err(validate_goals, kcal=10000.1)
    assert "protein_g" in err(validate_goals, protein_g=500.1)
    assert "protein_g" in err(validate_goals, protein_g=-1)
    assert "at least one" in err(validate_goals)


# --- privacy: errors never echo the value ---------------------------------


@pytest.mark.parametrize(
    "fn,args",
    [
        (validate_grams, (99999,)),
        (validate_weight, (99999,)),
        (validate_per_100g, (99999, 0, 0, 0)),
        (validate_per_100g, (0, 99999, 0, 0)),
        (validate_per_100g, (0, 0, 0, 0, 99999)),
        (validate_totals, (99999, 0, 0, 0)),
        (validate_totals, (0, 99999, 0, 0)),
        (validate_goals, (99999, None)),
        (validate_goals, (None, 99999)),
        (validate_grams, (12345.678,)),
    ],
)
def test_errors_do_not_echo_value(fn, args):
    msg = err(fn, *args)
    assert "99999" not in msg and "12345" not in msg


def test_text_errors_do_not_echo_value():
    assert "secretvalue" not in err(validate_slot, "secretvalue")
    assert "secretvalue" not in err(parse_date, "secretvalue", today=TODAY)
    assert "secretvalue" not in err(to_decimal, "secretvalue")
    assert "2020-01-01" not in err(parse_date, "2020-01-01", today=TODAY)
    assert "2027-01-01" not in err(parse_date, "2027-01-01", today=TODAY)
    assert "UNIQUEMARK" not in err(clean_label, "UNIQUEMARK" * 11, "description")
    assert "UNIQUEMARK" not in err(clean_label, "UNIQUEMARK\x00", "description")
