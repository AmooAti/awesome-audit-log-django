from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import patch

from django.db import OperationalError, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from awesome_audit_log.db import AuditDatabaseManager, MySQlDatabaseVendor
from tests.config.settings import AWESOME_AUDIT_LOG
from tests.fixtures.testapp.models import Widget
from tests.helpers import fetch_logs_for, require_database

require_database("mysql", "postgres")


@override_settings(
    AWESOME_AUDIT_LOG={
        **AWESOME_AUDIT_LOG,
        "DATABASE_ALIAS": "mysql",
        "ON_COMMIT_ROBUST": False,
    }
)
class TestMySQLAuditTransaction(TransactionTestCase):
    databases = ["default", "mysql"]

    def test_first_write_preserves_unrelated_transaction_and_its_rollback(self):
        with transaction.atomic(using="mysql"):
            Widget.objects.using("mysql").bulk_create([Widget(name="unrelated")])
            first = Widget.objects.create(name="committed")
            second = Widget.objects.create(name="also committed")
            transaction.set_rollback(True, using="mysql")

        self.assertFalse(Widget.objects.using("mysql").exists())
        self.assertCountEqual(
            [r["object_pk"] for r in fetch_logs_for("widget")],
            [str(first.pk), str(second.pk)],
        )

    def test_explicit_creation_does_not_commit_unrelated_changes(self):
        with transaction.atomic(using="mysql"):
            Widget.objects.using("mysql").bulk_create([Widget(name="unrelated")])
            AuditDatabaseManager().ensure_log_table_for_model_exist(Widget)
            transaction.set_rollback(True, using="mysql")

        self.assertFalse(Widget.objects.using("mysql").exists())
        self.assertIn("widget_log", connections["mysql"].introspection.table_names())

    def test_manual_transaction_keeps_its_own_session(self):
        connection = connections["mysql"]
        connection.set_autocommit(False)
        try:
            Widget.objects.using("mysql").bulk_create([Widget(name="unrelated")])
            writer = connection.copy()
            with patch.object(connection, "copy", return_value=writer):
                widget = Widget.objects.create(name="committed")
            self.assertIsNone(writer.connection)
            self.assertFalse(connection.get_autocommit())
        finally:
            connection.rollback()
            connection.set_autocommit(True)

        self.assertFalse(Widget.objects.using("mysql").exists())
        self.assertEqual(
            [row["object_pk"] for row in fetch_logs_for("widget")], [str(widget.pk)]
        )

    def test_creation_lock_times_out_and_is_released_on_error(self):
        owner = connections["mysql"]
        vendor = MySQlDatabaseVendor(owner)
        with closing(owner.copy()) as contender:
            with contender.cursor() as cursor:
                cursor.execute("SET SESSION innodb_lock_wait_timeout = 1")

            with self.assertRaisesRegex(
                OperationalError, "creation lock for widget_log"
            ):
                with vendor.creation_cursor(owner, "widget_log"):
                    with vendor.creation_cursor(contender, "widget_log"):
                        self.fail("Both sessions acquired the same lock")

            # The exception above must release the owner's session-level lock.
            with vendor.creation_cursor(contender, "widget_log"):
                pass


class TestConcurrentCreation(TransactionTestCase):
    databases = ["default", "postgres", "mysql"]

    def check_first_writes(self, alias):
        # Make every session miss the table before any of them can create it.
        workers = 4
        ready = Barrier(workers, timeout=10)
        create = AuditDatabaseManager._create_log_table

        def simultaneous_create(manager, *args):
            ready.wait()
            return create(manager, *args)

        def insert(index):
            payload = {
                "action": "insert",
                "object_pk": str(index),
                "created_at": "2026-01-01 00:00:00",
            }
            AuditDatabaseManager().insert_committed_log_rows(
                Widget, [payload], using="default"
            )

        def write(index):
            try:
                insert(index)
            finally:
                worker = connections[alias]
                worker.close()
                # Django keeps in-memory SQLite connections open. Only the
                # main thread needs to keep this database alive after the test.
                if worker.vendor == "sqlite" and worker.connection is not None:
                    worker.connection.close()
                    del connections[alias]

        with (
            override_settings(
                AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": alias}
            ),
            patch.object(
                AuditDatabaseManager, "_create_log_table", simultaneous_create
            ),
            ThreadPoolExecutor(max_workers=workers) as pool,
        ):
            list(pool.map(write, range(workers)))
            self.assertCountEqual(
                [r["object_pk"] for r in fetch_logs_for("widget")],
                [str(i) for i in range(workers)],
            )
            with CaptureQueriesContext(connections[alias]) as queries:
                insert(workers)
            self.assertEqual(len(queries), 1)
            self.assertIn("INSERT INTO", queries[0]["sql"])

    def test_postgres_concurrent_first_writes(self):
        self.check_first_writes("postgres")

    def test_mysql_concurrent_first_writes(self):
        self.check_first_writes("mysql")

    def test_sqlite_concurrent_first_writes(self):
        self.check_first_writes("default")
