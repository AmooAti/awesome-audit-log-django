from datetime import datetime, timezone

from django.db import models
from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver

from awesome_audit_log.conf import get_setting
from awesome_audit_log.context import audit_is_disabled, get_request_ctx
from awesome_audit_log.db import (
    log_table_name,
    resolve_business_alias,
    run_after_commit,
)
from awesome_audit_log.tasks import (
    CELERY_AVAILABLE,
    insert_audit_log_async,
    insert_audit_log_sync,
    insert_audit_logs_async,
    insert_audit_logs_sync,
)
from awesome_audit_log.utils import (
    diff_dicts,
    dumps,
    has_unserializable,
    serialize_instance,
)


def _matches_model_label(label: str, model_labels) -> bool:
    for model_label in model_labels or ():
        if isinstance(model_label, str):
            app_label, _, model_name = model_label.partition(".")
            if f"{app_label}.{model_name.lower()}" == label:
                return True
    return False


def _should_audit_model(model: models.Model) -> bool:
    if model._meta.app_label == "awesome_audit_log":
        return False
    if not get_setting("ENABLED"):
        return False
    if audit_is_disabled():
        return False
    label = model._meta.label_lower
    if _matches_model_label(label, get_setting("NOT_AUDIT_MODELS")):
        return False
    models_opt = get_setting("AUDIT_MODELS")
    return models_opt == "all" or _matches_model_label(label, models_opt)


def _is_raw_fixture_load(raw: bool) -> bool:
    return bool(raw) and get_setting("DISABLE_ON_RAW_SAVE")


def _is_noop_update(
    action: str, changes: dict, before: dict | None, after: dict
) -> bool:
    """Whether this row would record nothing and can be dropped.

    Keyed off the action, not just dict emptiness: an insert has no ``before``
    and a delete has no ``after``, so their diffs are not evidence about whether
    anything happened. Both are events in their own right and are always
    recorded, including a create that took every default.

    A snapshot holding an unreadable field is not a no-op either -- the diff came
    out empty because the values are unknown, and dropping the row would turn a
    serialization failure into a missing row.

    ROADMAP P3's ``force_log`` slots in as an early ``return False`` here, so it
    stays a setting rather than a rewrite.
    """
    if action != "update" or changes:
        return False
    return not has_unserializable(before, after)


@receiver(pre_save)
def _audit_pre_save(sender, instance, using=None, raw=False, **kwargs):
    if not _should_audit_model(sender) or _is_raw_fixture_load(raw):
        return
    if instance.pk:
        # ``_base_manager``, not ``_default_manager``: the declared default is
        # routinely filtered -- soft delete, tenant scope, ``is_active`` -- and a
        # before-image it excludes comes back as DoesNotExist, which records the
        # update as though every field had come from nothing.
        #
        # ``.using(alias)`` for the same reason bulk.py resolves the write alias:
        # manager routing goes through ``db_for_read``, which under a
        # read/write split would snapshot a replica.
        alias = resolve_business_alias(sender, instance, using)
        try:
            old = sender._base_manager.using(alias).get(pk=instance.pk)
            instance.__audit_before = serialize_instance(old)
        except sender.DoesNotExist:
            instance.__audit_before = None
    else:
        instance.__audit_before = None


@receiver(post_save)
def _audit_post_save(sender, instance, created, using=None, raw=False, **kwargs):
    if not _should_audit_model(sender) or _is_raw_fixture_load(raw):
        return

    before = getattr(instance, "__audit_before", None)
    after = serialize_instance(instance)
    action = "insert" if created else "update"
    changes = diff_dicts(before, after)

    if _is_noop_update(action, changes, before, after):
        return

    payload = {
        "action": action,
        "object_pk": str(instance.pk),
        "before": dumps(before),
        "after": dumps(after),
        "changes": dumps(changes),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    payload = _complete_request_data(payload)

    _insert_audit_log(
        sender, payload, using=resolve_business_alias(sender, instance, using)
    )


@receiver(pre_delete)
def _audit_pre_delete(sender, instance, using=None, **kwargs):
    if not _should_audit_model(sender):
        return
    before = serialize_instance(instance)
    payload = {
        "action": "delete",
        "object_pk": str(instance.pk),
        "before": dumps(before),
        "after": dumps(None),
        "changes": dumps(
            {k: {"from": v, "to": None} for k, v in (before or {}).items()}
        ),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    payload = _complete_request_data(payload)

    _insert_audit_log(
        sender, payload, using=resolve_business_alias(sender, instance, using)
    )


def _insert_audit_log(
    sender: models.Model, payload: dict[str, str], *, using=None
) -> None:
    """
    Insert audit log either synchronously or asynchronously based on settings.

    Args:
        sender: Django model class
        payload: Audit log data dictionary
        using: alias the audited change was written on, not the audit alias
    """
    model_path = f"{sender._meta.app_label}.{sender._meta.model_name}"
    alias = resolve_business_alias(sender, using=using)

    if get_setting("ASYNC") and CELERY_AVAILABLE:
        # Deferred so a rolled-back change is never queued for logging.
        run_after_commit(
            lambda: insert_audit_log_async.delay(model_path, payload, using=alias),
            using=alias,
            target=f"{log_table_name(sender._meta.db_table, alias)} (enqueue)",
        )
    else:
        insert_audit_log_sync(sender, payload, using=alias)


def _insert_audit_logs(
    sender: models.Model, payloads: list[dict], *, using=None
) -> None:
    """Insert a batch of audit rows for one bulk operation in a single write."""
    if not payloads:
        return

    model_path = f"{sender._meta.app_label}.{sender._meta.model_name}"
    alias = resolve_business_alias(sender, using=using)

    if get_setting("ASYNC") and CELERY_AVAILABLE:
        run_after_commit(
            lambda: insert_audit_logs_async.delay(model_path, payloads, using=alias),
            using=alias,
            target=f"{log_table_name(sender._meta.db_table, alias)} (enqueue)",
        )
    else:
        insert_audit_logs_sync(sender, payloads, using=alias)


def _complete_request_data(payload: dict[str, str]):
    ctx = get_request_ctx()
    if ctx:
        payload.update(
            {
                "entry_point": ctx.entry_point,
                "route": ctx.route,
                "path": ctx.path,
                "method": ctx.method,
                "ip": ctx.ip,
                "user_id": ctx.user_id,
                "user_name": ctx.user_name,
                "user_agent": ctx.user_agent,
            }
        )
    return payload
