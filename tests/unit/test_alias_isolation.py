from unittest.mock import patch

from django.db import connections
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from awesome_audit_log.db import AuditDatabaseManager, log_table_name
from awesome_audit_log.tasks import insert_audit_log_async, insert_audit_logs_async
from tests.config.settings import AWESOME_AUDIT_LOG
from tests.fixtures.testapp.models import Widget
from tests.helpers import fetch_logs_for


class TestAliasIsolation(TransactionTestCase):
    databases = {"default", "secondary"}

    def assert_separate_histories(self):
        self.assertEqual(
            [row["after"]["name"] for row in fetch_logs_for("widget")], ["primary"]
        )
        self.assertEqual(
            [
                row["after"]["name"]
                for row in fetch_logs_for("widget", using="secondary")
            ],
            ["batch", "single"],
        )

    def write_both(self):
        Widget.objects.create(pk=42, name="primary")
        Widget.objects.using("secondary").create(pk=42, name="single")
        Widget.audited_objects.using("secondary").bulk_create(
            [Widget(pk=43, name="batch")]
        )

    def test_same_table_and_pk_on_two_databases(self):
        self.write_both()
        self.assert_separate_histories()

    @override_settings(AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "ASYNC": True})
    def test_celery_preserves_source_for_single_and_batch(self):
        with (
            patch.object(
                insert_audit_log_async, "delay", side_effect=insert_audit_log_async.run
            ) as single,
            patch.object(
                insert_audit_logs_async,
                "delay",
                side_effect=insert_audit_logs_async.run,
            ) as batch,
        ):
            self.write_both()
        self.assertEqual(single.call_count, 2)
        batch.assert_called_once()
        self.assert_separate_histories()

    def test_explicit_table_resolution_and_insert_share_the_name(self):
        manager = AuditDatabaseManager()
        self.assertEqual(manager.ensure_log_table_for_model_exist(Widget), "widget_log")
        name = manager.ensure_log_table_for_model_exist(Widget, using="secondary")
        self.assertEqual(name, log_table_name("widget", "secondary"))
        with CaptureQueriesContext(connections["default"]) as queries:
            Widget.objects.using("secondary").create(name="other")
        self.assertEqual(len(queries), 1)
        self.assertIn(name, queries[0]["sql"])

    def test_worker_does_not_need_the_business_connection(self):
        payload = {
            "action": "insert",
            "object_pk": "1",
            "created_at": "2026-01-01T00:00:00+00:00",
        }
        insert_audit_log_async.run(Widget._meta.label, payload, using="source-only")
        insert_audit_logs_async.run(Widget._meta.label, [dict(payload, object_pk="2")])
        self.assertEqual(
            [row["object_pk"] for row in fetch_logs_for("widget", using="source-only")],
            ["1"],
        )
        self.assertEqual([row["object_pk"] for row in fetch_logs_for("widget")], ["2"])


class TestTableNames(SimpleTestCase):
    def test_names_remain_stable_across_upgrades(self):
        self.assertEqual(log_table_name("widget", "default"), "widget_log")
        self.assertEqual(
            log_table_name("widget", "secondary"),
            "widget__secondary_8ec05c3b28bcec3c_log",
        )

    def test_similar_aliases_and_long_tables_remain_distinct(self):
        tables = ["1" + "é" * 60 + end for end in ("a", "b")]
        aliases = ["East", "east", "a-b", "a_b", "x" * 60 + "1", "x" * 60 + "2"]
        names = {
            log_table_name(table, alias).lower()
            for table in tables
            for alias in aliases
        }
        self.assertEqual(len(names), len(tables) * len(aliases))
        for name in names:
            self.assertLessEqual(len(name.encode()), 63)
            self.assertRegex(name, r"^[a-z_][a-z0-9_]*_log$")
