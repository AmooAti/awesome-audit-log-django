from django.conf import settings

DEFAULTS = {
    "ENABLED": True,
    "DATABASE_ALIAS": "default",
    # False reserves table creation and schema repairs for Django's migrate command.
    "AUTO_CREATE_TABLES": True,
    # PostgreSQL schema for audit tables (defaults to 'public')
    "PG_SCHEMA": None,
    # Enable async logging with Celery (requires Celery to be installed and configured)
    "ASYNC": False,
    # "all" or list like ["app_label.ModelA", "app.ModelB"]
    "AUDIT_MODELS": "all",
    # like AUDIT_MODELS but for opt-out, useful when AUDIT_MODELS set to all
    "NOT_AUDIT_MODELS": None,
    "CAPTURE_HTTP": True,
    # Capture context for management commands
    "CAPTURE_COMMANDS": True,
    # Capture context for Celery tasks
    "CAPTURE_CELERY": True,
    # set to False means if audit db is unavailable,
    # silently skip logging (with a warning) instead of raising
    "RAISE_ERROR_IF_DB_UNAVAILABLE": False,
    # if audit alias missing/unavailable, use 'default' intentionally,
    # this requires RAISE_ERROR_IF_DB_UNAVAILABLE is set to False
    "FALLBACK_TO_DEFAULT": False,
    # rows per chunk when the bulk helpers snapshot and refetch a large queryset.
    # None derives it from the backend's placeholder limit.
    "BULK_CHUNK_SIZE": None,
    # skip logging when Django reports raw=True (loaddata / fixture loading).
    # Fixture loading is not a user action.
    "DISABLE_ON_RAW_SAVE": True,
    # an audit write that fails after the audited transaction has committed is
    # logged with its traceback instead of being raised at the call site, so it
    # cannot cancel the application's own later on_commit() callbacks.
    "ON_COMMIT_ROBUST": True,
}


def get_audit_settings():
    return getattr(settings, "AWESOME_AUDIT_LOG", {})


def get_setting(key):
    return get_audit_settings().get(key, DEFAULTS[key])


def _matches_model_label(label: str, model_labels) -> bool:
    for model_label in model_labels or ():
        if isinstance(model_label, str):
            app_label, _, model_name = model_label.partition(".")
            if f"{app_label}.{model_name.lower()}" == label:
                return True
    return False


def model_is_selected(model) -> bool:
    if model._meta.app_label == "awesome_audit_log":
        return False
    label = model._meta.label_lower
    if _matches_model_label(label, get_setting("NOT_AUDIT_MODELS")):
        return False
    models_opt = get_setting("AUDIT_MODELS")
    return models_opt == "all" or _matches_model_label(label, models_opt)
