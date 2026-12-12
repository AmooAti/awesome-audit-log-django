# Awesome Audit Log for Django

[![PyPI version](https://img.shields.io/pypi/v/awesome-audit-log-django)](https://pypi.org/project/awesome-audit-log-django/)
[![codecov](https://codecov.io/github/AmooAti/awesome-audit-log-django/graph/badge.svg?token=D5SCFRSM7H)](https://codecov.io/github/AmooAti/awesome-audit-log-django)
![Python versions](https://img.shields.io/pypi/pyversions/awesome-audit-log-django)
![License](https://img.shields.io/pypi/l/awesome-audit-log-django)

Django audit logging with separate history tables for each model and source database alias, with optional async logging via Celery.

A per-model log table (instead of one shared audit table) keeps writes cheap, makes per-model queries fast, and lets you truncate or archive a single model's history in isolation. Logs can live in your default database or a dedicated one.

Configure the business models you want audited. The package creates audit tables
automatically on first write by default. Deployments with restricted database
roles can [prepare them during migration](#restricted-database-roles).

## Compatible With

| Django | Python |
| --- | --- |
| 5.0 | 3.10–3.12 |
| 5.1 | 3.10–3.13. Python 3.13 requires Django 5.1.3 or newer. |
| 5.2 LTS | 3.10–3.14. Python 3.14 requires Django 5.2.8 or newer. |
| 6.0 | 3.12–3.14 |
| 6.1 | 3.12–3.15. Python 3.15 requires Django 6.1.3 or newer. |

- **Databases**: SQLite, PostgreSQL, and MySQL. Django 6.1 requires SQLite 3.37+, PostgreSQL 15+, or MySQL 8.4+, depending on the backend in use.
- **Celery**: optional, for async logging

MariaDB is currently unsupported. In testing, MariaDB 11.4 rejected the
timestamp format used for audit inserts, leaving gaps in the history.

## Installation

Add the app and middleware, then configure it in settings:

```python
INSTALLED_APPS = [
    # ...
    "awesome_audit_log.apps.AwesomeAuditLogConfig",
]

MIDDLEWARE = [
    # ...
    "awesome_audit_log.middleware.RequestEntryPointMiddleware",
]
```

## Configuration

All settings live under the `AWESOME_AUDIT_LOG` dict. Defaults are shown below; you only need to set the keys you want to change.

```python
AWESOME_AUDIT_LOG = {
    "ENABLED": True,
    "DATABASE_ALIAS": "default",
    # Set to False to reserve audit table creation and repairs for migrate.
    "AUTO_CREATE_TABLES": True,
    # PostgreSQL schema for audit tables (defaults to 'public')
    "PG_SCHEMA": None,
    # Log asynchronously via Celery (requires Celery configured in your project)
    "ASYNC": False,
    # "all", or a list like ["app_label.ModelA", "app.ModelB"]
    "AUDIT_MODELS": "all",
    # Opt-out list, useful when AUDIT_MODELS is "all"
    "NOT_AUDIT_MODELS": None,
    "CAPTURE_HTTP": True,
    "CAPTURE_COMMANDS": True,
    "CAPTURE_CELERY": True,
    # If the audit DB is unavailable: raise instead of skipping the log
    "RAISE_ERROR_IF_DB_UNAVAILABLE": False,
    # If the audit alias is missing/unavailable, fall back to 'default'
    # (requires RAISE_ERROR_IF_DB_UNAVAILABLE = False)
    "FALLBACK_TO_DEFAULT": False,
    # Rows per chunk when the bulk helpers snapshot and refetch a large queryset.
    # None derives it from the backend's placeholder limit: 500 on PostgreSQL/MySQL,
    # ~70 on SQLite.
    "BULK_CHUNK_SIZE": None,
    # Skip logging when Django reports raw=True, i.e. during `loaddata`
    "DISABLE_ON_RAW_SAVE": True,
    # Log a failed audit write instead of raising it at the call site
    "ON_COMMIT_ROBUST": True,
}
```

### Checking configuration

Run `python manage.py check --tag awesome_audit_log` to validate your settings
without connecting to the database. Model labels use Django's `app_label.ModelName`
syntax, with case-insensitive model names.

| Check ID | Level | Trigger |
| --- | --- | --- |
| `awesome_audit_log.E001` | Error | Unknown setting name |
| `awesome_audit_log.E002` | Error | Audit database alias is absent and there is no configured fallback |
| `awesome_audit_log.E003` | Error | Invalid setting value or type, including a nonpositive chunk size |
| `awesome_audit_log.E004` | Error | An audit model label cannot be resolved |
| `awesome_audit_log.W001` | Warning | The database error policy overrides the configured fallback |
| `awesome_audit_log.W002` | Warning | Async mode falls back to synchronous writes because Celery is unavailable |
| `awesome_audit_log.W003` | Warning | The selected audit database does not use `PG_SCHEMA` |
| `awesome_audit_log.W004` | Warning | An absent audit database alias falls back to `default` |

## What Gets Logged

A row is written for every create and every delete, and for an update **only when
something actually changed**. Re-saving an instance you did not modify writes
nothing — the `before` snapshot and the `after` snapshot compare equal, and a row
recording no change is noise. Creates and deletes are never judged this way: a
create has no `before` and a delete has no `after`, so both are recorded even
when their diff is empty, including a create that took every field default.

Fixture loading is not a user action. Django flags it with `raw=True`, and
`DISABLE_ON_RAW_SAVE` (on by default) skips it, so `loaddata` no longer fills the
log with changes nobody made. Set it to `False` to log fixture loads as ordinary
inserts.

The `before` snapshot is read through the model's `_base_manager`, not its
`_default_manager`. A filtered default manager — soft delete, tenant scoping, an
`is_active` flag — would hide the very row being updated, and the update would be
recorded with `before: null` and every field appearing to come from nothing,
which is indistinguishable from a creation.

### Turning auditing off for a block

Data migrations, backfills and imports are not user actions either:

```python
from awesome_audit_log import disable_audit

with disable_audit():
    Order.objects.filter(legacy=True).delete()
    audited_bulk_update(Order.objects, orders, fields=["status"])
```

It suppresses the save/delete receivers and the bulk helpers alike, and the
writes themselves still happen — only the logging is skipped. It is backed by a
`ContextVar`, so it nests, it restores on the way out even if the block raises,
and one thread or asyncio task cannot switch auditing off underneath another.

### When a field cannot be serialized

If serializing a field raises, the value is **not** recorded as `null` — a
failure stored as null is indistinguishable from a field genuinely set to NULL,
and against a previous real value it would manufacture a change to null that
never happened. The field is stored as an explicit marker
(`"<unserializable: ValueError: ...>"`), the exception is logged at `ERROR` with
the model, field name and primary key, and the field is **left out of `changes`**
— whether it changed is unknown, and neither answer would be honest. The row is
still written even if that leaves the diff empty.

## Table Resolution

An ordinary audit write to an existing table costs one `INSERT`. By default, if the backend
reports a missing table (PostgreSQL `42P01`, MySQL `1146`, SQLite `no such table`),
the package creates it automatically and retries once. PostgreSQL and SQLite
use savepoints to protect an open Django transaction during the insert attempts.

**Upgrading existing tables.** Run `python manage.py migrate` as usual. The
package migration upgrades legacy timestamps and adds missing context columns
while preserving history. For a separate audit database, also run
`python manage.py migrate awesome_audit_log --database=audit`, replacing
`audit` with your configured alias. No application-defined audit models or
migrations are needed. See the [upgrade guide](MIGRATION_GUIDE.md) for a
preview command and deployment requirements.

With `AUTO_CREATE_TABLES=True`, if an older audit table lacks optional context columns,
the package adds those columns and retries once. Startup and successful writes
do no schema inspection.

When several workers need the same new table, PostgreSQL and MySQL coordinate
creation with a database lock specific to that table. PostgreSQL releases the
lock at transaction end. MySQL uses the session's `innodb_lock_wait_timeout`
for the wait and releases the lock after the creation attempt. SQLite uses its
built-in write locking. Existing tables need no extra lock queries or probes.

**MySQL connection usage.** When the audit connection has autocommit disabled,
the package opens a temporary connection to the same database for the audit write
and closes it afterward. This prevents table creation from committing unrelated
work and keeps a later rollback of that work from discarding a committed event.
Allow room for this extra connection if your application uses this pattern.

On PostgreSQL, `PG_SCHEMA` names the existing schema where the package creates
and writes audit tables. It defaults to `public`. Set it to your audit schema if
an existing installation used `search_path` to route audit writes elsewhere.

Tables proven to exist are remembered per `(database alias, schema, table)` for the
life of the process. There is no expiry: the entry is dropped only when a write
shows it to be wrong.

If you drop `_log` tables at runtime — test fixtures, tear-down helpers, a
maintenance script in the same process — clear the cache afterwards:

```python
from awesome_audit_log.db import reset_table_cache

reset_table_cache()
```

The default mode recreates dropped tables on the next write. With
`AUTO_CREATE_TABLES=False`, rerun `migrate` to restore them.

### Restricted database roles

If the application can insert audit rows but only the deployment role can
change tables, set `AWESOME_AUDIT_LOG["AUTO_CREATE_TABLES"] = False` for
deployments, application processes and Celery workers. Run
`python manage.py migrate` with the deployment role. Django prepares the
selected histories even when there are no new migrations. Repeat this when
adding models or database aliases. No audit model or migration files are
needed in your project.

At runtime, this mode issues no audit schema changes. A missing table or
column produces an error naming the table and migration command. The usual
`ON_COMMIT_ROBUST` policy applies. See the [deployment guide](MIGRATION_GUIDE.md#restricted-database-roles)
for the order of operations and example grants.

## Transactions and Multiple Databases

The source alias selects the history table. `DATABASE_ALIAS` selects the database
that stores it. For example, order 42 on `default` and order 42 on `warehouse`
have separate histories even when both write to the same audit database.

- Writes on `default` keep the original `<table>_log` name.
- Other aliases use `<table>__<alias>_<digest>_log`. The package shortens and
  sanitizes names, then includes a digest of the full source alias and table
  name so similar names stay distinct. Renaming an alias starts a new history.

To look up the name without querying the database, use the same helper as the writer.
PostgreSQL additionally folds ASCII capitals to lowercase.

```python
from awesome_audit_log.db import log_table_name

log_table_name("orders", "default")    # orders_log
log_table_name("orders", "warehouse")  # orders__warehouse_5edf38ba45f8b990_log
```

**Upgrading a multi-database installation.** Keep the old `<table>_log` for
historical queries. Older rows have no source alias, so the package leaves them
in place. Update reports for non-default sources to read the new tables from
the first write after upgrade. The package creates them automatically using
the runtime role by default or the deployment role with `AUTO_CREATE_TABLES=False`.

If using Celery, upgrade all workers before producers. New jobs carry the source
alias. Already queued jobs without it still write to the original table.

An audit row is written only after the transaction that carried the change commits.
The deferral follows the connection the audited model was actually written on — the
alias Django passes to its signals, the instance's own `_state.db`, or `db_for_write()`
— **not** `DATABASE_ALIAS`. A change made on a non-default alias, whether through an
explicit `.using("other")` or a database router, is therefore logged when *that*
connection commits, and a rollback there leaves nothing behind. Writes made outside
any transaction are logged immediately.

The audit insert is not part of the audited transaction, and cannot be: it runs from
an `on_commit` hook, which is what makes a rolled-back change unloggable. The
consequence is that the two writes are not atomic with each other. If the process
dies between the commit and the audit insert, the change stands and its audit row is
lost — silently, with no retry and no way to detect the gap after the fact. That is
true even when audit rows share an alias with the audited model; pointing
`DATABASE_ALIAS` at a separate database only widens the window, since a second
database can be unreachable while the first one is healthy (see
`RAISE_ERROR_IF_DB_UNAVAILABLE` and `FALLBACK_TO_DEFAULT` for what happens then).
Closing this gap needs a durable outbox, which is not implemented.

### When the audit write itself fails

By the time the audit insert runs, the audited change has already committed, so
raising cannot undo it. All propagation achieves is a traceback at a call site
whose own work succeeded — and, worse, Django abandons **every later `on_commit`
callback the application registered**, so a hiccup in the audit database silently
cancels unrelated work: cache invalidation, outbound mail, webhooks.

`ON_COMMIT_ROBUST` (on by default) therefore logs the failure instead of raising
it. The log line goes to the `awesome_audit_log.db` logger at `ERROR` with the
full traceback, names the log table that lost the row, and says the row will not
be retried. Make sure that logger is not swallowed by your logging config: this
is the only signal that the audit trail has a hole in it.

It covers every failure, not a chosen subset. Error classes are not portable —
a missing log table is an `OperationalError` on SQLite and a `ProgrammingError`
on PostgreSQL and MySQL — so handling some classes and not others would make the
same bug loud on one backend and quiet on another.

Set `ON_COMMIT_ROBUST = False` to get the previous behaviour, where the exception
surfaces at whoever exited the `atomic()` block. Note that this is *not* the same
as fail-closed: it cannot roll the business change back either, it just adds the
collateral damage. `RAISE_ERROR_IF_DB_UNAVAILABLE` is a different switch, about
whether an unreachable audit *database* is an error at all, and it is consulted
before this point.

## Recorded Values

`before`, `after`, and `changes` hold JSON keyed by field `attname` (a `ForeignKey`
appears as `user_id`, not `user`). Field values are recorded like this:

| Type | Stored as | Example |
|---|---|---|
| Aware `DateTimeField` | ISO 8601 converted to UTC, offset kept | `"2026-01-01T09:00:00+00:00"` |
| Naive `DateTimeField` | ISO 8601, unchanged | `"2026-01-01T12:00:00"` |
| `DateField` / `TimeField` | ISO 8601 | `"2026-01-01"` / `"12:30:00"` |
| `DecimalField` | Exact decimal **string** at the field's `decimal_places` | `"1.10"` |
| `JSONField` | Real JSON, nested structure preserved | `{"a": 1}` |
| `FileField` / `ImageField` | The stored path; storage is never opened | `"ledger/receipt.pdf"` |
| `BinaryField` | Base64 ASCII | `"AAH+"` |
| Anything else | `get_prep_value()`, else `value_to_string()`, else `str()` | |
| A field that failed to serialize | An explicit marker, never `null` | `"<unserializable: ValueError: …>"` |

Two values that mean the same thing are recorded the same way, so a save that
changed nothing produces an empty diff: the same instant in a different offset, a
`JSONField` dict rebuilt in another key order, and `"1.10"`/`1.1`/`Decimal("1.1")`
on the same `DecimalField` are all *not* changes. Comparison is done on a canonical
form; what is written to `before`/`after` is the faithful value above.

Decimals are stored as strings rather than JSON numbers because `float(Decimal(...))`
does not round-trip — `Decimal(stored)` returns exactly what the column holds.

> **Upgrading from ≤ 1.3.0:** decimals used to be stored as floats and datetimes kept
> whatever offset the in-memory value carried. Rows written by older versions are not
> rewritten, so a log spanning the upgrade contains both shapes.

## Bulk Operations

Django's bulk operations bypass `save()`/`delete()` signals, so plain `bulk_create()`,
`bulk_update()`, and `QuerySet.update()` are **not** audited automatically. Use the
explicit helpers when a bulk operation should be logged — each call writes its audit
rows in a single batched insert:

```python
from awesome_audit_log.bulk import (
    audited_bulk_create,
    audited_bulk_update,
    audited_queryset_update,
)

widgets = audited_bulk_create(Widget.objects, [Widget(name="A", qty=10)])

audited_bulk_update(Widget.objects, widgets, fields=["qty"])

audited_queryset_update(Widget.objects.filter(qty__lt=10), qty=10)
```

For model-level opt-in, attach `AuditedBulkQuerySet` (or mix `AuditedBulkQuerySetMixin`
into your own queryset) so the standard bulk methods audit themselves:

```python
from awesome_audit_log.bulk import AuditedBulkQuerySet


class Widget(models.Model):
    objects = AuditedBulkQuerySet.as_manager()
```

```python
Widget.objects.bulk_create([Widget(name="A", qty=10)])
Widget.objects.filter(qty__lt=10).update(qty=100)
```

Notes:

- `bulk_update()` and `QuerySet.update()` log only the changed fields.
- `QuerySet.update()` snapshots the matched rows before the write and refetches them
  after it. Both passes run in chunks of `BULK_CHUNK_SIZE`, so neither the `IN` clause
  nor the batched audit insert grows with the size of the queryset. The `UPDATE` itself
  stays a single statement, so `F()` expressions are applied exactly once. The
  before-snapshot is still held in memory for the whole operation (one serialized dict
  per matched row) — that is what the audit rows are diffed against, and it cannot be
  streamed without `UPDATE ... RETURNING`.
- Pre-write snapshots are read from the alias the write will land on
  (`db_for_write`), not from `db_for_read`, so a primary/replica router can't make the
  `from` values stale.
- `bulk_create(..., update_conflicts=True)` is an upsert: rows that already existed are
  logged as `update` with a real `before`, and only genuinely new rows are logged as
  `insert`. This requires `unique_fields` so the helper can find the rows a conflict
  would hit. MySQL has no conflict target and therefore rejects `unique_fields`, so
  `update_conflicts=True` cannot be audited there — the helper raises
  `NotImplementedError` rather than recording an update as a creation.
- When a backend such as MySQL cannot return generated primary keys from a bulk insert,
  the helper uses supplied primary keys or looks up inserted rows by a populated,
  unconditional unique key on the business model. If the rows cannot be identified,
  it rejects the call before inserting. Individual audited saves also support models
  that have neither of these keys available before insertion.
- `bulk_create(..., ignore_conflicts=True)` audits only successful inserts. The audited
  variant inserts one row at a time with savepoints, so it costs more than a regular
  bulk insert. It skips duplicate-key conflicts and raises other database errors,
  rolling back the batch. Generated primary keys stay unset on the returned inputs.
- `QuerySet.delete()` is already covered by Django's delete signals.

Known limitations:

- **Race window.** Between the `UPDATE` and the refetch, a concurrent writer can change
  the same rows; its change is then attributed to this operation. Closing the window
  needs `UPDATE ... RETURNING` (PostgreSQL) or row locking, neither of which is
  implemented.
- **Bulk deletes are not batched.** `QuerySet.delete()` goes through `pre_delete` per
  row, so deleting 50k rows issues 50k audit inserts.
- **Fast delete is disabled globally.** The `pre_delete` receiver is connected for every
  model, so Django can never take its fast-delete path (a single `DELETE` with no
  per-object signals) anywhere in the project. That is a real cost on large deletes, and
  it applies to every model — including ones excluded via `NOT_AUDIT_MODELS`.

## Async Logging with Celery

Set `ASYNC = True` to offload audit writes to Celery. The package uses your existing
Celery setup (it does not configure Celery for you) and falls back to synchronous
logging if Celery isn't installed. Tasks are enqueued only after the surrounding
transaction commits, so a rolled-back change is never logged.

```python
# settings.py
CELERY_BROKER_URL = "redis://localhost:6379/0"
AWESOME_AUDIT_LOG = {"ASYNC": True}
```

Timestamps (`created_at`) are captured at event time, so they stay accurate even
with async delays.

## Entry Point Detection

Every log row records the `entry_point` it originated from:

- `http` — HTTP requests, via the middleware (`CAPTURE_HTTP`)
- `management_command` — Django management commands (`CAPTURE_COMMANDS`)
- `celery_task` — Celery tasks and Beat schedules (`CAPTURE_CELERY`)

HTTP rows also capture path, route, method, IP, user, and user agent.

## Development

```bash
poetry install

# Tests
poetry run pytest

# Lint
poetry run ruff check awesome_audit_log tests
poetry run ruff format --check awesome_audit_log tests
```

Start PostgreSQL and MySQL with `docker compose up -d --wait` to run the full suite.
The integration suites skip unavailable database services locally. CI treats an
unavailable database as a test failure. See [Contributing](CONTRIBUTING.md) for
the database matrix and commands for running individual suites.
