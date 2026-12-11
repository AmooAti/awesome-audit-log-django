"""
Celery tasks for async audit logging.
"""

import logging
from typing import Any

from django.apps import apps
from django.db import models

logger = logging.getLogger(__name__)

try:
    from celery import shared_task  # type: ignore

    CELERY_AVAILABLE = True
except ImportError:
    CELERY_AVAILABLE = False

    # Create a dummy decorator for when Celery is not available
    def shared_task(*args, **kwargs):
        def decorator(func):
            return func

        return decorator


@shared_task(bind=True, max_retries=3)
def insert_audit_log_async(self, model_path: str, payload: dict[str, Any]) -> None:
    """
    Async task to insert audit log entry.

    Args:
        model_path: Full model path (e.g., 'app_label.ModelName')
        payload: Audit log data dictionary
    """
    try:
        # Get the model class from the path
        app_label, model_name = model_path.split(".")
        model_class = apps.get_model(app_label, model_name)

        # Import here to avoid circular imports
        from awesome_audit_log.db import AuditDatabaseManager

        audit_manager = AuditDatabaseManager()
        # robust=False: retrying is better error handling than a log line, and the
        # audited transaction committed in another process, so there are no
        # application on_commit() callbacks here for a failure to cancel.
        audit_manager.insert_log_row(model_class, payload, robust=False)

        logger.debug(f"Successfully inserted audit log for {model_path}")

    except Exception as exc:
        logger.error(f"Failed to insert audit log for {model_path}: {exc}")
        # Retry the task with exponential backoff
        raise self.retry(countdown=60 * (2**self.request.retries), exc=exc)


def insert_audit_log_sync(
    model: models.Model, payload: dict[str, Any], *, using=None
) -> None:
    """
    Synchronous audit log insertion (fallback when Celery is not available).

    Args:
        model: Django model instance
        payload: Audit log data dictionary
        using: alias the audited change was written on, not the audit alias
    """
    from awesome_audit_log.db import AuditDatabaseManager

    audit_manager = AuditDatabaseManager()
    audit_manager.insert_log_row(model, payload, using=using)


@shared_task(bind=True, max_retries=3)
def insert_audit_logs_async(
    self, model_path: str, payloads: list[dict[str, Any]]
) -> None:
    """Async task to insert a batch of audit log entries in one round-trip."""
    try:
        app_label, model_name = model_path.split(".")
        model_class = apps.get_model(app_label, model_name)

        from awesome_audit_log.db import AuditDatabaseManager

        # robust=False for the same reason as insert_audit_log_async().
        AuditDatabaseManager().insert_log_rows(model_class, payloads, robust=False)

        logger.debug(
            f"Successfully inserted {len(payloads)} audit logs for {model_path}"
        )

    except Exception as exc:
        logger.error(f"Failed to insert audit logs for {model_path}: {exc}")
        raise self.retry(countdown=60 * (2**self.request.retries), exc=exc)


def insert_audit_logs_sync(
    model: models.Model, payloads: list[dict[str, Any]], *, using=None
) -> None:
    """Synchronous batch audit insertion (fallback when Celery is unavailable).

    ``using`` is the alias the audited change was written on, not the audit alias.
    """
    from awesome_audit_log.db import AuditDatabaseManager

    AuditDatabaseManager().insert_log_rows(model, payloads, using=using)
