from decimal import Decimal

from django.db import models

from awesome_audit_log.bulk import AuditedBulkQuerySet


class Widget(models.Model):
    name = models.CharField(max_length=100)
    qty = models.IntegerField(default=0)

    objects = models.Manager()
    audited_objects = AuditedBulkQuerySet.as_manager()

    class Meta:
        db_table = "widget"


class ActiveOnlyManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(deleted=False)


class SoftDeleted(models.Model):
    """The shape that made ``_default_manager`` the wrong manager to snapshot from.

    ``objects`` is declared first, so it is ``_default_manager``, and it hides
    every soft-deleted row. ``_base_manager`` stays unfiltered, which is what the
    before-image has to be read through.
    """

    name = models.CharField(max_length=100, default="")
    qty = models.IntegerField(default=0)
    deleted = models.BooleanField(default=False)

    objects = ActiveOnlyManager()
    all_objects = models.Manager()

    class Meta:
        db_table = "soft_deleted"


class Category(models.Model):
    name = models.CharField(max_length=100)
    updated_at = models.DateTimeField(auto_now=True)


class UpsertWidget(models.Model):
    code = models.CharField(max_length=100, unique=True)
    qty = models.IntegerField(default=0)
    note = models.CharField(max_length=100, default="")

    class Meta:
        db_table = "upsert_widget"


class ScopedWidget(models.Model):
    scope = models.CharField(max_length=100)
    code = models.CharField(max_length=100)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["scope", "code"], name="unique_scoped_widget"
            )
        ]


class BlobRecord(models.Model):
    """A binary column, which is where the vendors disagree about return types.

    psycopg2 hands a ``bytea`` back as a ``memoryview``; psycopg3 and mysqlclient
    hand back ``bytes``. The before-image is read from the database and the
    after-image comes from memory, so a driver that changes the type across that
    boundary is exactly what would manufacture a change that never happened.
    """

    label = models.CharField(max_length=100, default="")
    data = models.BinaryField(null=True, blank=True, default=None)

    class Meta:
        db_table = "blob_record"


class Assignment(models.Model):
    label = models.CharField(max_length=100)
    category = models.ForeignKey(
        Category, null=True, blank=True, on_delete=models.CASCADE
    )

    class Meta:
        db_table = "assignment"


class Ledger(models.Model):
    """Covers the field types diff normalization has to get right.

    ``amount`` is a money column on purpose -- the scale is what has to survive,
    and float() does not preserve it. SQLite caps DecimalField at 15 significant
    digits, so anything wider is exercised against the serializer directly.
    """

    label = models.CharField(max_length=100, default="")
    amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    occurred_at = models.DateTimeField(null=True, blank=True)
    payload = models.JSONField(null=True, blank=True, default=None)
    attachment = models.FileField(upload_to="ledger/", blank=True, default="")

    objects = models.Manager()
    audited_objects = AuditedBulkQuerySet.as_manager()

    class Meta:
        db_table = "ledger"
