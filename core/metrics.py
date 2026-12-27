"""The numbers of GET /metrics: Pulse itself, in totals over every organization, read
when asked and never kept by a worker (docs/adr/0066-metrics.md).

Each part reads some of them. A part that cannot be read leaves its metrics out and
is logged: never a partial total, never a 500. No label holds anything an
organization wrote: each value is one of a fixed set.
"""

import fcntl
import json
import logging
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from time import monotonic
from typing import Any, TypeAlias

import redis
from django.conf import settings
from django.db import DatabaseError, connection
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    When,
)
from django.db.models.functions import Coalesce

from core import backup_status, pipeline
from core.db import database_clock, statements_timed_out
from core.errors import AuthenticationError, NotFoundError, TooManyAttemptsError

log = logging.getLogger(__name__)

# A metric's name and its labels.
Series: TypeAlias = tuple[str, tuple[tuple[str, str], ...]]  # noqa: UP040
Figures: TypeAlias = dict[Series, float]  # noqa: UP040

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

KEPT_FOR_S = 15.0
SIZES_KEPT_FOR_S = 15 * 60.0
# For all the reads of a page together, so that a scrape gets its answer before the
# 25 s docs/HEALTH.md tells it to wait (docs/adr/0066-metrics.md, "How long a page
# may take").
PAGE_LIMIT_S = 10.0
# Any file the container's processes share does; nothing is written to it.
LOCKED = Path(__file__)
# Past the oldest age one may be sent at (PULSE_DELIVERY_MAX_AGE_HOURS): a delivery
# expires only then, so a window of that age would never show one that did.
DELIVERIES_WINDOW_PAST_MAX_AGE = timedelta(hours=24)
FAILURES_WINDOW = timedelta(hours=1)
ATTEMPTS_WINDOW = timedelta(minutes=15)
MAIL_WINDOW = timedelta(hours=1)
INVALID_WINDOW = timedelta(minutes=15)
# The default queue (checks and the rest), then those of CELERY_TASK_ROUTES.
QUEUES = ("celery", "scheduler", "deliveries")
LARGEST_TABLES = ("checks", "check_hours", "deliveries", "delivery_attempts")

# Every metric, in the order written. All are gauges.
METRICS = {
    "pulse_ready": "1 while this signal of /ready/pipeline holds, else 0.",
    "pulse_redis_up": "1 when the broker's and the cache's Redis answer a PING, else 0.",
    "pulse_queue_length": "Messages waiting in this queue of the broker.",
    "pulse_scheduler_lag_seconds": (
        "How long the most overdue monitor has waited to be queued for its check."
    ),
    "pulse_check_lag_seconds": (
        "The longest a monitor is past the time its next result was due."
    ),
    "pulse_missing_checks": "Monitors whose last result is past its freshness limit.",
    "pulse_monitors": "Monitors in this state.",
    "pulse_invalid_checks": (
        "Checks of the last 15 minutes that judged nothing: Pulse's own network failed."
    ),
    "pulse_deliveries": (
        "Deliveries in this state, made in the last PULSE_DELIVERY_MAX_AGE_HOURS + 24 h."
    ),
    "pulse_oldest_unsent_delivery_seconds": (
        "How long the most overdue delivery has been due and not sent."
    ),
    "pulse_delivery_attempts": "Attempts of the last 15 minutes that ended.",
    "pulse_delivery_failures": (
        "Deliveries that failed for good, last tried in the last hour."
    ),
    "pulse_outgoing_mail": "Messages of the last hour, by what became of them.",
    "pulse_backup_last_success_timestamp_seconds": (
        "When the last good dump finished, in Unix seconds."
    ),
    "pulse_backup_state": (
        "1 for the state of the dumps and of their off-site copies, 0 for the others."
    ),
    "pulse_backup_offsite_last_success_timestamp_seconds": (
        "When the newest dump with a checked off-site copy was made, in Unix seconds."
    ),
    "pulse_backup_offsite_required": (
        "0 when this installation has decided against an off-site copy, else 1."
    ),
    "pulse_database_bytes": (
        "Size of Pulse's database. Not the disk's free space: watch that on the host."
    ),
    "pulse_largest_table_bytes": (
        "Size of this table and its indexes, over every organization."
    ),
}


def series(metric: str, **labels: str) -> Series:
    return metric, tuple(labels.items())


# --- the answer, kept for 15 s ------------------------------------------------------

_kept: tuple[float, str] | None = None
_kept_sizes: tuple[float, Figures] | None = None


def require_token(authorization: str) -> None:
    """The metrics token's holder only. With no token set there is no such page."""
    if not settings.PULSE_METRICS_TOKEN:
        raise NotFoundError("Not found.")
    if not pipeline.holds_metrics_token(authorization):
        raise AuthenticationError("Missing or wrong metrics token.")


def exposition() -> str:
    """Prometheus text format 0.0.4, computed at most every 15 s in this process and
    by one process at a time."""
    global _kept
    if _kept is None or monotonic() - _kept[0] >= KEPT_FOR_S:
        with _alone(), pipeline.within(PAGE_LIMIT_S):
            text = _text(_figures())
        _kept = (monotonic(), text)
    return _kept[1]


@contextmanager
def _alone() -> Iterator[None]:
    """However many ask, scrapes hold one of api's processes. A file lock and not
    Redis or Postgres: the page answers without them, and a process that is killed
    lets go of it."""
    with LOCKED.open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TooManyAttemptsError(retry_after=int(PAGE_LIMIT_S)) from None
        yield


def forget() -> None:
    """As a new process: nothing kept."""
    global _kept, _kept_sizes
    _kept = _kept_sizes = None


def _figures() -> Figures:
    signals = pipeline.verdicts()
    figures: Figures = {
        series("pulse_ready", signal=name): ok for name, ok in signals.items()
    }
    if "redis" in signals:
        figures[series("pulse_redis_up")] = signals["redis"]
    figures |= _read("backups", _backups)
    # With Redis or Postgres gone, each part would wait for the same timeout again.
    if signals.get("redis"):
        figures |= _read("queues", _queues)
    if _database_answers():
        figures |= _read("organizations", _organizations)
        figures |= _read("mail", _mail)
        figures |= _read("sizes", _sizes)
    return figures


def _read(part: str, read: Callable[[], Figures]) -> Figures:
    try:
        return read()
    except Exception:
        log.warning("metrics: %s could not be read", part, exc_info=True)
        return {}


def _text(figures: Figures) -> str:
    lines = []
    for metric, meaning in METRICS.items():
        written = [
            f"{metric}{_labels(labels)} {_number(value)}"
            for (name, labels), value in figures.items()
            if name == metric
        ]
        if written:
            lines += [f"# HELP {metric} {meaning}", f"# TYPE {metric} gauge", *written]
    return "\n".join(lines) + "\n"


def _labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{name}="{value}"' for name, value in labels) + "}"


def _number(value: float) -> str:
    return str(int(value)) if value == int(value) else f"{value:.3f}"


# --- outside Postgres ---------------------------------------------------------------


def _queues() -> Figures:
    timeout = pipeline.time_for_one_read()
    client = redis.Redis.from_url(
        settings.CELERY_BROKER_URL,
        socket_connect_timeout=timeout,
        socket_timeout=timeout,
    )
    try:
        with client.pipeline(transaction=False) as asked:
            for queue in QUEUES:
                asked.llen(queue)
            lengths = asked.execute()
    finally:
        client.close()
    return {
        series("pulse_queue_length", queue=queue): length
        for queue, length in zip(QUEUES, lengths, strict=True)
    }


def _backups() -> Figures:
    status = backup_status.read()
    judged = backup_status.judge(status)
    figures: Figures = {
        series("pulse_backup_offsite_required"): settings.PULSE_OFFSITE_BACKUP_REQUIRED
    }
    for copies, held, states in (
        ("dumps", judged.dumps, backup_status.OF_DUMPS),
        ("offsite", judged.offsite, list(backup_status.CopyState)),
    ):
        for state in states:
            figures[series("pulse_backup_state", copies=copies, state=state)] = (
                state is held
            )
    if status is None:
        return figures
    for metric, made in (
        ("pulse_backup_last_success_timestamp_seconds", status.dumps),
        ("pulse_backup_offsite_last_success_timestamp_seconds", status.offsite),
    ):
        if made.last_good_at is not None:
            figures[series(metric)] = made.last_good_at
    return figures


# --- every organization, one visit each ---------------------------------------------


def _database_answers() -> bool:
    try:
        pipeline.time_for_one_read()
        connection.ensure_connection()
    except DatabaseError, pipeline.OutOfTime:
        log.warning("metrics: Postgres was not read", exc_info=True)
        return False
    return True


def _organizations() -> Figures:
    from monitors.state import State
    from notifications.models import DestinationType

    lags = dict.fromkeys(
        map(
            series,
            (
                "pulse_scheduler_lag_seconds",
                "pulse_check_lag_seconds",
                "pulse_oldest_unsent_delivery_seconds",
            ),
        ),
        0.0,
    )
    # A total of nothing is 0, not absent.
    totals: Counter[Series] = Counter(
        {
            series("pulse_missing_checks"): 0,
            series("pulse_invalid_checks"): 0,
            **{series("pulse_monitors", state=state): 0 for state in State.values},
            **{series("pulse_deliveries", state=state): 0 for state in _unsent()},
            **{
                series("pulse_delivery_attempts", type=kind, outcome=outcome): 0
                for kind in DestinationType.values
                for outcome in ("ok", "failed")
            },
        }
    )
    for _, here in pipeline.in_each_organization(_here):
        for lag, seconds in here.lags.items():
            lags[lag] = max(lags[lag], seconds)
        totals.update(here.totals)
    return {**lags, **totals}


@dataclass(frozen=True)
class Here:
    """One organization's part: its lags, of which the longest counts, its totals."""

    lags: Figures
    totals: Counter[Series]


def _here(now: datetime) -> Here:
    statement, params = _questions(now)
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        answers = [(question, json.loads(row)) for question, row in cursor]

    lags: Figures = {}
    totals: Counter[Series] = Counter()

    def lag(metric: str, due: str | None) -> None:
        if due is not None:
            late = (now - datetime.fromisoformat(due)).total_seconds()
            lags[series(metric)] = max(lags.get(series(metric), 0.0), late)

    for question, row in answers:
        match question:
            case "monitors":
                lag("pulse_scheduler_lag_seconds", row["check_due"])
                lag("pulse_check_lag_seconds", row["result_due"])
                totals[series("pulse_monitors", state=row["state"])] = row["n"]
                totals[series("pulse_missing_checks")] += row["missing"]
                totals[series("pulse_invalid_checks")] += row["invalid"]
            case "overdue":
                lag("pulse_oldest_unsent_delivery_seconds", row["due"])
            case "deliveries":
                totals[series("pulse_deliveries", state=row["status"])] = row["n"]
            case "attempts":
                outcome = "ok" if row["sent"] else "failed"
                key = series(
                    "pulse_delivery_attempts", type=row["type"], outcome=outcome
                )
                totals[key] = row["n"]
            case "failures":
                key = series(
                    "pulse_delivery_failures", type=row["type"], reason=row["reason"]
                )
                totals[key] = row["n"]
    return Here(lags, totals)


@lru_cache(maxsize=1)
def _questions(now: datetime) -> tuple[str, tuple[Any, ...]]:
    """One statement asking an organization everything: a row per answer, with its
    question's name. The SQL is every organization's, the search_path choosing the
    tables, so Django writes it once per computation and not once per visit: that
    was more than half of the time with 100 organizations."""
    parts: list[str] = []
    params: list[Any] = []
    for question, asked in {**_of_monitors(now), **_of_deliveries(now)}.items():
        sql, its_params = asked.query.sql_with_params()
        parts.append(f"SELECT '{question}', row_to_json(q)::text FROM ({sql}) q")
        params += its_params
    return " UNION ALL ".join(parts), tuple(params)


def _of_monitors(now: datetime) -> dict[str, QuerySet[Any, Any]]:
    from monitors import state
    from monitors.models import Check, CheckOutcome, Monitor

    expected = state.expected_fresh(now)
    # Monitor by monitor, on (monitor, checked_at): no index leads with the time alone.
    invalid = (
        Check.objects.filter(
            monitor_id=OuterRef("pk"),
            checked_at__gt=now - INVALID_WINDOW,
            outcome=CheckOutcome.INVALID,
        )
        .order_by()
        .values("monitor_id")
        .annotate(n=Count("pk"))
        .values("n")
    )
    monitors = Monitor.objects.annotate(
        since=state.expected_since(),
        state=state.state_in_sql(now),
        its_invalid=Coalesce(Subquery(invalid), 0),
    )
    return {
        "monitors": monitors.order_by()
        .values("state")
        .annotate(
            n=Count("pk"),
            check_due=Min("next_check_at"),
            result_due=Min(state.result_due(), filter=expected),
            missing=Count("pk", filter=expected & state.stale(now)),
            invalid=Sum("its_invalid"),
        )
    }


def _unsent() -> list[str]:
    from notifications.models import DeliveryStatus

    return [
        DeliveryStatus.PENDING,
        DeliveryStatus.SENDING,
        DeliveryStatus.FAILED,
        DeliveryStatus.EXPIRED,
    ]


def _of_deliveries(now: datetime) -> dict[str, QuerySet[Any, Any]]:
    from notifications.deliveries import max_age
    from notifications.models import (
        WAITING,
        AttemptOutcome,
        Delivery,
        DeliveryAttempt,
        DeliveryStatus,
    )

    earlier = Delivery.objects.filter(
        destination_id=OuterRef("destination_id"),
        ordering_key=OuterRef("ordering_key"),
        sequence__lt=OuterRef("sequence"),
        status__in=WAITING,
    )
    # A lease that ran out: its process died, and the delivery is due again.
    due = Case(
        When(status=DeliveryStatus.SENDING, then=F("lease_expires_at")),
        default=F("next_attempt_at"),
    )
    attempts = DeliveryAttempt.objects.order_by().annotate(
        type=F("delivery__destination__type")
    )
    return {
        "overdue": Delivery.objects.filter(~Exists(earlier), status__in=WAITING)
        .order_by()
        .values("status")
        .annotate(due=Min(due)),
        "deliveries": Delivery.objects.filter(
            created_at__gt=now - max_age() - DELIVERIES_WINDOW_PAST_MAX_AGE,
            status__in=_unsent(),
        )
        .order_by()
        .values("status")
        .annotate(n=Count("pk")),
        "attempts": attempts.filter(
            started_at__gt=now - ATTEMPTS_WINDOW, outcome__isnull=False
        )
        .values("type", sent=Q(outcome=AttemptOutcome.SENT))
        .annotate(n=Count("pk")),
        # No column says when a delivery ended: its last attempt does, near enough.
        "failures": attempts.filter(
            started_at__gt=now - FAILURES_WINDOW,
            delivery__status=DeliveryStatus.FAILED,
            number=F("delivery__attempts"),
        )
        .values("type", reason=F("delivery__reason"))
        .annotate(n=Count("pk")),
    }


# --- the installation's own ---------------------------------------------------------


def _mail() -> Figures:
    from core.models import OutgoingMail

    with statements_timed_out(connection, _budget_ms()):
        counted = (
            OutgoingMail.objects.filter(created_at__gt=database_clock() - MAIL_WINDOW)
            .values_list("kind", "result")
            .annotate(n=Count("pk"))
        )
        return {
            series("pulse_outgoing_mail", kind=kind, result=result): n
            for kind, result, n in counted
        }


def _budget_ms() -> int:
    return int(pipeline.time_for_one_read() * 1000)


# In one statement, so that both have one time limit.
BYTES = """
SELECT NULL AS name, pg_database_size(current_database())
UNION ALL
SELECT c.relname, sum(pg_total_relation_size(c.oid))
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND c.relname = ANY(%s) AND n.nspname <> 'public'
GROUP BY c.relname
"""


def _sizes() -> Figures:
    """Read at most every 15 minutes: Postgres asks the disk about every file."""
    global _kept_sizes
    if _kept_sizes is None or monotonic() - _kept_sizes[0] >= SIZES_KEPT_FOR_S:
        with (
            statements_timed_out(connection, _budget_ms()),
            connection.cursor() as cursor,
        ):
            cursor.execute(BYTES, [list(LARGEST_TABLES)])
            figures: Figures = {
                series("pulse_database_bytes")
                if table is None
                else series("pulse_largest_table_bytes", table=table): float(size)
                for table, size in cursor
            }
        _kept_sizes = (monotonic(), figures)
    return _kept_sizes[1]
