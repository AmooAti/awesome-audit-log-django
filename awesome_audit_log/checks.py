from collections.abc import Mapping
from difflib import get_close_matches

from django.apps import apps
from django.conf import settings
from django.core.checks import Error, Warning
from django.core.exceptions import ImproperlyConfigured
from django.db.utils import load_backend

from awesome_audit_log.conf import DEFAULTS, get_audit_settings


def _invalid_type(name, expected):
    return Error(f"{name} must be {expected}.", id="awesome_audit_log.E003")


def _check_model_labels(name, labels):
    if labels is None or (name == "AUDIT_MODELS" and labels == "all"):
        return []
    if not isinstance(labels, (list, tuple, set, frozenset)):
        expected = "a collection of model labels or None"
        if name == "AUDIT_MODELS":
            expected += ', or the string "all"'
        return [_invalid_type(name, expected)]

    messages = []
    for label in labels:
        if not isinstance(label, str):
            messages.append(_invalid_type(f"Each model label in {name}", "a string"))
            continue
        try:
            apps.get_model(label)
        except (LookupError, ValueError):
            messages.append(
                Error(
                    f"{name} names an unknown model {label!r}.",
                    hint="Use the app_label.ModelName of an installed model.",
                    id="awesome_audit_log.E004",
                )
            )
    return messages


def _check_database(config):
    messages = []
    alias = config["DATABASE_ALIAS"]
    fallback = config["FALLBACK_TO_DEFAULT"] is True
    raise_on_failure = config["RAISE_ERROR_IF_DB_UNAVAILABLE"] is True
    if fallback and raise_on_failure:
        messages.append(
            Warning(
                "FALLBACK_TO_DEFAULT is ignored when RAISE_ERROR_IF_DB_UNAVAILABLE is True.",
                hint="Set one of these settings to False to choose a failure policy.",
                id="awesome_audit_log.W001",
            )
        )

    schema = config["PG_SCHEMA"]
    if schema is not None and not isinstance(schema, str):
        messages.append(_invalid_type("PG_SCHEMA", "a string or None"))

    if not isinstance(alias, str) or not alias:
        messages.append(_invalid_type("DATABASE_ALIAS", "a non-empty string"))
        return messages
    if alias not in settings.DATABASES:
        if fallback and not raise_on_failure and "default" in settings.DATABASES:
            messages.append(
                Warning(
                    f"The audit database alias {alias!r} is absent from DATABASES. Audit writes use 'default'.",
                    hint="Set DATABASE_ALIAS to the intended configured alias.",
                    id="awesome_audit_log.W004",
                )
            )
            alias = "default"
        else:
            messages.append(
                Error(
                    f"The audit database alias {alias!r} is absent from DATABASES.",
                    hint="Set DATABASE_ALIAS to an alias defined in DATABASES.",
                    id="awesome_audit_log.E002",
                )
            )
            return messages

    if isinstance(schema, str) and schema:
        engine = settings.DATABASES[alias].get("ENGINE") or "django.db.backends.dummy"
        try:
            vendor = load_backend(engine).DatabaseWrapper.vendor
        except ImproperlyConfigured:
            # Django reports invalid engines and missing database drivers itself.
            return messages
        if vendor != "postgresql":
            messages.append(
                Warning(
                    f"PG_SCHEMA is ignored because the audit database {alias!r} isn't PostgreSQL.",
                    hint="Clear PG_SCHEMA or select a PostgreSQL DATABASE_ALIAS.",
                    id="awesome_audit_log.W003",
                )
            )
    return messages


def check_audit_settings(app_configs, **kwargs):
    configured = get_audit_settings()
    if not isinstance(configured, Mapping):
        return [
            _invalid_type("AWESOME_AUDIT_LOG", "a mapping of setting names to values")
        ]

    messages = []
    for name in configured:
        if name in DEFAULTS:
            continue
        matches = (
            get_close_matches(name, DEFAULTS, n=1) if isinstance(name, str) else []
        )
        hint = (
            f"Did you mean {matches[0]!r}?"
            if matches
            else "Use a documented setting name."
        )
        messages.append(
            Error(
                f"Unknown AWESOME_AUDIT_LOG setting {name!r}.",
                hint=hint,
                id="awesome_audit_log.E001",
            )
        )

    config = {**DEFAULTS, **configured}
    for name, default in DEFAULTS.items():
        if isinstance(default, bool) and not isinstance(config[name], bool):
            messages.append(_invalid_type(name, "True or False"))

    chunk_size = config["BULK_CHUNK_SIZE"]
    if chunk_size is not None and (type(chunk_size) is not int or chunk_size < 1):
        messages.append(_invalid_type("BULK_CHUNK_SIZE", "a positive integer or None"))

    for name in ("AUDIT_MODELS", "NOT_AUDIT_MODELS"):
        messages.extend(_check_model_labels(name, config[name]))
    messages.extend(_check_database(config))

    if config["ASYNC"] is True:
        from awesome_audit_log.tasks import CELERY_AVAILABLE

        if not CELERY_AVAILABLE:
            messages.append(
                Warning(
                    "ASYNC is enabled but Celery is unavailable. Audit writes run synchronously.",
                    hint="Install Celery or set ASYNC to False.",
                    id="awesome_audit_log.W002",
                )
            )
    return messages
