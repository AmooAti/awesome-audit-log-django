"""
Celery tasks for async audit logging.
"""

import logging
from typing import Any

from django.apps import apps
from django.db import DEFAULT_DB_ALIAS, models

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


def _write_committed(task, model_path, payloads, using):
    from awesome_audit_log.db import AuditDatabaseManager

    try:
        model = apps.get_model(model_path)
        AuditDatabaseManager().insert_committed_log_rows(model, payloads, using=using)
        logger.debug(
            "Inserted %d audit logs for %s on %s", len(payloads), model_path, using
        )
    except Exception as exc:
        logger.error(
            "Failed to insert audit logs for %s on %s: %s", model_path, using, exc
        )
        raise task.retry(countdown=60 * (2**task.request.retries), exc=exc)


# Messages queued before source isolation have no alias and keep the legacy table.
@shared_task(bind=True, max_retries=3)
def insert_audit_log_async(
    self, model_path: str, payload: dict[str, Any], *, using: str = DEFAULT_DB_ALIAS
) -> None:
    _write_committed(self, model_path, [payload], using)


@shared_task(bind=True, max_retries=3)
def insert_audit_logs_async(
    self,
    model_path: str,
    payloads: list[dict[str, Any]],
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> None:
    _write_committed(self, model_path, payloads, using)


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


def insert_audit_logs_sync(
    model: models.Model, payloads: list[dict[str, Any]], *, using=None
) -> None:
    """Synchronous batch audit insertion (fallback when Celery is unavailable).

    ``using`` is the alias the audited change was written on, not the audit alias.
    """
    from awesome_audit_log.db import AuditDatabaseManager

    AuditDatabaseManager().insert_log_rows(model, payloads, using=using)
