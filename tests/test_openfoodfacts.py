import httpx
import pytest
import respx

from pantry_mcp.nutrition.openfoodfacts import (
    OpenFoodFactsError,
    _user_agent,
    search_open_food_facts,
)

PRODUCT_URL = "https://world.openfoodfacts.org/api/v2/product/3017620422003.json"
SEARCH_URL = "https://world.openfoodfacts.org/cgi/search.pl"
NUTRIMENTS = {
    "energy-kcal_100g": 539,
    "proteins_100g": 6.3,
    "carbohydrates_100g": 57.5,
    "fat_100g": 30.9,
    "fiber_100g": 3.4,
}


def _product(**over):
    p = {"code": "3017620422003", "product_name": "Nutella", "brands": "Ferrero",
         "nutriments": dict(NUTRIMENTS)}
    p.update(over)
    return p


@respx.mock
async def test_barcode_hit():
    route = respx.get(PRODUCT_URL).respond(json={"status": 1, "product": _product()})
    res = await search_open_food_facts(barcode="3017620422003")
    assert res == [{
        "barcode": "3017620422003", "name": "Nutella", "brand": "Ferrero",
        "kcal": 539.0, "protein_g": 6.3, "carbs_g": 57.5, "fat_g": 30.9,
        "fiber_g": 3.4,
    }]
    assert route.calls[0].request.url.params["fields"] == (
        "code,product_name,brands,nutriments"
    )


@respx.mock
@pytest.mark.parametrize("resp", [
    httpx.Response(200, json={"status": 0}),
    httpx.Response(404, json={"status": 0}),
])
async def test_barcode_not_found(resp):
    respx.get(PRODUCT_URL).mock(return_value=resp)
    assert await search_open_food_facts(barcode="3017620422003") == []


@respx.mock
async def test_name_search_capped_at_5_with_params():
    route = respx.get(SEARCH_URL).respond(json={"products": [_product()] * 8})
    res = await search_open_food_facts(query="  nutella ")
    assert len(res) == 5
    p = route.calls[0].request.url.params
    assert p["search_terms"] == "nutella"
    assert p["page_size"] == "5"
    assert p["json"] == "1" and p["action"] == "process" and p["search_simple"] == "1"


@respx.mock
async def test_missing_fields_are_none_never_zero():
    prod = _product(nutriments={"energy-kcal_100g": 100, "proteins_100g": "x"})
    del prod["brands"]
    respx.get(PRODUCT_URL).respond(json={"status": 1, "product": prod})
    (r,) = await search_open_food_facts(barcode="3017620422003")
    assert r["kcal"] == 100.0
    assert r["protein_g"] is r["carbs_g"] is r["fat_g"] is r["fiber_g"] is None
    assert r["brand"] is None


@respx.mock
@pytest.mark.parametrize("side", [
    {"side_effect": httpx.ReadTimeout("t")},
    {"side_effect": httpx.ConnectError("c")},
    {"return_value": httpx.Response(500)},
    {"return_value": httpx.Response(200, content=b"<html>not json")},
    {"return_value": httpx.Response(200, json=[1, 2])},
])
async def test_failures_become_clean_error(side):
    respx.get(PRODUCT_URL).mock(**side)
    with pytest.raises(OpenFoodFactsError, match="unavailable") as e:
        await search_open_food_facts(barcode="3017620422003")
    assert "3017620422003" not in str(e.value)


@respx.mock
async def test_rate_limited():
    respx.get(PRODUCT_URL).respond(429)
    with pytest.raises(OpenFoodFactsError, match="rate limited"):
        await search_open_food_facts(barcode="3017620422003")


@respx.mock
async def test_search_drops_rows_without_any_nutrition():
    no_values = _product(
        code="1111111111111", product_name="Solo nome", nutriments={}
    )
    one_value = _product(
        code="2222222222222", product_name="Solo fibre",
        nutriments={"fiber_100g": 1.5},
    )
    respx.get(SEARCH_URL).respond(
        json={"products": [no_values, one_value, _product()]}
    )
    res = await search_open_food_facts(query="x")
    assert [r["barcode"] for r in res] == ["2222222222222", "3017620422003"]
    assert res[0]["fiber_g"] == 1.5


@respx.mock
async def test_barcode_without_any_nutrition_returns_empty():
    respx.get(PRODUCT_URL).respond(
        json={"status": 1, "product": _product(nutriments={})}
    )
    assert await search_open_food_facts(barcode="3017620422003") == []


@respx.mock
async def test_no_retry():
    route = respx.get(PRODUCT_URL).respond(500)
    with pytest.raises(OpenFoodFactsError):
        await search_open_food_facts(barcode="3017620422003")
    assert route.call_count == 1


@respx.mock
async def test_user_agent_exact_and_nothing_else_personal():
    route = respx.get(PRODUCT_URL).respond(json={"status": 0})
    await search_open_food_facts(barcode="3017620422003")
    req = route.calls[0].request
    assert req.headers["user-agent"] == _user_agent()
    assert _user_agent().startswith("restrackit-pantry-mcp/")
    assert "authorization" not in req.headers


@respx.mock
async def test_uses_injected_client_and_5s_timeout_everywhere():
    route = respx.get(PRODUCT_URL).respond(json={"status": 0})
    async with httpx.AsyncClient() as c:
        await search_open_food_facts(barcode="3017620422003", client=c)
        assert not c.is_closed
    assert route.calls[0].request.extensions["timeout"] == {
        "connect": 5.0,
        "read": 5.0,
        "write": 5.0,
        "pool": 5.0,
    }


@pytest.mark.parametrize("kw", [
    {}, {"query": "a", "barcode": "3017620422003"},
    {"barcode": "123"}, {"barcode": "30176204220ab"}, {"barcode": "1" * 15},
    {"barcode": "١٢٣٤٥٦٧٨"},
    {"query": "  "}, {"query": "x" * 101},
])
async def test_invalid_args(kw):
    with pytest.raises(ValueError):
        await search_open_food_facts(**kw)
