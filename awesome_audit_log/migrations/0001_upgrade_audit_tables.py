from django.db import DEFAULT_DB_ALIAS, connections, migrations

from awesome_audit_log.conf import get_setting
from awesome_audit_log.db import _vendor_for, _write_connection
from awesome_audit_log.schema_v1 import table_plan, upgrade_tables


def upgrade_existing_tables(apps, schema_editor):
    connection = schema_editor.connection
    alias = get_setting("DATABASE_ALIAS")
    if (
        alias not in connections
        and get_setting("FALLBACK_TO_DEFAULT")
        and not get_setting("RAISE_ERROR_IF_DB_UNAVAILABLE")
    ):
        alias = DEFAULT_DB_ALIAS
    if connection.alias != alias or not get_setting("ENABLED"):
        return
    with _write_connection(connection) as writer:
        vendor = _vendor_for(writer)
        _, upgrades = table_plan(writer, vendor)
        upgrade_tables(writer, vendor, upgrades)


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    # Never drop histories or added columns on a package downgrade.
    operations = [
        migrations.RunPython(
            upgrade_existing_tables, migrations.RunPython.noop, atomic=False
        )
    ]
