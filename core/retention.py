"""Data retention: the one daily job that deletes what Pulse has kept long enough, in
each organization and in public. A new kind of data is one line in a list below. Raw
checks and their sums have their own, hourly (monitors/retention.py).

Periods, and why entries are deleted here only: docs/adr/0044-audit-log.md
"""

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import connection, transaction
from django.db.models import QuerySet

from .db import database_clock, delete_at_once

log = logging.getLogger(__name__)

# Rows a transaction deletes at most, so a first run over years of rows never holds
# them all locked, and a run stopped halfway keeps what it did.
BATCH = 1000
# The append-only triggers let a DELETE through only in a transaction that set this.
AUDIT_RETENTION = "pulse.audit_retention"


@dataclass(frozen=True)
class Kind:
    """One kind of data: its table's name, its rows past their period at a given
    time, and the setting its append-only trigger asks for."""

    name: str
    past: Callable[[datetime], QuerySet[Any]]
    flag: str | None = None


def in_each_organization_schema() -> list[Kind]:
    from audit.models import AuditEvent

    return [Kind("audit_events", _before(AuditEvent.objects.all()), AUDIT_RETENTION)]


def in_public_schema() -> list[Kind]:
    from accounts.models import AccountEvent
    from orgs.models import OperatorEvent

    return [
        Kind("account_events", _before(AccountEvent.objects.all()), AUDIT_RETENTION),
        Kind("operator_events", _before(OperatorEvent.objects.all()), AUDIT_RETENTION),
    ]


def _before(events: QuerySet[Any]) -> Callable[[datetime], QuerySet[Any]]:
    def past(now: datetime) -> QuerySet[Any]:
        kept = timedelta(days=settings.PULSE_AUDIT_RETENTION_DAYS)
        return events.filter(at__lt=now - kept)

    return past


def run() -> Counter[str]:
    """How many rows of each kind went. One organization failing stops neither the
    others nor public; the run fails at the end."""
    from orgs.tenancy import in_each_organization, in_public

    now = database_clock()
    deleted: Counter[str] = Counter()

    def delete(kinds: list[Kind]) -> None:
        for kind in kinds:
            deleted[kind.name] += delete_old(kind, now)

    try:
        in_each_organization(
            "apply_retention", lambda: delete(in_each_organization_schema())
        )
    finally:
        with in_public():
            delete(in_public_schema())
        counted = ", ".join(
            f"{deleted[kind.name]} {kind.name}"
            for kind in [*in_each_organization_schema(), *in_public_schema()]
        )
        log.info("retention deleted %s", counted)
    return deleted


def delete_old(kind: Kind, now: datetime) -> int:
    """In the schema the connection is in, lowest ids first, a transaction per batch."""
    past = kind.past(now)
    batch = past.filter(pk__in=past.order_by("pk").values("pk")[:BATCH])
    total = 0
    while True:
        # Durable: inside another transaction the flag would outlive the batch.
        with transaction.atomic(durable=True):
            if kind.flag is not None:
                _allow_deletes(kind.flag)
            deleted = delete_at_once(batch)
        total += deleted
        if deleted < BATCH:
            return total


def _allow_deletes(flag: str) -> None:
    """Until the transaction ends."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config(%s, 'on', true)", [flag])
