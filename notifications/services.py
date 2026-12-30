"""An organization's destinations: listing, making, changing, deleting and restoring
them. A URL is judged, and a sealed one opened, before any
transaction: a lookup is slow, and no row lock waits on it. Names are decided by
uq_destination_org_name. Why, and what is never kept in clear: docs/adr/0046.

And notifying them: `notify` and `notify_ending`, inside the producer's transaction;
the deliveries are sent after it commits (docs/adr/0054)."""

import logging
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import QuerySet

from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import database_clock, violated_constraint
from core.encryption import CannotDecrypt
from orgs import policy
from orgs.policy import Action, Actor, Use
from orgs.tenancy import on_commit

from . import deliveries, ping
from . import secrets as destination_secrets
from .errors import (
    CredentialsUnreadable,
    DestinationNameTaken,
    DestinationNotFound,
    NoSecretToRotate,
    OpenIncidents,
    RotationInProgress,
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
from .strategies import STRATEGIES, Checked

log = logging.getLogger(__name__)

# What an audit entry keeps of a destination: `config` is what may be shown, never
# the sealed credentials or their key id.
AUDITED_FIELDS = ("name", "type", "status", "config")
CHANGED_FIELDS = ("name", "status", "config", "credentials_ciphertext", "key_id")


@dataclass(frozen=True)
class Created:
    destination: Destination
    # A webhook's signing secret: in this answer only. None for the other types.
    secret: str | None


class RotationMode(StrEnum):
    PLANNED = "planned"
    IMMEDIATE = "immediate"


# How long a planned rotation signs with the replaced secret too (docs/adr/0068).
OVERLAP = timedelta(hours=24)
PREVIOUS_SECRET = (
    "previous_secret_ciphertext",
    "previous_key_id",
    "previous_secret_valid_until",
)


@dataclass(frozen=True)
class Rotated:
    # The new signing secret: in this answer only.
    secret: str
    previous_valid_until: datetime | None


def _alive() -> QuerySet[Destination]:
    return Destination.objects.alive().filter(scope=Scope.ORGANIZATION)


def _restorable() -> QuerySet[Destination]:
    return Destination.objects.deleted_restorable().filter(scope=Scope.ORGANIZATION)


def list_destinations() -> QuerySet[Destination]:
    return _alive().order_by("id")


def list_deleted() -> QuerySet[Destination]:
    """The deleted ones that can still be restored."""
    return _restorable().order_by("id")


def has_active_destination() -> bool:
    """Whether an incident that opens now is told to anyone."""
    return Destination.objects.usable().filter(scope=Scope.ORGANIZATION).exists()


def destination_by_id(pk: int) -> Destination:
    found = _alive().filter(pk=pk).first()
    if found is None:
        raise DestinationNotFound(pk)
    return found


def create_destination(actor: Actor, data: Mapping[str, Any]) -> Created:
    """`data` holds `name`, `type` and the type's fields."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    checked = STRATEGIES[data["type"]].validate(data, None)
    destination = Destination(
        scope=Scope.ORGANIZATION,
        name=data["name"],
        type=data["type"],
        config=checked.config,
    )
    if checked.credentials is not None:
        destination_secrets.seal_credentials(destination, checked.credentials)
    with transaction.atomic():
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
        _log_after_commit("destination_created", destination)
        ping.queue_ping(destination, actor)
    return Created(destination, checked.secret)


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
    target = _new_target(current, data)
    if target is not None:
        policy.require_recent_password(
            Action.MANAGE_DESTINATIONS, Use.CHANGE_TARGET, recent=recent_password
        )
    _require_to_switch_on(current, data, recent_password)
    with transaction.atomic():
        row = _locked(_alive(), pk)
        _require_to_switch_on(row, data, recent_password)
        before = _audited(row)
        retargeted = _apply(row, data, target)
        after = _audited(row)
        if after == before and not retargeted:
            return
        if retargeted and not confirm:
            _refuse_while_open(row)
        with _name_taken_as_conflict(row.name):
            row.save(update_fields=CHANGED_FIELDS)
        # An email destination has none: its new address is in `config`.
        if retargeted and row.credentials_ciphertext is not None:
            after |= {"credentials_changed": True}
        audit.record(
            actor,
            Audited.DESTINATION_UPDATED,
            Target.destination(row),
            before,
            after,
        )
        skipped = _skip_if_switched_off(row, before["status"])
        _log_after_commit("destination_updated", row, skipped)


def _new_target(current: Destination, data: Mapping[str, Any]) -> Checked | None:
    """The URL or address in `data`, judged; None when there is none. Before any
    transaction: judging one is slow, and opens the credentials it partly keeps."""
    strategy = STRATEGIES[current.type]
    given = {field: data[field] for field in strategy.fields if field in data}
    if not given:
        return None
    previous = _opened(current) if strategy.keeps_previous else None
    return strategy.validate(given, previous)


def _require_to_switch_on(
    destination: Destination, data: Mapping[str, Any], recent_password: bool
) -> None:
    """Asked before the lock and again on the locked row: it may have been switched
    off meanwhile."""
    if (
        data.get("status") == DestinationStatus.ACTIVE
        and destination.status == DestinationStatus.INACTIVE
    ):
        policy.require_recent_password(
            Action.MANAGE_DESTINATIONS, Use.SWITCH_ON, recent=recent_password
        )


def _apply(row: Destination, data: Mapping[str, Any], target: Checked | None) -> bool:
    """The change on the locked row, not saved. Whether its target is a new one: the
    same URL or address sent again is not, and is not sealed again."""
    for field in ("name", "status"):
        if field in data:
            setattr(row, field, data[field])
    if target is not None:
        target = _keeping_the_rows_secret(target, row)
    if target is None or (
        target.config == STRATEGIES[row.type].shown(row.config)
        and target.credentials == _opened_or_none(row)
    ):
        return False
    row.config = target.config
    if target.credentials is not None:
        destination_secrets.seal_credentials(row, target.credentials)
    return True


def _keeping_the_rows_secret(target: Checked, row: Destination) -> Checked:
    """`target` was made before the lock, from the secret as it was then: a rotation
    since has destroyed that one."""
    if target.credentials is None or not STRATEGIES[row.type].keeps_previous:
        return target
    kept = {"secret": _opened(row)["secret"]}
    return replace(target, credentials={**target.credentials, **kept})


def _skip_if_switched_off(row: Destination, status_before: str) -> list[int]:
    if (status_before, row.status) != (
        DestinationStatus.ACTIVE,
        DestinationStatus.INACTIVE,
    ):
        return []
    return deliveries.skip_pending(row.deliveries.all(), Reason.DESTINATION_INACTIVE)


def rotate_secret(actor: Actor, pk: int, mode: RotationMode) -> Rotated:
    """A new signing secret for a webhook. `planned`: requests carry a signature with
    each secret for OVERLAP, so the receiver switches without refusing one.
    `immediate`, for a leak: no attempt claimed after this commits is signed with the
    old one, nor with one a planned rotation replaced. A planned one is refused while
    the secret the last one replaced still signs: the receiver may hold only that."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    with transaction.atomic():
        row = _locked(_alive(), pk)
        if row.type != DestinationType.WEBHOOK:
            raise NoSecretToRotate()
        credentials = _opened(row)
        now = database_clock()
        if mode == RotationMode.PLANNED:
            _refuse_during_an_overlap(row, now)
            destination_secrets.seal_previous(row, credentials["secret"], now + OVERLAP)
        else:
            destination_secrets.clear_previous(row)
        secret = destination_secrets.generate()
        destination_secrets.seal_credentials(row, credentials | {"secret": secret})
        row.secret_created_at = now
        row.save(
            update_fields=[
                "credentials_ciphertext",
                "key_id",
                "secret_created_at",
                *PREVIOUS_SECRET,
            ]
        )
        audit.record(
            actor,
            Audited.DESTINATION_ROTATED,
            Target.destination(row),
            after={
                "mode": mode,
                "previous_valid_until": row.previous_secret_valid_until,
            },
        )
        _log_after_commit("destination_rotated", row, mode=mode)
    return Rotated(secret, row.previous_secret_valid_until)


def end_overlap(actor: Actor, pk: int) -> None:
    """The receiver has the new secret: the one a planned rotation replaced stops
    signing now, not at its end. With none that signs, nothing changes."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    with transaction.atomic():
        row = _locked(_alive(), pk)
        until = row.previous_secret_valid_until
        if until is None or until <= database_clock():
            return
        destination_secrets.clear_previous(row)
        row.save(update_fields=PREVIOUS_SECRET)
        audit.record(
            actor,
            Audited.DESTINATION_ROTATION_COMPLETED,
            Target.destination(row),
            before={"previous_valid_until": until},
            after={"previous_valid_until": None},
        )
        _log_after_commit("destination_rotation_completed", row)


def delete_destination(actor: Actor, pk: int, *, confirm: bool = False) -> None:
    """Restorable for PULSE_GRACE_DAYS, on the database's clock. While it has open
    incidents, only with `confirm`. Its pending deliveries are skipped; restoring it
    brings none back."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    with transaction.atomic():
        row = _locked(_alive(), pk)
        if not confirm:
            _refuse_while_open(row)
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
        row = _locked(_restorable(), pk)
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
    return row


def _locked(found: QuerySet[Destination], pk: int) -> Destination:
    """The row, locked and read again: one deleted or restored meanwhile is a 404.
    FOR NO KEY UPDATE, so rows that will reference it are not held up."""
    row = found.select_for_update(no_key=True).filter(pk=pk).first()
    if row is None:
        raise DestinationNotFound(pk)
    return row


def _refuse_while_open(row: Destination) -> None:
    count = deliveries.open_count(row)
    if count:
        raise OpenIncidents(count)


def _refuse_during_an_overlap(row: Destination, now: datetime) -> None:
    until = row.previous_secret_valid_until
    if until is not None and now < until:
        raise RotationInProgress(until)


def _opened(row: Destination) -> dict[str, Any]:
    """A webhook's credentials, to keep part of them."""
    try:
        credentials = destination_secrets.credentials_of(row)
    except CannotDecrypt as exc:
        raise CredentialsUnreadable(row.pk) from exc
    assert credentials is not None
    return credentials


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
    action: str,
    destination: Destination,
    skipped: list[int] | None = None,
    **more: str,
) -> None:
    """Never a URL, an address, a secret or anything made from one: the id, the type,
    a rotation's mode and the deliveries it skipped, by id."""
    fields: dict[str, Any] = {
        "action": action,
        "destination_id": destination.pk,
        "type": destination.type,
        **more,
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
) -> Notification:
    """One notification and a pending delivery to each destination, in the caller's
    transaction. A repeated `dedup_key` returns the notification it made and creates
    nothing. Without an ordering key, the notification is its own first and last."""
    notification, made = _inserted(
        kind=kind,
        payload=payload,
        dedup_key=dedup_key,
        ordering_key=ordering_key,
        sequence=sequence,
        closes=closes,
        group_key=group_key,
        occurred_at=occurred_at,
    )
    if made:
        _deliver(notification, {pk: None for pk in destination_ids})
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
    changed is sent to the new one, read at the attempt."""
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
        _deliver(
            notification,
            {
                destination.pk: deliveries.unusable(destination)
                for destination in Destination.objects.filter(
                    pk__in=owed.values("destination_id")
                ).order_by("pk")
            },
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


def _deliver(notification: Notification, skipped: Mapping[int, Reason | None]) -> None:
    """A delivery per destination: pending, due now, or skipped with its reason."""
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
                **(
                    {}
                    if reason is None
                    else {"status": DeliveryStatus.SKIPPED, "reason": reason}
                ),
            )
            for pk, reason in skipped.items()
        ]
    )
    pending = [d.pk for d in made if d.status != DeliveryStatus.SKIPPED]
    if pending:
        on_commit(lambda: deliveries.queue(pending))
    on_commit(
        lambda: log.info(
            "notification_created: %s (%s), %s deliveries, %s pending",
            notification.pk,
            notification.kind,
            len(made),
            len(pending),
            extra={
                "notification": notification.pk,
                "event_id": str(notification.public_id),
                "kind": notification.kind,
            },
        )
    )
