# Upgrading audit tables

The package ships its own Django migration. You only configure which business
models to audit. By default, the first write creates each new table automatically.

## Deploying an upgrade

Back up existing histories before deploying. Use a migration role that can read
and alter the audit tables. SQLite also needs space for a temporary copy of each
table being rebuilt. If upgrading from before 1.0, retire any processes that
still rely on a database default for `created_at` before running the migration.
For Celery deployments, upgrade workers before producers.

Run the usual Django migrations with auditing enabled.

```sh
python manage.py migrate
```

If `DATABASE_ALIAS` points to a separate database, also apply the package
migration on that alias. For example, for an alias named `audit`, run

```sh
python manage.py migrate awesome_audit_log --database=audit
```

Ensure your database router permits migrations for `awesome_audit_log` there.
On PostgreSQL, set `PG_SCHEMA` to the existing audit schema if it differs from
`public`.

## Restricted database roles

To keep schema changes out of application and worker processes, set
`AWESOME_AUDIT_LOG["AUTO_CREATE_TABLES"] = False` in the shared configuration.

1. Use deployment credentials with permission to create, read and upgrade audit
   tables. Keep the same aliases, router rules and model selections as production.
2. If you use a dedicated audit database, run
   `python manage.py migrate awesome_audit_log --database=audit` on it first.
   Replace `audit` with your alias. Then run the usual `python manage.py migrate`
   on the application database.
3. Give the runtime role permission to insert into each prepared history.
   Include any new tables when adding models or source aliases.
4. Start application processes and workers with the restricted credentials.

For example, a PostgreSQL runtime role writing to `public.widget_log` needs
schema access and access to the sequence used by its generated ID.

```sql
GRANT USAGE ON SCHEMA public TO audit_writer;
GRANT INSERT ON TABLE public.widget_log TO audit_writer;
GRANT USAGE ON SEQUENCE public.widget_log_id_seq TO audit_writer;
```

For MySQL, an example for an existing account and one table is

```sql
GRANT INSERT ON audit_db.widget_log TO 'audit_writer'@'localhost';
```

Use the actual schema, table, sequence and account names for your deployment.
The package leaves grants to your database administrator.

The package runs before forward migrations and on empty migration plans.
It prepares each selected model for every configured source alias allowed
by the database router, without opening source connections. Unrestricted
routers can therefore produce empty histories for unused aliases. If you
enable fallback to `default`, run migrations and apply grants there too.
Rerun `migrate` after changing the model selection, aliases or routing.
Previously recorded rows remain in place.

`migrate --plan` does not run provisioning or list its changes. Django sends
the pre-migration signal even for `--fake`, so a fake forward migration can
still provision audit tables. Use `--plan` for a read-only preview of Django
migrations. Conflicting application tables, views and incompatible audit
tables stop provisioning.

## What changes

- The migration checks existing audit tables for selected, installed models and
  configured source aliases. It skips application tables and tables that lack
  the core audit columns. Histories for removed models or aliases stay in place.
- It removes the old database default for `created_at` and makes the column
  required. Older timestamps retain their recorded values. The original event
  time for a delayed historical write cannot be recovered.
- It adds missing request and user context columns. Existing rows receive
  `NULL` for those fields. The migration preserves IDs and snapshots.
- PostgreSQL and MySQL alter the table in place. SQLite rebuilds it inside a
  transaction and restores its indexes, triggers and autoincrement sequence.
  MySQL commits each schema change separately. If interrupted, resolve the
  cause and rerun the migration to finish the remaining changes.
- Reversing the migration leaves audit data and upgraded columns in place.

The migration stops if a row has a missing timestamp or if it cannot safely
rewrite a legacy timestamp declaration. Check the affected history against
your backups before retrying.

## Previewing or repeating an upgrade

The existing management command uses the same upgrade logic. Preview pending
changes without modifying the tables.

```sh
python manage.py migrate_audit_timestamps --dry-run
```

If you re-enable an excluded model or restore an old table after Django has
recorded the migration, run `python manage.py migrate_audit_timestamps` to
upgrade it. Use `--force` to skip confirmation or `--database=audit` to select
the destination explicitly. Running the command again skips current tables.

In the default mode the runtime role needs permission to create new tables. A failed insert caused
by missing optional context columns also triggers an automatic repair and one
retry, which requires permission to alter the table. Run migrations first to
keep that work out of the write path. Ordinary inserts and application startup
do no schema inspection.
