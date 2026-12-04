"""Tool MCP del dominio pantry: traducono le chiamate in richieste a restrackit-core."""

from typing import Any

from pantry_mcp import context
from pantry_mcp.auth.exchange import TokenExchanger
from pantry_mcp.config import get_settings
from pantry_mcp.mcp_server import mcp
from pantry_mcp.pantry import service as pantry
from pantry_mcp.pantry.client import RestrackitClient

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
    store_id = context.current_store_id.get()
    user_token = context.current_user_token.get()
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
