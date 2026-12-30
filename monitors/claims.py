"""Which due monitors are checked now, and how many of an organization's at once
(docs/adr/0069).

A check holds one of its organization's slots (monitors.shares says how many) from the
claim that queues it until it ends. `check_held_until`, on the database's clock, is when
the slot is free whatever happened to the message or its process.

A monitor stays due until its check starts, and any message may start it while it is
due and holds a slot: a lost message loses no check, a second one starts none, and a
monitor claimed again keeps its first message's place in the queue.

A slot that ran out was never freed: the message was lost, or the check's process was
killed or could not write. Its monitor is due again, whatever its next due time says.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db import connection, transaction
from django.db.models import Count, F, Min, Q, QuerySet, Value
from django.db.models.functions import Least

from core.db import database_clock, time_out_lock_waits
from orgs import lookup
from orgs.models import Organization
from orgs.tenancy import current_schema

from . import shares
from .errors import MonitorNotFound
from .models import Monitor

# pg_advisory_xact_lock's two-key form, with the organization's id: one claim at a time
# in an organization, so two never both count the same free slot.
CLAIM_LOCK = 7_011_990
# How long a claim waits for a lock before it gives up; the next tick tries again.
CLAIM_LOCK_TIMEOUT_MS = 1000
# From the claim, and again from the start. As long as run_check's lock: a killed check's
# slot and lock end together.
HELD_FOR = timedelta(seconds=90)


@dataclass(frozen=True)
class Slot:
    monitor_id: int
    held_until: datetime
    lent: bool = False
    """Beyond the cap, given because the organization was alone."""
    next_due_at: datetime | None = field(default=None, compare=False)
    """Once its check started: when the monitor's next one was due by the grid, passed
    already if a whole slot was missed."""


@dataclass(frozen=True)
class Claimed:
    slots: list[Slot] = field(default_factory=list)
    """The monitors claimed now, to queue."""
    in_use: int = 0
    """The organization's slots held, these included."""
    allowed: int | None = None
    """How many it may hold now; None: not asked, nothing was due."""
    active: bool = False
    """Its checks hold slots, or are due before one started now has ended."""


def claim_due(
    now: datetime | None = None, *, ended: Slot | None = None, again: bool = False
) -> Claimed:
    """Claim the monitors due longest, as many as the organization has free slots.
    `ended` is freed first, in the same transaction: its slot passes on directly. With
    `again`, its check could not write its result: it is made again when that slot would
    have run out, as a killed one is."""
    with transaction.atomic():
        time_out_lock_waits(connection, CLAIM_LOCK_TIMEOUT_MS, transaction_only=True)
        now = now or database_clock()
        seen = _look(now)
        if not seen.due and ended is None:
            return Claimed(in_use=seen.held, active=seen.active)
        org = lookup.serving(current_schema()) if seen.due else None
        allowed = shares.allowed() if org is not None else 0
        if org is not None:
            _one_claim_at_a_time(org)
        if ended is not None:
            if again:
                _due_when_it_runs_out(ended)
            _free(ended)
        in_use = _held(now).count()
        if org is None:
            return Claimed(in_use=in_use, active=in_use > 0)
        free = max(allowed - in_use, 0)
        # SKIP LOCKED: a monitor being changed is left to the next claim.
        taken = list(
            _due(now)
            .select_for_update(skip_locked=True, no_key=True)
            # LEAST leaves NULL out: the due time, or when the slot ran out if sooner.
            .order_by(Least("next_check_at", "check_held_until"), "pk")
            .values_list("pk", flat=True)[:free]
        )
        held_until = now + HELD_FOR
        Monitor.objects.filter(pk__in=taken).update(
            check_held_until=held_until,
            next_check_at=Least(F("next_check_at"), Value(now)),
        )
    own = shares.cap() - in_use
    slots = [Slot(pk, held_until, lent=n >= own) for n, pk in enumerate(taken)]
    return Claimed(slots, in_use + len(taken), allowed, active=True)


# The clock is read above the locked row, so once the wait for it is over: the slot may
# run out meanwhile. Slots stay on a fixed grid (previous slot + interval), so a 10 s
# monitor is due at every second 5 s tick; only when a whole slot was missed does the
# grid restart from now, instead of catching up. The previous release's claim has moved
# the due time already: its lateness is not known.
START = """
WITH locked AS MATERIALIZED (
    SELECT id, next_check_at AS due, check_held_until AS held_until,
           make_interval(secs => interval_s) AS interval
    FROM monitors
    WHERE id = %(monitor)s AND deleted_at IS NULL
    FOR NO KEY UPDATE
), read AS MATERIALIZED (
    SELECT *, COALESCE(%(now)s::timestamptz, clock_timestamp()) AS now FROM locked
)
UPDATE monitors
SET check_held_until = now + make_interval(secs => %(held_for_s)s),
    check_lateness = CASE WHEN due <= now THEN now - due END,
    next_check_at = CASE
        WHEN due > now THEN due
        WHEN due + interval > now THEN due + interval
        ELSE now + interval
    END
FROM read
WHERE monitors.id = read.id
  AND (NOT %(claimed)s OR (due <= now AND held_until > now))
RETURNING check_held_until, CASE WHEN due > now THEN due ELSE due + interval END
"""


def start(
    monitor_id: int, *, claimed: bool, now: datetime | None = None
) -> Slot | None:
    """The check starts: the monitor moves to its next interval and its slot is held
    anew. None: another message started it, or its slot ran out and the next tick claims
    it again. A check the previous release queued (`claimed` False) always starts.

    The caller holds the monitor's lock."""
    asked = {
        "monitor": monitor_id,
        "now": now,
        "held_for_s": HELD_FOR.total_seconds(),
        "claimed": claimed,
    }
    with connection.cursor() as cursor:
        cursor.execute(START, asked)
        started = cursor.fetchone()
    if started is not None:
        held_until, next_due_at = started
        return Slot(monitor_id, held_until, next_due_at=next_due_at)
    if Monitor.objects.filter(pk=monitor_id).exists():
        return None
    # Deleted while it was queued: nothing else will free its slot.
    Monitor.all_objects.filter(pk=monitor_id).update(check_held_until=None)
    raise MonitorNotFound(monitor_id)


def free(slots: list[Slot]) -> None:
    """These checks ended, or will never run: their slots are free."""
    with transaction.atomic():
        time_out_lock_waits(connection, CLAIM_LOCK_TIMEOUT_MS, transaction_only=True)
        for slot in slots:
            _free(slot)


@dataclass(frozen=True)
class LeftDue:
    checks: int
    first_for: timedelta
    """How long the first of them has waited."""


def left_due(longer_than: timedelta) -> LeftDue:
    """The due monitors that have waited longer, and that no claim has taken."""
    now = database_clock()
    left = (
        _due(now)
        .annotate(since=Least("next_check_at", "check_held_until"))
        .filter(since__lt=now - longer_than)
        .aggregate(checks=Count("pk"), first=Min("since"))
    )
    return LeftDue(left["checks"], now - (left["first"] or now))


def oldest_left_due(now: datetime) -> datetime | None:
    """The due time of the monitor due longest that no claim has taken."""
    oldest: datetime | None = _due(now).aggregate(oldest=Min("next_check_at"))["oldest"]
    return oldest


def used_its_share(now: datetime, since: timedelta) -> bool:
    """The organization's checks held a full share within `since`: what waits, waits
    behind them."""
    return _held(now - since).count() >= shares.cap()


@dataclass(frozen=True)
class Look:
    due: int
    held: int
    active: bool


def _look(now: datetime) -> Look:
    """One statement: most visits of a tick need no other."""
    alive = Q(deleted_at__isnull=True)
    soon = Q(next_check_at__lte=now + shares.LENT_BACK_IN)
    seen = Monitor.all_objects.aggregate(
        due=Count("pk", filter=alive & _is_due(now)),
        held=Count("pk", filter=_is_held(now)),
        soon=Count("pk", filter=alive & soon),
    )
    return Look(seen["due"], seen["held"], seen["held"] + seen["soon"] > 0)


def _is_due(now: datetime) -> Q:
    return Q(check_held_until__isnull=True, next_check_at__lte=now) | Q(
        check_held_until__lte=now
    )


def _is_held(now: datetime) -> Q:
    return Q(check_held_until__gt=now)


def _due(now: datetime) -> QuerySet[Monitor]:
    return Monitor.objects.filter(_is_due(now))


def _held(now: datetime) -> QuerySet[Monitor]:
    """Deleted monitors too: a check that is running when its monitor is deleted holds
    its process to the end."""
    return Monitor.all_objects.filter(_is_held(now))


def _free(slot: Slot) -> None:
    Monitor.all_objects.filter(
        pk=slot.monitor_id, check_held_until=slot.held_until
    ).update(check_held_until=None)


def _due_when_it_runs_out(slot: Slot) -> None:
    Monitor.objects.filter(pk=slot.monitor_id, check_held_until=slot.held_until).update(
        next_check_at=Least(F("next_check_at"), Value(slot.held_until))
    )


def _one_claim_at_a_time(org: Organization) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)", [CLAIM_LOCK, org.pk % 2**31]
        )
