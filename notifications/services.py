"""An organization's destinations: listing, making, changing, deleting and restoring
them. A URL is judged, and a sealed one opened, before any
transaction: a lookup is slow, and no row lock waits on it. Names are decided by
uq_destination_org_name. Why, and what is never kept in clear: docs/adr/0046."""

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import QuerySet

from accounts.errors import ReauthRequired
from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import database_clock, violated_constraint
from core.encryption import CannotDecrypt
from orgs import policy
from orgs.policy import Action, Actor
from orgs.tenancy import on_commit

from . import secrets as destination_secrets
from .errors import (
    CredentialsUnreadable,
    DestinationNameTaken,
    DestinationNotFound,
    TypeCannotChange,
)
from .models import Destination, DestinationStatus, DestinationType, Scope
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


def list_destinations() -> QuerySet[Destination]:
    return _alive().order_by("id")


def list_deleted() -> QuerySet[Destination]:
    """The deleted ones that can still be restored."""
    return _restorable().order_by("id")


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
    return Created(destination, checked.secret)


def change_destination(
    actor: Actor, pk: int, data: Mapping[str, Any], *, recent_password: bool
) -> None:
    """`data` holds any of `name`, `status` and the type's field. A new URL or
    address, after it is judged, and switching an inactive one back on ask for a
    recent password: each adds a live receiver. A webhook keeps its secret."""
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
            checked.config != row.config or checked.credentials != _opened_or_none(row)
        )
        if checked is not None and resealed:
            row.config = checked.config
            if checked.credentials is not None:
                destination_secrets.seal_credentials(row, checked.credentials)
        after = _audited(row)
        if after == before and not resealed:
            return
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
            after,
        )
        _log_after_commit("destination_updated", row)


def delete_destination(actor: Actor, pk: int) -> None:
    """Restorable for PULSE_GRACE_DAYS, on the database's clock."""
    policy.require(actor, Action.MANAGE_DESTINATIONS)
    with transaction.atomic():
        row = _locked(_alive(), pk)
        row.deleted_at = database_clock()
        row.purge_after = row.deleted_at + timedelta(days=settings.PULSE_GRACE_DAYS)
        row.save(update_fields=["deleted_at", "purge_after"])
        audit.record(
            actor,
            Audited.DESTINATION_DELETED,
            Target.destination(row),
            before=_audited(row),
        )
        _log_after_commit("destination_deleted", row)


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


def _opened_or_none(row: Destination) -> dict[str, Any] | None:
    """The row's credentials as they are now, read under its lock: whether a new
    URL differs is decided on the URL itself, not its shown fingerprint. None when
    no key opens them, which any new value replaces."""
    try:
        return destination_secrets.credentials_of(row)
    except CannotDecrypt:
        return None


def _audited(destination: Destination) -> dict[str, Any]:
    return {field: getattr(destination, field) for field in AUDITED_FIELDS}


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


def _log_after_commit(action: str, destination: Destination) -> None:
    """Never a URL, an address or a secret: the id, the type and, for a URL, its
    fingerprint."""
    fields: dict[str, Any] = {
        "action": action,
        "destination_id": destination.pk,
        "type": destination.type,
    }
    if "url_fingerprint" in destination.config:
        fields["url_fingerprint"] = destination.config["url_fingerprint"]
    on_commit(
        lambda: log.info(
            "%s: destination %s (%s)",
            action,
            destination.pk,
            destination.type,
            extra=fields,
        )
    )
