"""Audit table layout and upgrades shared by the writer and migration 0001.

Keep this version available to historical migrations. Add a new migration for
changes that cannot be handled by adding a nullable column.
"""

import re
from uuid import uuid4

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.db import OperationalError, connections, router
from django.db.migrations.recorder import MigrationRecorder

from .conf import model_is_selected


EVENT_COLUMNS = ("action", "object_pk", "before", "after", "changes")
REQUIRED = {"id", *EVENT_COLUMNS, "created_at"}


def context_columns(backend):
    sqlite = backend == "sqlite"
    return {
        "entry_point": "TEXT" if sqlite else "VARCHAR(20)",
        "route": "TEXT",
        "path": "TEXT",
        "method": "TEXT" if sqlite else "VARCHAR(10)",
        "ip": "TEXT",
        "user_id": "INTEGER" if sqlite else "BIGINT",
        "user_name": "TEXT",
        "user_agent": "TEXT",
    }


LOG_COLUMNS = [*EVENT_COLUMNS, *context_columns("sqlite"), "created_at"]


def create_sql(vendor, table):
    backend = vendor.backend
    types = {
        "postgresql": ("BIGSERIAL PRIMARY KEY", "JSONB", "TIMESTAMPTZ"),
        "mysql": ("BIGINT AUTO_INCREMENT PRIMARY KEY", "JSON", "TIMESTAMP"),
        "sqlite": ("INTEGER PRIMARY KEY AUTOINCREMENT", "TEXT", "TEXT"),
    }
    pk, json_type, timestamp = types[backend]
    fields = {
        "id": pk,
        "action": "TEXT NOT NULL" if backend == "sqlite" else "VARCHAR(10) NOT NULL",
        "object_pk": "TEXT NOT NULL",
        "before": json_type,
        "after": json_type,
        "changes": json_type,
        **context_columns(backend),
        "created_at": f"{timestamp} NOT NULL",
    }
    definitions = ", ".join(
        f"{vendor.parse_table_strings(name)} {sql_type}"
        for name, sql_type in fields.items()
    )
    engine = " ENGINE=InnoDB" if backend == "mysql" else ""
    return f"CREATE TABLE IF NOT EXISTS {vendor.format_table_name(table)} ({definitions}){engine};"


def table_columns(cursor, connection, vendor, table):
    """Map column names to (nullable, default) in the selected audit schema."""
    if connection.vendor == "sqlite":
        cursor.execute(
            'SELECT name, "notnull", dflt_value FROM pragma_table_info(%s)', [table]
        )
        return {
            name: (not required, default)
            for name, required, default in cursor.fetchall()
        }
    schema = vendor._get_schema() or connection.settings_dict["NAME"]
    cursor.execute(
        """SELECT column_name, is_nullable, column_default
           FROM information_schema.columns
           WHERE table_schema = %s AND table_name = %s""",
        [schema, table],
    )
    return {
        name: (nullable == "YES", default)
        for name, nullable, default in cursor.fetchall()
    }


def add_context_columns(cursor, connection, vendor, table, columns):
    if not columns.keys() >= REQUIRED:
        raise ValueError(
            f"{table} lacks required audit columns. Cannot safely upgrade it."
        )
    target = vendor.format_table_name(table)
    for name, sql_type in context_columns(connection.vendor).items():
        if name not in columns:
            column = vendor.parse_table_strings(name)
            try:
                cursor.execute(f"ALTER TABLE {target} ADD COLUMN {column} {sql_type}")
            except OperationalError as exc:
                # Another SQLite writer can add the column between inspection
                # and ALTER. Accept only the exact duplicate-column error.
                if (
                    connection.vendor != "sqlite"
                    or str(exc).lower() != f"duplicate column name: {name}"
                ):
                    raise


def _business_tables(vendor):
    return {
        vendor.normalize_log_table_name(m._meta.db_table)
        for m in apps.get_models(include_auto_created=True)
    }


def repair_columns(connection, vendor, table):
    if table in _business_tables(vendor):
        raise ValueError(f"Refusing to alter registered application table {table}.")
    with vendor.creation_cursor(connection, table) as cursor:
        columns = table_columns(cursor, connection, vendor, table)
        add_context_columns(cursor, connection, vendor, table, columns)


def _upgrade_sqlite_timestamp(cursor, table):
    # Keep the original column and constraint definitions. Only replace the
    # timestamp declaration. A prior additive repair may follow it.
    cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=%s", [table]
    )
    body = cursor.fetchone()[0].partition("(")[2]
    body, count = re.subn(
        r',\s*"?created_at"?\s+TEXT(?:\s+NOT NULL)?'
        r"(?:\s+DEFAULT\s*(?:\(datetime\('now'\)\)|CURRENT_TIMESTAMP))?\s*(?=,|\)\s*$)",
        ", created_at TEXT NOT NULL",
        body,
        flags=re.IGNORECASE,
    )
    if count != 1:
        raise ValueError(
            f"Unrecognized SQLite timestamp definition in {table}. No rows changed."
        )
    cursor.execute(
        """SELECT sql FROM sqlite_master WHERE tbl_name=%s
           AND type IN ('index', 'trigger') AND sql IS NOT NULL""",
        [table],
    )
    objects = cursor.fetchall()
    sequence = None
    if "AUTOINCREMENT" in body.upper():
        cursor.execute("SELECT seq FROM sqlite_sequence WHERE name=%s", [table])
        sequence = cursor.fetchone()
    temp = "audit_upgrade_" + uuid4().hex
    quoted = '"' + table.replace('"', '""') + '"'
    cursor.execute(f"CREATE TABLE {temp} ({body}")
    cursor.execute(f"INSERT INTO {temp} SELECT * FROM {quoted}")
    cursor.execute(f"DROP TABLE {quoted}")
    cursor.execute(f"ALTER TABLE {temp} RENAME TO {quoted}")
    if sequence:
        cursor.execute(
            "UPDATE sqlite_sequence SET seq = MAX(seq, %s) WHERE name = %s",
            [sequence[0], table],
        )
    for (sql,) in objects:
        cursor.execute(sql)


def _upgrade_timestamp(cursor, connection, vendor, table):
    target = vendor.format_table_name(table)
    cursor.execute(f"SELECT 1 FROM {target} WHERE created_at IS NULL LIMIT 1")
    if cursor.fetchone():
        raise ValueError(
            f"{table} contains NULL event timestamps. Cannot infer their original values."
        )
    if connection.vendor == "sqlite":
        _upgrade_sqlite_timestamp(cursor, table)
    elif connection.vendor == "postgresql":
        cursor.execute(
            f"ALTER TABLE {target} ALTER COLUMN created_at DROP DEFAULT, "
            "ALTER COLUMN created_at SET NOT NULL"
        )
    else:
        # MySQL MODIFY restates the column type. Preserve fractional precision
        # and refuse a custom type rather than silently converting timestamps.
        cursor.execute(
            """SELECT column_type FROM information_schema.columns
               WHERE table_schema=%s AND table_name=%s AND column_name='created_at'""",
            [connection.settings_dict["NAME"], table],
        )
        column_type = cursor.fetchone()[0]
        if not re.fullmatch(r"timestamp(?:\([0-6]\))?", column_type, re.IGNORECASE):
            raise ValueError(f"Unsupported timestamp type for {table}.created_at")
        cursor.execute(
            f"ALTER TABLE {target} MODIFY COLUMN created_at {column_type} NOT NULL"
        )


def _needs_upgrade(columns, backend):
    return columns.keys() >= REQUIRED and (
        columns["created_at"] != (False, None)
        or not columns.keys() >= context_columns(backend).keys()
    )


def table_plan(connection, vendor, *, provision=False):
    """Return missing and outdated tables without connecting to source databases."""
    from .db import log_table_name

    # The migration recorder sends save signals but uses a private app registry.
    models = [*apps.get_models(), MigrationRecorder.Migration]
    expected = {
        vendor.normalize_log_table_name(log_table_name(m._meta.db_table, alias))
        for m in models
        if model_is_selected(m)
        for alias in connections
        if not provision or router.allow_migrate_model(alias, m)
    }
    conflicts = expected & _business_tables(vendor)
    if provision and conflicts:
        raise ImproperlyConfigured(
            f"Audit table names conflict with application tables: {sorted(conflicts)}"
        )
    expected -= conflicts
    with connection.cursor() as cursor:
        if connection.vendor == "sqlite":
            cursor.execute(
                "SELECT name, type='table' FROM sqlite_master WHERE type IN ('table', 'view')"
            )
        else:
            schema = vendor._get_schema() or connection.settings_dict["NAME"]
            cursor.execute(
                """SELECT table_name, table_type='BASE TABLE'
                   FROM information_schema.tables WHERE table_schema=%s""",
                [schema],
            )
        existing = set()
        for name, is_table in cursor.fetchall():
            if name not in expected:
                continue
            if is_table:
                existing.add(name)
            elif provision:
                raise ImproperlyConfigured(
                    f"Cannot provision {name}. A view uses this name."
                )
        upgrades = []
        for name in sorted(existing):
            columns = table_columns(cursor, connection, vendor, name)
            if provision and not columns.keys() >= REQUIRED:
                raise ImproperlyConfigured(
                    f"Cannot provision {name}. It lacks required audit columns."
                )
            if _needs_upgrade(columns, connection.vendor):
                upgrades.append(name)
        return sorted(expected - existing), upgrades


def upgrade_tables(connection, vendor, tables):
    # The same database locks protect first-write repairs and deployment DDL.
    for table in tables:
        with vendor.creation_cursor(connection, table) as cursor:
            columns = table_columns(cursor, connection, vendor, table)
            if not _needs_upgrade(columns, connection.vendor):
                continue
            if columns["created_at"] != (False, None):
                _upgrade_timestamp(cursor, connection, vendor, table)
            add_context_columns(cursor, connection, vendor, table, columns)
