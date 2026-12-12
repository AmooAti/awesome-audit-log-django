from unittest.mock import patch

from django.db import connections, transaction
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from awesome_audit_log import bulk
from awesome_audit_log.bulk import audited_bulk_create
from awesome_audit_log.db import log_table_name
from tests.helpers import fetch_logs_for, require_database
from tests.fixtures.testapp.models import Category, UpsertWidget, Widget
from tests.config.settings import AWESOME_AUDIT_LOG

require_database("mysql")


@override_settings(AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "mysql"})
class TestAuditMySQL(TransactionTestCase):
    reset_sequences = True
    databases = ["default", "mysql"]

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Important: close old connections that may have been opened before the override
        connections.close_all()

    def test_log_table_created_on_first_user(self):
        # Ensure the log table does not exist initially
        conn = connections["mysql"]
        with conn.cursor() as c:
            c.execute(
                """
                SELECT COUNT(*)
                FROM information_schema.tables
                WHERE table_schema = DATABASE()
                AND table_name = 'widget_log'
                """
            )
            self.assertEqual(c.fetchone()[0], 0)

        w = Widget.objects.create(name="H", qty=1)

        # Now the log table must exist and have an 'insert' row
        with conn.cursor() as c:
            c.execute(
                """
                SELECT COUNT(*)
                FROM information_schema.tables
                WHERE table_schema = DATABASE()
                AND table_name = 'widget_log'
                """
            )
            self.assertEqual(c.fetchone()[0], 1)

        logs = fetch_logs_for("widget")
        self.assertTrue(len(logs) >= 1)
        last = logs[0]
        self.assertEqual(last["action"], "insert")
        self.assertEqual(last["object_pk"], str(w.pk))
        self.assertIn("qty", last["after"])
        self.assertEqual(last["after"]["qty"], 1)

    def test_bulk_create_recovers_generated_keys_from_the_write_database(self):
        self.assertFalse(connections["mysql"].features.can_return_rows_from_bulk_insert)
        widgets = [UpsertWidget(code="z"), UpsertWidget(code="a")]

        audited_bulk_create(UpsertWidget.objects.using("mysql"), widgets)

        stored = dict(UpsertWidget.objects.using("mysql").values_list("code", "pk"))
        logs = fetch_logs_for("upsert_widget", using="mysql")
        self.assertEqual(len(logs), 2)
        self.assertEqual(
            {row["after"]["code"]: row["object_pk"] for row in logs},
            {code: str(pk) for code, pk in stored.items()},
        )
        self.assertTrue(all(widget.pk is None for widget in widgets))

    def test_bulk_create_with_explicit_keys_does_not_refetch(self):
        with CaptureQueriesContext(connections["mysql"]) as captured:
            Widget.audited_objects.using("mysql").bulk_create(
                [Widget(pk=77, name="explicit")]
            )

        # A first write coordinates table creation, but never refetches widgets.
        selects = [q["sql"] for q in captured if "SELECT" in q["sql"]]
        for sql in selects:
            self.assertTrue(
                sql.startswith(("SELECT GET_LOCK(", "SELECT RELEASE_LOCK(")), sql
            )
        self.assertEqual(
            [row["object_pk"] for row in fetch_logs_for("widget", using="mysql")],
            ["77"],
        )

    def test_bulk_create_refuses_unidentifiable_batch_before_writing(self):
        with self.assertRaisesRegex(
            NotImplementedError, "Supply explicit primary keys"
        ):
            Widget.audited_objects.using("mysql").bulk_create(
                [Widget(pk=77, name="explicit"), Widget(name="generated")]
            )

        self.assertFalse(Widget.objects.using("mysql").exists())
        self.assertEqual(fetch_logs_for("widget", using="mysql"), [])

    def test_bulk_create_rolls_back_when_recovery_cannot_identify_the_insert(self):
        widgets = UpsertWidget.objects.using("mysql")
        with (
            patch.object(bulk, "_fetch_instances_by_unique_key", return_value={}),
            self.assertRaisesRegex(RuntimeError, "The insert was rolled back"),
        ):
            audited_bulk_create(widgets, [UpsertWidget(code="missing from refetch")])

        self.assertFalse(widgets.exists())
        self.assertEqual(fetch_logs_for("upsert_widget", using="mysql"), [])

    def test_ignore_conflicts_audits_the_actual_insert_on_commit(self):
        widgets = UpsertWidget.objects.using("mysql")
        widgets.bulk_create([UpsertWidget(code="existing", qty=30)])
        first = UpsertWidget(code="new", qty=10)
        attempts = [
            UpsertWidget(code="existing"),
            first,
            UpsertWidget(code="new", qty=20),
        ]
        with transaction.atomic(using="mysql"):
            audited_bulk_create(widgets, attempts, ignore_conflicts=True)
            self.assertEqual(fetch_logs_for("upsert_widget", using="mysql"), [])

        stored = widgets.get(code="new")
        logs = fetch_logs_for("upsert_widget", using="mysql")
        self.assertEqual(widgets.count(), 2)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["object_pk"], str(stored.pk))
        self.assertEqual(logs[0]["after"]["qty"], 10)
        self.assertIsNone(first.pk)

    def test_recovered_bulk_create_does_not_create_an_audit_table_on_rollback(self):
        widgets = UpsertWidget.objects.using("mysql")
        with transaction.atomic(using="mysql"):
            audited_bulk_create(widgets, [UpsertWidget(code="rolled back")])
            transaction.set_rollback(True, using="mysql")

        self.assertFalse(widgets.exists())
        self.assertNotIn(
            log_table_name("upsert_widget", "mysql"),
            connections["mysql"].introspection.table_names(),
        )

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
