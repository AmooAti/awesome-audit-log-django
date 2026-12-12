"""Helpers shared by the test suites.

These used to live in ``tests/config/conftest.py``, which the suites imported as
a plain module. They are not fixtures, so they belong in a plain module.
"""

import json
import os
import re
import socket
from functools import lru_cache

import pytest
from django.db import connection, connections

from awesome_audit_log.conf import get_setting
from awesome_audit_log.db import log_table_name

LOG_TABLE_REGEX = re.compile(r".*_log$")

# Long enough for a container that is still finishing its handshake, short
# enough that a laptop with nothing running gets its skip immediately.
_PROBE_TIMEOUT = 3.0

_DEFAULT_PORTS = {
    "django.db.backends.postgresql": 5432,
    "django.db.backends.mysql": 3306,
}


@lru_cache(maxsize=None)
def database_unavailable(alias: str) -> str | None:
    """Why ``alias`` cannot be used, or ``None`` when it answers.

    The connection is opened through the backend rather than left at a bare
    socket check: a port that accepts TCP and then refuses the handshake -- a
    mismatched auth plugin, a role that was never created -- is just as unusable
    as a closed port, and the reason should say which one it was.

    Deliberately not routed through ``connections[alias].ensure_connection()``:
    this runs at import time, where pytest-django has that method patched to
    reject database access outside a fixture.
    """
    settings_dict = connections.databases.get(alias)
    if settings_dict is None:
        return f"no database alias named {alias!r} is configured"

    host = settings_dict.get("HOST") or "127.0.0.1"
    port = settings_dict.get("PORT") or _DEFAULT_PORTS.get(settings_dict["ENGINE"])
    where = f"{alias} ({settings_dict['ENGINE'].rsplit('.', 1)[-1]}) at {host}:{port}"
    hint = "start it with `docker compose up -d --wait`"

    try:
        with socket.create_connection((host, int(port)), timeout=_PROBE_TIMEOUT):
            pass
    except OSError as exc:
        return f"{where} is unreachable ({exc}) -- {hint}"

    wrapper = connections[alias]
    try:
        driver_connection = wrapper.get_new_connection(wrapper.get_connection_params())
    except Exception as exc:
        return f"{where} refused the connection ({type(exc).__name__}: {exc}) -- {hint}"
    driver_connection.close()
    return None


def require_database(*aliases: str) -> None:
    """Require every ``alias`` in CI and skip unavailable databases locally.

    Module level on purpose. A skip raised here happens during collection, so
    the tests never enter ``session.items``, and pytest-django never asks
    ``setup_databases()`` to create a test database on a host that is not
    listening -- which is an error for the whole session, not a skip.
    """
    for alias in aliases:
        reason = database_unavailable(alias)
        if reason:
            if os.environ.get("CI", "").lower() in {"true", "1"}:
                pytest.fail(
                    f"Required integration database is unavailable: {reason}",
                    pytrace=False,
                )
            pytest.skip(reason, allow_module_level=True)


def fetch_logs_for(base_table: str, *, using="default") -> list[dict]:
    table = log_table_name(base_table, using)

    # Choose the audit connection based on settings, fall back to default
    alias = get_setting("DATABASE_ALIAS")
    conn = connections[alias] if alias in connections.databases else connection

    # Use different ORDER BY clauses based on database vendor
    vendor = conn.vendor
    if vendor == "sqlite":
        order_clause = "ORDER BY rowid DESC"
    elif vendor == "postgresql":
        order_clause = "ORDER BY id DESC"
    elif vendor == "mysql":
        order_clause = "ORDER BY id DESC"
    else:
        order_clause = "ORDER BY id DESC"

    if vendor == "mysql":
        select_cols = (
            "`action`, `object_pk`, `before`, `after`, `changes`, "
            "`entry_point`, `route`, `path`, `method`, `ip`, `user_id`, `user_name`, `user_agent`"
        )
        table_ident = f"`{table}`"
    else:
        select_cols = (
            "action, object_pk, before, after, changes, "
            "entry_point, route, path, method, ip, user_id, user_name, user_agent"
        )
        table_ident = table

    sql = f"""
          SELECT {select_cols}
          FROM {table_ident}
          {order_clause}
        """
    try:
        with conn.cursor() as c:
            c.execute(sql)
            cols = (
                [col[0] for col in c.cursor.description]
                if hasattr(c, "cursor")
                else [d[0] for d in c.cursor.description]
            )
            rows = c.fetchall()
    except Exception:
        return []

    out = []
    for r in rows:
        rec = dict(zip(cols, r, strict=False))
        for k in (
            "before",
            "after",
            "changes",
            "entry_point",
            "route",
            "path",
            "method",
        ):
            v = rec.get(k)
            if isinstance(v, str):
                try:
                    rec[k] = json.loads(v)
                except Exception:
                    pass
        out.append(rec)
    return out
