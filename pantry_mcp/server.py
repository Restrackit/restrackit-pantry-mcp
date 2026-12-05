"""App ASGI: middleware bearer, endpoint pubblici e registrazione dei tool dei domini."""

from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from pantry_mcp import context
from pantry_mcp.auth.jwks import JWTValidationError, validate_user_token
from pantry_mcp.config import get_settings
from pantry_mcp.cookidoo import (
    tools as _cookidoo_tools,  # noqa: F401  (registra i tool)
)
from pantry_mcp.mcp_server import mcp
from pantry_mcp.nutrition import health_import
from pantry_mcp.nutrition import (
    tools as _nutrition_tools,
)
from pantry_mcp.pantry import tools as _pantry_tools  # noqa: F401  (registra i tool)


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
            # /health-import ha il proprio token (non un JWT): lo valida l'handler
            request.url.path in ("/health", health_import.IMPORT_PATH, _PROTECTED_RESOURCE_PATH)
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

        token_reset = context.current_user_token.set(token)
        store_reset = context.current_store_id.set(store_id)
        # sub assente/non valido: nessun 401 (i tool pantry non ne hanno bisogno),
        # solo i tool nutrizione falliscono (fail closed).
        sub = payload.get("sub")
        sub_reset = context.current_user_sub.set(sub) if isinstance(sub, str) and sub else None
        try:
            return await call_next(request)
        finally:
            if sub_reset is not None:
                context.current_user_sub.reset(sub_reset)
            context.current_user_token.reset(token_reset)
            context.current_store_id.reset(store_reset)


async def health(request: Request) -> JSONResponse:
    """Liveness check, reachable without authentication."""
    return JSONResponse({"status": "ok"})


async def health_import_endpoint(request: Request):
    """POST /health-import: peso e passi da Rapidi, autenticato col token di import."""
    name = get_settings().nutrition_table_name
    table = _nutrition_tools._get_nutrition_table(name) if name else None
    return await health_import.handle(request, table)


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
    new_app.add_route(health_import.IMPORT_PATH, health_import_endpoint, methods=["POST"])
    new_app.add_route(_PROTECTED_RESOURCE_PATH, oauth_protected_resource)
    return new_app


app = create_app()
