from django.db import connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from awesome_audit_log.db import _vendor_for
from tests.config.settings import AWESOME_AUDIT_LOG
from tests.fixtures.testapp.models import Widget
from tests.helpers import fetch_logs_for, require_database

require_database("postgres", "mysql")


class TestDatabaseSchemaUpgrade(TransactionTestCase):
    databases = ["default", "mysql", "postgres"]

    def legacy_table(self, alias):
        conn = connections[alias]
        vendor = _vendor_for(conn)
        sql = vendor.get_create_table_sql("widget_log")
        sql = sql.replace("TIMESTAMPTZ NOT NULL", "TIMESTAMPTZ DEFAULT NOW()")
        sql = sql.replace(
            "TIMESTAMP NOT NULL", "TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6)"
        )
        with conn.cursor() as cursor:
            cursor.execute(sql)
            cursor.execute("ALTER TABLE widget_log DROP COLUMN user_agent")
            cursor.execute(
                "INSERT INTO widget_log (action, object_pk, created_at) VALUES ('delete','old','2020-01-01 00:00:00.123456')"
            )
            cursor.execute("SELECT id, created_at FROM widget_log")
            return cursor.fetchone()

    def test_django_migration_upgrades_existing_audit_tables(self):
        for alias in ("postgres", "mysql"):
            with (
                self.subTest(alias=alias),
                override_settings(
                    AWESOME_AUDIT_LOG={
                        **AWESOME_AUDIT_LOG,
                        "DATABASE_ALIAS": alias,
                        "ON_COMMIT_ROBUST": False,
                    }
                ),
            ):
                conn = connections[alias]
                target = ("awesome_audit_log", "0001_upgrade_audit_tables")
                MigrationExecutor(conn).migrate([("awesome_audit_log", None)])
                self.addCleanup(lambda c=conn: MigrationExecutor(c).migrate([target]))
                previous = self.legacy_table(alias)
                MigrationExecutor(conn).migrate([target])
                with conn.cursor() as cursor:
                    cursor.execute("SELECT id, created_at FROM widget_log")
                    self.assertEqual(cursor.fetchone(), previous)
                    cursor.execute(
                        "SELECT column_default, is_nullable FROM information_schema.columns WHERE table_schema=%s AND table_name='widget_log' AND column_name='created_at'",
                        [
                            "public"
                            if alias == "postgres"
                            else conn.settings_dict["NAME"]
                        ],
                    )
                    self.assertEqual(cursor.fetchone(), (None, "NO"))
                with CaptureQueriesContext(conn) as captured:
                    Widget.objects.create(name="after")
                self.assertEqual(len(captured), 1)
                self.assertEqual(
                    [r["action"] for r in fetch_logs_for("widget")],
                    ["insert", "delete"],
                )

    def test_first_write_restores_optional_columns_without_migrate(self):
        for alias in ("postgres", "mysql"):
            with (
                self.subTest(alias=alias),
                override_settings(
                    AWESOME_AUDIT_LOG={
                        **AWESOME_AUDIT_LOG,
                        "DATABASE_ALIAS": alias,
                        "ON_COMMIT_ROBUST": False,
                    }
                ),
            ):
                self.legacy_table(alias)
                with transaction.atomic(using=alias):
                    Widget.objects.create(name="after")
                self.assertEqual(
                    [r["action"] for r in fetch_logs_for("widget")],
                    ["insert", "delete"],
                )
