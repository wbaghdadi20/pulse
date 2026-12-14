"""Secrets sealed at rest, in every schema: moved to the current key
(reencrypt_secrets) and checked against the configured keys (check_secrets).

Public first, for shared models, then every organization oldest first, whatever its
state. A model takes part by declaring ENCRYPTED (core.encryption).
"""

import logging
from collections.abc import Iterator
from dataclasses import dataclass, field

from django.db import OperationalError, connection, transaction
from django.db.models import Model, QuerySet

from core import encryption
from core.db import lock_not_granted, time_out_lock_waits

from . import operator_log
from .models import Organization
from .operator_log import OperatorAction
from .tenancy import PUBLIC_SCHEMA, in_schema

log = logging.getLogger(__name__)

BATCH_SIZE = 500
LOCK_WAIT_MS = 2000


@dataclass(frozen=True)
class Place:
    """A schema and the encrypted models whose tables are in it."""

    label: str  # "public", or the organization's public id
    organization: Organization | None
    schema: str
    models: list[type[Model]]


@dataclass
class Reencrypted:
    moved: int = 0
    failing: int = 0
    lock_waits: int = 0


@dataclass
class Checked:
    ok: int = 0
    failing: int = 0
    failures: list[str] = field(default_factory=list)


def places() -> Iterator[Place]:
    found = encryption.encrypted_models()
    if found.shared:
        yield Place("public", None, PUBLIC_SCHEMA, found.shared)
    if found.tenant:
        for org in Organization.objects.any_state().order_by("id"):
            yield Place(str(org.public_id), org, org.schema_name, found.tenant)


def reencrypt(place: Place, *, operator: str, ran_by: str) -> Reencrypted:
    """Every token of the place not under the current key, resealed with it, in
    batches that each commit with an operator event of their own. A row no key
    opens is logged and passed over, so a run never loops; a lock wait past
    LOCK_WAIT_MS ends that model's run here."""
    result = Reencrypted()
    with in_schema(place.schema):
        for model in place.models:
            _reencrypt_model(place, model, result, operator=operator, ran_by=ran_by)
    log.info(
        "secrets reencrypted in %s: %d moved, %d failing",
        place.label,
        result.moved,
        result.failing,
    )
    return result


def check(place: Place) -> Checked:
    result = Checked()
    with in_schema(place.schema):
        for model in place.models:
            columns = _columns(model)
            for pk, token in _sealed(model).values_list("pk", columns.ciphertext):
                try:
                    encryption.unseal(bytes(token))
                except encryption.CannotDecrypt:
                    result.failing += 1
                    result.failures.append(f"{model._meta.label} {pk}")
                else:
                    result.ok += 1
    return result


def remaining_under_another_key() -> int:
    current = encryption.current_key_id()
    remaining = 0
    for place in places():
        with in_schema(place.schema):
            for model in place.models:
                columns = _columns(model)
                remaining += _sealed(model).exclude(**{columns.key_id: current}).count()
    return remaining


def _reencrypt_model(
    place: Place,
    model: type[Model],
    result: Reencrypted,
    *,
    operator: str,
    ran_by: str,
) -> None:
    columns = _columns(model)
    current = encryption.current_key_id()
    last = 0
    while True:
        moved = 0
        try:
            with transaction.atomic():
                time_out_lock_waits(connection, LOCK_WAIT_MS, transaction_only=True)
                batch = list(
                    _sealed(model)
                    .select_for_update(no_key=True)
                    .exclude(**{columns.key_id: current})
                    .filter(pk__gt=last)
                    .order_by("pk")
                    .only("pk", columns.ciphertext, columns.key_id)[:BATCH_SIZE]
                )
                for row in batch:
                    last = row.pk
                    try:
                        sealed = encryption.reseal(
                            bytes(getattr(row, columns.ciphertext))
                        )
                    except encryption.CannotDecrypt:
                        log.error(
                            "no configured key opens %s %s in organization %s",
                            model._meta.label,
                            row.pk,
                            place.label,
                        )
                        result.failing += 1
                        continue
                    setattr(row, columns.ciphertext, sealed.token)
                    setattr(row, columns.key_id, sealed.key_id)
                    row.save(update_fields=[columns.ciphertext, columns.key_id])
                    moved += 1
                if moved:
                    operator_log.record(
                        operator,
                        OperatorAction.SECRETS_REENCRYPTED,
                        organization=place.organization,
                        changes={"reencrypted": moved, "key_id": current},
                        ran_by=ran_by,
                    )
        except OperationalError as exc:
            if not lock_not_granted(exc):
                raise
            log.warning(
                "a lock wait over %d ms ended re-encryption of %s in %s; run it again",
                LOCK_WAIT_MS,
                model._meta.label,
                place.label,
            )
            result.lock_waits += 1
            return
        result.moved += moved
        if len(batch) < BATCH_SIZE:
            return


def _columns(model: type[Model]) -> encryption.EncryptedColumns:
    columns = getattr(model, "ENCRYPTED", None)
    if not isinstance(columns, encryption.EncryptedColumns):
        raise TypeError(f"{model._meta.label} declares no ENCRYPTED columns")
    return columns


def _sealed(model: type[Model]) -> QuerySet[Model]:
    columns = _columns(model)
    return model._base_manager.filter(**{f"{columns.ciphertext}__isnull": False})
