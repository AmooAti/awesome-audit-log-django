import logging
import re
from abc import ABC, abstractmethod
from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256

from django.core.exceptions import ImproperlyConfigured
from django.db import DEFAULT_DB_ALIAS, connections, models, router, transaction
from django.db.utils import ConnectionDoesNotExist, OperationalError

from awesome_audit_log import schema_v1
from awesome_audit_log.conf import get_setting

logger = logging.getLogger(__name__)

# Vendor codes for "the relation you named does not exist".
_PG_UNDEFINED_TABLE = "42P01"
_MYSQL_NO_SUCH_TABLE = 1146
_PG_IDENTIFIER_FOLD = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"
)

# ``(alias, schema, table)`` triples that are known to exist. Positive entries are
# kept for the life of the process Entries are dropped when a write proves one wrong,
# and by ``reset_table_cache()``.
_TABLE_CACHE = set()

# ``alias -> vendor class``. The vendor of an alias cannot change at runtime, but
# the *instance* is rebuilt per use so a connection from another thread is never
# retained (Django's connections are thread-local).
_VENDOR_CACHE = {}


def reset_table_cache() -> None:
    """Forget every cached table and vendor resolution."""
    _TABLE_CACHE.clear()
    _VENDOR_CACHE.clear()


def resolve_business_alias(model: models.Model, instance=None, using=None) -> str:
    """Alias the audited change itself was written on.

    This determines both the history table and the commit callback. The audit
    alias independently determines where the table lives.
    """
    if using:
        return using
    if instance is not None and instance._state.db:
        return instance._state.db
    return router.db_for_write(model)


def log_table_name(db_table: str, using: str) -> str:
    """Name a history by its source, independently of the audit destination."""
    if using == DEFAULT_DB_ALIAS:
        return f"{db_table}_log"

    # Keep the digest even for short names. Case folding, punctuation replacement
    # and truncation can all make distinct source names look identical.
    digest = sha256(f"{using}\0{db_table}".encode()).hexdigest()[:16]
    alias = re.sub("[^a-z0-9_]", "_", using.lower())[:16]
    suffix = f"__{alias}_{digest}_log"
    # ASCII keeps the entire identifier within PostgreSQL's 63-byte limit.
    base = re.sub("[^a-zA-Z0-9_]", "_", db_table)
    if base[:1].isdigit():
        base = "_" + base
    return base[: 63 - len(suffix)] + suffix


def run_after_commit(fn, using: str, *, target: str = "audit log", robust=None) -> None:
    """Run ``fn`` once the change on ``using`` has committed.

    ``using`` is mandatory on purpose. ``transaction.get_connection()`` and
    ``transaction.on_commit()`` both fall back to the ``default`` alias, so a
    bare call answers for -- and registers against -- the wrong connection the
    moment the audited model lives anywhere else.

    ``target`` only names the audit stream in the log line an ON_COMMIT_ROBUST
    failure produces; it never affects where anything is written.

    ``robust`` defaults to ON_COMMIT_ROBUST. Pass False to propagate errors
    to a caller with its own error handling.
    """
    if get_setting("ON_COMMIT_ROBUST") if robust is None else robust:
        fn = _log_instead_of_raising(fn, target)
    if transaction.get_connection(using=using).in_atomic_block:
        transaction.on_commit(fn, using=using)
    else:
        fn()


def _log_instead_of_raising(fn, target: str):
    """Wrap ``fn`` so an audit failure is logged with its traceback, not raised.

    Both branches of run_after_commit() are wrapped, not only the deferred one.
    Django's ``on_commit(robust=True)`` covers the deferred branch alone, and a
    setting honoured in one branch means identical code raises or does not
    depending on whether a transaction happened to be open.

    Propagating cannot fail closed: by the time either branch runs, the audited
    change has committed. It buys a traceback at a call site whose own work
    succeeded, and it costs every later on_commit() callback the application
    registered -- cache invalidation, outbound mail, webhooks -- which an audit
    write has no business cancelling.

    Every exception is covered, not a chosen subset. The same defect carries a
    different class per vendor -- a missing table is an OperationalError on
    SQLite and a ProgrammingError on PostgreSQL and MySQL -- so swallowing one
    class and propagating another would make one bug loud on some backends and
    quiet on others. This is not silence: it is ERROR with the traceback, the
    table that lost the row, and the setting that changes the behaviour.
    """

    def run():
        try:
            fn()
        except Exception:
            logger.exception(
                "Audit write to %s failed after the audited change committed. The "
                "change stands; this audit row is lost and will not be retried. If "
                "this repeats, the audit trail has a hole in it -- check the audit "
                "database and the log table's schema. Set "
                "AWESOME_AUDIT_LOG['ON_COMMIT_ROBUST'] = False to raise at the call "
                "site instead; it cannot roll the change back either way.",
                target,
            )

    return run


def _exception_chain(exc: BaseException):
    """Yield ``exc`` and the driver exceptions it wraps.

    Django re-raises driver errors as ``django.db.utils.*`` with the original on
    ``__cause__``, so the vendor's error code usually lives one link down.
    """
    depth = 0
    while exc is not None and depth < 5:
        yield exc
        exc = exc.__cause__
        depth += 1


def _sqlstate(exc: BaseException):
    # psycopg3 exposes .sqlstate, psycopg2 .pgcode, and both carry .diag.sqlstate.
    return (
        getattr(exc, "sqlstate", None)
        or getattr(exc, "pgcode", None)
        or getattr(getattr(exc, "diag", None), "sqlstate", None)
    )


class AuditDBIsNotAvailable(Exception):
    pass


class LogSchemaMissing(Exception):
    """An INSERT reported a missing audit table or column.

    ``pending`` holds the statements that still need to run so a retry after
    a schema upgrade does not replay rows that already landed.
    """

    def __init__(self, pending, *, column):
        super().__init__()
        self.column = column
        self.pending = pending


class AbstractDatabaseVendor(ABC):
    """Abstract base class for database vendor-specific operations."""

    def __init__(self, connection=None):
        self.connection = connection

    @abstractmethod
    def get_table_exist_query(self, table_name: str) -> tuple[str, tuple]:
        """Return a SQL statement to check if a table exists."""
        pass

    def get_create_table_sql(self, table_name: str) -> str:
        return schema_v1.create_sql(self, table_name)

    @abstractmethod
    def is_undefined_column_error(self, exc: BaseException) -> bool:
        pass

    def creation_cursor(self, connection, table_name: str):
        return connection.cursor()

    def _get_schema(self):
        """Schema the log tables live in, or None for vendors without one."""
        return

    def is_undefined_table_error(self, exc: BaseException) -> bool:
        """Whether ``exc`` means the table being written to does not exist."""
        return False

    def parse_table_strings(self, table_name: str) -> str:
        """Return database specific table/column name."""
        return table_name

    def normalize_log_table_name(self, table_name: str) -> str:
        return table_name

    def format_table_name(self, table_name: str) -> str:
        """Return a table reference for SQL statements."""
        return self.parse_table_strings(table_name)


class PostgresDatabaseVendor(AbstractDatabaseVendor):
    backend = "postgresql"

    def is_undefined_column_error(self, exc: BaseException) -> bool:
        return any(_sqlstate(err) == "42703" for err in _exception_chain(exc))

    @contextmanager
    def creation_cursor(self, connection, table_name: str):
        # IF NOT EXISTS alone can race on the catalog entries for BIGSERIAL.
        # Coordinate across processes and aliases pointing at the same schema.
        key = "awesome_audit_log:" + self.format_table_name(table_name)
        with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [key]
            )
            yield cursor

    def _get_schema(self) -> str:
        """Get the schema from settings or default to 'public'."""
        schema = get_setting("PG_SCHEMA") or "public"
        # Accept the quoted spelling used by older configurations.
        if len(schema) > 1 and schema.startswith('"') and schema.endswith('"'):
            return schema[1:-1].replace('""', '"')
        return schema

    def normalize_log_table_name(self, table_name: str) -> str:
        # Keep the physical names previously created with unquoted identifiers.
        return table_name.translate(_PG_IDENTIFIER_FOLD)

    def format_table_name(self, table_name: str) -> str:
        schema = self._get_schema().replace('"', '""')
        table = table_name.replace('"', '""')
        return f'"{schema}"."{table}"'

    def get_table_exist_query(self, table_name: str) -> tuple[str, tuple]:
        # to_regclass() reads pg_catalog and returns NULL for a missing relation.
        # information_schema.tables is filtered by privilege.
        return "SELECT to_regclass(%s) IS NOT NULL", (
            self.format_table_name(table_name),
        )

    def is_undefined_table_error(self, exc: BaseException) -> bool:
        return any(
            _sqlstate(err) == _PG_UNDEFINED_TABLE for err in _exception_chain(exc)
        )


class MySQlDatabaseVendor(AbstractDatabaseVendor):
    backend = "mysql"

    def is_undefined_column_error(self, exc: BaseException) -> bool:
        return any(err.args and err.args[0] == 1054 for err in _exception_chain(exc))

    @contextmanager
    def creation_cursor(self, connection, table_name: str):
        # Named locks are server-wide and limited to 64 characters. Different
        # Django aliases can share a database, including on case-folding hosts.
        database = connection.settings_dict["NAME"]
        key = sha256(
            f"awesome_audit_log:{database}\0{table_name}".casefold().encode()
        ).hexdigest()
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT GET_LOCK(%s, @@session.innodb_lock_wait_timeout)", [key]
            )
            if cursor.fetchone()[0] != 1:
                raise OperationalError(
                    f"Could not acquire creation lock for {table_name}"
                )
            try:
                yield cursor
            finally:
                cursor.execute("SELECT RELEASE_LOCK(%s)", [key])

    def get_table_exist_query(self, table_name: str) -> tuple[str, tuple]:
        # MySQL offers no privilege-independent catalog: information_schema and
        # SHOW TABLES are both filtered by privilege, so a locked-down role can
        # get a false negative here. The write path does not depend on it -- it
        # inserts first and only creates the table if MySQL reports errno 1146.
        query = """
                SELECT COUNT(*) > 0
                FROM information_schema.tables
                WHERE table_schema = %s
                  AND table_name = %s; \
                """
        params = (self.connection.settings_dict["NAME"], table_name)
        return query, params

    def is_undefined_table_error(self, exc: BaseException) -> bool:
        for err in _exception_chain(exc):
            args = getattr(err, "args", ())
            if args and isinstance(args[0], int) and args[0] == _MYSQL_NO_SUCH_TABLE:
                return True
        return False

    def parse_table_strings(self, table_name: str) -> str:
        return "`" + table_name.replace("`", "``") + "`"


class SQLiteDatabaseVendor(AbstractDatabaseVendor):
    backend = "sqlite"

    def format_table_name(self, table_name: str) -> str:
        if re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            return table_name
        return '"' + table_name.replace('"', '""') + '"'

    def is_undefined_column_error(self, exc: BaseException) -> bool:
        return (
            isinstance(exc, OperationalError)
            and "has no column named" in str(exc).lower()
        )

    def get_table_exist_query(self, table_name: str) -> tuple[str, tuple]:
        query = """
                SELECT EXISTS (SELECT 1 \
                               FROM sqlite_master \
                               WHERE type = 'table' \
                                 AND name = %s); \
                """
        params = (table_name,)
        return query, params

    def is_undefined_table_error(self, exc: BaseException) -> bool:
        return any(
            isinstance(err, OperationalError) and "no such table" in str(err).lower()
            for err in _exception_chain(exc)
        )


_VENDOR_CLASSES = {
    "postgresql": PostgresDatabaseVendor,
    "mysql": MySQlDatabaseVendor,
    "sqlite": SQLiteDatabaseVendor,
}


def _vendor_for(connection) -> AbstractDatabaseVendor:
    vendor_class = _VENDOR_CACHE.get(connection.alias)
    if vendor_class is None:
        vendor_class = _VENDOR_CLASSES.get(connection.vendor, SQLiteDatabaseVendor)
        _VENDOR_CACHE[connection.alias] = vendor_class
    return vendor_class(connection)


def _write_connection(connection):
    # MySQL DDL implicitly commits the session. Isolate the whole write before
    # the first INSERT so an unrelated rollback cannot discard the audit row
    # either. A copy uses the same database and credentials but a new session.
    if connection.features.can_rollback_ddl or connection.get_autocommit():
        return nullcontext(connection)
    writer = connection.copy()
    writer.settings_dict["AUTOCOMMIT"] = True
    return closing(writer)


class AuditDatabaseManager:
    LOG_COLUMNS = schema_v1.LOG_COLUMNS

    def __init__(self):
        self._connection = None
        self._vendor = None

    def _cache_key(self, connection, table_name: str) -> tuple:
        return connection.alias, self._vendor._get_schema(), table_name

    def _table_exists(self, connection, table_name: str) -> bool:
        query, params = self._vendor.get_table_exist_query(table_name)

        with connection.cursor() as cursor:
            cursor.execute(query, params)
            return cursor.fetchone()[0]

    def _create_log_table(self, connection, log_table: str):
        create_sql = self._vendor.get_create_table_sql(log_table)

        with self._vendor.creation_cursor(connection, log_table) as cursor:
            cursor.execute(create_sql)

    def _adopt(self, connection):
        self._connection = connection
        self._vendor = _vendor_for(connection)

    def _get_connection(self):
        if self._connection is not None:
            return self._connection

        alias = get_setting("DATABASE_ALIAS")
        try:
            connection = connections[alias]
        except ConnectionDoesNotExist as e:
            if get_setting("RAISE_ERROR_IF_DB_UNAVAILABLE"):
                raise AuditDBIsNotAvailable from e
            if get_setting("FALLBACK_TO_DEFAULT"):
                logger.warning("Audit fall backed to default", exc_info=True)
                connection = connections["default"]
            else:
                logger.warning("Audit db is not available", exc_info=True)
                return None

        self._adopt(connection)
        return connection

    def _ping(self, connection) -> bool:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            return True
        except OperationalError:
            return False

    def _verify_or_fallback(self, connection):
        """Return a usable connection or None.

        Only reached once a write has already failed; it is no longer on the
        happy path. Pings ``connection`` and, when it is unreachable, falls back
        to the ``default`` alias if allowed. The working connection is returned
        so the caller actually adopts the fallback instead of the broken alias.
        """
        if self._ping(connection):
            return connection

        if get_setting("RAISE_ERROR_IF_DB_UNAVAILABLE"):
            raise AuditDBIsNotAvailable

        if connection.alias != "default" and get_setting("FALLBACK_TO_DEFAULT"):
            logger.warning(
                "Audit fall backed to default because of operational error",
                exc_info=True,
            )
            default = connections["default"]
            if self._ping(default):
                return default
            logger.critical(
                "Unexpected error from audit db when fall backed to default",
                exc_info=True,
            )
            return None

        logger.warning("Audit db is not available", exc_info=True)
        return None

    def ensure_log_table_for_model_exist(
        self, model: models.Model, *, using=None
    ) -> str | None:
        connection = self._get_connection()
        if not connection:
            return None

        alias = resolve_business_alias(model, using=using)
        log_table = self._vendor.normalize_log_table_name(
            log_table_name(model._meta.db_table, alias)
        )
        key = self._cache_key(connection, log_table)
        if not get_setting("AUTO_CREATE_TABLES") or key in _TABLE_CACHE:
            return log_table

        with _write_connection(connection) as writer:
            if not self._table_exists(writer, log_table):
                self._create_log_table(writer, log_table)

        _TABLE_CACHE.add(key)
        return log_table

    def insert_log_row(
        self, model: models.Model, payload: dict, *, using=None, robust=None
    ):
        self.insert_log_rows(model, [payload], using=using, robust=robust)

    def insert_log_rows(
        self, model: models.Model, payloads: list[dict], *, using=None, robust=None
    ):
        """Insert one or more audit rows for ``model`` in as few statements as the
        backend's parameter limit allows, after the transaction that carried the
        change commits. ``using`` is that change's alias, not the audit alias."""
        if not payloads:
            return

        connection = self._get_connection()
        if not connection:
            return

        alias = resolve_business_alias(model, using=using)
        log_table = log_table_name(model._meta.db_table, alias)

        def _do_insert():
            self._write_rows(log_table, payloads)

        run_after_commit(
            _do_insert,
            using=alias,
            target=log_table,
            robust=robust,
        )

    def insert_committed_log_rows(self, model, payloads: list[dict], *, using: str):
        """Celery runs after commit. The worker only needs the audit connection."""
        if payloads and self._get_connection():
            self._write_rows(log_table_name(model._meta.db_table, using), payloads)

    def _write_rows(self, log_table: str, payloads: list[dict]):
        connection = self._connection
        try:
            self._insert_rows(connection, log_table, payloads)
            return
        except OperationalError:
            fallback = self._verify_or_fallback(connection)
            if fallback is None:
                return
            if fallback is connection:
                # The connection answers fine, so this was a genuine write error.
                raise
            self._adopt(fallback)

        self._insert_rows(self._connection, log_table, payloads)

    def _insert_rows(self, connection, log_table: str, payloads: list[dict]):
        log_table = self._vendor.normalize_log_table_name(log_table)
        statements = self._build_insert_statements(connection, log_table, payloads)
        key = self._cache_key(connection, log_table)
        with _write_connection(connection) as writer:
            try:
                self._attempt_insert(writer, statements)
            except LogSchemaMissing as missing:
                _TABLE_CACHE.discard(key)
                if not get_setting("AUTO_CREATE_TABLES"):
                    raise ImproperlyConfigured(
                        f"Audit table {self._vendor.format_table_name(log_table)} "
                        f"is missing or outdated. Run 'python manage.py migrate "
                        f"--database={connection.alias}' with the migration role "
                        "and AUTO_CREATE_TABLES=False."
                    ) from missing.__cause__
                if missing.column:
                    schema_v1.repair_columns(writer, self._vendor, log_table)
                else:
                    self._create_log_table(writer, log_table)
                try:
                    self._attempt_insert(writer, missing.pending)
                except LogSchemaMissing as still_missing:
                    raise still_missing.__cause__ or still_missing
        _TABLE_CACHE.add(key)

    def _attempt_insert(self, connection, statements):
        if not connection.in_atomic_block:
            self._execute(connection, statements)
            return

        try:
            with transaction.atomic(using=connection.alias, savepoint=True):
                self._execute(connection, statements)
        except LogSchemaMissing as missing:
            missing.pending = statements
            raise

    def _execute(self, connection, statements):
        with connection.cursor() as cursor:
            for index, (sql, values) in enumerate(statements):
                try:
                    cursor.execute(sql, values)
                except Exception as exc:
                    if self._vendor.is_undefined_table_error(exc):
                        raise LogSchemaMissing(
                            statements[index:], column=False
                        ) from exc
                    if self._vendor.is_undefined_column_error(exc):
                        raise LogSchemaMissing(statements[index:], column=True) from exc
                    raise

    def _build_insert_statements(self, connection, log_table: str, payloads: list):
        # The driver parses percent placeholders even inside quoted identifiers.
        table = self._vendor.format_table_name(log_table).replace("%", "%%")
        cols = self.LOG_COLUMNS
        parsed_cols = ",".join(self._vendor.parse_table_strings(name) for name in cols)
        row_placeholder = "(" + ",".join(["%s"] * len(cols)) + ")"
        batch_size = self._insert_batch_size(connection, len(cols))

        statements = []
        for start in range(0, len(payloads), batch_size):
            chunk = payloads[start : start + batch_size]
            sql = (
                f"INSERT INTO {table} ({parsed_cols}) "
                f"VALUES {','.join([row_placeholder] * len(chunk))}"
            )
            values = [payload.get(c) for payload in chunk for c in cols]
            statements.append((sql, values))
        return statements

    @staticmethod
    def _insert_batch_size(connection, num_cols: int) -> int:
        """Max rows per INSERT, bounded by the backend's placeholder limit."""
        max_params = getattr(connection.features, "max_query_params", None)
        if max_params:
            return max(1, max_params // num_cols)
        # Backends without a known limit (PostgreSQL, MySQL): stay well within
        # their generous caps while still batching aggressively.
        return 500
