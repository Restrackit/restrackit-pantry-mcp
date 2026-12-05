"""Tool MCP del dominio nutrizione: leggono solo DynamoDB e Open Food Facts."""

import logging
from functools import lru_cache, wraps
from typing import Any

import boto3
from mcp.server.mcpserver.exceptions import ToolError

from pantry_mcp import context
from pantry_mcp.config import get_settings
from pantry_mcp.mcp_server import mcp
from pantry_mcp.nutrition import health_import
from pantry_mcp.nutrition import service as nutrition
from pantry_mcp.nutrition.openfoodfacts import (
    OpenFoodFactsError,
    search_open_food_facts,
)
from pantry_mcp.nutrition.store import ImportStore, NutritionStore

# boto3/botocore a DEBUG loggano parametri e risposte complete di ogni chiamata
# DynamoDB (peso, pasti, macro): li teniamo ad almeno WARNING anche se qualcuno
# alza il root logger.
for _name in ("boto3", "botocore"):
    logging.getLogger(_name).setLevel(logging.WARNING)


@lru_cache
def _get_nutrition_table(name: str):
    """Return the (cached) DynamoDB Table resource for the nutrition module."""
    return boto3.resource("dynamodb").Table(name)


def _get_nutrition_store() -> NutritionStore:
    """Build the per-request NutritionStore; fails closed without table or identity."""
    name = get_settings().nutrition_table_name
    if name is None:
        raise ValueError("Nutrition module is not configured")
    sub = context.current_user_sub.get(None)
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


# --- import da Rapidi (vedi health_import.py): il token non e' mai loggato ----
def _import_store() -> ImportStore:
    _get_nutrition_store()  # stessi controlli: modulo configurato e identita' presente
    return ImportStore(_get_nutrition_table(get_settings().nutrition_table_name))


@mcp.tool()
@_nutrition_tool
async def create_import_token() -> dict[str, Any]:
    """Create the personal token for the iPhone Shortcuts import (``POST /health-import``).

    The token is returned ONCE and cannot be recovered; only its hash is stored.
    It works only for that endpoint (weight, steps, body fat), not for these tools.
    Creating a new token revokes the previous one.
    """
    return await health_import.create_token(
        _get_nutrition_store(), _import_store(), context.current_user_sub.get()
    )


@mcp.tool()
@_nutrition_tool
async def revoke_import_token() -> dict[str, Any]:
    """Revoke the personal import token; the Shortcut stops working immediately."""
    return await health_import.revoke_token(_get_nutrition_store(), _import_store())


@mcp.tool()
@_nutrition_tool
async def get_daily_steps(from_date: str, to_date: str) -> dict[str, Any]:
    """Return the daily steps imported from Apple Health between two dates (``YYYY-MM-DD``, inclusive).

    Days with no import are omitted. Dates cannot be in the future or older than 365 days.
    """
    return await health_import.get_daily_steps(_get_nutrition_store(), from_date, to_date)
