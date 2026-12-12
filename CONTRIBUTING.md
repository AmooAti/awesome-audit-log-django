# Testing changes

Install dependencies with `poetry install`. For a quick check without Docker, run

```bash
poetry run pytest tests/unit
poetry run ruff check awesome_audit_log tests
poetry run ruff format --check awesome_audit_log tests
```

## Database tests

Use the disposable PostgreSQL and MySQL services from this repository. The
tests create databases, tables and restricted users. Compose keeps data in
memory and uses ports 5432 and 3306.

```bash
docker compose up -d --wait
poetry run pytest
docker compose down
```

While the services are running, select a suite with one of these commands.

```bash
poetry run pytest tests/integration/test_audit_postgres.py
poetry run pytest tests/integration/test_audit_mysql.py
poetry run pytest tests/integration/test_restricted_privileges.py
poetry run pytest tests/integration/test_table_creation.py
```

The first two suites each need only the named server. The last two need both.
Local runs report skipped modules when a required database is unreachable.
Use `CI=true poetry run pytest tests/integration` to make those failures fatal.

## CI coverage

The [test workflow](.github/workflows/test.yml) runs the SQLite unit suite on
all 19 supported Python and Django pairings. Five additional jobs run the full
integration suite, including restricted database roles and concurrent first
writes. Each matrix finishes even if one combination fails.

| Python | Django | PostgreSQL | MySQL |
| --- | --- | --- | --- |
| 3.10 | 5.0 | 14 | 8.0 |
| 3.12 | 5.1 | 16 | 8.0 |
| 3.13 | 5.2 | 18 | 8.4 |
| 3.14 | 6.0 | 17 | 8.4 |
| 3.15 | 6.1 | 15 | 8.4 |

Local Compose matches the Django 6.1 job. Python 3.10 skips one SQLite
parameter-limit test because it uses `sqlite3.Connection.setlimit()`.
