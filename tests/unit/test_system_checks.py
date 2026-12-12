from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.core.checks import WARNING, run_checks
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.backends.base.base import BaseDatabaseWrapper
from django.test import SimpleTestCase, override_settings


class TestAuditSystemChecks(SimpleTestCase):
    def _check(self):
        return run_checks(tags=["awesome_audit_log"])

    @override_settings(AWESOME_AUDIT_LOG={})
    def test_default_configuration_passes_when_the_setting_is_absent(self):
        del settings.AWESOME_AUDIT_LOG
        self.assertEqual(self._check(), [])

    @override_settings(
        AWESOME_AUDIT_LOG={
            "DATABASE_ALIAS": "postgres",
            "PG_SCHEMA": "audit_log",
            "AUDIT_MODELS": ("tests_testapp.Widget",),
            "NOT_AUDIT_MODELS": {"tests_testapp.category"},
            "BULK_CHUNK_SIZE": 20,
        }
    )
    def test_valid_configuration_passes_without_opening_a_connection(self):
        with patch.object(BaseDatabaseWrapper, "ensure_connection") as connect:
            self.assertEqual(self._check(), [])
        connect.assert_not_called()

    @override_settings(AWESOME_AUDIT_LOG={"DATABSE_ALIAS": "default"})
    def test_manage_py_check_reports_unknown_setting_with_a_suggestion(self):
        [issue] = self._check()
        self.assertEqual(issue.id, "awesome_audit_log.E001")
        self.assertIn("DATABASE_ALIAS", issue.hint)
        with self.assertRaisesRegex(CommandError, "awesome_audit_log.E001"):
            call_command("check", "--tag", "awesome_audit_log")

    @override_settings(AWESOME_AUDIT_LOG={"DATABASE_ALIAS": "missing"})
    def test_unknown_database_alias_is_an_error(self):
        [issue] = self._check()
        self.assertEqual(issue.id, "awesome_audit_log.E002")

    @override_settings(AWESOME_AUDIT_LOG=[])
    def test_invalid_top_level_setting(self):
        [issue] = self._check()
        self.assertEqual(issue.id, "awesome_audit_log.E003")
        self.assertIn("AWESOME_AUDIT_LOG", issue.msg)

    def test_invalid_setting_values(self):
        for name, value in (
            ("AUDIT_MODELS", "tests_testapp.Widget"),
            ("NOT_AUDIT_MODELS", "all"),
            ("AUDIT_MODELS", [1]),
            ("DATABASE_ALIAS", []),
            ("DATABASE_ALIAS", ""),
            ("CAPTURE_HTTP", "False"),
            ("AUTO_CREATE_TABLES", "False"),
            ("DISABLE_ON_RAW_SAVE", 1),
            ("ON_COMMIT_ROBUST", None),
            ("PG_SCHEMA", ["public"]),
            ("BULK_CHUNK_SIZE", True),
            ("BULK_CHUNK_SIZE", 0),
        ):
            with (
                self.subTest(name=name, value=value),
                override_settings(AWESOME_AUDIT_LOG={name: value}),
            ):
                [issue] = self._check()
                self.assertEqual(issue.id, "awesome_audit_log.E003")
                self.assertIn(name, issue.msg)

    @override_settings(
        AWESOME_AUDIT_LOG={
            "AUDIT_MODELS": ["widget"],
            "NOT_AUDIT_MODELS": ["tests_testapp.Missing"],
        }
    )
    def test_invalid_labels_are_reported_in_both_settings(self):
        issues = self._check()
        self.assertEqual([issue.id for issue in issues], ["awesome_audit_log.E004"] * 2)
        self.assertIn("'widget'", issues[0].msg)
        self.assertIn("'tests_testapp.Missing'", issues[1].msg)

    def test_warnings_allow_the_check_command_to_succeed(self):
        for config, check_id in (
            (
                {"FALLBACK_TO_DEFAULT": True, "RAISE_ERROR_IF_DB_UNAVAILABLE": True},
                "W001",
            ),
            ({"ASYNC": True}, "W002"),
            ({"PG_SCHEMA": "audit_log"}, "W003"),
            ({"DATABASE_ALIAS": "missing", "FALLBACK_TO_DEFAULT": True}, "W004"),
        ):
            with (
                self.subTest(check_id=check_id),
                override_settings(AWESOME_AUDIT_LOG=config),
                patch("awesome_audit_log.tasks.CELERY_AVAILABLE", False),
            ):
                [issue] = self._check()
                self.assertEqual(issue.id, f"awesome_audit_log.{check_id}")
                self.assertEqual(issue.level, WARNING)
                output = StringIO()
                call_command("check", "--tag", "awesome_audit_log", stderr=output)
                self.assertIn(issue.id, output.getvalue())
