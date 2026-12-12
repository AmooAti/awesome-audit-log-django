# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Releases before 1.3.0 predate this file; see the git history for those.

## [2.0.0] - 2026-12-12

### Added

- Set `AUTO_CREATE_TABLES=False` to prepare audit tables during `migrate`
  and use restricted runtime roles. The default keeps automatic first-write
  creation and repair.
- A bundled Django migration upgrades legacy audit timestamps and missing
  context columns on SQLite, PostgreSQL and MySQL. Writes can also restore
  missing optional columns and retry once. See the [upgrade guide](MIGRATION_GUIDE.md).
- Django system checks validate audit settings, database aliases, and model labels
  without opening database connections.

### Fixed

- Automatic table creation on MySQL preserves unrelated open transactions on the
  audit connection. Concurrent first writes on PostgreSQL and MySQL coordinate
  creation so workers can record their events without racing to create the table.
- PostgreSQL audit writes, table creation, and timestamp migration use the configured
  schema even when it is outside the connection's `search_path`.
- Audited bulk creates on MySQL and other backends without bulk `RETURNING` now use
  supplied primary keys or recover them through an existing unique key. Batches whose
  rows cannot be identified are rejected before insertion.
- Audited `ignore_conflicts=True` records successful inserts only. It uses per-row
  savepoints, skips duplicate-key conflicts, and raises other database errors.
- Audit writes follow the transaction on the business database alias. Rolling back
  the business write also cancels its pending audit write.

### Changed

- Audit writes from non-default source databases now use separate, automatically
  created tables. The default source keeps `<table>_log`. Existing rows stay in
  place. Upgrade Celery workers before producers and update multi-database reports
  as described in the [upgrade notes](README.md#transactions-and-multiple-databases).
- Added Python 3.15 and Django 6.1 support. Python 3.15 requires Django 6.1.3 or newer.
- Audit snapshots now store decimals as exact strings, aware datetimes in UTC, JSON as
  structured data, and binary values as base64. Existing audit rows keep their original
  representation.

## [1.3.0] - 2026-07-30

### Added
- Audited bulk helpers: `audited_bulk_create`, `audited_bulk_update`,
  `audited_queryset_update`, and `AuditedBulkQuerySet` — Django's bulk operations bypass
  signals and were previously not captured at all. PostgreSQL, MariaDB and SQLite 3.35+;
  see Known limitations for MySQL.
- `BULK_CHUNK_SIZE` setting. Defaults to the backend's placeholder limit.

### Changed
- Audit writes cost 1 round trip instead of 3. Table existence is cached at module
  level, keyed on `(alias, schema, table)`, and the per-write `SELECT 1` ping is gone.
- PostgreSQL existence checks use `to_regclass` instead of `information_schema`, which
  returns zero rows — a false "absent" — for a role without privileges on the log table.
- A missing log table is now handled by retrying the `INSERT` after `CREATE`, so writing
  no longer requires read privilege on the log table.

### Known limitations
- MySQL is not supported by the bulk helpers yet. `audited_bulk_create` records no rows,
  and `bulk_create(update_conflicts=True)` raises `NotImplementedError` rather than
  guess. Same applies to SQLite < 3.35. Signal-based auditing (`save`, `delete`) is
  unaffected on every backend.
- `bulk_create(ignore_conflicts=True)` logs skipped rows as inserts.
- Bulk deletes are not batched; fast delete is disabled project-wide.
