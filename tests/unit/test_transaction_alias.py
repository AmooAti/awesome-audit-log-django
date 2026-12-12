"""Deferral has to key off the connection the audited change was written on.

``transaction.get_connection()`` and ``transaction.on_commit()`` both default to the
``default`` alias, so every test here writes the business change on ``secondary`` --
a second SQLite alias -- while audit rows keep landing on ``default``. A bare call
inspects the wrong connection and lets a rolled-back change reach the log.
"""

from unittest.mock import MagicMock, patch

from django.db import transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from awesome_audit_log.db import resolve_business_alias, run_after_commit
from tests.config.settings import AWESOME_AUDIT_LOG
from tests.fixtures.testapp.models import Widget
from tests.helpers import fetch_logs_for

BUSINESS_ALIAS = "secondary"


class _Rollback(Exception):
    """Raised inside atomic() to roll it back without faking the rollback flag."""


class _SecondaryRouter:
    """Routes every model to the business alias, as a real multi-db app would."""

    def db_for_read(self, model, **hints):
        return BUSINESS_ALIAS

    def db_for_write(self, model, **hints):
        return BUSINESS_ALIAS


def _audit_settings(**overrides):
    return override_settings(AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, **overrides})


class TestNonDefaultAliasDeferral(TransactionTestCase):
    databases = {"default", BUSINESS_ALIAS}

    def test_rolled_back_change_is_not_logged(self):
        with self.assertRaises(_Rollback):
            with transaction.atomic(using=BUSINESS_ALIAS):
                Widget.objects.using(BUSINESS_ALIAS).create(name="rolled-back", qty=1)
                raise _Rollback

        self.assertEqual(Widget.objects.using(BUSINESS_ALIAS).count(), 0)
        self.assertEqual(fetch_logs_for("widget", using=BUSINESS_ALIAS), [])

    def test_committed_change_is_logged_exactly_once(self):
        with transaction.atomic(using=BUSINESS_ALIAS):
            widget = Widget.objects.using(BUSINESS_ALIAS).create(
                name="committed", qty=1
            )

        logs = fetch_logs_for("widget", using=BUSINESS_ALIAS)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["action"], "insert")
        self.assertEqual(logs[0]["object_pk"], str(widget.pk))

    def test_rolled_back_change_is_not_logged_when_routed(self):
        with override_settings(DATABASE_ROUTERS=[_SecondaryRouter()]):
            with self.assertRaises(_Rollback):
                with transaction.atomic(using=BUSINESS_ALIAS):
                    Widget.objects.create(name="routed", qty=1)
                    raise _Rollback

        self.assertEqual(fetch_logs_for("widget", using=BUSINESS_ALIAS), [])

    def test_deferral_does_not_ride_on_an_unrelated_default_transaction(self):
        # The inverse failure: a bare on_commit() registers against ``default``, so an
        # open transaction there makes the callback fire on *its* commit instead.
        with transaction.atomic(using="default"):
            with self.assertRaises(_Rollback):
                with transaction.atomic(using=BUSINESS_ALIAS):
                    Widget.objects.using(BUSINESS_ALIAS).create(name="crossed", qty=1)
                    raise _Rollback

        self.assertEqual(fetch_logs_for("widget", using=BUSINESS_ALIAS), [])

    def test_rolled_back_update_and_delete_are_not_logged(self):
        widget = Widget.objects.using(BUSINESS_ALIAS).create(name="kept", qty=1)
        self.assertEqual(len(fetch_logs_for("widget", using=BUSINESS_ALIAS)), 1)

        with self.assertRaises(_Rollback):
            with transaction.atomic(using=BUSINESS_ALIAS):
                widget.qty = 2
                widget.save(using=BUSINESS_ALIAS)
                widget.delete(using=BUSINESS_ALIAS)
                raise _Rollback

        self.assertEqual(
            [r["action"] for r in fetch_logs_for("widget", using=BUSINESS_ALIAS)],
            ["insert"],
        )

    def test_before_image_is_read_from_the_business_alias(self):
        widget = Widget.objects.using(BUSINESS_ALIAS).create(name="before-image", qty=1)
        widget.qty = 2
        widget.save(using=BUSINESS_ALIAS)

        updates = [
            r
            for r in fetch_logs_for("widget", using=BUSINESS_ALIAS)
            if r["action"] == "update"
        ]
        self.assertEqual(len(updates), 1)
        self.assertIsNotNone(updates[0]["before"])
        self.assertEqual(updates[0]["before"]["qty"], 1)
        self.assertEqual(updates[0]["changes"]["qty"], {"from": 1, "to": 2})


class TestNonDefaultAliasBulkDeferral(TransactionTestCase):
    databases = {"default", BUSINESS_ALIAS}

    def test_rolled_back_bulk_create_is_not_logged(self):
        with self.assertRaises(_Rollback):
            with transaction.atomic(using=BUSINESS_ALIAS):
                Widget.audited_objects.using(BUSINESS_ALIAS).bulk_create(
                    [Widget(name=f"bulk-{i}", qty=i) for i in range(3)]
                )
                raise _Rollback

        self.assertEqual(fetch_logs_for("widget", using=BUSINESS_ALIAS), [])

    def test_committed_bulk_create_is_logged(self):
        with transaction.atomic(using=BUSINESS_ALIAS):
            Widget.audited_objects.using(BUSINESS_ALIAS).bulk_create(
                [Widget(name=f"bulk-{i}", qty=i) for i in range(3)]
            )

        logs = fetch_logs_for("widget", using=BUSINESS_ALIAS)
        self.assertEqual(len(logs), 3)
        self.assertEqual({r["action"] for r in logs}, {"insert"})

    def test_rolled_back_queryset_update_is_not_logged(self):
        Widget.objects.using(BUSINESS_ALIAS).create(name="qs-update", qty=1)

        with self.assertRaises(_Rollback):
            with transaction.atomic(using=BUSINESS_ALIAS):
                Widget.audited_objects.using(BUSINESS_ALIAS).update(qty=9)
                raise _Rollback

        self.assertEqual(
            [r["action"] for r in fetch_logs_for("widget", using=BUSINESS_ALIAS)],
            ["insert"],
        )


class TestNonDefaultAliasAsyncDispatch(TransactionTestCase):
    databases = {"default", BUSINESS_ALIAS}

    @_audit_settings(ASYNC=True)
    def test_rolled_back_change_is_never_queued(self):
        with patch("awesome_audit_log.signals.insert_audit_log_async") as mock_async:
            mock_async.delay = MagicMock()
            with patch("awesome_audit_log.signals.CELERY_AVAILABLE", True):
                with self.assertRaises(_Rollback):
                    with transaction.atomic(using=BUSINESS_ALIAS):
                        Widget.objects.using(BUSINESS_ALIAS).create(name="q", qty=1)
                        raise _Rollback

        mock_async.delay.assert_not_called()

    @_audit_settings(ASYNC=True)
    def test_committed_change_is_queued_once(self):
        with patch("awesome_audit_log.signals.insert_audit_log_async") as mock_async:
            mock_async.delay = MagicMock()
            with patch("awesome_audit_log.signals.CELERY_AVAILABLE", True):
                with transaction.atomic(using=BUSINESS_ALIAS):
                    Widget.objects.using(BUSINESS_ALIAS).create(name="q", qty=1)

        mock_async.delay.assert_called_once()


class TestAuditAliasIsNotTheDeferralAlias(TransactionTestCase):
    """Audit rows go to the audit alias; the deferral still follows the business one."""

    databases = {"default", BUSINESS_ALIAS}

    @_audit_settings(DATABASE_ALIAS=BUSINESS_ALIAS)
    def test_committed_change_on_default_is_logged_on_the_audit_alias(self):
        with transaction.atomic(using="default"):
            widget = Widget.objects.create(name="split", qty=1)

        logs = fetch_logs_for("widget")
        self.assertEqual([r["object_pk"] for r in logs], [str(widget.pk)])

    @_audit_settings(DATABASE_ALIAS=BUSINESS_ALIAS)
    def test_rolled_back_change_on_default_is_not_logged_on_the_audit_alias(self):
        with self.assertRaises(_Rollback):
            with transaction.atomic(using="default"):
                Widget.objects.create(name="split", qty=1)
                raise _Rollback

        self.assertEqual(fetch_logs_for("widget"), [])


class TestDefaultAliasBehaviourUnchanged(TransactionTestCase):
    databases = {"default"}

    def test_committed_change_is_logged_exactly_once(self):
        with transaction.atomic(using="default"):
            widget = Widget.objects.create(name="default-commit", qty=1)

        logs = fetch_logs_for("widget")
        self.assertEqual([r["object_pk"] for r in logs], [str(widget.pk)])

    def test_rolled_back_change_is_not_logged(self):
        with self.assertRaises(_Rollback):
            with transaction.atomic(using="default"):
                Widget.objects.create(name="default-rollback", qty=1)
                raise _Rollback

        self.assertEqual(fetch_logs_for("widget"), [])

    def test_change_outside_a_transaction_is_logged_immediately(self):
        widget = Widget.objects.create(name="default-autocommit", qty=1)

        self.assertEqual(
            [r["object_pk"] for r in fetch_logs_for("widget")], [str(widget.pk)]
        )


class TestRunAfterCommit(TransactionTestCase):
    databases = {"default", BUSINESS_ALIAS}

    def test_defers_until_the_named_alias_commits(self):
        calls = []

        with transaction.atomic(using=BUSINESS_ALIAS):
            run_after_commit(lambda: calls.append("ran"), using=BUSINESS_ALIAS)
            self.assertEqual(calls, [])

        self.assertEqual(calls, ["ran"])

    def test_discards_the_callback_when_the_named_alias_rolls_back(self):
        calls = []

        with self.assertRaises(_Rollback):
            with transaction.atomic(using=BUSINESS_ALIAS):
                run_after_commit(lambda: calls.append("ran"), using=BUSINESS_ALIAS)
                raise _Rollback

        self.assertEqual(calls, [])

    def test_runs_immediately_when_the_named_alias_has_no_transaction(self):
        calls = []

        with transaction.atomic(using="default"):
            run_after_commit(lambda: calls.append("ran"), using=BUSINESS_ALIAS)
            self.assertEqual(calls, ["ran"])


class TestResolveBusinessAlias(SimpleTestCase):
    def test_explicit_alias_wins(self):
        instance = Widget()
        instance._state.db = "default"

        self.assertEqual(
            resolve_business_alias(Widget, instance, BUSINESS_ALIAS), BUSINESS_ALIAS
        )

    def test_falls_back_to_the_instance_state(self):
        instance = Widget()
        instance._state.db = BUSINESS_ALIAS

        self.assertEqual(resolve_business_alias(Widget, instance), BUSINESS_ALIAS)

    def test_falls_back_to_the_router(self):
        self.assertEqual(resolve_business_alias(Widget), "default")

        with override_settings(DATABASE_ROUTERS=[_SecondaryRouter()]):
            self.assertEqual(resolve_business_alias(Widget), BUSINESS_ALIAS)
