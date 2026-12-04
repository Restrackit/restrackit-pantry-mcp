"""Accesso a Cookidoo tramite cookidoo-api, una sessione per chiamata.

Su Lambda l'event loop può cambiare tra le invocazioni e una ClientSession di
aiohttp non sopravvive al loop che l'ha creata, quindi login e sessione vivono
solo per la durata del singolo tool.
# ponytail: un login per chiamata, cache del token se la latenza diventa un problema
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from aiohttp import ClientSession, ClientTimeout
from cookidoo_api import (
    Cookidoo,
    CookidooConfig,
    CookidooCreateCustomRecipe,
    CookidooCustomRecipe,
    CookidooSearchResult,
    CookidooUpdateCustomRecipe,
    ThermomixMachineType,
)
from cookidoo_api.const import CUSTOM_RECIPES_PATH_ACCEPT
from cookidoo_api.helpers import (
    cookidoo_custom_recipe_from_json,
    cookidoo_search_result_from_json,
    get_localization_options,
)

from pantry_mcp.cookidoo.guided import to_instruction
from pantry_mcp.cookidoo.schemas import CustomRecipe

# Tetto complessivo (login incluso) per una chiamata: la Lambda ha 15 s e, se
# Cookidoo non risponde, un errore nostro è meglio del timeout muto della Lambda.
HTTP_TIMEOUT_S = 12


@asynccontextmanager
async def cookidoo_client(
    email: str, password: str, country: str, language: str
) -> AsyncIterator[Cookidoo]:
    """Client autenticato; la sessione HTTP si chiude all'uscita."""
    localizations = await get_localization_options(country=country, language=language)
    if not localizations:
        raise ValueError(
            f"No Cookidoo site for country '{country}' and language '{language}'"
        )
    async with ClientSession(timeout=ClientTimeout(total=HTTP_TIMEOUT_S)) as session:
        client = Cookidoo(
            session=session,
            cfg=CookidooConfig(
                email=email, password=password, localization=localizations[0]
            ),
        )
        await client.login()
        yield client


async def search_recipes(
    api: Cookidoo,
    query: str | None,
    ingredients: list[str],
    max_total_time: int | None,
    max_results: int,
) -> CookidooSearchResult:
    """Cerca nel catalogo (`max_total_time` in minuti).

    Chiama l'endpoint direttamente invece di `Cookidoo.search_recipes`: l'API
    vuole un parametro `ingredients` per ingrediente (il valore unito da virgole
    non restituisce nulla), `limit` e non `pageSize`, e `languages` per tenere i
    risultati nella lingua dell'account. Logica ripresa da alexandrepa/mcp-cookidoo (MIT).
    """
    locale = api.localization.language.split("-")[0]
    params: list[tuple[str, str]] = [("languages", locale)]
    if query:
        params.append(("query", query))
    params += [("ingredients", ingredient) for ingredient in ingredients]
    if max_total_time:
        params.append(("totalTime", str(max_total_time * 60)))
    params.append(("limit", str(max_results)))

    await api._ensure_endpoints()
    url = api.api_endpoint / api._path("search:home").format(locale=locale)
    result = await api._request_json("get", url, "search recipes", params=params)
    if not result:
        return CookidooSearchResult(recipes=[], total=0)
    return cookidoo_search_result_from_json(result, api.localization)


async def get_custom_recipe(
    api: Cookidoo, recipe_id: str
) -> tuple[CookidooCustomRecipe, list]:
    """Ricetta personale con i passaggi come JSON grezzo di Cookidoo.

    cookidoo-api scarta le annotazioni che non modella (impulsi turbo, tempi
    sotto il secondo), quindi i passaggi si leggono dalla stessa risposta.
    """
    await api._ensure_endpoints()
    url = api.api_endpoint / api._path("customer-recipes:recipe-details").format(
        **api.localization.__dict__, id=recipe_id
    )
    result = await api._request_json(
        "get",
        url,
        "loading custom recipe",
        headers={"ACCEPT": CUSTOM_RECIPES_PATH_ACCEPT},
    )
    recipe = cookidoo_custom_recipe_from_json(result, api.localization)
    steps = result["recipeContent"].get("instructions") or [
        step if isinstance(step, str) else step.text for step in recipe.instructions
    ]
    return recipe, list(steps)


def _instructions(recipe: CustomRecipe, language: str) -> list:
    return [to_instruction(step, language) for step in recipe.steps]


async def create_custom_recipe(
    api: Cookidoo, recipe: CustomRecipe, language: str, device: str
) -> CookidooCustomRecipe:
    return await api.create_custom_recipe(
        CookidooCreateCustomRecipe(
            name=recipe.name,
            ingredients=recipe.ingredients,
            instructions=_instructions(recipe, language),
            serving_size=recipe.servings,
            active_time=recipe.prep_time * 60,
            total_time=recipe.total_time * 60,
            tools=[ThermomixMachineType(device.upper())],
            hints=recipe.hints or [],
        )
    )


async def update_custom_recipe(
    api: Cookidoo, recipe_id: str, recipe: CustomRecipe, language: str
) -> CookidooCustomRecipe:
    return await api.update_custom_recipe(
        recipe_id,
        CookidooUpdateCustomRecipe(
            name=recipe.name,
            ingredients=recipe.ingredients,
            instructions=_instructions(recipe, language),
            serving_size=recipe.servings,
            active_time=recipe.prep_time * 60,
            total_time=recipe.total_time * 60,
            hints=recipe.hints or [],
        ),
    )
