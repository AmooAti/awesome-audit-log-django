"""Django emits pre_migrate only for apps with a models module.

Audit tables are managed directly by the package, without concrete ORM models.
"""

from django.db import DEFAULT_DB_ALIAS, connections, router

from .conf import get_setting
from .db import _vendor_for, _write_connection
from .schema_v1 import table_plan, upgrade_tables


def provision_audit_tables(sender, using, plan, verbosity, stdout, **kwargs):
    if not get_setting("ENABLED") or get_setting("AUTO_CREATE_TABLES"):
        return
    fallback = (
        using == DEFAULT_DB_ALIAS
        and get_setting("FALLBACK_TO_DEFAULT")
        and not get_setting("RAISE_ERROR_IF_DB_UNAVAILABLE")
    )
    if using != get_setting("DATABASE_ALIAS") and not fallback:
        return
    if any(backwards for _, backwards in plan) or not router.allow_migrate(
        using, sender.label
    ):
        return

    # Reconcile on every migrate, including empty plans. A model selection or
    # source alias can change without a new migration in the installed package.
    with _write_connection(connections[using]) as writer:
        vendor = _vendor_for(writer)
        missing, upgrades = table_plan(writer, vendor, provision=True)
        if not missing and not upgrades:
            return
        with writer.schema_editor():
            upgrade_tables(writer, vendor, upgrades)
            for table in missing:
                with vendor.creation_cursor(writer, table) as cursor:
                    cursor.execute(vendor.get_create_table_sql(table))
        if verbosity:
            stdout.write(
                f"Audit tables on {using}: {len(missing)} created, "
                f"{len(upgrades)} upgraded."
            )
