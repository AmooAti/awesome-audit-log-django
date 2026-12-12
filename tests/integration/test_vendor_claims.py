"""The vendor-specific claims P0-01, P0-05 and P0-06 made without ever running.

Every assertion here was inferred from Django's or a driver's source before this
file existed. Each one now either observes the claim on a live engine or records
that the premise was wrong.
"""

import base64

from django.db import connections
from django.db.utils import OperationalError, ProgrammingError
from django.test import TransactionTestCase, override_settings

from awesome_audit_log.db import (
    MySQlDatabaseVendor,
    PostgresDatabaseVendor,
    SQLiteDatabaseVendor,
    _exception_chain,
    _sqlstate,
)
from awesome_audit_log.utils import _to_primitive, diff_dicts
from tests.config.settings import AWESOME_AUDIT_LOG
from tests.helpers import fetch_logs_for, require_database
from tests.fixtures.testapp.models import BlobRecord, Widget

require_database("postgres", "mysql")

MISSING_TABLE = "definitely_absent_log"


def _insert_into_missing_table(alias: str) -> Exception:
    """Run an INSERT against a table that does not exist and return the error."""
    with connections[alias].cursor() as cursor:
        try:
            cursor.execute(f"INSERT INTO {MISSING_TABLE} (action) VALUES ('x')")
        except Exception as exc:
            return exc
    raise AssertionError(f"{alias} accepted an INSERT into a table that is not there")


class TestUndefinedTableDetection(TransactionTestCase):
    """P0-01: the error codes the write path keys off, from the real engines.

    The unit tests synthesize these exceptions. Nothing until now confirmed that
    psycopg reports 42P01 where the code looks for it, or that mysqlclient puts
    1146 in ``args[0]``.
    """

    databases = ["default", "postgres", "mysql"]

    def test_postgres_reports_42p01_where_the_vendor_looks_for_it(self):
        exc = _insert_into_missing_table("postgres")

        self.assertIn(
            "42P01",
            [_sqlstate(link) for link in _exception_chain(exc)],
            "psycopg no longer carries the SQLSTATE the vendor class reads",
        )
        self.assertTrue(PostgresDatabaseVendor().is_undefined_table_error(exc))

    def test_mysql_reports_1146_where_the_vendor_looks_for_it(self):
        exc = _insert_into_missing_table("mysql")

        self.assertIn(
            1146,
            [
                link.args[0]
                for link in _exception_chain(exc)
                if link.args and isinstance(link.args[0], int)
            ],
            "mysqlclient no longer carries errno 1146 in args[0]",
        )
        self.assertTrue(MySQlDatabaseVendor().is_undefined_table_error(exc))

    def test_sqlite_still_only_says_it_in_english(self):
        exc = _insert_into_missing_table("default")

        self.assertTrue(SQLiteDatabaseVendor().is_undefined_table_error(exc))


class TestMissingTableExceptionClass(TransactionTestCase):
    """P0-05, Problem 6: the class of a missing-table error is vendor-dependent.

    ``ON_COMMIT_ROBUST`` covers every exception rather than a chosen subset, and
    the reasoning for that is exactly this table. It had never been checked.
    """

    databases = ["default", "postgres", "mysql"]

    def test_the_same_defect_arrives_as_a_different_class_per_backend(self):
        classes = {
            alias: type(_insert_into_missing_table(alias))
            for alias in ("default", "postgres", "mysql")
        }

        self.assertEqual(
            classes,
            {
                "default": OperationalError,
                "postgres": ProgrammingError,
                "mysql": ProgrammingError,
            },
        )

    def test_neither_class_catches_the_other(self):
        # If one were a subclass of the other, an ``except OperationalError``
        # carve-out would at least be consistent across vendors. It is not.
        self.assertFalse(issubclass(ProgrammingError, OperationalError))
        self.assertFalse(issubclass(OperationalError, ProgrammingError))


@override_settings(
    AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "postgres"}
)
class TestCreateOnMissPostgres(TransactionTestCase):
    databases = ["default", "postgres"]

    def test_a_table_dropped_behind_the_cache_is_recreated_by_the_write(self):
        Widget.objects.create(name="before-drop", qty=1)

        # Out of band and deliberately without resetting the cache: this is the
        # state a DBA leaves behind, and the retry is the only thing that digs
        # the process out of it.
        with connections["postgres"].cursor() as cursor:
            cursor.execute("DROP TABLE widget_log")

        widget = Widget.objects.create(name="after-drop", qty=2)

        self.assertEqual(
            [row["object_pk"] for row in fetch_logs_for("widget")], [str(widget.pk)]
        )


@override_settings(AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "mysql"})
class TestCreateOnMissMySQL(TransactionTestCase):
    databases = ["default", "mysql"]

    def test_a_table_dropped_behind_the_cache_is_recreated_by_the_write(self):
        Widget.objects.create(name="before-drop", qty=1)

        with connections["mysql"].cursor() as cursor:
            cursor.execute("DROP TABLE widget_log")

        widget = Widget.objects.create(name="after-drop", qty=2)

        self.assertEqual(
            [row["object_pk"] for row in fetch_logs_for("widget")], [str(widget.pk)]
        )


@override_settings(
    AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "postgres"}
)
class TestPostgresBinaryColumns(TransactionTestCase):
    """P0-06: the ``bytea`` -> ``memoryview`` phantom diff.

    The premise turned out to be false for the driver this package is tested
    with: psycopg3 returns ``bytes``, not ``memoryview``. psycopg2 does return
    ``memoryview``, so the conversion still earns its place -- these tests pin
    the observed type so a driver change is visible, and pin the outcome that
    matters either way, which is that a binary column never fabricates a change.
    """

    databases = ["default", "postgres"]

    def test_what_the_driver_actually_returns_for_bytea(self):
        record = BlobRecord.objects.using("postgres").create(
            label="a", data=b"\x00\x01\xfe"
        )

        with connections["postgres"].cursor() as cursor:
            cursor.execute("SELECT data FROM blob_record WHERE id = %s", [record.pk])
            value = cursor.fetchone()[0]

        # psycopg3: bytes. psycopg2: memoryview. Both are storable; the point of
        # the assertion is that it is one of the two and not something new.
        self.assertIsInstance(value, (bytes, memoryview))
        self.assertEqual(bytes(value), b"\x00\x01\xfe")

    def test_a_binary_column_does_not_manufacture_a_change(self):
        # ``record`` keeps the in-memory bytes it was created with, while the
        # before-image of the update is read back out of PostgreSQL. That
        # crossing is where the phantom would appear.
        record = BlobRecord.objects.using("postgres").create(
            label="a", data=b"\x00\x01\xfe"
        )
        record.label = "b"
        record.save(using="postgres")

        updates = [
            row
            for row in fetch_logs_for("blob_record", using="postgres")
            if row["action"] == "update"
        ]
        self.assertEqual(len(updates), 1)
        self.assertIn("label", updates[0]["changes"])
        self.assertNotIn("data", updates[0]["changes"])
        # Not vacuous: the column really is in both snapshots, and stored in the
        # form P0-06 chose.
        expected = base64.b64encode(b"\x00\x01\xfe").decode("ascii")
        self.assertEqual(updates[0]["before"]["data"], expected)
        self.assertEqual(updates[0]["after"]["data"], expected)

    def test_the_conversion_still_covers_a_driver_that_returns_memoryview(self):
        raw = b"\x00\x01\xfe"

        self.assertEqual(
            diff_dicts(
                {"data": _to_primitive(memoryview(raw))}, {"data": _to_primitive(raw)}
            ),
            {},
        )
        self.assertEqual(
            _to_primitive(memoryview(raw)), base64.b64encode(raw).decode("ascii")
        )
        # And without the conversion it would have been a change every time:
        # a memoryview renders as its address.
        self.assertNotEqual(str(memoryview(raw)), str(raw))


@override_settings(AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "mysql"})
class TestMySQLBinaryColumns(TransactionTestCase):
    databases = ["default", "mysql"]

    def test_what_the_driver_actually_returns_for_a_blob(self):
        record = BlobRecord.objects.using("mysql").create(
            label="a", data=b"\x00\x01\xfe"
        )

        with connections["mysql"].cursor() as cursor:
            cursor.execute(
                "SELECT `data` FROM `blob_record` WHERE id = %s", [record.pk]
            )
            value = cursor.fetchone()[0]

        self.assertIsInstance(value, (bytes, memoryview))
        self.assertEqual(bytes(value), b"\x00\x01\xfe")

    def test_a_binary_column_does_not_manufacture_a_change(self):
        record = BlobRecord.objects.using("mysql").create(
            label="a", data=b"\x00\x01\xfe"
        )
        record.label = "b"
        record.save(using="mysql")

        updates = [
            row
            for row in fetch_logs_for("blob_record", using="mysql")
            if row["action"] == "update"
        ]
        self.assertEqual(len(updates), 1)
        self.assertIn("label", updates[0]["changes"])
        self.assertNotIn("data", updates[0]["changes"])
        expected = base64.b64encode(b"\x00\x01\xfe").decode("ascii")
        self.assertEqual(updates[0]["before"]["data"], expected)
        self.assertEqual(updates[0]["after"]["data"], expected)


class TestSharedAuditDestination(TransactionTestCase):
    databases = ["default", "postgres", "mysql"]

    def test_same_primary_key_on_three_sources_stays_separate(self):
        for destination in ("postgres", "mysql"):
            with (
                self.subTest(destination=destination),
                override_settings(
                    AWESOME_AUDIT_LOG={
                        **AWESOME_AUDIT_LOG,
                        "DATABASE_ALIAS": destination,
                    }
                ),
            ):
                pk = 42 if destination == "postgres" else 43
                for source in ("default", "postgres", "mysql"):
                    Widget.objects.using(source).create(pk=pk, name=source)

                for source in ("default", "postgres", "mysql"):
                    logs = fetch_logs_for("widget", using=source)
                    self.assertEqual(
                        [(row["object_pk"], row["after"]["name"]) for row in logs],
                        [(str(pk), source)],
                    )
