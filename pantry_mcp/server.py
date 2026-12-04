"""MCP server exposing the pantry tools over streamable HTTP, bearer-protected.

Uses ``mcp`` 2.x, where the v1 ``FastMCP`` class was renamed ``MCPServer``
(module ``mcp.server.mcpserver``); the ``.tool()`` decorator and
``.streamable_http_app()`` method keep the same signature as v1, so only the
import needs adapting.
"""

import logging
from contextvars import ContextVar
from functools import lru_cache, wraps
from typing import Any

import boto3
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from pantry_mcp.auth.exchange import TokenExchanger
from pantry_mcp.auth.jwks import JWTValidationError, validate_user_token
from pantry_mcp.config import get_settings
from pantry_mcp.nutrition import service as nutrition
from pantry_mcp.nutrition.openfoodfacts import (
    OpenFoodFactsError,
    search_open_food_facts,
)
from pantry_mcp.nutrition.store import NutritionStore
from pantry_mcp.pantry import service as pantry
from pantry_mcp.pantry.client import RestrackitClient

_SERVER_INSTRUCTIONS = """\
Personal pantry and nutrition server, multi-user.

Pantry tools read and update the household inventory stored in restrackit-core
(products, purchases, consumption, moves, deletes). Nutrition tools keep
per-user health data in DynamoDB: foods saved with per-100 g values, logged
meals, weight and daily goals. The two domains are separate: nutrition tools
never touch the pantry or restrackit-core.

Typical workflows:
- Groceries: add_purchase per item, reusing existing product names.
- Pantry questions: get_pantry_status shows quantities, locations and expiry;
  check what is about to expire before planning meals.
- Consumption: record_consumption draws from open batches, oldest first.
- Logging food: search_open_food_facts first, show the candidates to the user,
  then set_product_nutrition with the confirmed values, then log_meal with
  grams. Always reuse the same request_id when retrying the same meal.
- Free-text meals: log_meal with description and totals.

Rules: dates are YYYY-MM-DD in Europe/Rome, omit for today; never invent
nutrition values; delete_meal and other destructive deletions only after
explicit user confirmation; never ask for or pass user/sub/store parameters —
identity always comes from the logged-in user's token.
"""

mcp = MCPServer("restrackit-pantry-mcp", instructions=_SERVER_INSTRUCTIONS)

# boto3/botocore a DEBUG loggano parametri e risposte complete di ogni chiamata
# DynamoDB (peso, pasti, macro): li teniamo ad almeno WARNING anche se qualcuno
# alza il root logger.
for _name in ("boto3", "botocore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

_current_user_token: ContextVar[str] = ContextVar("current_user_token")
_current_store_id: ContextVar[int] = ContextVar("current_store_id")
# `sub` del token già validato: unico proprietario dei dati nutrizione.
_current_user_sub: ContextVar[str] = ContextVar("current_user_sub")

# Un solo TokenExchanger per processo: è stateless verso Keycloak (nessuna
# credenziale di tenant), la sua cache interna è già chiavata per user_token
# (Task 4), quindi condividerlo tra richieste è sicuro e riusa la cache.
# Costruito lazy (non al momento dell'import) perché Settings richiede env var
# che nei test vengono impostate da una fixture per-test, dopo che il modulo
# è già stato importato una volta dal collector di pytest.
_exchanger: TokenExchanger | None = None


def _get_exchanger() -> TokenExchanger:
    """Return the process-wide TokenExchanger, creating it on first use."""
    global _exchanger
    if _exchanger is None:
        _exchanger = TokenExchanger(get_settings())
    return _exchanger


class _TokenExchangeSource:
    """Adatta TokenExchanger.exchange al protocollo `_TokenSource` di RestrackitClient."""

    def __init__(self, exchanger: TokenExchanger, user_token: str) -> None:
        """Store the shared exchanger and the current request's user token."""
        self._exchanger = exchanger
        self._user_token = user_token

    async def get_token(self) -> str:
        """Return a restrackit-backend-scoped token for the current user token."""
        return await self._exchanger.exchange(self._user_token)


async def _get_client() -> RestrackitClient:
    """Build a RestrackitClient scoped to the current request's store and user token."""
    settings = get_settings()
    store_id = _current_store_id.get()
    user_token = _current_user_token.get()
    token_source = _TokenExchangeSource(_get_exchanger(), user_token)
    return RestrackitClient(settings, token_source, store_id=store_id)


@mcp.tool()
async def list_products(category: str | None = None) -> list[dict[str, str]]:
    """List the product masters already registered (name and category).

    Call this before ``add_purchase`` and reuse the exact name and category of
    products that already exist, instead of inventing new ones.
    """
    return await pantry.list_products(await _get_client(), category)


@mcp.tool()
async def delete_product(product_name: str) -> dict[str, str]:
    """Delete a product master by exact name (soft delete).

    Destructive: only call it after the user has explicitly confirmed which
    product to delete. Fails if the product still has open batches in the
    pantry; consume or close those first.
    """
    return await pantry.delete_product(await _get_client(), product_name)


@mcp.tool()
async def delete_category(category_name: str) -> dict[str, str]:
    """Delete a category by exact name (soft delete).

    Destructive: only call it after the user has explicitly confirmed. Fails if
    any product still belongs to the category; delete or move those first.
    """
    return await pantry.delete_category(await _get_client(), category_name)


@mcp.tool()
async def add_purchase(items: list[pantry.PurchaseItem]) -> dict[str, int]:
    """Record a purchase: creates products/categories/storage methods as needed, one batch per unit.

    Each item's ``storage_method`` should be one of ``"dispensa"`` (pantry),
    ``"frigo"`` (fridge), or ``"congelatore"`` (freezer) — these are the only
    values with a tuned default shelf life. Other values are accepted but fall
    back to a generic long shelf life, which is wrong for anything that
    actually needs refrigeration. ``expiry_date`` must be in ``YYYY-MM-DD``
    format. Call ``list_products`` first and reuse the names of products that
    already exist; a product found by name keeps its registered category.
    """
    return await pantry.add_purchase(await _get_client(), items)


@mcp.tool()
async def get_pantry_status(product_name: str | None = None) -> dict[str, int]:
    """Return the available quantity per product (all products, or one if specified)."""
    return await pantry.get_pantry_status(await _get_client(), product_name)


@mcp.tool()
async def record_consumption(product_name: str, quantity: int) -> dict[str, Any]:
    """Close `quantity` open units of a product (oldest first)."""
    return await pantry.record_consumption(await _get_client(), product_name, quantity)


@mcp.tool()
async def get_expiring_items() -> list[dict[str, Any]]:
    """Return open batches sorted by expiry date, soonest first."""
    return await pantry.get_expiring_items(await _get_client())


@mcp.tool()
async def move_item(
    product_name: str,
    destination_storage_method: str,
    quantity: int = 1,
    source_storage_method: str | None = None,
) -> dict[str, Any]:
    """Move `quantity` units of a product to a new storage method (e.g. from fridge to freezer).

    `destination_storage_method` should be one of `"dispensa"` (pantry), `"frigo"`
    (fridge), or `"congelatore"` (freezer). Other values are accepted as custom methods.
    `source_storage_method` is optional: if specified, only units currently in that
    storage method are moved.
    Units are moved oldest-first. Automatically ensures the target storage method and
    rule exist, and restrackit recalculates secondary shelf-life expiration.
    """
    return await pantry.move_item(
        await _get_client(),
        product_name=product_name,
        destination_storage_method=destination_storage_method,
        quantity=quantity,
        source_storage_method=source_storage_method,
    )


@lru_cache
def _get_nutrition_table(name: str):
    """Return the (cached) DynamoDB Table resource for the nutrition module."""
    return boto3.resource("dynamodb").Table(name)


def _get_nutrition_store() -> NutritionStore:
    """Build the per-request NutritionStore; fails closed without table or identity."""
    name = get_settings().nutrition_table_name
    if name is None:
        raise ValueError("Nutrition module is not configured")
    sub = _current_user_sub.get(None)
    if not sub:
        raise ValueError("Missing user identity")
    return NutritionStore(_get_nutrition_table(name), sub)


def _nutrition_tool(fn):
    """Registra il tool; i ValueError (già privi di valori) diventano ToolError leggibili.

    Senza la conversione MCPServer li tratterebbe come crash e nasconderebbe
    il messaggio a Claude (e ne loggherebbe il traceback).
    """

    @wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except ValueError as error:
            raise ToolError(str(error)) from None

    return wrapper


# I tool nutrizione non usano mai TokenExchanger né restrackit-core, e non
# loggano mai valori (peso, pasti, macro): gli errori nominano il campo, non il valore.
# ponytail: sync boto3 nella coroutine, to_thread se il throughput lo richiede
@mcp.tool()
@_nutrition_tool
async def set_product_nutrition(
    name: str,
    kcal: float,
    protein_g: float,
    carbs_g: float,
    fat_g: float,
    fiber_g: float | None = None,
    source: str = "manual",
    barcode: str | None = None,
) -> dict[str, Any]:
    """Save or overwrite the nutrition facts of a food, used later by ``log_meal``.

    All values are per 100 g. ``source`` is ``"manual"`` or ``"open_food_facts"``;
    ``barcode`` (8-14 digits) is optional. Typical workflow: ``search_open_food_facts``,
    show the candidates to the user, and only after the user confirms one call this
    tool with its values.
    """
    return await nutrition.set_product_nutrition(
        _get_nutrition_store(), name, kcal, protein_g, carbs_g, fat_g, fiber_g, source, barcode
    )


@mcp.tool()
@_nutrition_tool
async def get_product_nutrition(name: str) -> dict[str, Any]:
    """Return the saved nutrition facts (per 100 g) of a food by name."""
    return await nutrition.get_product_nutrition(_get_nutrition_store(), name)


@mcp.tool(name="search_open_food_facts")
@_nutrition_tool
async def search_open_food_facts_tool(
    query: str | None = None, barcode: str | None = None
) -> list[dict[str, Any]]:
    """Search Open Food Facts by text ``query`` or by ``barcode`` (exactly one of them).

    Returns up to a few candidates with per-100 g values, which can be incomplete
    or wrong. Never save them silently: show them to the user, then call
    ``set_product_nutrition`` with the confirmed one.
    """
    try:
        return await search_open_food_facts(query=query, barcode=barcode)
    except OpenFoodFactsError as error:
        raise ToolError(str(error)) from None


@mcp.tool()
@_nutrition_tool
async def log_meal(
    meal_slot: str,
    date: str | None = None,
    product_name: str | None = None,
    grams: float | None = None,
    description: str | None = None,
    kcal: float | None = None,
    protein_g: float | None = None,
    carbs_g: float | None = None,
    fat_g: float | None = None,
    fiber_g: float | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Log a meal. ``meal_slot`` is one of ``colazione``, ``pranzo``, ``cena``, ``spuntino``.

    ``date`` is ``YYYY-MM-DD`` (default today, Europe/Rome; no future dates, max 365 days back).
    Two mutually exclusive modes: (a) ``product_name`` + ``grams`` for a product already
    saved with ``set_product_nutrition``; (b) free text: ``description`` plus totals
    ``kcal``, ``protein_g``, ``carbs_g``, ``fat_g`` (``fiber_g`` and ``grams`` optional).
    Always pass a stable ``request_id`` for the same meal, so a retry does not log it twice.
    Does not touch the pantry. Returns the meal with its ``meal_id``.
    """
    return await nutrition.log_meal(
        _get_nutrition_store(),
        meal_slot,
        date,
        product_name,
        grams,
        description,
        kcal,
        protein_g,
        carbs_g,
        fat_g,
        fiber_g,
        request_id,
    )


@mcp.tool()
@_nutrition_tool
async def delete_meal(meal_id: str) -> dict[str, bool]:
    """Delete a logged meal by its ``meal_id`` (permanent).

    Destructive: only call it after the user has explicitly confirmed which meal to delete.
    """
    return await nutrition.delete_meal(_get_nutrition_store(), meal_id)


@mcp.tool()
@_nutrition_tool
async def get_daily_summary(date: str | None = None) -> dict[str, Any]:
    """Return the meals and the totals (kcal, protein, carbs, fat, fiber) of a day.

    ``date`` is ``YYYY-MM-DD``, default today (Europe/Rome).
    """
    return await nutrition.get_daily_summary(_get_nutrition_store(), date)


@mcp.tool()
@_nutrition_tool
async def get_week_summary(end_date: str | None = None) -> dict[str, Any]:
    """Summarize the 7 days ending at ``end_date`` (``YYYY-MM-DD``, default today).

    Per-day totals, averages over logged days only, difference from goals and
    weight change in the window.
    """
    return await nutrition.get_week_summary(_get_nutrition_store(), end_date)


@mcp.tool()
@_nutrition_tool
async def get_remaining_today() -> dict[str, Any]:
    """Return today's goals minus what was eaten (can be negative). Needs ``set_goals`` first."""
    return await nutrition.get_remaining_today(_get_nutrition_store())


@mcp.tool()
@_nutrition_tool
async def log_weight(kg: float, date: str | None = None) -> dict[str, Any]:
    """Record the body weight in kg (20-400, rounded to 0.1) for ``date`` (``YYYY-MM-DD``, default today)."""
    return await nutrition.log_weight(_get_nutrition_store(), kg, date)


@mcp.tool()
@_nutrition_tool
async def get_weight_history(days: int = 30) -> dict[str, Any]:
    """Return the recorded weights of the last ``days`` days (1-365, default 30)."""
    return await nutrition.get_weight_history(_get_nutrition_store(), days)


@mcp.tool()
@_nutrition_tool
async def set_goals(kcal: float | None = None, protein_g: float | None = None) -> dict[str, Any]:
    """Set the daily goals: ``kcal`` (500-10000) and/or ``protein_g`` (0-500).

    At least one is required; a goal not passed keeps its previous value.
    """
    return await nutrition.set_goals(_get_nutrition_store(), kcal, protein_g)


@mcp.tool()
@_nutrition_tool
async def get_goals() -> dict[str, Any]:
    """Return the current daily goals (``null`` for the ones not set)."""
    return await nutrition.get_goals(_get_nutrition_store())


def _extract_store_id(payload: dict) -> int:
    """Estrae store_id dal claim del token; solleva se mancante o non numerico.

    Il claim è multivalued nello schema esistente (store_id_mapper in
    restrackit-core, vedi provision_keycloak_realm.sh) — pantry-mcp-connector
    ne assegna sempre uno solo per utente, quindi prende il primo.
    """
    claim = payload.get("store_id")
    if not claim:
        raise JWTValidationError("Missing store_id claim")
    try:
        return int(claim[0] if isinstance(claim, list) else claim)
    except (TypeError, ValueError) as error:
        raise JWTValidationError("Non-numeric store_id claim") from error


_PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"


def _unauthorized(settings) -> JSONResponse:
    """Build the uniform 401, with the RFC 9728 discovery hint (RFC 6750 s3)."""
    resource_metadata_url = f"{settings.mcp_public_base_url}{_PROTECTED_RESOURCE_PATH}"
    return JSONResponse(
        {"error": "unauthorized"},
        status_code=401,
        headers={"WWW-Authenticate": f'Bearer resource_metadata="{resource_metadata_url}"'},
    )


class _BearerAuthMiddleware(BaseHTTPMiddleware):
    """Valida il JWT utente di ogni richiesta, o la rifiuta.

    Un header mancante, un JWT invalido/scaduto/con audience errata e un
    claim store_id mancante risultano tutti nello stesso 401 — il chiamante
    non deve poter distinguere quale caso si è verificato.
    """

    async def dispatch(self, request: Request, call_next):
        """Reject requests with no bearer token or one that fails JWT validation."""
        if (
            request.url.path in ("/health", _PROTECTED_RESOURCE_PATH)
            or request.method == "OPTIONS"
        ):
            return await call_next(request)

        settings = get_settings()
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return _unauthorized(settings)
        token = auth_header.removeprefix("Bearer ")

        try:
            payload = await validate_user_token(settings, token)
            store_id = _extract_store_id(payload)
        except JWTValidationError:
            return _unauthorized(settings)

        token_reset = _current_user_token.set(token)
        store_reset = _current_store_id.set(store_id)
        # sub assente/non valido: nessun 401 (i tool pantry non ne hanno bisogno),
        # solo i tool nutrizione falliscono (fail closed).
        sub = payload.get("sub")
        sub_reset = _current_user_sub.set(sub) if isinstance(sub, str) and sub else None
        try:
            return await call_next(request)
        finally:
            if sub_reset is not None:
                _current_user_sub.reset(sub_reset)
            _current_user_token.reset(token_reset)
            _current_store_id.reset(store_reset)


async def health(request: Request) -> JSONResponse:
    """Liveness check, reachable without authentication."""
    return JSONResponse({"status": "ok"})


async def oauth_protected_resource(request: Request) -> JSONResponse:
    """RFC 9728 protected-resource metadata, reachable without authentication.

    Tells an MCP client (e.g. Claude) where the authorization server is, so it
    can start the OAuth login flow instead of getting a bare 401.
    """
    settings = get_settings()
    return JSONResponse(
        {
            "resource": f"{settings.mcp_public_base_url}/mcp",
            "authorization_servers": [
                f"{settings.keycloak_url}/realms/{settings.keycloak_realm}"
            ],
            "bearer_methods_supported": ["header"],
            # Senza questo campo, alcuni client (es. Claude) risalgono a
            # scopes_supported nel discovery OIDC di Keycloak, che è per
            # l'intero realm (include scope di altri client come
            # restrackit-backend-audience, riservato a pantry-mcp-token-
            # exchange) e viene rifiutato da Keycloak con "Invalid scopes".
            # pantry-mcp-connector richiede solo openid.
            "scopes_supported": ["openid"],
        }
    )


def create_app():
    """Build a fresh ASGI app.

    ``streamable_http_app()`` creates a new ``StreamableHTTPSessionManager``
    each call; that manager's lifespan can only run once per instance, so a
    module-level singleton reused across warm Lambda invocations crashes on
    the second request. Call this once per invocation instead.
    """
    new_app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )
    new_app.add_middleware(_BearerAuthMiddleware)
    new_app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    new_app.add_route("/health", health)
    new_app.add_route(_PROTECTED_RESOURCE_PATH, oauth_protected_resource)
    return new_app


app = create_app()
