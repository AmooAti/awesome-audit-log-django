from io import StringIO
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from awesome_audit_log.db import AuditDatabaseManager, log_table_name
from tests.config.settings import AWESOME_AUDIT_LOG
from tests.fixtures.testapp.models import UpsertWidget, Widget
from tests.helpers import fetch_logs_for
from tests.unit.test_schema_upgrade import columns, legacy_table

RESTRICTED = {
    **AWESOME_AUDIT_LOG,
    "AUDIT_MODELS": ["tests_testapp.Widget"],
    "AUTO_CREATE_TABLES": False,
    "ON_COMMIT_ROBUST": False,
}


class SourceRouter:
    def allow_migrate(self, db, app_label, **hints):
        if app_label == "tests_testapp":
            return db == "secondary"


def migrate(alias="default", **options):
    call_command(
        "migrate",
        "awesome_audit_log",
        database=alias,
        interactive=False,
        verbosity=0,
        stdout=StringIO(),
        skip_checks=True,
        **options,
    )


@override_settings(AWESOME_AUDIT_LOG=RESTRICTED)
class TestProvisioning(TransactionTestCase):
    databases = ["default", "secondary"]

    def test_migrate_prepares_selected_sources_and_reruns_without_ddl(self):
        migrate()
        tables = connection.introspection.table_names()
        self.assertIn("widget_log", tables)
        self.assertIn(log_table_name("widget", "secondary"), tables)
        self.assertNotIn("upsert_widget_log", tables)
        with CaptureQueriesContext(connection) as queries:
            Widget.objects.using("secondary").create(name="other")
        self.assertEqual(len(queries), 1)
        self.assertIn("INSERT", queries[0]["sql"])
        with CaptureQueriesContext(connection) as queries:
            migrate()
        self.assertFalse(
            any(q["sql"].startswith(("CREATE ", "ALTER ", "DROP ")) for q in queries)
        )
        self.assertEqual(len(fetch_logs_for("widget", using="secondary")), 1)

    def test_newly_selected_models_and_legacy_tables(self):
        legacy_table()
        migrate()
        self.assertEqual(columns()["created_at"], (1, None))
        with override_settings(
            AWESOME_AUDIT_LOG={
                **RESTRICTED,
                "AUDIT_MODELS": "all",
                "NOT_AUDIT_MODELS": ["tests_testapp.SoftDeleted"],
            }
        ):
            migrate()
        tables = connection.introspection.table_names()
        self.assertIn("upsert_widget_log", tables)
        self.assertNotIn("soft_deleted_log", tables)
        self.assertEqual(fetch_logs_for("widget")[0]["object_pk"], "10")

    @override_settings(DATABASE_ROUTERS=[SourceRouter()])
    def test_router_limits_source_tables(self):
        migrate()
        tables = connection.introspection.table_names()
        self.assertIn(log_table_name("widget", "secondary"), tables)
        self.assertNotIn("widget_log", tables)

    @override_settings(
        AWESOME_AUDIT_LOG={
            **RESTRICTED,
            "DATABASE_ALIAS": "secondary",
            "FALLBACK_TO_DEFAULT": True,
        }
    )
    def test_explicit_fallback_destination_is_also_prepared(self):
        migrate()
        self.assertIn("widget_log", connection.introspection.table_names())

    @override_settings(AWESOME_AUDIT_LOG={**RESTRICTED, "DATABASE_ALIAS": "secondary"})
    def test_only_the_audit_destination_is_changed(self):
        migrate()
        self.assertNotIn("widget_log", connection.introspection.table_names())
        migrate("secondary")
        self.assertIn(
            "widget_log", connections["secondary"].introspection.table_names()
        )
        Widget.audited_objects.bulk_create([Widget(name="bulk")])
        self.assertEqual(len(fetch_logs_for("widget")), 1)

    def test_no_provisioning_when_disabled_in_default_mode_or_previewing(self):
        migrate(plan=True)
        for override in ({"AUTO_CREATE_TABLES": True}, {"ENABLED": False}):
            with override_settings(AWESOME_AUDIT_LOG={**RESTRICTED, **override}):
                migrate()
        self.assertNotIn("widget_log", connection.introspection.table_names())

    def test_missing_table_never_triggers_runtime_ddl_or_probes(self):
        with CaptureQueriesContext(connection) as queries:
            manager = AuditDatabaseManager()
            self.assertEqual(
                manager.ensure_log_table_for_model_exist(Widget), "widget_log"
            )
            with self.assertRaisesRegex(ImproperlyConfigured, "widget_log.*migrate"):
                manager.insert_committed_log_rows(
                    Widget, [{"action": "insert"}], using="default"
                )
        self.assertEqual(len(queries), 1)
        self.assertIn("INSERT", queries[0]["sql"])

    def test_missing_columns_are_only_repaired_at_deployment(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE widget_log (id INTEGER PRIMARY KEY, action TEXT, object_pk TEXT, before TEXT, after TEXT, changes TEXT, created_at TEXT NOT NULL)"
            )
        with self.assertRaisesRegex(ImproperlyConfigured, "widget_log.*migrate"):
            Widget.objects.create(name="unprepared")
        self.assertNotIn("user_agent", columns())
        migrate()
        Widget.objects.create(name="prepared")
        self.assertEqual(len(fetch_logs_for("widget")), 1)

    @override_settings(AWESOME_AUDIT_LOG={**RESTRICTED, "ON_COMMIT_ROBUST": True})
    def test_missing_table_logs_actionable_error_and_preserves_callbacks(self):
        callbacks = []
        with (
            self.assertLogs("awesome_audit_log.db", level="ERROR") as captured,
            transaction.atomic(),
        ):
            Widget.objects.create(name="missing")
            transaction.on_commit(lambda: callbacks.append(True), using="default")
        self.assertEqual(callbacks, [True])
        self.assertRegex("\n".join(captured.output), "widget_log.*migrate")

    def test_refuse_incompatible_table_or_registered_model(self):
        with patch.object(UpsertWidget._meta, "db_table", "widget_log"):
            with self.assertRaisesRegex(ImproperlyConfigured, "widget_log"):
                migrate()
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE widget_log (id INTEGER PRIMARY KEY)")
        with self.assertRaisesRegex(ImproperlyConfigured, "widget_log"):
            migrate()
        self.assertEqual(set(columns()), {"id"})

    def test_refuse_view_shadowing_audit_table(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE VIEW widget_log AS SELECT id FROM widget")
            try:
                with self.assertRaisesRegex(ImproperlyConfigured, "widget_log.*view"):
                    migrate()
            finally:
                cursor.execute("DROP VIEW widget_log")
