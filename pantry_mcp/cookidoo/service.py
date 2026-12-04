"""Accesso a Cookidoo tramite cookidoo-api, una sessione per chiamata.

Su Lambda l'event loop può cambiare tra le invocazioni e una ClientSession di
aiohttp non sopravvive al loop che l'ha creata, quindi login e sessione vivono
solo per la durata del singolo tool.
# ponytail: un login per chiamata, cache del token se la latenza diventa un problema
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from aiohttp import ClientSession
from cookidoo_api import Cookidoo, CookidooConfig, CookidooSearchResult
from cookidoo_api.helpers import (
    cookidoo_search_result_from_json,
    get_localization_options,
)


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
    async with ClientSession() as session:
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
