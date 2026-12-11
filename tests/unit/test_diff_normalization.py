"""Diff normalization: no audit row for a save that changed nothing.

The phantom cases go through the bulk helpers, which drop an empty diff, so
"produces no audit row" can be asserted literally. Since P0-05 the signal path
drops it too, so the assertion is now the same on both.
"""

import base64
import datetime as dt
from decimal import Decimal
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from django.db import models
from django.test import TransactionTestCase

from awesome_audit_log.utils import _to_primitive, diff_dicts, dumps
from tests.fixtures.testapp.models import Ledger
from tests.helpers import fetch_logs_for

ISTANBUL = ZoneInfo("Europe/Istanbul")
UTC_INSTANT = dt.datetime(2026, 1, 1, 9, 0, tzinfo=dt.timezone.utc)


class _Opaque:
    """No ``__str__`` and no ``__repr__``, so ``str()`` yields a memory address."""


class _Money:
    def __init__(self, cents):
        self.cents = cents


class _MoneyField(models.IntegerField):
    def get_prep_value(self, value):
        if isinstance(value, _Money):
            return value.cents
        return super().get_prep_value(value)


def _updates(pk) -> list:
    return [
        row
        for row in fetch_logs_for("ledger")
        if row["action"] == "update" and row["object_pk"] == str(pk)
    ]


class TestNoPhantomAuditRows(TransactionTestCase):
    """Each of these logs a row on 1.3.0 for a save that changed nothing."""

    reset_sequences = True
    databases = ["default"]

    def test_same_instant_in_another_offset_is_not_a_change(self):
        ledger = Ledger.objects.create(occurred_at=UTC_INSTANT)
        fresh = Ledger.objects.get(pk=ledger.pk)
        # The same instant wearing the offset a differently configured session
        # would hand back.
        fresh.occurred_at = UTC_INSTANT.astimezone(ISTANBUL)

        Ledger.audited_objects.bulk_update([fresh], fields=["occurred_at"])

        self.assertEqual(_updates(ledger.pk), [])

    def test_reordered_json_is_not_a_change(self):
        ledger = Ledger.objects.create(payload={"a": 1, "b": {"x": 1, "y": 2}})
        fresh = Ledger.objects.get(pk=ledger.pk)
        fresh.payload = {"b": {"y": 2, "x": 1}, "a": 1}

        Ledger.audited_objects.bulk_update([fresh], fields=["payload"])

        self.assertEqual(_updates(ledger.pk), [])

    def test_uncoerced_decimal_is_not_a_change(self):
        ledger = Ledger.objects.create(amount=Decimal("1.10"))
        fresh = Ledger.objects.get(pk=ledger.pk)
        # What a form or serializer hands over: never coerced to Decimal until the
        # write, so the audit trail sees a str against the column's Decimal.
        fresh.amount = "1.10"

        Ledger.audited_objects.bulk_update([fresh], fields=["amount"])

        self.assertEqual(_updates(ledger.pk), [])

    def test_equal_decimals_spelled_differently_are_not_a_change(self):
        ledger = Ledger.objects.create(amount=Decimal("1.10"))
        fresh = Ledger.objects.get(pk=ledger.pk)
        fresh.amount = Decimal("1.1")

        Ledger.audited_objects.bulk_update([fresh], fields=["amount"])

        self.assertEqual(_updates(ledger.pk), [])

    def test_unchanged_save_writes_no_row_at_all(self):
        # P0-06 made the diff come out empty; P0-05 then dropped the row carrying
        # it, so the signal path now agrees with the bulk helpers. Until that
        # guard existed this row was written with ``changes == {}``.
        ledger = Ledger.objects.create(
            amount=Decimal("1.10"),
            occurred_at=UTC_INSTANT.astimezone(ISTANBUL),
            payload={"a": 1, "b": 2},
        )
        # Re-saved from memory, so ``before`` comes off the database and ``after``
        # does not -- the asymmetry every one of these values has to survive.
        ledger.amount = "1.10"
        ledger.payload = {"b": 2, "a": 1}
        ledger.save()

        self.assertEqual(_updates(ledger.pk), [])

    def test_the_create_and_a_later_delete_are_still_recorded(self):
        # Dropping the empty update must not be mistaken for dropping empty rows:
        # an insert has no ``before`` and a delete has no ``after``, so neither is
        # judged on its diff.
        ledger = Ledger.objects.create()
        ledger.save()
        ledger.delete()

        self.assertEqual(
            [row["action"] for row in fetch_logs_for("ledger")], ["delete", "insert"]
        )


class TestGenuineChangesStillLogged(TransactionTestCase):
    reset_sequences = True
    databases = ["default"]

    def test_datetime_change_logs_one_row(self):
        ledger = Ledger.objects.create(occurred_at=UTC_INSTANT)
        ledger.occurred_at = UTC_INSTANT + dt.timedelta(hours=1)
        ledger.save()

        rows = _updates(ledger.pk)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["changes"],
            {
                "occurred_at": {
                    "from": "2026-01-01T09:00:00+00:00",
                    "to": "2026-01-01T10:00:00+00:00",
                }
            },
        )

    def test_json_change_logs_one_row(self):
        ledger = Ledger.objects.create(payload={"a": 1, "b": 2})
        ledger.payload = {"b": 2, "a": 9}
        ledger.save()

        rows = _updates(ledger.pk)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["changes"],
            {"payload": {"from": {"a": 1, "b": 2}, "to": {"a": 9, "b": 2}}},
        )

    def test_decimal_change_logs_one_row(self):
        ledger = Ledger.objects.create(amount=Decimal("1.10"))
        ledger.amount = Decimal("1.11")
        ledger.save()

        rows = _updates(ledger.pk)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["changes"], {"amount": {"from": "1.10", "to": "1.11"}})

    def test_nested_json_change_logs_one_row(self):
        ledger = Ledger.objects.create(payload={"a": {"x": 1, "y": 2}})
        ledger.payload = {"a": {"y": 2, "x": 3}}
        ledger.save()

        rows = _updates(ledger.pk)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["changes"],
            {
                "payload": {
                    "from": {"a": {"x": 1, "y": 2}},
                    "to": {"a": {"x": 3, "y": 2}},
                }
            },
        )


class TestStoredRepresentation(TransactionTestCase):
    """The shapes ROADMAP P4 will hash. Changing one is a compatibility break."""

    reset_sequences = True
    databases = ["default"]

    def test_aware_datetime_is_stored_as_utc_iso(self):
        Ledger.objects.create(occurred_at=UTC_INSTANT.astimezone(ISTANBUL))

        row = fetch_logs_for("ledger")[0]
        self.assertEqual(row["after"]["occurred_at"], "2026-01-01T09:00:00+00:00")

    def test_decimal_is_stored_as_an_exact_string(self):
        ledger = Ledger.objects.create(amount=Decimal("1.10"))

        row = fetch_logs_for("ledger")[0]
        stored = row["after"]["amount"]
        self.assertIsInstance(stored, str)
        self.assertEqual(stored, "1.10")
        self.assertEqual(Decimal(stored), Decimal("1.10"))
        self.assertEqual(row["object_pk"], str(ledger.pk))

    def test_json_is_stored_as_json_not_a_python_repr(self):
        Ledger.objects.create(payload={"a": 1, "b": [1, 2]})

        row = fetch_logs_for("ledger")[0]
        self.assertEqual(row["after"]["payload"], {"a": 1, "b": [1, 2]})

    def test_file_field_stores_the_path_and_never_touches_storage(self):
        field = Ledger._meta.get_field("attachment")
        storage = MagicMock()
        with patch.object(field, "storage", storage):
            Ledger.objects.create(attachment="ledger/receipt.pdf")

        row = fetch_logs_for("ledger")[0]
        self.assertEqual(row["after"]["attachment"], "ledger/receipt.pdf")
        self.assertEqual(storage.method_calls, [])


class TestSerializerUnits(TransactionTestCase):
    """Cases SQLite cannot hold, plus the pieces with no model field behind them."""

    databases = ["default"]

    def test_decimal_beyond_float_precision_survives(self):
        field = models.DecimalField(max_digits=30, decimal_places=18)
        low = Decimal("0.100000000000000001")
        high = Decimal("0.100000000000000002")

        self.assertEqual(_to_primitive(low, field), "0.100000000000000001")
        self.assertEqual(Decimal(_to_primitive(low, field)), low)
        # float() collapses both onto 0.1 and the change disappears.
        self.assertNotEqual(_to_primitive(low, field), _to_primitive(high, field))

    def test_decimal_without_a_declared_scale_has_one_spelling(self):
        self.assertEqual(_to_primitive(Decimal("1.10")), _to_primitive(Decimal("1.1")))
        self.assertEqual(_to_primitive(Decimal("100")), "100")
        self.assertEqual(_to_primitive(Decimal("0.00")), "0")

    def test_naive_datetimes_are_left_alone(self):
        naive = dt.datetime(2026, 1, 1, 12, 0)
        self.assertEqual(_to_primitive(naive), "2026-01-01T12:00:00")

    def test_date_and_time_are_isoformatted(self):
        self.assertEqual(_to_primitive(dt.date(2026, 1, 1)), "2026-01-01")
        self.assertEqual(_to_primitive(dt.time(12, 30)), "12:30:00")

    def test_object_without_a_stable_str_is_not_a_phantom_change(self):
        first = _to_primitive(_Opaque())
        second = _to_primitive(_Opaque())

        self.assertEqual(first, second)
        self.assertNotIn("0x", first)

    def test_field_get_prep_value_beats_str(self):
        self.assertEqual(_to_primitive(_Money(150), _MoneyField()), 150)

    def test_bytes_and_memoryview_agree(self):
        raw = b"\x00\x01\xfe"
        self.assertEqual(_to_primitive(raw), base64.b64encode(raw).decode("ascii"))
        self.assertEqual(_to_primitive(memoryview(raw)), _to_primitive(raw))


class TestDiffDicts(TransactionTestCase):
    databases = ["default"]

    def test_container_shape_is_levelled_for_comparison_only(self):
        # A JSON array is a tuple in memory and a list out of the database; a JSON
        # object key is an int in memory and a string out of the database.
        self.assertEqual(diff_dicts({"p": {"a": [1, 2]}}, {"p": {"a": (1, 2)}}), {})
        self.assertEqual(diff_dicts({"p": {"1": "x"}}, {"p": {1: "x"}}), {})

    def test_key_order_is_not_a_change_at_any_depth(self):
        before = {"p": {"a": 1, "b": {"x": 1, "y": 2}}}
        after = {"p": {"b": {"y": 2, "x": 1}, "a": 1}}
        self.assertEqual(diff_dicts(before, after), {})

    def test_changes_report_the_stored_value_not_the_canonical_one(self):
        before = {"amount": "1.10", "p": {"a": (1, 2)}}
        after = {"amount": "2.50", "p": {"a": (1, 2)}}

        self.assertEqual(
            diff_dicts(before, after),
            {"amount": {"from": "1.10", "to": "2.50"}},
        )

    def test_dumps_is_stable_under_key_order(self):
        self.assertEqual(dumps({"b": 1, "a": 2}), dumps({"a": 2, "b": 1}))

    def test_dumps_survives_mixed_key_types(self):
        self.assertIn('"1"', dumps({1: "x", "b": 2}))
