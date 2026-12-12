from io import StringIO
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.db import connection, connections, OperationalError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from awesome_audit_log.db import (
    AuditDatabaseManager,
    SQLiteDatabaseVendor,
    log_table_name,
)
from tests.config.settings import AWESOME_AUDIT_LOG
from tests.fixtures.testapp.models import UpsertWidget, Widget
from tests.helpers import fetch_logs_for


def legacy_table(name="widget_log"):
    sql = SQLiteDatabaseVendor().get_create_table_sql(name)
    sql = sql.replace(
        "created_at TEXT NOT NULL", "created_at TEXT DEFAULT (datetime('now'))"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql)
        cursor.execute(
            f"INSERT INTO {name} (id, action, object_pk, created_at) VALUES (7, 'insert', '10', '2020-01-01')"
        )
        cursor.execute(f"CREATE INDEX {name}_pk ON {name}(object_pk)")


def columns(name="widget_log"):
    with connection.cursor() as cursor:
        cursor.execute(f"PRAGMA table_info({name})")
        return {row[1]: (row[3], row[4]) for row in cursor.fetchall()}


@override_settings(AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "ON_COMMIT_ROBUST": False})
class TestAuditUpgrades(TransactionTestCase):
    def test_migrate_upgrades_only_recognized_tables_and_preserves_history(self):
        executor = MigrationExecutor(connection)
        target = ("awesome_audit_log", "0001_upgrade_audit_tables")
        executor.migrate([("awesome_audit_log", None)])
        self.addCleanup(lambda: MigrationExecutor(connection).migrate([target]))
        legacy_table()
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE unrelated_log (created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
            )
            cursor.execute("UPDATE sqlite_sequence SET seq=35 WHERE name='widget_log'")
            cursor.execute(
                """CREATE TRIGGER widget_log_trigger AFTER INSERT ON widget_log
                   BEGIN UPDATE widget_log SET route='triggered' WHERE id=NEW.id; END"""
            )
        call_command(
            "migrate",
            "awesome_audit_log",
            verbosity=0,
            interactive=False,
            skip_checks=True,
        )
        self.assertEqual(columns()["created_at"], (1, None))
        self.assertIsNotNone(columns("unrelated_log")["created_at"][1])
        Widget.objects.create(name="after")
        with connection.cursor() as cursor:
            cursor.execute("SELECT id, created_at FROM widget_log ORDER BY id")
            old, new = cursor.fetchall()
            self.assertEqual(old, (7, "2020-01-01"))
            self.assertEqual(new[0], 36)
            cursor.execute("SELECT route FROM widget_log WHERE id=36")
            self.assertEqual(cursor.fetchone(), ("triggered",))
            cursor.execute("PRAGMA index_list(widget_log)")
            self.assertIn("widget_log_pk", [row[1] for row in cursor.fetchall()])

    def test_command_preview_and_repeat(self):
        legacy_table()
        out = StringIO()
        call_command("migrate_audit_timestamps", dry_run=True, stdout=out)
        self.assertIn("widget_log", out.getvalue())
        self.assertIn("DRY RUN MODE - No changes will be made", out.getvalue())
        self.assertIn("Found 1 audit log tables", out.getvalue())
        self.assertIn("DRY RUN: Would migrate 1 tables", out.getvalue())
        self.assertIsNotNone(columns()["created_at"][1])
        call_command("migrate_audit_timestamps", force=True, stdout=out)
        self.assertEqual(columns()["created_at"], (1, None))
        with CaptureQueriesContext(connection) as captured:
            call_command("migrate_audit_timestamps", force=True, stdout=out)
        self.assertFalse(
            any(q["sql"].startswith(("ALTER ", "CREATE ", "DROP ")) for q in captured)
        )

    def test_missing_optional_columns_are_restored_on_first_batch_only(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE widget_log (id INTEGER PRIMARY KEY, action TEXT, object_pk TEXT, before TEXT, after TEXT, changes TEXT, created_at TEXT NOT NULL)"
            )
            cursor.execute(
                "INSERT INTO widget_log (action,object_pk,created_at) VALUES ('delete','old','2020-01-01')"
            )
        Widget.audited_objects.bulk_create([Widget(name="a"), Widget(name="b")])
        self.assertTrue(set(AuditDatabaseManager.LOG_COLUMNS) <= columns().keys())
        self.assertEqual(
            [r["action"] for r in fetch_logs_for("widget")],
            ["insert", "insert", "delete"],
        )
        with CaptureQueriesContext(connection) as captured:
            Widget.objects.create(name="warm")
        self.assertEqual(len(captured), 2)

    def test_never_fabricates_a_timestamp_or_loses_rows(self):
        legacy_table()
        with connection.cursor() as cursor:
            cursor.execute("UPDATE widget_log SET created_at=NULL")
        with self.assertRaisesRegex(CommandError, "NULL event timestamps"):
            call_command("migrate_audit_timestamps", force=True, stdout=StringIO())
        self.assertIsNotNone(columns()["created_at"][1])
        self.assertEqual([r["object_pk"] for r in fetch_logs_for("widget")], ["10"])

    def test_source_alias_tables_are_upgraded_too(self):
        name = log_table_name("widget", "secondary")
        legacy_table(name)
        call_command("migrate_audit_timestamps", force=True, stdout=StringIO())
        self.assertEqual(columns(name)["created_at"], (1, None))

    @override_settings(
        AWESOME_AUDIT_LOG={
            **AWESOME_AUDIT_LOG,
            "AUDIT_MODELS": ["tests_testapp.Widget", "tests_testapp.UpsertWidget"],
            "NOT_AUDIT_MODELS": ["tests_testapp.UpsertWidget"],
        }
    )
    def test_upgrade_respects_included_and_excluded_models(self):
        legacy_table()
        legacy_table("upsert_widget_log")
        legacy_table("soft_deleted_log")
        call_command("migrate_audit_timestamps", force=True, stdout=StringIO())
        self.assertEqual(columns()["created_at"], (1, None))
        for name in ("upsert_widget_log", "soft_deleted_log"):
            self.assertIsNotNone(columns(name)["created_at"][1])

    def test_timestamp_upgrade_after_first_write_added_columns(self):
        with connection.cursor() as cursor:
            cursor.execute(
                """CREATE TABLE widget_log (
                   id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT, object_pk TEXT,
                   before TEXT, after TEXT, changes TEXT,
                   created_at TEXT DEFAULT (datetime('now')))"""
            )
        Widget.objects.create(name="before migration")
        previous = fetch_logs_for("widget")
        self.assertEqual(len(previous), 1)
        call_command("migrate_audit_timestamps", force=True, stdout=StringIO())
        self.assertEqual(columns()["created_at"], (1, None))
        self.assertEqual(fetch_logs_for("widget"), previous)

    def test_wrong_table_is_never_repaired_on_insert(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE widget_log (id INTEGER PRIMARY KEY, created_at TEXT)"
            )
        with self.assertRaisesRegex(ValueError, "required audit columns"):
            Widget.objects.create(name="wrong")
        self.assertEqual(set(columns()), {"id", "created_at"})

    def test_registered_business_table_is_never_upgraded(self):
        with connection.cursor() as cursor:
            cursor.execute(
                """CREATE TABLE widget_log (
                   id INTEGER PRIMARY KEY, action TEXT, object_pk TEXT, before TEXT,
                   after TEXT, changes TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)"""
            )
        original = columns()
        with patch.object(UpsertWidget._meta, "db_table", "widget_log"):
            call_command("migrate_audit_timestamps", force=True, stdout=StringIO())
            with self.assertRaisesRegex(ValueError, "registered application table"):
                Widget.objects.create(name="conflict")
        self.assertEqual(columns(), original)

    def test_failure_during_sqlite_rebuild_rolls_back(self):
        legacy_table()

        def fail_rename(execute, sql, params, many, context):
            if sql.startswith("ALTER TABLE") and "RENAME TO" in sql:
                raise OperationalError("rename failed")
            return execute(sql, params, many, context)

        with (
            connection.execute_wrapper(fail_rename),
            self.assertRaisesRegex(CommandError, "rename failed"),
        ):
            call_command("migrate_audit_timestamps", force=True, stdout=StringIO())
        self.assertIsNotNone(columns()["created_at"][1])
        self.assertEqual([r["object_pk"] for r in fetch_logs_for("widget")], ["10"])
        self.assertFalse(
            any(
                t.startswith("audit_upgrade_")
                for t in connection.introspection.table_names()
            )
        )

    @override_settings(
        AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "secondary"}
    )
    def test_migrate_skips_the_wrong_destination(self):
        from importlib import import_module

        upgrade = import_module(
            "awesome_audit_log.migrations.0001_upgrade_audit_tables"
        ).upgrade_existing_tables
        legacy_table()
        with connections["default"].schema_editor() as editor:
            upgrade(None, editor)
        self.assertIsNotNone(columns()["created_at"][1])
