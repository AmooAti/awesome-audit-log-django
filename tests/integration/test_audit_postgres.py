import pytest
from django.core.management import call_command
from django.db import connections
from django.test import TransactionTestCase, override_settings

from awesome_audit_log.bulk import audited_bulk_create
from awesome_audit_log.db import PostgresDatabaseVendor
from tests.helpers import fetch_logs_for, require_database
from tests.config.settings import AWESOME_AUDIT_LOG
from tests.fixtures.testapp.models import Category, UpsertWidget, Widget

require_database("postgres", "postgres_with_different_schema")

OFF_PATH_SCHEMA = 'Audit-Log "%Ops"'
OFF_PATH_SCHEMA_SQL = '"Audit-Log ""%Ops"""'


@pytest.mark.django_db(databases=["postgres", "postgres_with_different_schema"])
@override_settings(
    AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "postgres"}
)
class TestAuditPostgreSQL(TransactionTestCase):
    reset_sequences = True
    databases = ["default", "postgres", "postgres_with_different_schema"]

    def test_log_table_created_and_has_insert_row(self):
        conn = connections["postgres"]
        with conn.cursor() as c:
            c.execute("SELECT to_regclass(%s);", ["public.widget_log"])
            self.assertIsNone(
                c.fetchone()[0], "widget_log should NOT exist before creating a Widget"
            )

        w = Widget.objects.create(name="H", qty=1)

        # Now the log table must exist
        with conn.cursor() as c:
            c.execute("SELECT to_regclass(%s);", ["public.widget_log"])
            self.assertIsNotNone(
                c.fetchone()[0], "widget_log should exist after creating a Widget"
            )

            c.execute(
                "SELECT COUNT(*) FROM public.widget_log WHERE action = %s AND object_pk = %s;",
                ["insert", str(w.pk)],
            )
            self.assertEqual(c.fetchone()[0], 1)

        logs = fetch_logs_for("widget")
        self.assertTrue(len(logs) >= 1)
        last = logs[0]
        self.assertEqual(last["action"], "insert")
        self.assertEqual(last["object_pk"], str(w.pk))
        self.assertIn("qty", last["after"])
        self.assertEqual(last["after"]["qty"], 1)

    def test_ignore_conflicts_continues_after_unique_violation(self):
        widgets = UpsertWidget.objects.using("postgres")
        widgets.bulk_create([UpsertWidget(code="existing")])
        inserted = UpsertWidget(code="new")
        audited_bulk_create(
            widgets, [UpsertWidget(code="existing"), inserted], ignore_conflicts=True
        )

        stored = widgets.get(code="new")
        logs = fetch_logs_for("upsert_widget", using="postgres")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["action"], "insert")
        self.assertEqual(logs[0]["object_pk"], str(stored.pk))
        self.assertIsNone(inserted.pk)

    def test_update_and_delete_logged(self):
        w = Widget.objects.create(name="B", qty=2)
        w.qty = 5
        w.save()
        pk = w.pk
        w.delete()

        logs = fetch_logs_for("widget")
        # Expect at least 3 rows: insert, update, delete
        actions = [r["action"] for r in logs]
        self.assertIn("insert", actions)
        self.assertIn("update", actions)
        self.assertIn("delete", actions)

        # Update
        update_rows = [
            r for r in logs if r["action"] == "update" and r["object_pk"] == str(pk)
        ]
        self.assertTrue(update_rows)
        diff = update_rows[0]["changes"]
        self.assertIn("qty", diff)
        self.assertEqual(diff["qty"]["from"], 2)
        self.assertEqual(diff["qty"]["to"], 5)

        # Delete
        del_rows = [
            r for r in logs if r["action"] == "delete" and r["object_pk"] == str(pk)
        ]
        self.assertTrue(del_rows)
        self.assertIsNone(del_rows[0]["after"])
        self.assertEqual(del_rows[0]["before"]["name"], "B")
        self.assertEqual(del_rows[0]["before"]["qty"], 5)

    def test_only_updated_fields_are_logged(self):
        w = Widget.objects.create(name="F", qty=2)
        w.qty = 5
        w.save()
        pk = w.pk

        logs = fetch_logs_for("widget")
        update_rows = [
            r for r in logs if r["action"] == "update" and r["object_pk"] == str(pk)
        ]
        self.assertIn("qty", update_rows[0]["changes"])
        self.assertNotIn("name", update_rows[0]["changes"])

    @override_settings(
        AWESOME_AUDIT_LOG={
            **AWESOME_AUDIT_LOG,
            "AUDIT_MODELS": ["tests_testapp.category"],
        }
    )
    def test_only_selected_models_are_logged(self):
        widget = Widget.objects.create(name="C", qty=2)
        category = Category.objects.create(name="B")

        widget_logs = fetch_logs_for("widget")
        widget_logs = [
            r
            for r in widget_logs
            if r["action"] == "insert" and r["object_pk"] == str(widget.pk)
        ]

        category_logs = fetch_logs_for(Category._meta.db_table)

        category_logs = [
            r
            for r in category_logs
            if r["action"] == "insert" and r["object_pk"] == str(category.pk)
        ]
        self.assertEqual(len(widget_logs), 0)
        self.assertEqual(len(category_logs), 1)

    @override_settings(
        AWESOME_AUDIT_LOG={
            **AWESOME_AUDIT_LOG,
            "NOT_AUDIT_MODELS": ["tests_testapp.widget"],
        }
    )
    def test_opt_out_models_not_logged(self):
        widget = Widget.objects.create(name="C", qty=2)
        widget_logs = fetch_logs_for("widget")
        widget_logs = [
            r
            for r in widget_logs
            if r["action"] == "insert" and r["object_pk"] == str(widget.pk)
        ]

        self.assertEqual(len(widget_logs), 0)

    @override_settings(
        AWESOME_AUDIT_LOG={
            **AWESOME_AUDIT_LOG,
            "DATABASE_ALIAS": "postgres_with_different_schema",
            "PG_SCHEMA": "audit_log",
        }
    )
    def test_logs_recorded_on_different_schema(self):
        conn = connections["postgres_with_different_schema"]

        with conn.cursor() as cursor:
            cursor.execute("CREATE SCHEMA IF NOT EXISTS audit_log;")

        # Verify the schema exists and the log table doesn't exist yet
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'audit_log' AND table_name = 'widget_log');"
            )
            self.assertFalse(
                cursor.fetchone()[0],
                "widget_log should NOT exist in audit_log schema before creating a Widget",
            )

        widget = Widget.objects.create(
            name="postgres_with_different_schema_widget", qty=2
        )

        widget_logs = fetch_logs_for("widget")
        widget_logs = [
            w
            for w in widget_logs
            if w["action"] == "insert" and w["object_pk"] == str(widget.pk)
        ]

        self.assertEqual(len(widget_logs), 1)
        self.assertEqual(
            widget_logs[0]["after"]["name"], "postgres_with_different_schema_widget"
        )
        self.assertEqual(widget_logs[0]["after"]["qty"], 2)

    def _drop_off_path_schema(self):
        with connections["postgres"].cursor() as cursor:
            cursor.execute(f"DROP SCHEMA IF EXISTS {OFF_PATH_SCHEMA_SQL} CASCADE")

    def _create_off_path_schema(self):
        conn = connections["postgres"]
        self.addCleanup(self._drop_off_path_schema)
        with conn.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {OFF_PATH_SCHEMA_SQL}")
            cursor.execute("SELECT current_schemas(false)")
            self.assertNotIn(OFF_PATH_SCHEMA, cursor.fetchone()[0])
        return conn

    def test_off_path_schema_does_not_write_to_a_same_named_table_in_public(self):
        conn = self._create_off_path_schema()
        public_widget = Widget.objects.create(name="public")

        with self.settings(
            AWESOME_AUDIT_LOG={
                **AWESOME_AUDIT_LOG,
                "DATABASE_ALIAS": "postgres",
                "PG_SCHEMA": OFF_PATH_SCHEMA,
                "ON_COMMIT_ROBUST": False,
            }
        ):
            widget = Widget.objects.create(name="custom schema")
            widget.name = "updated"
            widget.save()
            sql, params = PostgresDatabaseVendor(conn).get_table_exist_query(
                "widget_log"
            )
            with conn.cursor() as cursor:
                cursor.execute(sql, params)
                self.assertTrue(cursor.fetchone()[0])

        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT action, object_pk FROM {OFF_PATH_SCHEMA_SQL}.widget_log ORDER BY id"
            )
            self.assertEqual(
                cursor.fetchall(),
                [("insert", str(widget.pk)), ("update", str(widget.pk))],
            )
            cursor.execute("SELECT object_pk FROM public.widget_log")
            self.assertEqual(cursor.fetchall(), [(str(public_widget.pk),)])

    def test_timestamp_migration_only_alters_the_configured_schema(self):
        conn = self._create_off_path_schema()
        with conn.cursor() as cursor:
            for schema in ("public", OFF_PATH_SCHEMA_SQL):
                cursor.execute(
                    f"CREATE TABLE {schema}.widget_log (id BIGSERIAL PRIMARY KEY, "
                    "action VARCHAR(10), object_pk TEXT, before JSONB, after JSONB, "
                    "changes JSONB, created_at TIMESTAMPTZ DEFAULT NOW())"
                )

        with self.settings(
            AWESOME_AUDIT_LOG={
                **AWESOME_AUDIT_LOG,
                "DATABASE_ALIAS": "postgres",
                "PG_SCHEMA": OFF_PATH_SCHEMA,
            }
        ):
            call_command("migrate_audit_timestamps", force=True, skip_checks=True)

        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT table_schema, column_default
                FROM information_schema.columns
                WHERE table_name = 'widget_log' AND column_name = 'created_at'
                """
            )
            defaults = dict(cursor.fetchall())
        self.assertIsNone(defaults[OFF_PATH_SCHEMA])
        self.assertIsNotNone(defaults["public"])
