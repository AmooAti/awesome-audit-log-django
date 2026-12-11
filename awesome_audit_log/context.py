from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class RequestContext:
    entry_point: str  # http, management, shell, celery
    path: str | None = None
    route: str | None = None
    method: str | None = None
    ip: str | None = None
    user_id: int | None = None
    user_name: str | None = None
    user_agent: str | None = None


_ctx: ContextVar[RequestContext | None] = ContextVar(
    "awesome_audit_log_ctx", default=None
)


def set_request_ctx(ctx: RequestContext):
    _ctx.set(ctx)


def clear_request_ctx():
    _ctx.set(None)


def get_request_ctx(default: RequestContext | None = None) -> RequestContext | None:
    try:
        return _ctx.get()
    except KeyError:
        return default


_disabled: ContextVar[bool] = ContextVar("awesome_audit_log_disabled", default=False)


@contextmanager
def disable_audit():
    """Turn auditing off for the duration of the block.

    For work that is not a user action: data migrations, backfills, imports.
    Suppresses the save/delete receivers and the bulk helpers alike, since both
    ask audit_is_disabled() through _should_audit_model().

    A ContextVar rather than a module global, so a block in one thread or one
    asyncio task cannot switch auditing off underneath another. Nests, and the
    token is reset from a finally so an exception leaving the block still
    restores the previous state.
    """
    token = _disabled.set(True)
    try:
        yield
    finally:
        _disabled.reset(token)


def audit_is_disabled() -> bool:
    return _disabled.get()
