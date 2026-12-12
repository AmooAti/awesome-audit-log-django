"""The append-only story, run against roles that actually lack the privileges.

P0-01 chose ``to_regclass`` so table resolution keeps working for a role holding
no privilege on the log table, and P4-05 plans to revoke SELECT/UPDATE/DELETE
from the application role outright. Both are claims made to an auditor, and
until this file nothing exercised either of them.

The roles are created here rather than in ``docker-compose.yml`` on purpose: the
grants have to name the *test* database, whose name Django only decides at run
time.
"""

import MySQLdb
from django.core.management import call_command
from django.db import connections
from django.db.utils import OperationalError, ProgrammingError
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from awesome_audit_log.db import (
    MySQlDatabaseVendor,
    PostgresDatabaseVendor,
    reset_table_cache,
)
from tests.config.settings import AWESOME_AUDIT_LOG, RESTRICTED_ROLE_PASSWORD
from tests.helpers import require_database
from tests.fixtures.testapp.models import Widget

require_database("postgres", "mysql")

APPEND_ONLY = "audit_append_only"
APPEND_CREATE = "audit_append_create"
TABLE_GRANT = "audit_table_grant"
LOG_TABLE = "widget_log"


def _admin_log_rows(alias: str, table: str = LOG_TABLE) -> list:
    """Read the audit rows back as the superuser.

    Not through ``fetch_logs_for()``: the whole point of these roles is that they
    cannot SELECT, and a helper that swallows the resulting permission error and
    returns ``[]`` would make a broken write look like an empty table.
    """
    quoted = f"`{table}`" if connections[alias].vendor == "mysql" else table
    with connections[alias].cursor() as cursor:
        cursor.execute(f"SELECT action, object_pk FROM {quoted}")
        # mysqlclient hands back a tuple of rows, psycopg a list of them.
        return list(cursor.fetchall())


def _create_log_table_as_admin(alias: str) -> None:
    vendor = (
        PostgresDatabaseVendor(connections[alias])
        if connections[alias].vendor == "postgresql"
        else MySQlDatabaseVendor(connections[alias])
    )
    with connections[alias].cursor() as cursor:
        cursor.execute(vendor.get_create_table_sql(LOG_TABLE))


def _migrate_as_admin(alias):
    with override_settings(
        AWESOME_AUDIT_LOG={
            **AWESOME_AUDIT_LOG,
            "DATABASE_ALIAS": alias,
            "AUTO_CREATE_TABLES": False,
            "AUDIT_MODELS": [Widget._meta.label],
        }
    ):
        call_command(
            "migrate",
            "awesome_audit_log",
            database=alias,
            interactive=False,
            verbosity=0,
            skip_checks=True,
        )


def _write_as_restricted_user(test, alias):
    with (
        override_settings(
            AWESOME_AUDIT_LOG={
                **AWESOME_AUDIT_LOG,
                "DATABASE_ALIAS": alias,
                "AUTO_CREATE_TABLES": False,
                "ON_COMMIT_ROBUST": False,
            }
        ),
        CaptureQueriesContext(connections[alias]) as queries,
    ):
        widget = Widget.objects.create(name="provisioned")
    test.assertEqual(len(queries), 1)
    test.assertTrue(queries[0]["sql"].startswith("INSERT"))
    return widget


# --------------------------------------------------------------------------- #
# PostgreSQL
# --------------------------------------------------------------------------- #


class PostgresRestrictedRoleTestCase(TransactionTestCase):
    databases = [
        "default",
        "postgres",
        "postgres_append_only",
        "postgres_append_create",
    ]

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with connections["postgres"].cursor() as cursor:
            # PostgreSQL 14 grants CREATE on ``public`` to PUBLIC and 15 does
            # not. Revoking it makes "this role has no CREATE" mean the same
            # thing on every version in the matrix.
            cursor.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            for role in (APPEND_ONLY, APPEND_CREATE):
                cursor.execute(
                    "DO $$ BEGIN "
                    "IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = %s) THEN "
                    "EXECUTE format('CREATE ROLE %%I LOGIN PASSWORD %%L', %s, %s); "
                    "END IF; END $$;",
                    [role, role, RESTRICTED_ROLE_PASSWORD],
                )
                cursor.execute(f"REVOKE ALL ON SCHEMA public FROM {role}")
                cursor.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
                cursor.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}")
                cursor.execute(
                    f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {role}"
                )
            cursor.execute(f"GRANT CREATE ON SCHEMA public TO {APPEND_CREATE}")
        connections.close_all()

    def setUp(self):
        super().setUp()
        reset_table_cache()

    def _grant_append_only(self):
        with connections["postgres"].cursor() as cursor:
            cursor.execute(f"GRANT INSERT ON {LOG_TABLE} TO {APPEND_ONLY}")
            # BIGSERIAL means the INSERT calls nextval(), and that needs its own
            # grant. An append-only setup that stops at the table is not enough.
            cursor.execute(
                f"GRANT USAGE ON SEQUENCE {LOG_TABLE}_id_seq TO {APPEND_ONLY}"
            )

    def _table_exists_as(self, alias: str, table: str) -> bool:
        query, params = PostgresDatabaseVendor(
            connections[alias]
        ).get_table_exist_query(table)
        with connections[alias].cursor() as cursor:
            cursor.execute(query, params)
            return cursor.fetchone()[0]

    def _visible_in_information_schema(self, alias: str, table: str) -> bool:
        with connections[alias].cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) > 0 FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name = %s",
                [table],
            )
            return cursor.fetchone()[0]


class TestPostgresTableResolutionWithoutPrivilege(PostgresRestrictedRoleTestCase):
    def test_to_regclass_answers_for_a_role_that_holds_nothing_on_the_table(self):
        _create_log_table_as_admin("postgres")

        # ``postgres_append_create`` has CREATE on the schema and nothing at all
        # on this table, which is the case information_schema gets wrong.
        self.assertTrue(self._table_exists_as("postgres_append_create", LOG_TABLE))
        self.assertFalse(
            self._visible_in_information_schema("postgres_append_create", LOG_TABLE),
            "information_schema stopped filtering by privilege -- if this is now "
            "reliable, the reason to_regclass was chosen has changed",
        )

    def test_to_regclass_does_not_invent_a_table_that_is_not_there(self):
        self.assertFalse(
            self._table_exists_as("postgres_append_create", "never_created_log")
        )


@override_settings(
    AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "postgres_append_only"}
)
class TestPostgresAppendOnlyWrites(PostgresRestrictedRoleTestCase):
    def test_migration_role_provisions_for_insert_only_runtime(self):
        _migrate_as_admin("postgres")
        self._grant_append_only()
        widget = _write_as_restricted_user(self, "postgres_append_only")
        self.assertEqual(_admin_log_rows("postgres"), [("insert", str(widget.pk))])

    def test_a_role_with_insert_and_nothing_else_records_the_audit_row(self):
        _create_log_table_as_admin("postgres")
        self._grant_append_only()

        widget = Widget.objects.create(name="append-only", qty=1)

        self.assertEqual(_admin_log_rows("postgres"), [("insert", str(widget.pk))])

    def test_that_role_genuinely_cannot_read_what_it_wrote(self):
        _create_log_table_as_admin("postgres")
        self._grant_append_only()
        Widget.objects.create(name="append-only", qty=1)

        with self.assertRaises(ProgrammingError):
            with connections["postgres_append_only"].cursor() as cursor:
                cursor.execute(f"SELECT COUNT(*) FROM {LOG_TABLE}")

    def test_a_missing_table_it_cannot_create_is_loud(self):
        with self.assertLogs("awesome_audit_log.db", level="ERROR") as captured:
            Widget.objects.create(name="no-create-privilege", qty=1)

        self.assertIn(LOG_TABLE, "\n".join(captured.output))
        self.assertFalse(self._table_exists_as("postgres", LOG_TABLE))


@override_settings(
    AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "postgres_append_create"}
)
class TestPostgresCreateOnMissWithoutSelect(PostgresRestrictedRoleTestCase):
    def test_a_role_with_create_but_no_select_builds_the_table_and_writes(self):
        self.assertFalse(self._table_exists_as("postgres", LOG_TABLE))

        widget = Widget.objects.create(name="create-on-miss", qty=1)

        self.assertTrue(self._table_exists_as("postgres", LOG_TABLE))
        self.assertEqual(_admin_log_rows("postgres"), [("insert", str(widget.pk))])


# --------------------------------------------------------------------------- #
# MySQL
# --------------------------------------------------------------------------- #


class MySQLRestrictedRoleTestCase(TransactionTestCase):
    databases = ["default", "mysql", "mysql_append_only", "mysql_append_create"]

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.db_name = connections["mysql"].settings_dict["NAME"]
        # No placeholders anywhere below on purpose: Django only turns ``%%``
        # back into ``%`` when parameters are passed, and every one of these
        # statements names a host of ``'%'`` that no placeholder can carry.
        with connections["mysql"].cursor() as cursor:
            for user in (APPEND_ONLY, APPEND_CREATE, TABLE_GRANT):
                cursor.execute(
                    f"CREATE USER IF NOT EXISTS '{user}'@'%' "
                    f"IDENTIFIED BY '{RESTRICTED_ROLE_PASSWORD}'"
                )
                cursor.execute(f"REVOKE ALL PRIVILEGES, GRANT OPTION FROM '{user}'@'%'")
            # Database-level, not table-level: MySQL refuses to grant on a table
            # that does not exist yet (errno 1146), so a log table that has not
            # been created cannot be pre-granted the way PostgreSQL allows.
            cursor.execute(f"GRANT INSERT ON `{cls.db_name}`.* TO '{APPEND_ONLY}'@'%'")
            cursor.execute(
                f"GRANT INSERT, CREATE ON `{cls.db_name}`.* TO '{APPEND_CREATE}'@'%'"
            )
        connections.close_all()

    def setUp(self):
        super().setUp()
        reset_table_cache()
        # Database-level grants are read when the connection picks the schema, so
        # a connection left open from an earlier test can be carrying stale ones.
        for alias in ("mysql_append_only", "mysql_append_create"):
            connections[alias].close()

    def _table_exists_as(self, alias: str, table: str) -> bool:
        query, params = MySQlDatabaseVendor(connections[alias]).get_table_exist_query(
            table
        )
        with connections[alias].cursor() as cursor:
            cursor.execute(query, params)
            return bool(cursor.fetchone()[0])


@override_settings(
    AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "mysql_append_only"}
)
class TestMySQLAppendOnlyWrites(MySQLRestrictedRoleTestCase):
    def test_migration_role_provisions_for_insert_only_runtime(self):
        _migrate_as_admin("mysql")
        widget = _write_as_restricted_user(self, "mysql_append_only")
        self.assertEqual(_admin_log_rows("mysql"), [("insert", str(widget.pk))])

    def test_a_role_with_insert_and_nothing_else_records_the_audit_row(self):
        _create_log_table_as_admin("mysql")

        widget = Widget.objects.create(name="append-only", qty=1)

        self.assertEqual(_admin_log_rows("mysql"), [("insert", str(widget.pk))])

    def test_that_role_genuinely_cannot_read_what_it_wrote(self):
        _create_log_table_as_admin("mysql")
        Widget.objects.create(name="append-only", qty=1)

        with self.assertRaises(OperationalError):
            with connections["mysql_append_only"].cursor() as cursor:
                cursor.execute(f"SELECT COUNT(*) FROM `{LOG_TABLE}`")

    def test_a_missing_table_it_cannot_create_is_loud(self):
        with self.assertLogs("awesome_audit_log.db", level="ERROR") as captured:
            Widget.objects.create(name="no-create-privilege", qty=1)

        self.assertIn(LOG_TABLE, "\n".join(captured.output))
        self.assertFalse(self._table_exists_as("mysql", LOG_TABLE))


@override_settings(
    AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "mysql_append_create"}
)
class TestMySQLCreateOnMissWithoutSelect(MySQLRestrictedRoleTestCase):
    def test_a_role_with_create_but_no_select_builds_the_table_and_writes(self):
        self.assertFalse(self._table_exists_as("mysql", LOG_TABLE))

        widget = Widget.objects.create(name="create-on-miss", qty=1)

        self.assertTrue(self._table_exists_as("mysql", LOG_TABLE))
        self.assertEqual(_admin_log_rows("mysql"), [("insert", str(widget.pk))])


class TestMySQLCatalogLimitation(MySQLRestrictedRoleTestCase):
    """What a MySQL role cannot find out, asserted rather than assumed.

    MySQL has no privilege-independent catalog. ``information_schema`` and
    ``SHOW TABLES`` are both filtered to the tables the role holds *some*
    privilege on, so what a role can discover depends on how its grants were
    scoped -- and the write path's fallback, "INSERT and read the errno", stops
    working too, because a table the role has no grant on reports 1142 (command
    denied) rather than 1146 (no such table).
    """

    def _connect_as(self, user: str):
        params = connections["mysql"].get_connection_params()
        params.update(user=user, password=RESTRICTED_ROLE_PASSWORD)
        connection = MySQLdb.connect(**params)
        connection.autocommit(True)
        return connection

    def test_a_database_level_grant_can_still_see_the_catalog(self):
        _create_log_table_as_admin("mysql")

        self.assertTrue(self._table_exists_as("mysql_append_only", LOG_TABLE))
        self.assertFalse(
            self._table_exists_as("mysql_append_only", "never_created_log")
        )

    def test_a_table_level_grant_reports_an_existing_table_as_missing(self):
        _create_log_table_as_admin("mysql")
        with connections["mysql"].cursor() as cursor:
            cursor.execute("CREATE TABLE IF NOT EXISTS other_log (id INT)")
            cursor.execute(
                f"GRANT INSERT ON `{self.db_name}`.`{LOG_TABLE}` TO '{TABLE_GRANT}'@'%'"
            )

        connection = self._connect_as(TABLE_GRANT)
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT COUNT(*) > 0 FROM information_schema.tables "
                "WHERE table_schema = %s AND table_name = %s",
                (self.db_name, "other_log"),
            )
            # ``other_log`` exists. This role simply cannot find out.
            self.assertEqual(cursor.fetchone()[0], 0)

            with self.assertRaises(Exception) as caught:
                cursor.execute("INSERT INTO other_log (id) VALUES (1)")
        finally:
            connection.close()
            with connections["mysql"].cursor() as cursor:
                cursor.execute("DROP TABLE IF EXISTS other_log")

        # 1142, not 1146: the write path cannot tell "the table is missing, go
        # create it" from "you may not touch that table", so create-on-miss does
        # not fire for a table-level grant. Documented, not worked around.
        self.assertEqual(caught.exception.args[0], 1142)
        self.assertFalse(
            MySQlDatabaseVendor().is_undefined_table_error(caught.exception)
        )
