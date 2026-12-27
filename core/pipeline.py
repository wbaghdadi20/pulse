"""Is Pulse doing its work? What /ready/pipeline asks (docs/adr/0058).

/ready says this process can serve; these say whether due checks are claimed,
their results arrive, alerts leave and Redis answers. Each signal is one function in SIGNALS;
a new one (a queue, the network) is its function and one line there. Backups answer
apart (core/backup_status.py).
"""

import hmac
import logging
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic

import redis
from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.db.models import Count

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
        except OutOfTime:
            raise
        except Exception:
            # The error names the host: the log has it, the answer never does.
            log.warning("pipeline: the %s's Redis did not answer", which, exc_info=True)
            return Verdict(False, f"the {which}'s Redis did not answer")
    return OK


def ping(url: str) -> None:
    timeout = time_for_one_read()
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


# Those that never wait for Postgres first: within a limit, a slow one costs only itself.
SIGNALS: dict[str, Callable[[], Verdict]] = {
    "redis": redis_answers,
    "checking": checking,
    "scheduler": scheduler,
    "delivering": delivering,
}


# --- every organization, within the budget ------------------------------------------


class OverBudget(Exception):
    pass


class OutOfTime(Exception):
    """within() ended before this read could have its own time: nothing is known."""


_ends: ContextVar[float | None] = ContextVar("pipeline_ends", default=None)


@contextmanager
def within(seconds: float) -> Iterator[None]:
    """The reads of the block share these seconds, whatever each one may take. The last
    one can pass them: by a connection's own timeout, and by a name's lookup, which
    nothing can interrupt."""
    before = _ends.set(monotonic() + seconds)
    try:
        yield
    finally:
        _ends.reset(before)


def time_for_one_read() -> float:
    """PULSE_DEPENDENCY_TIMEOUT_S, or what within() has left when that is less."""
    ends = _ends.get()
    if ends is None:
        return settings.PULSE_DEPENDENCY_TIMEOUT_S
    left = ends - monotonic()
    # Under a millisecond is 0 to Postgres, which reads it as no limit.
    if left < 0.001:
        raise OutOfTime("no time left")
    return min(settings.PULSE_DEPENDENCY_TIMEOUT_S, left)


def in_each_organization[T](work: Callable[[datetime], T]) -> list[tuple[str, T]]:
    """(slug, work(now)) for each active organization, `now` the database clock when
    the signal starts. Each organization in a transaction of its own, so no lock
    outlives its visit. The signal has PULSE_DEPENDENCY_TIMEOUT_S in all: each
    statement may take what is left, and once nothing is left, or a statement is
    cancelled for it, the remaining organizations are not visited: OverBudget, or
    OutOfTime when within() left it less. Any other failure raises."""
    from orgs import tenancy

    budget_s = time_for_one_read()
    cut_short = budget_s < settings.PULSE_DEPENDENCY_TIMEOUT_S
    over = OutOfTime if cut_short else OverBudget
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
        with statements_timed_out(connection, int(budget_s * 1000)):
            now = database_clock()
            found = tenancy.in_each_organization("pipeline signal", each)
    except DatabaseError as exc:
        if not timed_out(exc):
            raise
        raise over("over budget before any organization") from exc
    if skipped:
        raise over(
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
    whoever asks, so a flood of requests costs the database no more. Those that
    within() had no time for are left out, and then nothing is kept."""
    global _kept
    if _kept is not None and monotonic() - _kept[0] < KEPT_FOR_S:
        judged = _kept[1]
    else:
        judged = _judge_all()
        if len(judged) == len(SIGNALS):
            _kept = (monotonic(), judged)
        for name, verdict in judged.items():
            _log_change(name, verdict)
    return {name: verdict.ok for name, verdict in judged.items()}


def _judge_all() -> dict[str, Verdict]:
    judged: dict[str, Verdict] = {}
    for name, signal in SIGNALS.items():
        try:
            time_for_one_read()
            judged[name] = _judged(name, signal)
        except OutOfTime as exc:
            log.warning("pipeline signal %s was not judged: %s", name, exc)
    return judged


def _judged(name: str, signal: Callable[[], Verdict]) -> Verdict:
    try:
        return signal()
    except OutOfTime:
        raise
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
