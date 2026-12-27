"""Where an organization's alerts go (docs/adr/0046-destinations.md), and what is
sent there (docs/adr/0054-delivery-per-destination.md), in its own schema.

A webhook's and a Slack destination's URL are credentials: they are kept sealed in
`credentials_ciphertext`, and `config` holds only what may be shown.
"""

import uuid
from typing import ClassVar

from django.db import models
from django.db.models import F, Q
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


class Observed(models.TextChoices):
    """What a destination's last attempt or ping came to."""

    OK = "ok"
    FAILED = "failed"


class Health(models.TextChoices):
    """A destination's health as answered, from its last outcome."""

    WORKING = "working"
    FAILING = "failing"
    UNTESTED = "untested"


class DestinationQuerySet(models.QuerySet["Destination"]):
    def alive(self) -> DestinationQuerySet:
        return self.filter(deleted_at__isnull=True)

    def deleted_restorable(self) -> DestinationQuerySet:
        """Deleted, still restorable on the database's clock, and not emptied: a
        restore whose statement began before purge_after reads a row the purge
        emptied meanwhile against that earlier clock."""
        return self.filter(
            deleted_at__isnull=False, purge_after__gt=Now(), purged_at__isnull=True
        )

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
    # True: a trigger gives it a route without filters (docs/adr/0070). Every insert
    # that leaves it out does, the previous release's included.
    needs_route = models.BooleanField(db_default=True, editable=False)
    # Emptied by the purge: no secret or configuration left, kept as a name for
    # the deliveries that still name it (docs/adr/0059).
    purged_at = models.DateTimeField(null=True, blank=True)
    # The last test sent to it (docs/adr/0063). The error is a code or a status.
    last_ping_at = models.DateTimeField(null=True, blank=True)
    last_ping_status_code = models.SmallIntegerField(null=True, blank=True)
    last_ping_ms = models.IntegerField(null=True, blank=True)
    last_ping_error = models.CharField(max_length=255, blank=True, db_default="")
    # Its health: what the last attempt or ping saw, when, and since when it has
    # been so.
    last_outcome = models.CharField(
        max_length=16, choices=Observed.choices, blank=True, db_default=""
    )
    last_outcome_at = models.DateTimeField(null=True, blank=True)
    last_outcome_reason = models.CharField(max_length=64, blank=True, db_default="")
    health_since = models.DateTimeField(null=True, blank=True)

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
            # the key that sealed it, until the purge empties it.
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
                )
                | Q(
                    purged_at__isnull=False,
                    credentials_ciphertext__isnull=True,
                    key_id="",
                ),
                name="ck_destination_credentials",
            ),
            models.CheckConstraint(
                condition=Q(purged_at__isnull=True) | Q(deleted_at__isnull=False),
                name="ck_destination_purged",
            ),
            models.CheckConstraint(
                condition=Q(deleted_at__isnull=True, purge_after__isnull=True)
                | Q(deleted_at__isnull=False, purge_after__isnull=False),
                name="ck_destination_deleted",
            ),
            models.CheckConstraint(
                condition=~Q(name=""), name="ck_destination_name_not_blank"
            ),
            # Untested has no time; an outcome has its time and the start of its state.
            models.CheckConstraint(
                condition=Q(
                    last_outcome="",
                    last_outcome_at__isnull=True,
                    health_since__isnull=True,
                )
                | Q(
                    last_outcome__in=Observed.values,
                    last_outcome_at__isnull=False,
                    health_since__isnull=False,
                ),
                name="ck_destination_health",
            ),
        ]

    def __str__(self) -> str:
        return f"destination {self.pk} ({self.type})"

    @property
    def usable(self) -> bool:
        """Of one row, what DestinationQuerySet.usable() asks of many."""
        return self.deleted_at is None and self.status == DestinationStatus.ACTIVE


# --- what is sent, and each try (docs/adr/0054) ----------------------------------


class Reason(models.TextChoices):
    """Why a delivery ended without being sent: a code, never the receiver's words."""

    RECEIVER_REFUSED = "receiver_refused"
    RECEIVER_AUTH_REFUSED = "receiver_auth_refused"
    REDIRECT_REFUSED = "redirect_refused"
    SLACK_REJECTED = "slack_rejected"
    EMAIL_REJECTED = "email_rejected"
    BLOCKED_ADDRESS = "blocked_address"
    CANNOT_DECRYPT = "cannot_decrypt"
    # A fault in Pulse while sending; its log line names the exception's type.
    SEND_FAILED = "send_failed"
    RETRY_WINDOW_ENDED = "retry_window_ended"
    RATE_LIMITED = "rate_limited"
    NOT_SENT_IN_TIME = "not_sent_in_time"
    DESTINATION_DELETED = "destination_deleted"
    DESTINATION_INACTIVE = "destination_inactive"
    MONITOR_DELETED = "monitor_deleted"
    ORGANIZATION_WAS_DELETED = "organization_was_deleted"


class NoFallback(models.TextChoices):
    """Why a decided fallback told nobody (docs/adr/0070)."""

    NO_MATCHING_ROUTE = "no_matching_route"  # nor does one that matched still stand
    DESTINATION_NOT_USABLE = "destination_not_usable"
    TOO_OLD = "too_old"  # past the age limit of any delivery


class Notification(models.Model):
    """One event to announce, as its producer built it."""

    # The event_id of every delivery of it.
    public_id = models.UUIDField(default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=64)
    payload = models.JSONField()
    dedup_key = models.CharField(max_length=128)
    # The notifications of one ordering key go to a destination in `sequence` order;
    # the one with `closes` is the last.
    ordering_key = models.CharField(max_length=128)
    sequence = models.SmallIntegerField()
    closes = models.BooleanField()
    group_key = models.CharField(max_length=128, blank=True)
    occurred_at = models.DateTimeField()
    created_at = models.DateTimeField(db_default=Now())
    # When its monitor's purge stripped it (docs/adr/0059): never sent again.
    content_purged_at = models.DateTimeField(null=True, blank=True)
    # When its fallback was decided, once, whether or not there was somebody to tell
    # (docs/adr/0070).
    fallback_at = models.DateTimeField(null=True, blank=True)
    # Why it told nobody; blank otherwise.
    fallback_reason = models.CharField(
        max_length=32, choices=NoFallback.choices, blank=True, db_default=""
    )

    class Meta:
        db_table = "notifications"
        constraints = [
            models.UniqueConstraint(
                fields=["public_id"], name="uq_notification_public_id"
            ),
            models.UniqueConstraint(
                fields=["dedup_key"], name="uq_notification_dedup_key"
            ),
            models.CheckConstraint(
                condition=Q(sequence__gte=1), name="ck_notification_sequence_positive"
            ),
            models.CheckConstraint(
                condition=Q(content_purged_at__isnull=True) | Q(payload={}),
                name="ck_notification_content_purged",
            ),
            models.CheckConstraint(
                condition=Q(fallback_reason="")
                | Q(
                    fallback_reason__in=NoFallback.values,
                    fallback_at__isnull=False,
                ),
                name="ck_notification_fallback_reason",
            ),
        ]
        indexes = [
            models.Index(fields=["group_key"], name="ix_notification_group_key"),
            models.Index(fields=["ordering_key"], name="ix_notification_ordering_key"),
        ]

    def __str__(self) -> str:
        return f"notification {self.pk} ({self.kind})"


class DeliveryStatus(models.TextChoices):
    PENDING = "pending"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    EXPIRED = "expired"
    SKIPPED = "skipped"


ENDED = (
    DeliveryStatus.SENT,
    DeliveryStatus.FAILED,
    DeliveryStatus.EXPIRED,
    DeliveryStatus.SKIPPED,
)
NOT_SENT = (DeliveryStatus.FAILED, DeliveryStatus.EXPIRED, DeliveryStatus.SKIPPED)
WAITING = (DeliveryStatus.PENDING, DeliveryStatus.SENDING)


class Delivery(models.Model):
    """One notification to one destination. A worker sends it while it holds the
    lease; every try is a DeliveryAttempt."""

    # The delivery_id, sent as `webhook-id` on every attempt.
    public_id = models.UUIDField(default=uuid.uuid4, editable=False)
    notification = models.ForeignKey(
        Notification, on_delete=models.CASCADE, related_name="deliveries"
    )
    # Soft deletion keeps the destination's row, and so does the purge while a
    # delivery names it (docs/adr/0059).
    destination = models.ForeignKey(
        Destination, on_delete=models.PROTECT, related_name="deliveries"
    )
    ordering_key = models.CharField(max_length=128)
    sequence = models.SmallIntegerField()
    status = models.CharField(
        max_length=16, choices=DeliveryStatus.choices, db_default=DeliveryStatus.PENDING
    )
    reason = models.CharField(
        max_length=64, choices=Reason.choices, blank=True, db_default=""
    )
    attempts = models.SmallIntegerField(db_default=0)
    cycle_attempts = models.SmallIntegerField(db_default=0)
    # The retry window counts from the cycle's first attempt.
    cycle_started_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField()
    lease_token = models.UUIDField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    # PULSE_DELIVERY_MAX_AGE_HOURS count from here.
    age_from = models.DateTimeField()
    last_status_code = models.SmallIntegerField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True, db_default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    # Its destination is told only because the others were not (docs/adr/0070).
    fallback = models.BooleanField(db_default=False)
    created_at = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "deliveries"
        constraints = [
            models.UniqueConstraint(fields=["public_id"], name="uq_delivery_public_id"),
            models.UniqueConstraint(
                fields=["notification", "destination"],
                name="uq_delivery_notification_destination",
            ),
            models.CheckConstraint(
                condition=Q(status__in=DeliveryStatus.values), name="ck_delivery_status"
            ),
            models.CheckConstraint(
                condition=(
                    Q(lease_token__isnull=True, lease_expires_at__isnull=True)
                    | Q(lease_token__isnull=False, lease_expires_at__isnull=False)
                )
                & (~Q(status=DeliveryStatus.SENDING) | Q(lease_token__isnull=False)),
                name="ck_delivery_lease",
            ),
            models.CheckConstraint(
                condition=Q(status=DeliveryStatus.SENT, sent_at__isnull=False)
                | (~Q(status=DeliveryStatus.SENT) & Q(sent_at__isnull=True)),
                name="ck_delivery_sent",
            ),
            # Every delivery that ends unsent says why.
            models.CheckConstraint(
                condition=~Q(status__in=NOT_SENT) | ~Q(reason=""),
                name="ck_delivery_reason",
            ),
            models.CheckConstraint(
                condition=Q(reason="") | Q(reason__in=Reason.values),
                name="ck_delivery_reason_code",
            ),
        ]
        indexes = [
            models.Index(
                fields=["next_attempt_at"],
                condition=Q(status__in=WAITING),
                name="ix_delivery_due",
            ),
            models.Index(
                fields=["age_from"],
                condition=Q(status=DeliveryStatus.PENDING),
                name="ix_delivery_age",
            ),
            models.Index(
                fields=["destination", "ordering_key", "sequence"],
                name="ix_delivery_destination_order",
            ),
            models.Index(
                F("destination"), F("id").desc(), name="ix_delivery_destination_recent"
            ),
            models.Index(
                fields=["destination"],
                condition=Q(status=DeliveryStatus.SENDING),
                name="ix_delivery_sending",
            ),
            # The delivery log's: what was not sent, newest first, and a time window.
            models.Index(
                F("id").desc(),
                condition=Q(status__in=NOT_SENT),
                name="ix_delivery_not_sent",
            ),
            models.Index(fields=["created_at"], name="ix_delivery_created"),
        ]

    def __str__(self) -> str:
        return f"delivery {self.pk} ({self.status})"


class AttemptOutcome(models.TextChoices):
    SENT = "sent"
    REJECTED = "rejected"  # an answer that refuses
    ERROR = "error"  # no answer
    BLOCKED = "blocked"  # the address may not be reached; nothing sent
    LEASE_LOST = "lease_lost"  # the worker never recorded it


class DeliveryAttempt(models.Model):
    """Inserted when the delivery is claimed, its result written once."""

    delivery = models.ForeignKey(
        Delivery, on_delete=models.CASCADE, related_name="attempt_rows"
    )
    number = models.SmallIntegerField()
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(  # noqa: DJ001
        max_length=16, choices=AttemptOutcome.choices, null=True, blank=True
    )
    # An HTTP status, or the SMTP reply code.
    status_code = models.SmallIntegerField(null=True, blank=True)
    duration_ms = models.IntegerField(null=True, blank=True)
    error = models.CharField(max_length=255, blank=True, db_default="")
    target_shown = models.CharField(max_length=2048, blank=True, db_default="")

    class Meta:
        db_table = "delivery_attempts"
        constraints = [
            models.UniqueConstraint(
                fields=["delivery", "number"], name="uq_attempt_delivery_number"
            ),
            models.CheckConstraint(
                condition=Q(outcome__isnull=True)
                | Q(outcome__in=AttemptOutcome.values),
                name="ck_attempt_outcome",
            ),
            models.CheckConstraint(
                condition=Q(finished_at__isnull=True, outcome__isnull=True)
                | Q(finished_at__isnull=False, outcome__isnull=False),
                name="ck_attempt_finished",
            ),
        ]
        indexes = [
            models.Index(fields=["started_at"], name="ix_attempt_started_at"),
        ]

    def __str__(self) -> str:
        return f"attempt {self.number} of delivery {self.delivery_id}"
