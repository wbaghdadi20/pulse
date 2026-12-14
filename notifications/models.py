"""Where an organization's alerts go, in its own schema (docs/adr/0046-destinations.md).

A webhook's and a Slack destination's URL are credentials: they are kept sealed in
`credentials_ciphertext`, and `config` holds only what may be shown.
"""

from typing import ClassVar

from django.db import models
from django.db.models import Q
from django.db.models.functions import Now

from core.encryption import EncryptedColumns

NAME_MAX_LENGTH = 100


class Scope(models.TextChoices):
    ORGANIZATION = "organization"
    PERSONAL = "personal"
    RESOURCE = "resource"


class DestinationType(models.TextChoices):
    WEBHOOK = "webhook"
    SLACK = "slack"
    EMAIL = "email"


class DestinationStatus(models.TextChoices):
    ACTIVE = "active"
    INACTIVE = "inactive"


class DestinationQuerySet(models.QuerySet["Destination"]):
    def alive(self) -> DestinationQuerySet:
        return self.filter(deleted_at__isnull=True)

    def deleted_restorable(self) -> DestinationQuerySet:
        """Deleted, and still restorable on the database's clock."""
        return self.filter(deleted_at__isnull=False, purge_after__gt=Now())

    def usable(self) -> DestinationQuerySet:
        return self.alive().filter(status=DestinationStatus.ACTIVE)


class Destination(models.Model):
    ENCRYPTED: ClassVar[EncryptedColumns] = EncryptedColumns(
        ciphertext="credentials_ciphertext", key_id="key_id"
    )

    scope = models.CharField(max_length=16, choices=Scope.choices)
    # A public.memberships id for a personal destination. No database constraint
    # across schemas (docs/adr/0026).
    membership_id = models.BigIntegerField(null=True, blank=True)
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    type = models.CharField(max_length=16, choices=DestinationType.choices)
    config = models.JSONField(default=dict)
    status = models.CharField(
        max_length=16,
        choices=DestinationStatus.choices,
        db_default=DestinationStatus.ACTIVE,
    )
    status_reason = models.CharField(max_length=32, blank=True, db_default="")
    credentials_ciphertext = models.BinaryField(null=True, blank=True)
    key_id = models.CharField(max_length=16, blank=True, db_default="")
    secret_created_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(db_default=Now())
    deleted_at = models.DateTimeField(null=True, blank=True)
    purge_after = models.DateTimeField(null=True, blank=True)

    objects = DestinationQuerySet.as_manager()

    class Meta:
        db_table = "destinations"
        constraints = [
            models.UniqueConstraint(
                fields=["name"],
                condition=Q(scope=Scope.ORGANIZATION, deleted_at__isnull=True),
                name="uq_destination_org_name",
            ),
            models.UniqueConstraint(
                fields=["membership_id", "name"],
                condition=Q(scope=Scope.PERSONAL, deleted_at__isnull=True),
                name="uq_destination_personal_name",
            ),
            models.CheckConstraint(
                condition=Q(scope=Scope.PERSONAL, membership_id__isnull=False)
                | (~Q(scope=Scope.PERSONAL) & Q(membership_id__isnull=True)),
                name="ck_destination_personal_membership",
            ),
            models.CheckConstraint(
                condition=Q(type__in=DestinationType.values),
                name="ck_destination_type",
            ),
            models.CheckConstraint(
                condition=Q(scope__in=Scope.values), name="ck_destination_scope"
            ),
            models.CheckConstraint(
                condition=Q(status__in=DestinationStatus.values),
                name="ck_destination_status",
            ),
            # Email has no credentials; every other type has a token and the id of
            # the key that sealed it.
            models.CheckConstraint(
                condition=Q(
                    type=DestinationType.EMAIL,
                    credentials_ciphertext__isnull=True,
                    key_id="",
                )
                | (
                    ~Q(type=DestinationType.EMAIL)
                    & Q(credentials_ciphertext__isnull=False)
                    & ~Q(key_id="")
                ),
                name="ck_destination_credentials",
            ),
            models.CheckConstraint(
                condition=Q(deleted_at__isnull=True, purge_after__isnull=True)
                | Q(deleted_at__isnull=False, purge_after__isnull=False),
                name="ck_destination_deleted",
            ),
            models.CheckConstraint(
                condition=~Q(name=""), name="ck_destination_name_not_blank"
            ),
        ]

    def __str__(self) -> str:
        return f"destination {self.pk} ({self.type})"
