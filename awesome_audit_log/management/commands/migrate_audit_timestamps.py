from django.core.management.base import BaseCommand, CommandError
from django.db import connections
from django.db.utils import ConnectionDoesNotExist

from awesome_audit_log.conf import get_setting
from awesome_audit_log.db import _vendor_for, _write_connection
from awesome_audit_log.schema_v1 import table_plan, upgrade_tables


class Command(BaseCommand):
    help = (
        "Upgrade existing audit tables for event timestamps and missing context columns"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be changed without making actual changes",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Skip confirmation prompts",
        )
        parser.add_argument(
            "--database",
            type=str,
            help="Database alias to migrate (defaults to configured audit database)",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        force = options["force"]
        database_alias = options.get("database") or get_setting("DATABASE_ALIAS")

        self.stdout.write(
            self.style.SUCCESS(f"Checking audit tables on database {database_alias}")
        )

        if dry_run:
            self.stdout.write(
                self.style.WARNING("DRY RUN MODE - No changes will be made")
            )

        try:
            try:
                connection = connections[database_alias]
            except ConnectionDoesNotExist:
                if (
                    not options.get("database")
                    and get_setting("FALLBACK_TO_DEFAULT")
                    and not get_setting("RAISE_ERROR_IF_DB_UNAVAILABLE")
                ):
                    self.stdout.write(
                        self.style.WARNING(
                            f"Database '{database_alias}' not found, falling back to 'default'"
                        )
                    )
                    connection = connections["default"]
                else:
                    raise CommandError(f"Database '{database_alias}' not found")

            vendor = _vendor_for(connection)
            _, tables = table_plan(connection, vendor)
            if not tables:
                self.stdout.write("No audit log tables found to migrate")
                return

            self.stdout.write(f"Found {len(tables)} audit log tables:")
            for table in tables:
                self.stdout.write(f"  - {table}")
            if dry_run:
                self.stdout.write(f"DRY RUN: Would migrate {len(tables)} tables")
                return
            if not force and input("Proceed with migration? (y/N): ").lower() != "y":
                self.stdout.write("Migration cancelled")
                return

            with _write_connection(connection) as writer, writer.schema_editor():
                upgrade_tables(writer, vendor, tables)
            self.stdout.write(f"Successfully migrated {len(tables)} audit log tables")
        except Exception as exc:
            raise CommandError(f"Migration failed: {exc}") from exc
