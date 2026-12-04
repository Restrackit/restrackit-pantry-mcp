"""Orchestrazione nutrition: calcoli e riepiloghi sopra un NutritionStore.

Nessun log di valori (dati di salute). Errori = ValueError senza eco dei valori.
Ai chiamanti si restituiscono float, mai Decimal; pk/sk non escono mai.
"""

import hashlib
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal

from pantry_mcp.nutrition.store import NutritionStore
from pantry_mcp.nutrition.validation import (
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

_MEAL_ID_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})_([0-9a-f]{32})")
_BARCODE_RE = re.compile(r"[0-9]{8,14}")
_SOURCES = ("manual", "open_food_facts")
_MACROS = ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g")


def _f(x: Decimal | None) -> float | None:
    return None if x is None else float(x)


def _macros_out(item: dict) -> dict:
    return {k: _f(item.get(k)) for k in _MACROS}


def _meal_out(item: dict) -> dict:
    day = item["sk"].split("#")[1]
    return {
        "meal_id": f"{day}_{item['sk'].split('#')[2]}",
        "slot": item["slot"],
        "label": item["label"],
        "grams": _f(item.get("grams")),
        **_macros_out(item),
    }


def _sum(meals: list[dict]) -> dict[str, Decimal]:
    # fiber None conta 0
    return {
        k: sum((m.get(k) or Decimal(0) for m in meals), Decimal(0)) for k in _MACROS
    }


def _totals_out(totals: dict[str, Decimal]) -> dict:
    return {k: float(to_decimal(v)) for k, v in totals.items()}


def _day_of(item: dict) -> date:
    return date.fromisoformat(item["sk"].split("#")[1])


# --- prodotti -----------------------------------------------------------
async def set_product_nutrition(
    store: NutritionStore,
    name: str,
    kcal,
    protein_g,
    carbs_g,
    fat_g,
    fiber_g=None,
    source: str = "manual",
    barcode: str | None = None,
) -> dict:
    display = " ".join(clean_label(name, "name").split())
    key = normalize_name(name)
    if source not in _SOURCES:
        raise ValueError("source must be one of: " + ", ".join(_SOURCES))
    if barcode is not None and not (
        isinstance(barcode, str) and _BARCODE_RE.fullmatch(barcode)
    ):
        raise ValueError("barcode must be 8 to 14 digits")
    macros = validate_per_100g(kcal, protein_g, carbs_g, fat_g, fiber_g)
    item = {"display_name": display, **macros, "source": source, "barcode": barcode}
    store.put_product(key, item)
    return {"name": display, **_macros_out(item), "source": source, "barcode": barcode}


def _product_out(item: dict) -> dict:
    return {
        "name": item["display_name"],
        **_macros_out(item),
        "source": item.get("source"),
        "barcode": item.get("barcode"),
    }


async def get_product_nutrition(store: NutritionStore, name: str) -> dict:
    item = store.get_product(normalize_name(name))
    if item is None:
        raise ValueError("unknown product: call set_product_nutrition first")
    return _product_out(item)


# --- pasti --------------------------------------------------------------
async def log_meal(
    store: NutritionStore,
    meal_slot: str,
    date: str | None = None,
    product_name: str | None = None,
    grams=None,
    description: str | None = None,
    kcal=None,
    protein_g=None,
    carbs_g=None,
    fat_g=None,
    fiber_g=None,
    request_id: str | None = None,
    *,
    today=None,
) -> dict:
    slot = validate_slot(meal_slot)
    day = parse_date(date, today=today)
    free = (description, kcal, protein_g, carbs_g, fat_g, fiber_g)
    if product_name is not None:
        if any(v is not None for v in free):
            raise ValueError("product mode and free-text mode are mutually exclusive")
        if grams is None:
            raise ValueError("grams is required with product_name")
        g = validate_grams(grams)
        prod = store.get_product(normalize_name(product_name))
        if prod is None:
            raise ValueError(
                "unknown product: call set_product_nutrition first or log the meal as free text"
            )
        label = prod["display_name"]
        # macro scalati e fissati al momento della scrittura
        macros = {
            k: None if prod.get(k) is None else to_decimal(prod[k] * g / 100, k)
            for k in _MACROS
        }
    else:
        if description is None:
            raise ValueError(
                "either product_name with grams, or description with totals"
            )
        if any(v is None for v in (kcal, protein_g, carbs_g, fat_g)):
            raise ValueError(
                "kcal, protein_g, carbs_g, fat_g are required with description"
            )
        label = clean_label(description, "description")
        macros = validate_totals(kcal, protein_g, carbs_g, fat_g, fiber_g)
        g = None if grams is None else validate_grams(grams)
    if request_id is None:
        h = uuid.uuid4().hex
    else:
        h = hashlib.sha256(clean_label(request_id, "request_id").encode()).hexdigest()[
            :32
        ]
    item = {"slot": slot, "label": label, "grams": g, **macros}
    stored, _ = store.put_meal(day, h, item, replay_safe=request_id is not None)
    return _meal_out(stored)


async def delete_meal(store: NutritionStore, meal_id: str) -> dict:
    m = _MEAL_ID_RE.fullmatch(meal_id) if isinstance(meal_id, str) else None
    if m is None:
        raise ValueError("meal_id is not valid")
    try:
        day = date.fromisoformat(m.group(1))
    except ValueError:
        raise ValueError("meal_id is not valid") from None
    return {"deleted": store.delete_meal(day, m.group(2))}


async def get_daily_summary(
    store: NutritionStore, date: str | None = None, *, today=None
) -> dict:
    day = parse_date(date, today=today)
    items = store.list_meals(day, day)
    return {
        "date": day.isoformat(),
        "meals": [_meal_out(i) for i in items],
        "totals": _totals_out(_sum(items)),
    }


# --- riepiloghi ---------------------------------------------------------
def _goals_out(item: dict | None) -> dict:
    item = item or {}
    return {k: _f(item.get(k)) for k in ("kcal", "protein_g")}


async def get_week_summary(
    store: NutritionStore, end_date: str | None = None, *, today=None
) -> dict:
    end = parse_date(end_date, today=today)
    start = end - timedelta(days=6)
    by_day: dict[date, list[dict]] = {}
    for i in store.list_meals(start, end):
        by_day.setdefault(_day_of(i), []).append(i)
    days = []
    for n in range(7):
        d = start + timedelta(days=n)
        meals = by_day.get(d, [])
        days.append(
            {"date": d.isoformat(), "logged": bool(meals), **_totals_out(_sum(meals))}
        )
    logged = [x for x in days if x["logged"]]
    average = None
    if logged:
        average = {
            k: float(to_decimal(sum(Decimal(str(x[k])) for x in logged) / len(logged)))
            for k in _MACROS
        }
    goals = _goals_out(store.get_goals())
    diff = {
        k: float(to_decimal(Decimal(str(average[k])) - Decimal(str(goals[k]))))
        for k in goals
        if average is not None and goals[k] is not None
    }
    weights = [w["kg"] for w in store.list_weights(start, end)]
    change = float(to_decimal(weights[-1] - weights[0])) if len(weights) >= 2 else None
    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "days": days,
        "days_logged": len(logged),
        "average": average,
        "goals_diff": diff,
        "weight_change_kg": change,
    }


async def get_remaining_today(store: NutritionStore, *, today=None) -> dict:
    day = parse_date(None, today=today)
    goals = _goals_out(store.get_goals())
    active = [k for k, v in goals.items() if v is not None]
    if not active:
        raise ValueError("no goals set: call set_goals first")
    totals = _sum(store.list_meals(day, day))
    return {
        "date": day.isoformat(),
        "consumed": {k: float(totals[k]) for k in active},
        "remaining": {
            k: float(to_decimal(Decimal(str(goals[k])) - totals[k])) for k in active
        },
    }


# --- peso ---------------------------------------------------------------
async def log_weight(
    store: NutritionStore, kg, date: str | None = None, *, today=None
) -> dict:
    day = parse_date(date, today=today)
    w = validate_weight(kg)
    store.put_weight(day, w)
    return {"date": day.isoformat(), "kg": float(w)}


async def get_weight_history(
    store: NutritionStore, days: int = 30, *, today=None
) -> dict:
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 365:
        raise ValueError("days must be an integer between 1 and 365")
    end = today or today_rome()
    start = end - timedelta(days=days - 1)
    items = store.list_weights(start, end)
    return {
        "weights": [
            {"date": i["sk"].split("#")[1], "kg": float(i["kg"])} for i in items
        ]
    }


# --- obiettivi ----------------------------------------------------------
async def set_goals(store: NutritionStore, kcal=None, protein_g=None) -> dict:
    new = validate_goals(kcal, protein_g)
    merged = {
        k: v for k, v in (store.get_goals() or {}).items() if k in ("kcal", "protein_g")
    }
    merged.update(new)
    store.put_goals(merged)
    return _goals_out(merged)


async def get_goals(store: NutritionStore) -> dict:
    return _goals_out(store.get_goals())
