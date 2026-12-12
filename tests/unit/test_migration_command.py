from io import StringIO

from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings

from tests.config.settings import AWESOME_AUDIT_LOG


class MigrationCommandTestCase(TestCase):
    def test_no_audit_tables_found(self):
        out = StringIO()
        call_command("migrate_audit_timestamps", "--dry-run", stdout=out)
        self.assertIn("No audit log tables found to migrate", out.getvalue())

    @override_settings(
        AWESOME_AUDIT_LOG={
            **AWESOME_AUDIT_LOG,
            "DATABASE_ALIAS": "nonexistent",
            "FALLBACK_TO_DEFAULT": True,
        }
    )
    def test_database_not_found_with_fallback(self):
        out = StringIO()
        call_command("migrate_audit_timestamps", "--dry-run", stdout=out)
        self.assertIn(
            "Database 'nonexistent' not found, falling back to 'default'",
            out.getvalue(),
        )

    @override_settings(
        AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "FALLBACK_TO_DEFAULT": True}
    )
    def test_explicit_database_never_falls_back(self):
        with self.assertRaisesRegex(CommandError, "Database 'typo' not found"):
            call_command("migrate_audit_timestamps", database="typo", force=True)

    @override_settings(
        AWESOME_AUDIT_LOG={**AWESOME_AUDIT_LOG, "DATABASE_ALIAS": "nonexistent"}
    )
    def test_database_not_found_without_fallback(self):
        with self.assertRaisesRegex(CommandError, "Database 'nonexistent' not found"):
            call_command("migrate_audit_timestamps", "--dry-run")
