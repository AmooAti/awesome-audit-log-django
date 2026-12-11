"""Receiver behaviour: which saves are logged at all, and what a failure costs.

Every case here is about a row that should not exist, a row that should exist and
did not, or a value the receivers were in no position to assert. SQLite only --
none of it is vendor-specific, since the decisions are taken in Python before any
SQL is built.
"""

from unittest.mock import patch

from django.core.management import call_command
from django.db import transaction
from django.db.utils import OperationalError, ProgrammingError
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from awesome_audit_log import disable_audit
from awesome_audit_log import utils
from awesome_audit_log.bulk import _mark_inside_bulk_helper
from awesome_audit_log.db import AuditDatabaseManager
from awesome_audit_log.signals import _is_noop_update, _should_audit_model
from awesome_audit_log.utils import Unserializable, diff_dicts, serialize_instance
from tests.config.settings import AWESOME_AUDIT_LOG
from tests.fixtures.testapp.models import Ledger, SoftDeleted, Widget
from tests.helpers import fetch_logs_for


class _Boom(Exception):
    """Raised to leave a block by exception without faking anything."""


def _audit_settings(**overrides):
    return override_settings(AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, **overrides})


def _widget_payload() -> dict:
    return {"action": "insert", "object_pk": "1", "created_at": "2026-01-01T00:00:00"}


def _failing_field(attname: str, exc=None):
    """Make _to_primitive() raise for one field and behave normally for the rest."""
    real = utils._to_primitive

    def fake(value, field=None, instance=None):
        if field is not None and getattr(field, "attname", None) == attname:
            raise exc or ValueError("boom")
        return real(value, field, instance)

    return patch.object(utils, "_to_primitive", side_effect=fake)


class TestFilteredDefaultManager(TransactionTestCase):
    """Problem 1 -- a filtered _default_manager turned updates into fake inserts."""

    databases = ["default"]

    def test_an_update_the_default_manager_hides_still_records_its_before(self):
        row = SoftDeleted.all_objects.create(name="hidden", qty=1, deleted=True)
        # The manager the package used to read through cannot see this row at all.
        self.assertFalse(SoftDeleted.objects.filter(pk=row.pk).exists())

        row.qty = 2
        row.save()

        updates = [r for r in fetch_logs_for("soft_deleted") if r["action"] == "update"]
        self.assertEqual(len(updates), 1)
        # On main the before-image is null and every field reads as coming from
        # nothing, which is indistinguishable from a creation.
        self.assertIsNotNone(updates[0]["before"])
        self.assertEqual(updates[0]["before"]["qty"], 1)
        self.assertEqual(updates[0]["changes"], {"qty": {"from": 1, "to": 2}})

    def test_a_visible_row_is_unaffected(self):
        row = SoftDeleted.all_objects.create(name="visible", qty=1)
        row.qty = 2
        row.save()

        updates = [r for r in fetch_logs_for("soft_deleted") if r["action"] == "update"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["changes"], {"qty": {"from": 1, "to": 2}})


class TestRawFixtureLoad(TransactionTestCase):
    """Problem 2 -- loaddata is not a user action."""

    databases = ["default"]

    def test_loaddata_writes_no_audit_rows_by_default(self):
        call_command("loaddata", "widgets", verbosity=0)

        self.assertEqual(Widget.objects.count(), 1)
        self.assertEqual(fetch_logs_for("widget"), [])

    @_audit_settings(DISABLE_ON_RAW_SAVE=False)
    def test_loaddata_writes_audit_rows_when_the_setting_is_off(self):
        call_command("loaddata", "widgets", verbosity=0)

        self.assertEqual([r["action"] for r in fetch_logs_for("widget")], ["insert"])

    def test_an_ordinary_save_is_unaffected_by_the_setting(self):
        widget = Widget.objects.create(name="real", qty=1)

        self.assertEqual(
            [r["object_pk"] for r in fetch_logs_for("widget")], [str(widget.pk)]
        )


class TestDisableAudit(TransactionTestCase):
    """Problem 3 -- an escape hatch for migrations, backfills and imports."""

    databases = ["default"]

    def test_saves_and_deletes_are_not_logged_inside_the_block(self):
        with disable_audit():
            widget = Widget.objects.create(name="quiet", qty=1)
            widget.qty = 2
            widget.save()
            widget.delete()

        self.assertEqual(fetch_logs_for("widget"), [])

    def test_bulk_helpers_are_not_logged_inside_the_block(self):
        with disable_audit():
            Widget.audited_objects.bulk_create([Widget(name="quiet", qty=1)])
            Widget.audited_objects.update(qty=5)
            Widget.audited_objects.bulk_update(list(Widget.objects.all()), ["qty"])

        self.assertEqual(fetch_logs_for("widget"), [])
        # The writes themselves still happened; only the logging was suppressed.
        self.assertEqual(Widget.objects.get().qty, 5)

    def test_logging_resumes_after_the_block(self):
        with disable_audit():
            Widget.objects.create(name="quiet", qty=1)
        widget = Widget.objects.create(name="loud", qty=1)

        self.assertEqual(
            [r["object_pk"] for r in fetch_logs_for("widget")], [str(widget.pk)]
        )

    def test_logging_resumes_when_the_block_exits_via_exception(self):
        with self.assertRaises(_Boom):
            with disable_audit():
                Widget.objects.create(name="quiet", qty=1)
                raise _Boom

        widget = Widget.objects.create(name="loud", qty=1)
        self.assertEqual(
            [r["object_pk"] for r in fetch_logs_for("widget")], [str(widget.pk)]
        )

    def test_nested_blocks_restore_the_outer_state_not_the_global_one(self):
        with disable_audit():
            with disable_audit():
                Widget.objects.create(name="inner", qty=1)
            # Leaving the inner block must not re-enable auditing.
            Widget.objects.create(name="outer", qty=1)

        widget = Widget.objects.create(name="after", qty=1)
        self.assertEqual(
            [r["object_pk"] for r in fetch_logs_for("widget")], [str(widget.pk)]
        )


class TestDisableAuditIsNotTheBulkReentrancyGuard(SimpleTestCase):
    """The two ContextVars answer different questions; neither stands in for the other."""

    def test_the_public_switch_stops_auditing(self):
        with disable_audit():
            self.assertFalse(_should_audit_model(Widget))
        self.assertTrue(_should_audit_model(Widget))

    def test_the_reentrancy_guard_does_not(self):
        # It only stops AuditedBulkQuerySetMixin re-entering the helper that is
        # already running; the logging that helper does afterwards must survive it.
        with _mark_inside_bulk_helper():
            self.assertTrue(_should_audit_model(Widget))


class TestEmptyDiffGuard(TransactionTestCase):
    """Problem 4 -- a save that changed nothing is not an event."""

    databases = ["default"]

    def test_a_save_that_changes_nothing_writes_no_row(self):
        widget = Widget.objects.create(name="same", qty=1)
        widget.save()

        self.assertEqual([r["action"] for r in fetch_logs_for("widget")], ["insert"])

    def test_a_real_change_still_writes_exactly_one_row(self):
        widget = Widget.objects.create(name="x", qty=1)
        widget.qty = 2
        widget.save()

        logs = fetch_logs_for("widget")
        self.assertEqual([r["action"] for r in logs], ["update", "insert"])
        self.assertEqual(logs[0]["changes"], {"qty": {"from": 1, "to": 2}})

    def test_a_create_taking_every_default_still_writes_a_row(self):
        Ledger.objects.create()

        self.assertEqual([r["action"] for r in fetch_logs_for("ledger")], ["insert"])

    def test_a_delete_still_writes_a_row(self):
        widget = Widget.objects.create(name="gone", qty=1)
        widget.delete()

        self.assertEqual(
            [r["action"] for r in fetch_logs_for("widget")], ["delete", "insert"]
        )


class TestNoopUpdateGuard(SimpleTestCase):
    """The guard keys off the action, so an empty diff is not the whole test."""

    def test_an_update_with_no_changes_is_a_noop(self):
        self.assertTrue(_is_noop_update("update", {}, {"a": 1}, {"a": 1}))

    def test_an_update_with_changes_is_not(self):
        self.assertFalse(_is_noop_update("update", {"a": {}}, {"a": 1}, {"a": 2}))

    def test_an_insert_with_an_empty_diff_is_still_recorded(self):
        self.assertFalse(_is_noop_update("insert", {}, None, {}))

    def test_a_delete_with_an_empty_diff_is_still_recorded(self):
        self.assertFalse(_is_noop_update("delete", {}, {}, {}))

    def test_an_unreadable_field_keeps_the_row(self):
        snapshot = {"qty": Unserializable("ValueError: boom")}
        self.assertFalse(_is_noop_update("update", {}, snapshot, snapshot))


class TestSerializationFailures(TransactionTestCase):
    """Problem 5 -- a failure must not be recorded as the value NULL."""

    databases = ["default"]

    def test_a_failing_field_is_not_recorded_as_null(self):
        widget = Widget.objects.create(name="x", qty=1)

        with _failing_field("qty"):
            snapshot = serialize_instance(widget)

        self.assertIsNotNone(snapshot["qty"])
        self.assertIsInstance(snapshot["qty"], Unserializable)

    def test_a_failing_field_does_not_manufacture_a_diff(self):
        widget = Widget.objects.create(name="x", qty=1)

        before = serialize_instance(widget)
        with _failing_field("qty"):
            after = serialize_instance(widget)

        # On main ``after["qty"]`` is None, so the field reads as changed to null.
        self.assertNotIn("qty", diff_dicts(before, after))
        self.assertEqual(before["qty"], 1)

    def test_the_failure_is_logged_with_model_field_and_pk(self):
        widget = Widget.objects.create(name="x", qty=1)

        with self.assertLogs("awesome_audit_log.utils", level="ERROR") as caught:
            with _failing_field("qty"):
                serialize_instance(widget)

        message = "\n".join(caught.output)
        self.assertIn(Widget._meta.label, message)
        self.assertIn("qty", message)
        self.assertIn(str(widget.pk), message)
        self.assertIn("ValueError", message)

    def test_the_stored_row_says_the_field_was_unreadable(self):
        widget = Widget.objects.create(name="x", qty=1)
        widget.name = "y"

        with _failing_field("qty"):
            widget.save()

        update = fetch_logs_for("widget")[0]
        self.assertEqual(update["action"], "update")
        self.assertEqual(update["changes"], {"name": {"from": "x", "to": "y"}})
        self.assertIn("unserializable", str(update["after"]["qty"]))

    def test_a_row_emptied_only_by_a_failure_is_still_written(self):
        # The Problem 4 guard must not turn a serialization failure into a
        # missing row: the diff is empty because the value is unknown.
        widget = Widget.objects.create(name="x", qty=1)

        with _failing_field("qty"):
            widget.save()

        self.assertEqual(
            [r["action"] for r in fetch_logs_for("widget")], ["update", "insert"]
        )

    def test_the_bulk_path_keeps_such_a_row_too(self):
        Ledger.objects.create(label="x")
        rows = list(Ledger.objects.all())

        with _failing_field("label"):
            Ledger.audited_objects.bulk_update(rows, ["label"])

        updates = [r for r in fetch_logs_for("ledger") if r["action"] == "update"]
        self.assertEqual(len(updates), 1)


class TestOnCommitRobust(TransactionTestCase):
    """Problem 6 -- a failed audit insert must not cancel the caller's own work."""

    databases = ["default"]

    def _failing_write(self, exc=None):
        return patch.object(
            AuditDatabaseManager,
            "_write_rows",
            autospec=True,
            side_effect=exc or ProgrammingError("audit table schema is wrong"),
        )

    def test_a_failed_insert_neither_propagates_nor_cancels_later_callbacks(self):
        callbacks = []

        with self._failing_write():
            with self.assertLogs("awesome_audit_log.db", level="ERROR"):
                with transaction.atomic(using="default"):
                    Widget.objects.create(name="x", qty=1)
                    transaction.on_commit(
                        lambda: callbacks.append("app"), using="default"
                    )

        # The half a naive fix misses: on main the audit failure propagates out of
        # atomic() and Django never reaches the application's own callback.
        self.assertEqual(callbacks, ["app"])

    @_audit_settings(ON_COMMIT_ROBUST=False)
    def test_the_legacy_setting_still_propagates_and_cancels_them(self):
        callbacks = []

        with self._failing_write():
            with self.assertRaises(ProgrammingError):
                with transaction.atomic(using="default"):
                    Widget.objects.create(name="x", qty=1)
                    transaction.on_commit(
                        lambda: callbacks.append("app"), using="default"
                    )

        self.assertEqual(callbacks, [])

    def test_the_inline_branch_behaves_identically(self):
        # No open transaction, so run_after_commit() calls fn() directly. An
        # implementation that only passes robust= to on_commit() raises here.
        with self._failing_write():
            with self.assertLogs("awesome_audit_log.db", level="ERROR"):
                Widget.objects.create(name="x", qty=1)

        self.assertEqual(Widget.objects.count(), 1)

    @_audit_settings(ON_COMMIT_ROBUST=False)
    def test_the_inline_branch_propagates_when_robust_is_off(self):
        with self._failing_write():
            with self.assertRaises(ProgrammingError):
                Widget.objects.create(name="x", qty=1)

    def test_an_operational_error_is_covered_as_well_as_a_programming_one(self):
        # The derived-from-RAISE_ERROR_IF_DB_UNAVAILABLE design covered neither
        # class reliably; both reach the hook and both are handled the same way.
        with self._failing_write(OperationalError("connection reset by peer")):
            with self.assertLogs("awesome_audit_log.db", level="ERROR"):
                Widget.objects.create(name="x", qty=1)

    def test_the_log_line_names_the_table_and_the_way_out(self):
        with self._failing_write():
            with self.assertLogs("awesome_audit_log.db", level="ERROR") as caught:
                Widget.objects.create(name="x", qty=1)

        message = "\n".join(caught.output)
        self.assertIn("widget_log", message)
        self.assertIn("ON_COMMIT_ROBUST", message)
        # The traceback is kept, so the class of failure is still diagnosable.
        self.assertIn("ProgrammingError", message)

    def test_a_healthy_write_is_unaffected(self):
        widget = Widget.objects.create(name="x", qty=1)

        self.assertEqual(
            [r["object_pk"] for r in fetch_logs_for("widget")], [str(widget.pk)]
        )

    def test_an_explicit_robust_false_propagates_whatever_the_setting_says(self):
        # Inside a Celery worker there is no open transaction, so the inline branch
        # runs. Swallowing there would leave the task reporting success and
        # silently disable its retries, losing the row with no second attempt.
        with self._failing_write():
            with self.assertRaises(ProgrammingError):
                AuditDatabaseManager().insert_log_row(
                    Widget, _widget_payload(), robust=False
                )

    # That the Celery tasks actually pass robust=False is asserted in
    # tests/unit/test_celery_integration.py, against the call they make.
