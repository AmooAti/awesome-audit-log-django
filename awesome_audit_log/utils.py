import base64
import datetime as dt
import decimal
import json
import logging
from typing import Any

from django.conf import settings
from django.db import models
from django.utils import timezone

logger = logging.getLogger(__name__)

# Reported once per class, not once per save.
_UNSTABLE_TYPES_WARNED = set()

# What _to_primitive() already knows how to store. get_prep_value() is only worth
# taking when it lands on one of these; otherwise it has told us nothing new.
_STORABLE = (
    str,
    int,
    float,
    bool,
    dt.date,
    dt.time,
    decimal.Decimal,
    dict,
    list,
    bytes,
    bytearray,
    memoryview,
)


def _to_primitive(value: Any, field: Any = None, instance: Any = None) -> Any:
    """Storage form -- what lands in ``before``/``after``."""
    if value is None:
        return None
    value = _coerce_via_field(value, field)
    if isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, dt.datetime):
        return _datetime_to_primitive(value)
    if isinstance(value, dt.date | dt.time):
        # Neither carries a timezone, so there is nothing to normalize.
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return _decimal_to_primitive(value, field)
    if isinstance(value, dict | list):
        # Kept as a structure. dumps() encodes it as real JSON, and comparing
        # structures beats comparing their repr().
        return value
    if isinstance(value, bytes | bytearray | memoryview):
        # memoryview -- what psycopg hands back for bytea -- has no stable repr.
        return base64.b64encode(bytes(value)).decode("ascii")
    return _unknown_to_primitive(value, field, instance)


def _coerce_via_field(value: Any, field: Any) -> Any:
    if isinstance(field, models.DecimalField):
        if isinstance(value, str | int | float) and not isinstance(value, bool):
            return _try_to_python(field, value)
    elif isinstance(value, str) and isinstance(
        field, models.DateField | models.TimeField
    ):
        return _try_to_python(field, value)
    return value


def _try_to_python(field: Any, value: Any) -> Any:
    try:
        return field.to_python(value)
    except Exception:
        return value


def _datetime_to_primitive(value: dt.datetime) -> str:
    if settings.USE_TZ and timezone.is_aware(value):
        value = value.astimezone(dt.timezone.utc)
    return value.isoformat()


def _decimal_to_primitive(value: decimal.Decimal, field: Any) -> str:
    places = getattr(field, "decimal_places", None)
    if places is not None:
        try:
            return str(value.quantize(decimal.Decimal(1).scaleb(-places)))
        except (decimal.InvalidOperation, ValueError, OverflowError):
            pass
    return str(_normalized_decimal(value))


def _normalized_decimal(value: decimal.Decimal) -> decimal.Decimal:
    if not value.is_finite():
        return value
    value = value.normalize()
    exponent = value.as_tuple().exponent
    if isinstance(exponent, int) and exponent > 0:
        value = value.quantize(decimal.Decimal(1))
    return value


def _unknown_to_primitive(value: Any, field: Any, instance: Any) -> Any:
    if field is not None:
        try:
            prepped = field.get_prep_value(value)
        except Exception:
            prepped = value
        if prepped is not value and isinstance(prepped, _STORABLE):
            return _to_primitive(prepped, field)
        custom = type(field).value_to_string is not models.Field.value_to_string
        if custom and instance is not None:
            try:
                return field.value_to_string(instance)
            except Exception:
                pass

    cls = type(value)
    if cls.__str__ is not object.__str__ or cls.__repr__ is not object.__repr__:
        return str(value)
    _warn_unstable(cls)
    return f"<{cls.__module__}.{cls.__qualname__}>"


def _warn_unstable(cls: type) -> None:
    if cls in _UNSTABLE_TYPES_WARNED:
        return
    _UNSTABLE_TYPES_WARNED.add(cls)
    logger.warning(
        "%s.%s has no stable string form -- str() on it would include its memory "
        "address -- so it is audited as a placeholder and changes to it cannot be "
        "detected. Give the type a __str__/__repr__, or the field a "
        "get_prep_value()/value_to_string().",
        cls.__module__,
        cls.__qualname__,
    )


class Unserializable:
    """Stands in for a field whose value could not be serialized.

    Deliberately not ``None``. A failure recorded as null is indistinguishable
    from a field genuinely set to NULL, and against a previous real value it
    manufactures a change to null that never happened -- a log that is
    confidently wrong rather than merely incomplete.

    It carries no field value, so it is not a comparison form either: what the
    field held is *unknown*, and diff_dicts() reports unknown as neither changed
    nor unchanged. dumps() renders it through ``default=str``, so the stored row
    says so in plain text.
    """

    __slots__ = ("reason",)

    def __init__(self, reason: str):
        self.reason = reason

    def __str__(self):
        return f"<unserializable: {self.reason}>"

    def __repr__(self):
        return f"Unserializable({self.reason!r})"

    def __eq__(self, other):
        # Two unknowns are not a change either way; the diff skips them outright.
        return isinstance(other, Unserializable)

    def __hash__(self):
        return hash(Unserializable)


def has_unserializable(*snapshots: dict | None) -> bool:
    """Whether any snapshot holds a field that could not be read.

    A row carrying one is worth writing even when its diff came out empty: the
    diff is empty because the values are unknown, not because nothing changed.
    """
    return any(
        isinstance(value, Unserializable)
        for snapshot in snapshots
        if snapshot
        for value in snapshot.values()
    )


def _canonical(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_canonical(v) for v in value]
    return value


def serialize_instance(instance: models.Model) -> dict:
    """Serialize concrete fields of a model instance to a JSON-serializable dict."""
    data = {}
    for field in instance._meta.fields:
        if getattr(field, "concrete", False) and not getattr(
            field, "many_to_many", False
        ):
            name = field.attname if hasattr(field, "attname") else field.name
            try:
                data[name] = _to_primitive(getattr(instance, name), field, instance)
            except Exception as exc:
                data[name] = _unserializable(instance, name, exc)
    return data


def _unserializable(instance: models.Model, name: str, exc: Exception):
    # Loud, and once per occurrence: this is a hole in the audit trail for one
    # field of one row, and the pk is the only thing that makes it findable
    # afterwards.
    logger.error(
        "%s(pk=%r).%s could not be serialized for the audit log; it is recorded "
        "as unreadable rather than as NULL, and is excluded from the diff.",
        instance._meta.label,
        instance.pk,
        name,
        exc_info=True,
    )
    return Unserializable(f"{type(exc).__name__}: {exc}")


def diff_dicts(before: dict | None, after: dict | None) -> dict:
    before = before or {}
    after = after or {}
    changes = {}
    keys = set(before.keys()) | set(after.keys())
    for k in keys:
        old = before.get(k)
        new = after.get(k)
        if isinstance(old, Unserializable) or isinstance(new, Unserializable):
            # Unknown on either side. Reporting a change would invent one, and
            # reporting no change would claim the value held still; both are
            # assertions the serializer is in no position to make. The row still
            # carries the marker in ``before``/``after``.
            continue
        # Compared canonically, reported as stored.
        if _canonical(old) != _canonical(new):
            changes[k] = {"from": old, "to": new}
    return changes


def dumps(obj) -> str:
    try:
        return json.dumps(
            obj,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            default=str,
        )
    except TypeError:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
