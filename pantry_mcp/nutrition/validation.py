"""Validazione pura degli input nutrition.

Tutti gli errori sono ValueError che nominano campo e limite, MAI il valore
ricevuto (dati di salute: niente eco nei messaggi).
"""

import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

ROME = ZoneInfo("Europe/Rome")

SLOTS = ("colazione", "pranzo", "cena", "spuntino")
BARCODE_RE = re.compile(r"[0-9]{8,14}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")
_TENTH = Decimal("0.1")


def today_rome() -> date:
    return datetime.now(ROME).date()


def to_decimal(x: object, field: str = "value") -> Decimal:
    """Numero -> Decimal arrotondato a 0.1 (ROUND_HALF_UP); rifiuta bool, NaN, inf."""
    if isinstance(x, bool) or not isinstance(x, (int, float, Decimal, str)):
        raise ValueError(f"{field} must be a number")  # noqa: TRY004 - contratto: sempre ValueError
    try:
        d = Decimal(str(x))
    except InvalidOperation:
        raise ValueError(f"{field} must be a number") from None
    if not d.is_finite():
        raise ValueError(f"{field} must be a finite number")
    try:
        return d.quantize(_TENTH, rounding=ROUND_HALF_UP)
    except InvalidOperation:  # valori enormi: precisione del contesto superata
        raise ValueError(f"{field} is out of range") from None


def _ranged(x: object, field: str, lo: float, hi: float, *, lo_exclusive: bool = False) -> Decimal:
    d = to_decimal(x, field)
    if d < Decimal(str(lo)) or (lo_exclusive and d == Decimal(str(lo))) or d > Decimal(str(hi)):
        op = ">" if lo_exclusive else ">="
        raise ValueError(f"{field} must be {op} {lo:g} and <= {hi:g}")
    return d


def clean_label(text: str, field: str) -> str:
    if not isinstance(text, str):
        raise ValueError(f"{field} must be a string")  # noqa: TRY004
    text = text.strip()
    if not text:
        raise ValueError(f"{field} must not be empty")
    if len(text) > 100:
        raise ValueError(f"{field} must be at most 100 characters")
    if _CONTROL_RE.search(text):
        raise ValueError(f"{field} must not contain control characters")
    return text


def normalize_name(name: str) -> str:
    """Chiave prodotto: trim + spazi interni compressi + casefold."""
    return " ".join(clean_label(name, "product_name").split()).casefold()


def parse_date(value: str | None, *, today: date | None = None) -> date:
    today = today or today_rome()
    if value is None:
        return today
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise ValueError("date must be in YYYY-MM-DD format")
    try:
        d = date.fromisoformat(value)
    except ValueError:
        raise ValueError("date must be a valid calendar date in YYYY-MM-DD format") from None
    if d > today:
        raise ValueError("date must not be in the future")
    if d < today - timedelta(days=365):
        raise ValueError("date must not be older than 365 days")
    return d


def validate_slot(slot: object) -> str:
    if slot not in SLOTS:
        raise ValueError("slot must be one of: " + ", ".join(SLOTS))
    return slot  # type: ignore[return-value]


def validate_grams(g: object) -> Decimal:
    return _ranged(g, "grams", 0, 5000, lo_exclusive=True)


def _macros(
    kcal, protein_g, carbs_g, fat_g, fiber_g, kcal_max: float, macro_max: float
) -> dict[str, Decimal | None]:
    out: dict[str, Decimal | None] = {
        "kcal": _ranged(kcal, "kcal", 0, kcal_max),
        "protein_g": _ranged(protein_g, "protein_g", 0, macro_max),
        "carbs_g": _ranged(carbs_g, "carbs_g", 0, macro_max),
        "fat_g": _ranged(fat_g, "fat_g", 0, macro_max),
        "fiber_g": None if fiber_g is None else _ranged(fiber_g, "fiber_g", 0, macro_max),
    }
    return out


def validate_per_100g(kcal, protein_g, carbs_g, fat_g, fiber_g=None) -> dict[str, Decimal | None]:
    out = _macros(kcal, protein_g, carbs_g, fat_g, fiber_g, 900, 100)
    total = sum((v for k, v in out.items() if k != "kcal" and v is not None), Decimal(0))
    if total > 100:
        raise ValueError("protein_g + carbs_g + fat_g + fiber_g must be <= 100 per 100 g")
    return out


def validate_totals(kcal, protein_g, carbs_g, fat_g, fiber_g=None) -> dict[str, Decimal | None]:
    """Totali di un intero pasto a testo libero: kcal <= 10000, macro <= 2000."""
    return _macros(kcal, protein_g, carbs_g, fat_g, fiber_g, 10000, 2000)


def validate_weight(kg: object, hi: float = 400) -> Decimal:
    return _ranged(kg, "weight_kg", 20, hi)


def validate_body_fat(pct: object) -> Decimal:
    return _ranged(pct, "body_fat_pct", 1, 80)


def validate_steps(steps: object) -> int:
    """Passi giornalieri: numero intero 0-100000 (8432.0 ok; 8432.5, bool, NaN, stringhe no)."""
    if isinstance(steps, bool) or not isinstance(steps, (int, float)):
        raise ValueError("steps must be a number")  # noqa: TRY004 - contratto: sempre ValueError
    if isinstance(steps, float) and not steps.is_integer():  # False anche per NaN e inf
        raise ValueError("steps must be a whole number")
    if not 0 <= steps <= 100000:
        raise ValueError("steps must be >= 0 and <= 100000")
    return int(steps)


def validate_goals(kcal=None, protein_g=None) -> dict[str, Decimal]:
    if kcal is None and protein_g is None:
        raise ValueError("at least one of kcal, protein_g is required")
    out: dict[str, Decimal] = {}
    if kcal is not None:
        out["kcal"] = _ranged(kcal, "kcal", 500, 10000)
    if protein_g is not None:
        out["protein_g"] = _ranged(protein_g, "protein_g", 0, 500)
    return out
