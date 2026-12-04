"""ContextVar per-richiesta, valorizzati dal middleware di auth e letti dai tool."""

from contextvars import ContextVar

current_user_token: ContextVar[str] = ContextVar("current_user_token")
current_store_id: ContextVar[int] = ContextVar("current_store_id")
# `sub` del token già validato: unico proprietario dei dati nutrizione.
current_user_sub: ContextVar[str] = ContextVar("current_user_sub")
