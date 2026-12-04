"""Tool MCP Cookidoo (sola lettura): ogni utente usa il proprio account Cookidoo.

Nessun tool accetta identità o credenziali: l'account si sceglie dal `sub` del
token già validato, in una mappa dentro un unico secret gestito a mano
(`{"<sub>": {"email", "password"}}`). Nessun fallback: chi non è nella mappa non
ha accesso. Le scritture toccano solo le ricette personali del *proprio* account.
"""

import json
import re
import time

import boto3
from mcp.server.mcpserver.exceptions import ToolError

from pantry_mcp import context
from pantry_mcp.config import get_settings
from pantry_mcp.cookidoo import service
from pantry_mcp.cookidoo.guided import from_raw
from pantry_mcp.cookidoo.schemas import CustomRecipe
from pantry_mcp.mcp_server import mcp

_CACHE_TTL = (
    300  # s: un amico aggiunto al secret è attivo entro 5 minuti, senza cold start
)
_accounts_cache: tuple[float, dict] | None = None


def _accounts(secret_name: str) -> dict[str, dict[str, str]]:
    """Mappa sub -> {"email", "password"} dal secret JSON, con cache a tempo."""
    global _accounts_cache
    now = time.time()  # mai monotonic: su Lambda non avanza a istanza congelata
    if _accounts_cache is None or now - _accounts_cache[0] > _CACHE_TTL:
        raw = boto3.client("secretsmanager").get_secret_value(SecretId=secret_name)[
            "SecretString"
        ]
        _accounts_cache = (now, json.loads(raw))
    return _accounts_cache[1]


def _client():
    """Context manager del client per l'utente corrente; fallisce chiuso senza config o account."""
    settings = get_settings()
    if settings.cookidoo_secret_name is None:
        raise ToolError("Cookidoo module is not configured")
    sub = context.current_user_sub.get(None)
    if not sub:
        raise ToolError("Missing user identity")
    accounts = _accounts(settings.cookidoo_secret_name)
    account = accounts.get(sub)
    if account is None:
        raise ToolError("No Cookidoo account is linked to this user")
    return service.cookidoo_client(
        account["email"],
        account["password"],
        settings.cookidoo_country,
        settings.cookidoo_language,
    )


def _fail(action: str, error: Exception) -> ToolError:
    # Solo il tipo dell'errore: i messaggi di rete/auth potrebbero citare l'account.
    return ToolError(f"{action} failed ({type(error).__name__})")


def _split_list(text: str) -> list[str]:
    parts = text.split("\n") if "\n" in text else text.split(",")
    return [part.strip() for part in parts if part.strip()]


def _minutes(seconds: int | None) -> str:
    return f"{round(seconds / 60)} min" if seconds else "?"


def _strip_markup(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text).strip()


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def cookidoo_search_recipes(
    query: str = "",
    ingredients: str = "",
    max_total_time: int | None = None,
    max_results: int = 10,
) -> str:
    """Search the Cookidoo (Thermomix) recipe catalogue.

    Use it for inspiration or to cook with what is in the pantry, then pass the
    returned IDs to cookidoo_get_recipe.

    Args:
        query: Free-text query (e.g. "risotto", "quick soup")
        ingredients: Ingredients that must be used, comma- or newline-separated
        max_total_time: Maximum total time in minutes
        max_results: Maximum number of recipes to return (1-30, default 10)
    """
    if not (query or ingredients):
        raise ToolError("Provide a query and/or a list of ingredients.")
    max_results = min(max(max_results, 1), 30)
    try:
        async with _client() as api:
            result = await service.search_recipes(
                api, query, _split_list(ingredients), max_total_time, max_results
            )
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001 (cookidoo-api solleva tipi vari: rete, auth, parsing)
        raise _fail("Search", e) from None

    if not result.recipes:
        return "No recipes found. Try fewer or more common ingredients."
    lines = [f"Found {len(result.recipes)} recipes:", ""]
    for i, hit in enumerate(result.recipes, 1):
        lines.append(f"{i}. {hit.name}\n   ID: {hit.id} | {hit.url}")
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def cookidoo_get_recipe(recipe_id: str) -> str:
    """Get a Cookidoo catalogue recipe: ingredients, steps, times.

    Args:
        recipe_id: The Cookidoo recipe ID (e.g. "r59322")
    """
    try:
        async with _client() as api:
            recipe = await api.get_recipe_details(recipe_id)
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001 (cookidoo-api solleva tipi vari: rete, auth, parsing)
        raise _fail("Recipe lookup", e) from None

    lines = [
        f"Name: {recipe.name}",
        f"ID: {recipe.id}",
        f"Servings: {recipe.serving_size}",
        f"Active time: {_minutes(recipe.active_time)}",
        f"Total time: {_minutes(recipe.total_time)}",
        f"Difficulty: {recipe.difficulty}",
    ]
    if recipe.utensils:
        lines.append(f"Utensils: {', '.join(recipe.utensils)}")

    lines += ["", "Ingredients:"]
    for ingredient in recipe.ingredients:
        line = "  - " + " ".join(
            p for p in (ingredient.description, ingredient.name) if p
        )
        if ingredient.preparation:
            line += f", {ingredient.preparation}"
        lines.append(line)

    step_number = 0
    for group in recipe.step_groups:
        lines += ["", f"{group.title}:" if group.title else "Steps:"]
        for step in group.recipe_steps:
            step_number += 1
            lines.append(f"{step_number}. {_strip_markup(step.formatted_text)}")

    if recipe.notes:
        lines += [
            "",
            "Notes:",
            *(f"  - {_strip_markup(note)}" for note in recipe.notes),
        ]
    lines += ["", f"URL: {recipe.url}"]
    return "\n".join(lines)


_WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def cookidoo_list_custom_recipes() -> str:
    """List the custom recipes saved on the user's own Cookidoo account."""
    try:
        async with _client() as api:
            recipes = await api.list_custom_recipes()
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001 (cookidoo-api solleva tipi vari: rete, auth, parsing)
        raise _fail("Listing", e) from None

    if not recipes:
        return "No custom recipes on this account yet."
    return "\n".join(
        f"- {r.name} ({r.serving_size} servings, {_minutes(r.total_time)})\n  ID: {r.id} | {r.url}"
        for r in recipes
    )


@mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
async def cookidoo_get_custom_recipe(recipe_id: str) -> str:
    """Get one of the user's custom recipes as JSON, ready to edit and pass to
    cookidoo_update_recipe. Steps with Thermomix settings or ingredient links come
    back as structured steps.

    Args:
        recipe_id: The custom recipe ID returned by cookidoo_list_custom_recipes
    """
    try:
        async with _client() as api:
            r, instructions = await service.get_custom_recipe(api, recipe_id)
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001 (cookidoo-api solleva tipi vari: rete, auth, parsing)
        raise _fail("Custom recipe lookup", e) from None

    recipe = {
        "name": r.name,
        "ingredients": r.ingredients,
        "steps": [
            s if isinstance(s, str) else s.model_dump()
            for s in map(from_raw, instructions)
        ],
        "servings": r.serving_size,
        "prep_time": max(1, round(r.active_time / 60)),
        "total_time": max(1, round(r.total_time / 60)),
        "hints": r.hints or None,
    }
    return f"URL: {r.url}\n\n{json.dumps(recipe, indent=2, ensure_ascii=False)}"


@mcp.tool(annotations=_WRITE)
async def cookidoo_create_recipe(recipe: CustomRecipe) -> str:
    """Create a brand new custom recipe on the user's own Cookidoo account.

    Show the full recipe to the user and call this only after their explicit approval.
    """
    settings = get_settings()
    try:
        async with _client() as api:
            created = await service.create_custom_recipe(
                api, recipe, settings.cookidoo_language, settings.cookidoo_device
            )
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001 (cookidoo-api solleva tipi vari: rete, auth, parsing)
        raise _fail("Upload", e) from None
    return (
        f"Recipe '{created.name}' created.\nRecipe ID: {created.id}\nURL: {created.url}"
    )


@mcp.tool(annotations={**_WRITE, "destructiveHint": True, "idempotentHint": True})
async def cookidoo_update_recipe(recipe_id: str, recipe: CustomRecipe) -> str:
    """Replace the whole content of an existing custom recipe on the user's own account.

    Start from cookidoo_get_custom_recipe, edit it, show the result to the user and call
    this only after their explicit approval.

    Args:
        recipe_id: The custom recipe ID returned by cookidoo_list_custom_recipes
        recipe: The full recipe, same format as cookidoo_create_recipe
    """
    try:
        async with _client() as api:
            updated = await service.update_custom_recipe(
                api, recipe_id, recipe, get_settings().cookidoo_language
            )
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001 (cookidoo-api solleva tipi vari: rete, auth, parsing)
        raise _fail("Update", e) from None
    return (
        f"Recipe '{updated.name}' updated.\nRecipe ID: {updated.id}\nURL: {updated.url}"
    )
