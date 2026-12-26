"""Is Pulse doing its work? What /ready/pipeline asks (docs/adr/0058).

/ready says this process can serve; these say whether due checks are claimed,
their results arrive, alerts leave, Redis answers and backups are made. Each signal is
one function in SIGNALS; a new one (the network) is its function and one line there.
"""

import hmac
import logging
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic, time

import redis
from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.db.models import Count

from core import backup_status
from core.backup_status import Copies
from core.db import (
    database_clock,
    statements_timed_out,
    time_out_statements,
    timed_out,
)

log = logging.getLogger(__name__)

# Fixed by what they follow from (ADR 0058, "Thresholds"): the 10 s tick, a check's
# time limit (75 s) plus margin, and the first retries of a delivery (ADR 0054).
SCHEDULER_LATE = timedelta(seconds=60)
CHECKS_WAITING_S = 120
DELIVERY_OVERDUE = timedelta(minutes=5)
FAILURE_WINDOW = timedelta(minutes=15)
FAILED_ATTEMPTS = 5
FAILING_ORGANIZATIONS = 3
# As the backup container's own health check (docs/adr/0052).
BACKUP_LATE = timedelta(hours=2)
KEPT_FOR_S = 10.0
NAMED_AT_MOST = 5


@dataclass(frozen=True)
class Verdict:
    ok: bool
    # Why it failed: for the log only, never for an answer.
    reason: str = ""


OK = Verdict(True)


# --- the signals --------------------------------------------------------------------


def scheduler() -> Verdict:
    """Due monitors are claimed: none is due since more than 60 s."""
    late = [slug for slug, is_late in in_each_organization(_late_here) if is_late]
    if late:
        return Verdict(False, f"a monitor due more than 60 s ago in {_named(late)}")
    return OK


def _late_here(now: datetime) -> bool:
    from monitors.models import Monitor

    return Monitor.objects.filter(next_check_at__lt=now - SCHEDULER_LATE).exists()


def checking() -> Verdict:
    """The worker gets through the checks it is given: none has waited more than
    120 s with none finished since. Read from the worker's own record of finished
    check tasks, never from monitors: no value an organization can write moves it.
    How many monitors are past their freshness limit is told in the reason only."""
    from monitors import progress

    seen = progress.read()
    if seen.waiting_s is None or seen.waiting_s <= CHECKS_WAITING_S:
        return OK
    last = (
        "none in a day"
        if seen.finished_s is None
        else f"the last {seen.finished_s} s ago"
    )
    return Verdict(
        False,
        f"checks queued {seen.waiting_s} s ago and none finished since ({last}); "
        f"{_stale_monitors()}",
    )


def _stale_monitors() -> str:
    try:
        found = [counts for _, counts in in_each_organization(_counted_and_stale_here)]
    except Exception:
        log.warning("pipeline: could not count stale monitors", exc_info=True)
        return "stale monitors not counted"
    counted = sum(c for c, _ in found)
    stale = sum(s for _, s in found)
    return f"{stale} of {counted} counted monitors past their freshness limit"


def _counted_and_stale_here(now: datetime) -> tuple[int, int]:
    from monitors import state
    from monitors.models import Monitor

    totals = (
        Monitor.objects.filter(next_check_at__gte=now - SCHEDULER_LATE)
        .annotate(since=state.expected_since())
        .filter(state.expected_fresh(now))
        .aggregate(counted=Count("pk"), stale=Count("pk", filter=state.stale(now)))
    )
    return totals["counted"], totals["stale"]


def redis_answers() -> Verdict:
    """The broker and the cache each answer a PING in time."""
    for which, url in (
        ("broker", settings.CELERY_BROKER_URL),
        ("cache", settings.PULSE_REDIS_URL),
    ):
        try:
            ping(url)
        except Exception:
            # The error names the host: the log has it, the answer never does.
            log.warning("pipeline: the %s's Redis did not answer", which, exc_info=True)
            return Verdict(False, f"the {which}'s Redis did not answer")
    return OK


def ping(url: str) -> None:
    timeout = settings.PULSE_DEPENDENCY_TIMEOUT_S
    client = redis.Redis.from_url(
        url, socket_connect_timeout=timeout, socket_timeout=timeout
    )
    try:
        client.ping()
    finally:
        client.close()


UNREACHED = {
    "webhook": "reached no receiver",
    "slack": "could not reach Slack",
    "email": "failed at the relay",
}


def delivering() -> Verdict:
    """Alerts leave: no organization has overdue deliveries while nothing is
    attempted there, and no kind of destination fails for a cause no organization
    can produce (ADR 0058): an unreachable relay or Slack, or webhook receivers
    unreachable in 3 organizations, with none of that kind sent."""
    found = in_each_organization(_deliveries_here)
    unserved = [slug for slug, (stuck, _) in found if stuck]
    if unserved:
        return Verdict(
            False,
            "deliveries overdue and none attempted for 5 minutes in "
            + _named(unserved),
        )
    failed: Counter[str] = Counter()
    sent: Counter[str] = Counter()
    where: defaultdict[str, set[str]] = defaultdict(set)
    for slug, (_, kinds) in found:
        for kind, failures, sends in kinds:
            failed[kind] += failures
            sent[kind] += sends
            if failures:
                where[kind].add(slug)
    for kind in sorted(failed):
        if failed[kind] < FAILED_ATTEMPTS or sent[kind]:
            continue
        if kind == "webhook" and len(where[kind]) < FAILING_ORGANIZATIONS:
            continue
        return Verdict(
            False,
            f"{kind}: {failed[kind]} attempts {UNREACHED.get(kind, 'failed')} in "
            f"{len(where[kind])} organization(s) in 15 minutes, none sent",
        )
    return OK


# What notifications.strategies records for a failure no organization can produce:
# no answer from the network (webhook, Slack), or the operator's relay down or
# refusing before it has the recipient.
NOT_REACHED = ["name_not_resolved", "timeout", "connection_refused", "connection_error"]
RELAY_DOWN = ["relay_unavailable", "unreadable_reply", "relay_refused"]
SHARED_TRANSPORTS = ["email", "slack"]

# One statement per organization. Overdue: a pending delivery due 5 minutes ago that
# waits for no earlier one of its order (ADR 0054), or, to a shared transport, a
# lease that expired 5 minutes ago; unserved when no attempt started there since.
# Then, per kind of destination, the attempts of the last 15 minutes: failed for a
# cause above, and sent.
DELIVERIES_HERE = """
WITH recent AS (
    SELECT t.type, a.outcome,
           CASE t.type
               WHEN 'email' THEN a.error = ANY(%(relay_down)s)
               ELSE a.outcome = 'error' AND a.error = ANY(%(not_reached)s)
           END AS failed
    FROM delivery_attempts a
    JOIN deliveries d ON d.id = a.delivery_id
    JOIN destinations t ON t.id = d.destination_id
    WHERE a.started_at > %(since)s
),
kinds AS (
    SELECT type,
           count(*) FILTER (WHERE failed) AS failed,
           count(*) FILTER (WHERE outcome = 'sent') AS sent
    FROM recent
    GROUP BY type
)
SELECT
    EXISTS (
        SELECT 1 FROM deliveries d
        JOIN destinations t ON t.id = d.destination_id
        WHERE (
            d.status = 'pending'
            AND d.next_attempt_at <= %(late)s
            AND NOT EXISTS (
                SELECT 1 FROM deliveries e
                WHERE e.destination_id = d.destination_id
                  AND e.ordering_key = d.ordering_key
                  AND e.sequence < d.sequence
                  AND e.status IN ('pending', 'sending')
            )
        )
        OR (
            d.status = 'sending'
            AND d.lease_expires_at <= %(late)s
            AND t.type = ANY(%(shared)s)
        )
    )
    AND NOT EXISTS (SELECT 1 FROM delivery_attempts a WHERE a.started_at > %(late)s),
    k.type, k.failed, k.sent
FROM (SELECT) AS one
LEFT JOIN kinds k ON true
"""


def _deliveries_here(now: datetime) -> tuple[bool, list[tuple[str, int, int]]]:
    with connection.cursor() as cursor:
        cursor.execute(
            DELIVERIES_HERE,
            {
                "late": now - DELIVERY_OVERDUE,
                "since": now - FAILURE_WINDOW,
                "not_reached": NOT_REACHED,
                "relay_down": RELAY_DOWN,
                "shared": SHARED_TRANSPORTS,
            },
        )
        rows = cursor.fetchall()
    kinds = [(kind, failed, sent) for _, kind, failed, sent in rows if kind is not None]
    return rows[0][0], kinds


def backups() -> Verdict:
    """A dump and its off-site copy were made in time and the latest did not fail
    (docs/adr/0066). In development, with none yet or no off-site copy, ok."""
    status = backup_status.read()
    if status is None:
        return _missing_backup("no backup status could be read")
    verdict = _copied(status.dumps, "dumps", "dump")
    if not verdict.ok:
        return verdict
    if status.offsite is None:
        return _missing_backup("the off-site copy is off")
    return _copied(status.offsite, "off-site copies", "off-site copy")


def _copied(copies: Copies, plural: str, singular: str) -> Verdict:
    if copies.failing_since is not None:
        since = datetime.fromtimestamp(copies.failing_since, UTC)
        return Verdict(False, f"{plural} failing since {since.isoformat()}")
    if copies.last_good_at is None:
        return _missing_backup(f"no good {singular} yet")
    age = timedelta(seconds=time() - copies.last_good_at)
    if age > timedelta(hours=settings.PULSE_BACKUP_INTERVAL_HOURS) + BACKUP_LATE:
        hours = int(age / timedelta(hours=1))
        return Verdict(False, f"the last good {singular} is {hours} h old")
    return OK


def _missing_backup(why: str) -> Verdict:
    return OK if settings.DEBUG else Verdict(False, why)


SIGNALS: dict[str, Callable[[], Verdict]] = {
    "scheduler": scheduler,
    "checking": checking,
    "redis": redis_answers,
    "delivering": delivering,
    "backups": backups,
}


# --- every organization, within the budget ------------------------------------------


class OverBudget(Exception):
    pass


def in_each_organization[T](work: Callable[[datetime], T]) -> list[tuple[str, T]]:
    """(slug, work(now)) for each active organization, `now` the database clock when
    the signal starts. Each organization in a transaction of its own, so no lock
    outlives its visit. The signal has PULSE_DEPENDENCY_TIMEOUT_S in all: each
    statement may take what is left, and once nothing is left, or a statement is
    cancelled for it, the remaining organizations are not visited. Any other
    failure raises."""
    from orgs import tenancy

    budget_s = settings.PULSE_DEPENDENCY_TIMEOUT_S
    ends = monotonic() + budget_s
    skipped = 0

    def each() -> tuple[str, T] | None:
        nonlocal skipped, ends
        left_ms = int((ends - monotonic()) * 1000)
        if left_ms <= 0:
            skipped += 1
            return None
        slug = tenancy.current_organization().slug
        try:
            with transaction.atomic():
                time_out_statements(connection, left_ms)
                return slug, work(now)
        except DatabaseError as exc:
            if not timed_out(exc):
                raise
            log.warning("pipeline: the budget ran out in %s", slug, exc_info=True)
            ends = monotonic()
            skipped += 1
            return None

    try:
        with statements_timed_out(connection, budget_s * 1000):
            now = database_clock()
            found = tenancy.in_each_organization("pipeline signal", each)
    except DatabaseError as exc:
        if not timed_out(exc):
            raise
        raise OverBudget("over budget before any organization") from exc
    if skipped:
        raise OverBudget(
            f"over budget after {len(found) - skipped} organization(s), "
            f"{skipped} not visited"
        )
    return [result for result in found if result is not None]


def _named(slugs: list[str]) -> str:
    named = ", ".join(slugs[:NAMED_AT_MOST])
    more = len(slugs) - NAMED_AT_MOST
    return f"{named} and {more} more" if more > 0 else named


# --- kept for 10 s, logged when it changes ------------------------------------------

_kept: tuple[float, dict[str, Verdict]] | None = None
_last: dict[str, bool] = {}


def verdicts() -> dict[str, bool]:
    """Each signal by name: True if ok. Computed at most every 10 s in this process,
    whoever asks, so a flood of requests costs the database no more."""
    global _kept
    if _kept is None or monotonic() - _kept[0] >= KEPT_FOR_S:
        judged = {name: _judged(name, signal) for name, signal in SIGNALS.items()}
        _kept = (monotonic(), judged)
        for name, verdict in judged.items():
            _log_change(name, verdict)
    return {name: verdict.ok for name, verdict in _kept[1].items()}


def _judged(name: str, signal: Callable[[], Verdict]) -> Verdict:
    try:
        return signal()
    except OverBudget as exc:
        return Verdict(False, str(exc))
    except Exception as exc:
        # A failure to compute is a failure: never a 500, and never an ok.
        log.warning("pipeline signal %s could not be computed", name, exc_info=True)
        return Verdict(False, f"could not be computed ({type(exc).__name__})")


def _log_change(name: str, verdict: Verdict) -> None:
    before = _last.get(name)
    _last[name] = verdict.ok
    if before == verdict.ok or (before is None and verdict.ok):
        return
    if verdict.ok:
        log.warning("pipeline signal %s is now ok", name)
    else:
        log.warning("pipeline signal %s is now failed: %s", name, verdict.reason)


def forget() -> None:
    """As a new process: nothing kept, nothing logged yet."""
    global _kept
    _kept = None
    _last.clear()


# --- who sees the signals -----------------------------------------------------------


def holds_metrics_token(authorization: str) -> bool:
    """`Bearer <PULSE_METRICS_TOKEN>` exactly, compared in constant time. With no
    token set, nobody does."""
    token = settings.PULSE_METRICS_TOKEN
    scheme, _, given = authorization.partition(" ")
    if not token or scheme != "Bearer":
        return False
    return hmac.compare_digest(given.encode(), token.encode())
