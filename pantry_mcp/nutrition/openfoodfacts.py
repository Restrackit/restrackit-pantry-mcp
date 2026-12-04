"""Client read-only per Open Food Facts.

Nessun log di query o valori nutrizionali. Nessun retry. Al server si invia
solo lo User-Agent fisso, mai dati dell'utente.
"""

import math
from importlib.metadata import PackageNotFoundError, version

import httpx

from pantry_mcp.nutrition.validation import BARCODE_RE, clean_label

_BASE = "https://world.openfoodfacts.org"
_FIELDS = "code,product_name,brands,nutriments"
_UNAVAILABLE = (
    "Open Food Facts is unavailable, enter the values manually with "
    "set_product_nutrition"
)
_RATE_LIMITED = (
    "Open Food Facts is rate limited, retry later or enter the values "
    "manually with set_product_nutrition"
)
_NUTRIMENTS = {
    "kcal": "energy-kcal_100g",
    "protein_g": "proteins_100g",
    "carbs_g": "carbohydrates_100g",
    "fat_g": "fat_100g",
    "fiber_g": "fiber_100g",
}


class OpenFoodFactsError(Exception):
    """Errore leggibile dall'utente, senza dettagli della richiesta."""


def _user_agent() -> str:
    try:
        v = version("restrackit-pantry-mcp")
    except PackageNotFoundError:
        v = "0"
    return f"restrackit-pantry-mcp/{v}"


def _num(x: object) -> float | None:
    # bool e' un int in Python: non e' un valore nutrizionale
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return float(x) if math.isfinite(x) else None


def _result(p: object) -> dict:
    p = p if isinstance(p, dict) else {}
    n = p.get("nutriments")
    n = n if isinstance(n, dict) else {}

    def text(key: str) -> str | None:
        v = p.get(key)
        return v.strip() or None if isinstance(v, str) else None

    return {
        "barcode": text("code"),
        "name": text("product_name"),
        "brand": text("brands"),
        **{k: _num(n.get(src)) for k, src in _NUTRIMENTS.items()},
    }


def _has_nutrition(result: dict) -> bool:
    """True se almeno un valore nutrizionale e' presente."""
    return any(result[k] is not None for k in _NUTRIMENTS)


async def search_open_food_facts(
    query: str | None = None,
    barcode: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> list[dict]:
    if (query is None) == (barcode is None):
        raise ValueError("provide exactly one of query or barcode")
    if barcode is not None:
        if not (isinstance(barcode, str) and BARCODE_RE.fullmatch(barcode)):
            raise ValueError("barcode must be 8 to 14 digits")
        url, params = f"{_BASE}/api/v2/product/{barcode}.json", {"fields": _FIELDS}
    else:
        url = f"{_BASE}/cgi/search.pl"
        params = {
            "search_terms": clean_label(query, "query"),
            "search_simple": 1,
            "action": "process",
            "json": 1,
            "page_size": 5,
            "fields": _FIELDS,
        }

    own = client is None
    http = client or httpx.AsyncClient()
    try:
        resp = await http.get(
            url,
            params=params,
            headers={"User-Agent": _user_agent()},
            timeout=httpx.Timeout(5.0),
        )
    except httpx.HTTPError:
        raise OpenFoodFactsError(_UNAVAILABLE) from None
    finally:
        if own:
            await http.aclose()

    if barcode is not None and resp.status_code == 404:
        return []
    if resp.status_code == 429:
        raise OpenFoodFactsError(_RATE_LIMITED)
    if resp.status_code != 200:
        raise OpenFoodFactsError(_UNAVAILABLE)
    try:
        data = resp.json()
    except ValueError:
        raise OpenFoodFactsError(_UNAVAILABLE) from None
    if not isinstance(data, dict):
        raise OpenFoodFactsError(_UNAVAILABLE)

    if barcode is not None:
        if data.get("status") != 1 or not isinstance(data.get("product"), dict):
            results = []
        else:
            results = [_result(data["product"])]
    else:
        products = data.get("products")
        if not isinstance(products, list):
            raise OpenFoodFactsError(_UNAVAILABLE)
        results = [_result(p) for p in products[:5]]
    # righe con solo barcode+nome (nessun valore) non servono al flusso di log
    return [r for r in results if _has_nutrition(r)]
