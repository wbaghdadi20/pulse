"""An organization's destinations: listing, making, changing, deleting and restoring
them. A URL is judged, and a sealed one opened, before any
transaction: a lookup is slow, and no row lock waits on it. Names are decided by
uq_destination_org_name. Why, and what is never kept in clear: docs/adr/0046.

And notifying them: `notify` and `notify_ending`, inside the producer's transaction;
the deliveries are sent after it commits (docs/adr/0054)."""

import logging
import uuid
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import BooleanField, ExpressionWrapper, Q, QuerySet

from accounts.errors import ReauthRequired
from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import database_clock, violated_constraint
from core.encryption import CannotDecrypt
from orgs import members, policy
from orgs.limits import require_below
from orgs.models import Organization
from orgs.policy import Action, Actor
from orgs.tenancy import on_commit

from . import deliveries, ping
from . import secrets as destination_secrets
from .errors import (
    CredentialsUnreadable,
    DestinationInUse,
    DestinationNameTaken,
    DestinationNotFound,
    OpenIncidents,
    TypeCannotChange,
)
from .models import (
    Delivery,
    DeliveryStatus,
    Destination,
    DestinationStatus,
    DestinationType,
    Notification,
    Reason,
    Scope,
)
from .router import Backups, router
from .strategies import STRATEGIES

log = logging.getLogger(__name__)

# What an audit entry keeps of a destination: `config` is what may be shown, never
# the sealed credentials or their key id.
AUDITED_FIELDS = ("name", "type", "status", "config")


@dataclass(frozen=True)
class Created:
    destination: Destination
    # A webhook's signing secret: in this answer only. None for the other types.
    secret: str | None


def _alive() -> QuerySet[Destination]:
    return Destination.objects.alive().filter(scope=Scope.ORGANIZATION)


def _restorable() -> QuerySet[Destination]:
    return Destination.objects.deleted_restorable().filter(scope=Scope.ORGANIZATION)


def _shown(found: QuerySet[Destination]) -> QuerySet[Destination]:
    """Each with `routed`: whether an enabled route sends it alerts."""
    return found.annotate(
        routed=ExpressionWrapper(
            Q(pk__in=router().destinations_routed()), output_field=BooleanField()
        )
    )


def list_destinations() -> QuerySet[Destination]:
    return _shown(_alive()).order_by("id")


def list_deleted() -> QuerySet[Destination]:
    """The deleted ones that can still be restored."""
    return _shown(_restorable()).order_by("id")


def destination_by_id(pk: int) -> Destination:
    found = _shown(_alive()).filter(pk=pk).first()
    if found is None:
        raise DestinationNotFound(pk)
    return found


def create_destination(actor: Actor, data: Mapping[str, Any]) -> Created:
    """`data` holds `name`, `type` and the type's fields. The organization's lock
    makes the count hold and decides which destination is its first, the one that
    gets a route without filters (docs/adr/0070)."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    checked = STRATEGIES[data["type"]].validate(data, None)
    destination = Destination(
        scope=Scope.ORGANIZATION,
        name=data["name"],
        type=data["type"],
        config=checked.config,
        # Its route is made below, not by the trigger for the previous release.
        needs_route=False,
    )
    if checked.credentials is not None:
        destination_secrets.seal_credentials(destination, checked.credentials)
    with transaction.atomic():
        org, actor = _in_turn(actor)
        others = _alive().count()
        require_below(org, "max_organization_destinations", others)
        if destination.type == DestinationType.WEBHOOK:
            destination.secret_created_at = database_clock()
        with _name_taken_as_conflict(destination.name):
            destination.save(force_insert=True)
        destination.refresh_from_db()
        audit.record(
            actor,
            Audited.DESTINATION_CREATED,
            Target.destination(destination),
            after=_audited(destination),
        )
        router().destination_created(actor, destination, first=others == 0)
        _log_after_commit("destination_created", destination)
        ping.queue_ping(destination, actor)
        made = destination_by_id(destination.pk)
    return Created(made, checked.secret)


def change_destination(
    actor: Actor,
    pk: int,
    data: Mapping[str, Any],
    *,
    recent_password: bool,
    confirm: bool = False,
) -> None:
    """`data` holds any of `name`, `status` and the type's field. A new URL or
    address, after it is judged, and switching an inactive one back on ask for a
    recent password: each adds a live receiver. A new URL or address also asks for
    `confirm` while the destination has open incidents. A webhook keeps its secret.
    Switched off, its pending deliveries are skipped."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    current = destination_by_id(pk)
    if "type" in data:
        raise TypeCannotChange()
    strategy = STRATEGIES[current.type]
    target_changes = {field: data[field] for field in strategy.fields if field in data}
    checked = None
    if target_changes:
        previous = None
        if strategy.keeps_previous:
            try:
                previous = destination_secrets.credentials_of(current)
            except CannotDecrypt as exc:
                raise CredentialsUnreadable(pk) from exc
        checked = strategy.validate(target_changes, previous)
    switched_on = (
        data.get("status") == DestinationStatus.ACTIVE
        and current.status == DestinationStatus.INACTIVE
    )
    if (target_changes or switched_on) and not recent_password:
        raise ReauthRequired()
    # A new address alone leaves every route as it is.
    switched_off = data.get("status") == DestinationStatus.INACTIVE
    uncovered = (
        router().uncovered_without(pk)
        if target_changes and switched_off and not confirm
        else 0
    )
    with transaction.atomic():
        row = _locked(_alive(), pk)
        if (
            data.get("status") == DestinationStatus.ACTIVE
            and row.status == DestinationStatus.INACTIVE
            and not recent_password
        ):
            raise ReauthRequired()
        before = _audited(row)
        for field in ("name", "status"):
            if field in data:
                setattr(row, field, data[field])
        resealed = checked is not None and (
            checked.config != before["config"]
            or checked.credentials != _opened_or_none(row)
        )
        if checked is not None and resealed:
            row.config = checked.config
            if checked.credentials is not None:
                destination_secrets.seal_credentials(row, checked.credentials)
        after = _audited(row)
        if after == before and not resealed:
            return
        if resealed and not confirm:
            _refuse_while_open(row, uncovered)
        with _name_taken_as_conflict(row.name):
            row.save(
                update_fields=[
                    "name",
                    "status",
                    "config",
                    "credentials_ciphertext",
                    "key_id",
                ]
            )
        audit.record(
            actor,
            Audited.DESTINATION_UPDATED,
            Target.destination(row),
            before,
            # An email destination has none: its new address is in `config`.
            after
            | (
                {"credentials_changed": True}
                if resealed and row.credentials_ciphertext is not None
                else {}
            ),
        )
        skipped = []
        if (before["status"], after["status"]) == (
            DestinationStatus.ACTIVE,
            DestinationStatus.INACTIVE,
        ):
            skipped = deliveries.skip_pending(
                row.deliveries.all(), Reason.DESTINATION_INACTIVE
            )
        _log_after_commit("destination_updated", row, skipped)


def delete_destination(actor: Actor, pk: int, *, confirm: bool = False) -> None:
    """Restorable for PULSE_GRACE_DAYS, on the database's clock. While it has open
    incidents or an enabled route names it, only with `confirm`. Its pending deliveries
    are skipped; restoring it brings none back."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    uncovered = 0 if confirm else router().uncovered_without(pk)
    with transaction.atomic():
        row = _locked(_alive(), pk)
        if not confirm:
            _refuse_while_open(row, uncovered)
            named_by = router().routes_to(row)
            if named_by.routes:
                raise DestinationInUse(named_by, uncovered)
        row.deleted_at = database_clock()
        row.purge_after = row.deleted_at + timedelta(days=settings.PULSE_GRACE_DAYS)
        row.save(update_fields=["deleted_at", "purge_after"])
        audit.record(
            actor,
            Audited.DESTINATION_DELETED,
            Target.destination(row),
            before=_audited(row),
        )
        skipped = deliveries.skip_pending(
            row.deliveries.all(), Reason.DESTINATION_DELETED
        )
        _log_after_commit("destination_deleted", row, skipped)


def restore_destination(actor: Actor, pk: int) -> Destination:
    """As it was when deleted, an inactive one inactive. Past its purge_after it is
    gone for this, whether or not a purge has run."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    with transaction.atomic():
        org, actor = _in_turn(actor)
        row = _locked(_restorable(), pk)
        require_below(org, "max_organization_destinations", _alive().count())
        row.deleted_at = row.purge_after = None
        with _name_taken_as_conflict(row.name):
            row.save(update_fields=["deleted_at", "purge_after"])
        audit.record(
            actor,
            Audited.DESTINATION_RESTORED,
            Target.destination(row),
            after=_audited(row),
        )
        _log_after_commit("destination_restored", row)
        restored = destination_by_id(pk)
    return restored


def _in_turn(actor: Actor) -> tuple[Organization, Actor]:
    """The organization, locked: what is counted after this holds until the commit.
    And the actor read again, still allowed."""
    org = members.lock_this_organization()
    actor, _ = members.again(actor)
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    return org, actor


def _locked(found: QuerySet[Destination], pk: int) -> Destination:
    """The row, locked and read again: one deleted or restored meanwhile is a 404.
    FOR NO KEY UPDATE, so rows that will reference it are not held up."""
    row = found.select_for_update(no_key=True).filter(pk=pk).first()
    if row is None:
        raise DestinationNotFound(pk)
    return row


def _refuse_while_open(row: Destination, uncovered: int) -> None:
    count = deliveries.open_count(row)
    if count:
        raise OpenIncidents(count, router().routes_to(row), uncovered)


def _opened_or_none(row: Destination) -> dict[str, Any] | None:
    """The row's credentials as they are now, read under its lock: whether a new
    URL differs is decided on the URL itself, not on what is shown of it. None when
    no key opens them, which any new value replaces."""
    try:
        return destination_secrets.credentials_of(row)
    except CannotDecrypt:
        return None


def _audited(destination: Destination) -> dict[str, Any]:
    shown = STRATEGIES[destination.type].shown(destination.config)
    return {
        **{field: getattr(destination, field) for field in AUDITED_FIELDS},
        "config": shown,
    }


@contextmanager
def _name_taken_as_conflict(name: str) -> Iterator[None]:
    """In a savepoint, so the surrounding transaction can go on."""
    try:
        with transaction.atomic():
            yield
    except IntegrityError as exc:
        if violated_constraint(exc) == "uq_destination_org_name":
            raise DestinationNameTaken(name) from exc
        raise


def _log_after_commit(
    action: str, destination: Destination, skipped: list[int] | None = None
) -> None:
    """Never a URL, an address, a secret or anything made from one: the id, the type
    and the deliveries it skipped, by id."""
    fields: dict[str, Any] = {
        "action": action,
        "destination_id": destination.pk,
        "type": destination.type,
    }
    if skipped:
        fields["skipped_deliveries"] = skipped
    on_commit(
        lambda: log.info(
            "%s: destination %s (%s)",
            action,
            destination.pk,
            destination.type,
            extra=fields,
        )
    )


# --- notifying -------------------------------------------------------------------


def notify(
    *,
    kind: str,
    payload: dict[str, Any],
    destination_ids: Iterable[int],
    dedup_key: str,
    occurred_at: datetime,
    ordering_key: str | None = None,
    sequence: int = 1,
    closes: bool = True,
    group_key: str = "",
    fallback: Backups | None = None,
) -> Notification:
    """One notification and a pending delivery to each destination, in the caller's
    transaction. A repeated `dedup_key` returns the notification it made and creates
    nothing. Without an ordering key, the notification is its own first and last.
    `fallback`: told too, in place of destinations that cannot be. Its fallback is then
    decided, even with nobody to tell: no later failure adds one."""
    backups = [] if fallback is None else fallback.destination_ids
    notification, made = _inserted(
        kind=kind,
        payload=payload,
        dedup_key=dedup_key,
        ordering_key=ordering_key,
        sequence=sequence,
        closes=closes,
        group_key=group_key,
        occurred_at=occurred_at,
        fallback_at=None if fallback is None else database_clock(),
        fallback_reason="" if fallback is None else fallback.reason or "",
    )
    if made:
        _announce(
            notification,
            deliver(
                notification,
                dict.fromkeys([*destination_ids, *backups]),
                fallback=backups,
            ),
        )
    return notification


def notify_ending(
    *,
    kind: str,
    payload: dict[str, Any],
    dedup_key: str,
    ordering_key: str,
    sequence: int,
    occurred_at: datetime,
    group_key: str = "",
) -> Notification:
    """The last notification of `ordering_key`, to every destination owed it: each
    that was told an earlier one (an attempt made, or one still on its way). One
    deleted or inactive since gets a skipped delivery saying so; one whose address
    changed is sent to the new one, read at the attempt; one told as a fallback is
    still one."""
    notification, made = _inserted(
        kind=kind,
        payload=payload,
        dedup_key=dedup_key,
        ordering_key=ordering_key,
        sequence=sequence,
        closes=True,
        group_key=group_key,
        occurred_at=occurred_at,
    )
    if made:
        owed = Delivery.objects.filter(
            notification__ordering_key=ordering_key,
            sequence__lt=sequence,
        ).filter(deliveries.counted())
        by_fallback = owed.filter(fallback=True).values_list(
            "destination_id", flat=True
        )
        _announce(
            notification,
            deliver(
                notification,
                {
                    destination.pk: deliveries.unusable(destination)
                    for destination in Destination.objects.filter(
                        pk__in=owed.values("destination_id")
                    ).order_by("pk")
                },
                fallback=set(by_fallback),
            ),
        )
    return notification


def _inserted(**fields: Any) -> tuple[Notification, bool]:
    if fields["ordering_key"] is None:
        public_id = uuid.uuid4()
        fields |= {
            "public_id": public_id,
            "ordering_key": f"notification:{public_id}",
            "closes": True,
        }
    try:
        with transaction.atomic():
            return Notification.objects.create(**fields), True
    except IntegrityError as exc:
        if violated_constraint(exc) != "uq_notification_dedup_key":
            raise
    return Notification.objects.get(dedup_key=fields["dedup_key"]), False


def deliver(
    notification: Notification,
    skipped: Mapping[int, Reason | None],
    *,
    fallback: Collection[int],
) -> list[Delivery]:
    """A delivery per destination, in the caller's transaction: pending, due now and
    queued after the commit, or skipped with its reason. `fallback`: which of them are
    told as fallbacks."""
    now = database_clock()
    made = Delivery.objects.bulk_create(
        [
            Delivery(
                notification=notification,
                destination_id=pk,
                ordering_key=notification.ordering_key,
                sequence=notification.sequence,
                next_attempt_at=now,
                age_from=notification.occurred_at,
                fallback=pk in fallback,
                **(
                    {}
                    if reason is None
                    else {"status": DeliveryStatus.SKIPPED, "reason": reason}
                ),
            )
            for pk, reason in skipped.items()
        ]
    )
    pending = _pending(made)
    if pending:
        on_commit(lambda: deliveries.queue(pending))
    return made


def _pending(made: list[Delivery]) -> list[int]:
    return [d.pk for d in made if d.status != DeliveryStatus.SKIPPED]


def _announce(notification: Notification, made: list[Delivery]) -> None:
    on_commit(
        lambda: log.info(
            "notification_created: %s (%s), %s deliveries, %s pending",
            notification.pk,
            notification.kind,
            len(made),
            len(_pending(made)),
            extra={
                "notification": notification.pk,
                "event_id": str(notification.public_id),
                "kind": notification.kind,
            },
        )
    )
