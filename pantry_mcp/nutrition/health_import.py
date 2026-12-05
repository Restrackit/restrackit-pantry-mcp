"""Import di peso, passi e grasso corporeo da Rapidi (iPhone), senza passare dall'AI.

Il token personale (`pmi_...`, 256 bit) vale solo per `POST /health-import`: ne
salviamo solo l'hash SHA-256, legato al `sub`. L'identita' viene sempre dal token,
mai dal body. Nessun log di dati di salute ne' del token: errori = tipo/campo, mai valori.
"""

import hashlib
import hmac
import json
import logging
import secrets
from datetime import UTC, date, datetime, timedelta

from starlette.requests import Request
from starlette.responses import JSONResponse

from pantry_mcp.config import get_settings
from pantry_mcp.nutrition.store import ImportStore, NutritionStore
from pantry_mcp.nutrition.validation import (
    parse_date,
    validate_body_fat,
    validate_steps,
    validate_weight,
)

logger = logging.getLogger(__name__)

IMPORT_PATH = "/health-import"
MAX_BODY_BYTES = 4096
RATE_LIMIT_PER_HOUR = 60
MAX_WEIGHT_KG = 300  # piu' stretto di log_weight (400): qui l'input arriva da uno script
_FIELDS = ("date", "weight_kg", "steps", "body_fat_pct")
_TOKEN_PREFIX = "pmi_"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- tool: ciclo di vita del token -----------------------------------------
async def create_token(store: NutritionStore, imports: ImportStore, sub: str) -> dict:
    """Genera un token nuovo, sostituendo (e quindi revocando) quello precedente."""
    old = store.get_import_token_hash()
    if old:
        imports.delete_token(old)
    token = _TOKEN_PREFIX + secrets.token_urlsafe(32)
    token_hash = hash_token(token)
    imports.put_token(token_hash, sub)
    store.put_import_token_hash(token_hash)
    return {
        "token": token,
        "endpoint": f"{get_settings().mcp_public_base_url}{IMPORT_PATH}",
        "replaced_previous": old is not None,
        "note": "Shown only once: it is not stored and cannot be recovered. Valid only for POST /health-import.",
    }


async def revoke_token(store: NutritionStore, imports: ImportStore) -> dict:
    old = store.get_import_token_hash()
    if old:
        imports.delete_token(old)
        store.delete_import_token_hash()
    return {"revoked": old is not None}


# --- tool: lettura ------------------------------------------------------
async def get_daily_steps(
    store: NutritionStore, from_date: str, to_date: str, *, today: date | None = None
) -> dict:
    start = parse_date(from_date, today=today)
    end = parse_date(to_date, today=today)
    if start > end:
        raise ValueError("from_date must not be after to_date")
    return {
        "steps": [
            {"date": i["sk"].split("#")[1], "steps": int(i["steps"])}
            for i in store.list_steps(start, end)
        ]
    }


# --- endpoint ---------------------------------------------------------------
def parse_body(raw: bytes, *, today: date | None = None) -> dict:
    """Valida il body; ValueError senza eco dei valori. Ritorna campi gia' normalizzati."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("body must be a JSON object") from None
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")  # noqa: TRY004 - contratto: sempre ValueError
    if unknown := sorted(set(body) - set(_FIELDS)):
        raise ValueError("unknown field(s): " + ", ".join(k[:40] for k in unknown))
    if not any(k in body for k in _FIELDS[1:]):
        raise ValueError("at least one of weight_kg, steps, body_fat_pct is required")
    date_value = body.get("date")
    if "date" in body and date_value is None:
        raise ValueError("date must be in YYYY-MM-DD format")
    out: dict = {"date": parse_date(date_value, today=today)}
    if "weight_kg" in body:
        out["weight_kg"] = validate_weight(body["weight_kg"], MAX_WEIGHT_KG)
    if "steps" in body:
        out["steps"] = validate_steps(body["steps"])
    if "body_fat_pct" in body:
        out["body_fat_pct"] = validate_body_fat(body["body_fat_pct"])
    return out


def save(store: NutritionStore, parsed: dict) -> dict:
    """Upsert per giorno: stessa logica di log_weight (un valore per giorno, vince l'ultimo invio)."""
    day = parsed["date"]
    saved: dict = {"date": day.isoformat()}
    if "weight_kg" in parsed:
        store.put_weight(day, parsed["weight_kg"])
        saved["weight_kg"] = float(parsed["weight_kg"])
    if "steps" in parsed:
        store.put_steps(day, parsed["steps"])
        saved["steps"] = parsed["steps"]
    if "body_fat_pct" in parsed:
        store.put_body_fat(day, parsed["body_fat_pct"])
        saved["body_fat_pct"] = float(parsed["body_fat_pct"])
    return saved


def _json(status: int, payload: dict, **headers: str) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers=headers or None)


async def _read_capped(request: Request) -> bytes | None:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > MAX_BODY_BYTES:
            return None
    return bytes(buf)


async def handle(request: Request, table, *, now: datetime | None = None) -> JSONResponse:
    """POST /health-import. `table` e' la tabella DynamoDB nutrizione (o None se spenta)."""
    raw = await _read_capped(request)
    if raw is None:
        return _json(413, {"error": "payload_too_large"})
    if table is None:
        return _json(503, {"error": "not_configured"})

    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""
    unauthorized = _json(401, {"error": "unauthorized"}, **{"WWW-Authenticate": "Bearer"})
    if not token:
        return unauthorized
    imports = ImportStore(table)
    token_hash = hash_token(token)
    try:
        found = imports.get_owner(token_hash)
        # confronto a tempo costante anche se la chiave e' gia' l'hash (cintura e bretelle)
        if found is None or not hmac.compare_digest(found[0], token_hash):
            return unauthorized
        sub = found[1]

        now = now or datetime.now(UTC)
        if imports.hit(
            token_hash,
            now.strftime("%Y%m%d%H"),
            int((now + timedelta(hours=2)).timestamp()),
        ) > RATE_LIMIT_PER_HOUR:
            retry = 3600 - (now.minute * 60 + now.second)
            return _json(429, {"error": "rate_limited"}, **{"Retry-After": str(retry)})

        try:
            parsed = parse_body(raw)
        except ValueError as error:
            return _json(422, {"error": "invalid_body", "detail": str(error)})
        return _json(200, {"saved": save(NutritionStore(table, sub), parsed)})
    except Exception as error:  # noqa: BLE001 (mai loggare dati/token: solo il tipo)
        logger.error("health-import failed: %s", type(error).__name__)
        return _json(500, {"error": "internal_error"})

