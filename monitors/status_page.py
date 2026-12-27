"""The public status page: each public monitor's state, 90-day uptime and latest incidents.

Why it is cached this way: docs/adr/0009-status-page-cache.md. Who builds it, what is
answered meanwhile, and what is never served again: docs/adr/0072-status-page-builds.md
"""

import hashlib
import json
import logging
import math
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.models import F, Q, QuerySet, Window
from django.db.models.functions import RowNumber
from django.utils import timezone
from packaging.version import Version
from redis.exceptions import RedisError

from core.errors import TooManyAttemptsError
from core.system_checks import MAX_STATUS_CACHE_SECONDS
from orgs import lookup, releases, tenancy
from orgs.errors import OrganizationGone

from . import at_once, report_time, state, status_figures, uptime
from .errors import StatusPageNotReady
from .models import Incident, Monitor, StatusPageWithdrawals

log = logging.getLogger(__name__)

WINDOW_DAYS = 90
RECENT_INCIDENTS = 3
# How often the live page asks. Most answers are a 304, so asking often is cheap.
LIVE_POLL_SECONDS = 5
# The last release whose key had no release in it.
LAST_RELEASE_WITHOUT_KEY = "0.2.0"

# Two random tokens, in keys every release shares. A page is stamped with those read
# before its build, and is never served under another generation, nor under none: a
# withdrawal replaces the generation. Any other change replaces the second token, and
# the page is out of date.
GENERATION = "status:generation"
CHANGE = "status:change"
# A lost token costs one build, so this only clears those nobody asks for any more.
TOKEN_SECONDS = 86_400
# The generation of a deleted organization, for longer than any page is kept.
GONE = "organization_deleted"
GONE_SECONDS = 2 * MAX_STATUS_CACHE_SECONDS
# How long a page out of date is there for those who ask while the next one is built:
# until the live page's next poll starts that build, and for the longest build.
KEPT_WHILE_BUILDING_S = math.ceil(
    LIVE_POLL_SECONDS + report_time.FREE_S + report_time.DEADLINE_S
)

CachedPage = tuple[dict[str, Any], str]
# Pages the previous release cached hold members of State pickled under this path
# (docs/adr/0041): reading one must not fail while both releases share the cache.
State = state.State


@dataclass(frozen=True)
class Kept:
    """What the cache holds: the page and its ETag, how many withdrawals there had been
    before it was built, and whether it may be answered as it is."""

    page: CachedPage | None = None
    withdrawals: int = 0
    fresh: bool = False
    cache_answers: bool = True


def served_page() -> Kept:
    """OrganizationGone when the organization is deleted: told by its marker or,
    unless the page is fresh, by its row, read before any table of its schema
    (docs/adr/0061)."""
    kept = _kept()
    if not kept.fresh and lookup.serving(tenancy.current_schema()) is None:
        if kept.cache_answers:
            # A page's lifetime; not over the token of a restore that committed since.
            cache.add(GENERATION, GONE, settings.PULSE_STATUS_CACHE_SECONDS)
        raise OrganizationGone
    return kept


def is_served() -> bool:
    """As served_page, for a view outside DRF."""
    try:
        served_page()
    except OrganizationGone:
        return False
    return True


def _kept() -> Kept:
    try:
        found = cache.get_many([GENERATION, CHANGE, cache_key(), _fresh_key()])
    except RedisError:
        return Kept(cache_answers=False)
    if found.get(GENERATION) == GONE:
        raise OrganizationGone
    if cache_key() not in found:
        return Kept()
    generation, change, *built = found[cache_key()]
    if generation != found.get(GENERATION):
        return Kept()
    fresh = _fresh_key() in found and change == found.get(CHANGE)
    withdrawals, page, etag = built
    return Kept((page, etag), withdrawals, fresh)


def get_status_page(kept: Kept | None = None) -> CachedPage:
    """The page and its ETag. One request at a time builds an organization's page;
    nobody waits for it: the others get the page out of date meanwhile, or
    StatusPageNotReady without one."""
    kept = kept or served_page()
    if kept.fresh and kept.page:
        return kept.page
    with at_once.the_only_status_build() as ours:
        if ours:
            if kept.cache_answers:
                # Another build may have ended since.
                kept = _kept()
                if kept.fresh and kept.page:
                    return kept.page
            try:
                return _built(kept.cache_answers)
            except TooManyAttemptsError:
                pass  # logged by core.places
            except TimeoutError:
                log.warning(
                    "status_build_stopped", extra={"seconds": report_time.DEADLINE_S}
                )
    if kept.page is None:
        raise StatusPageNotReady
    _require_nothing_withdrawn_since(kept.withdrawals)
    return kept.page


def _built(cache_answers: bool) -> CachedPage:
    # Before anything is read: a change committed from here on makes the page out of
    # date, or withdraws it.
    stamp = _stamp() if cache_answers else None
    withdrawals = _withdrawals()
    page = report_time.computed(
        build_status_page,
        budget="status",
        place=at_once.place_for_a_long_status_build,
        counted=cache_answers,
    )
    _require_nothing_withdrawn_since(withdrawals)
    built = (page, etag_of(page))
    if stamp is not None:
        _keep((*stamp, withdrawals), built)
    return built


def _stamp() -> tuple[str, str] | None:
    try:
        generation, change = _token(GENERATION), _token(CHANGE)
    except RedisError:
        return None
    return (generation, change) if generation and change else None


def _token(key: str) -> str | None:
    cache.add(key, _new_token(), TOKEN_SECONDS)
    token: str | None = cache.get(key)
    return token


def _new_token() -> str:
    return uuid.uuid4().hex


def _keep(stamp: tuple[str, str, int], built: CachedPage) -> None:
    """Withdrawn since the last look, it is kept under a stamp nobody accepts any more.
    Plain values only: a Pulse class would tie the entry to one release's module
    paths."""
    fresh_s = settings.PULSE_STATUS_CACHE_SECONDS
    try:
        cache.set(cache_key(), (*stamp, *built), fresh_s + KEPT_WHILE_BUILDING_S)
        cache.set(_fresh_key(), True, fresh_s)
    except RedisError:
        pass


def _require_nothing_withdrawn_since(withdrawals: int) -> None:
    """Postgres's word, which no cache has to have been told, and which a monitor
    public again or an organization restored does not take back."""
    if lookup.serving(tenancy.current_schema()) is None:
        raise OrganizationGone
    if _withdrawals() != withdrawals:
        raise StatusPageNotReady


# As the trigger of migration 0046 does.
COUNT_ONE = """
    INSERT INTO status_page_withdrawals AS counted (id, total) VALUES (1, 1)
    ON CONFLICT (id) DO UPDATE SET total = counted.total + 1
"""


def _withdrawals() -> int:
    total: int | None = StatusPageWithdrawals.objects.values_list(
        "total", flat=True
    ).first()
    return total or 0


def cache_key(release: str | None = None) -> str:
    """The key `release` (this one by default) keeps its page under. With the
    release: while two releases serve, neither serves a page the other built, whose
    shape may differ (docs/adr/0048). The schema is added by the cache's key
    function."""
    release = release or releases.RELEASE
    if Version(release) <= Version(LAST_RELEASE_WITHOUT_KEY):
        return "status:page"
    return f"status:page:{release}"


def _fresh_key() -> str:
    return f"{cache_key()}:fresh"


def etag_of(page: dict[str, Any]) -> str:
    """The same for two pages that say the same about the monitors.

    generated_at is left out: it changes every time the page is rebuilt, and a
    rebuilt page that says nothing new should still be "not modified". Two such
    pages are equivalent, not byte for byte identical, which is what a weak
    validator (W/) means.
    """
    monitors = json.dumps(page["monitors"], sort_keys=True, default=str)
    return f'W/"{hashlib.sha256(monitors.encode()).hexdigest()[:32]}"'


def outdate() -> None:
    """Something the page says changed. Once the current transaction has committed the
    next request builds it again, and whoever asks meanwhile gets the page as it was:
    never for what must no longer be seen, which is withdraw()'s."""

    def replace_token() -> None:
        cache.set(CHANGE, _new_token(), TOKEN_SECONDS)
        cache.delete(cache_key(releases.PREVIOUS_RELEASE))

    tenancy.on_commit(replace_token)


def withdraw() -> None:
    """Something the page shows must no longer be seen. Once the current transaction
    has committed, no page built from what was there before is served again, nor one
    a build now running makes. The previous release's page is dropped too: while both
    serve, a monitor made private or deleted must leave both."""

    def replace_generation() -> None:
        cache.set(GENERATION, _new_token(), TOKEN_SECONDS)
        cache.delete_many([cache_key(), cache_key(releases.PREVIOUS_RELEASE)])

    tenancy.on_commit(replace_generation)


def forget_for_deletion() -> None:
    """withdraw(), for an organization deleted, in its deletion's transaction: every
    process answers 404 from the commit on. No monitor changes, so no trigger counts
    this withdrawal."""
    with connection.cursor() as cursor:
        cursor.execute(COUNT_ONE)

    def leave_marker() -> None:
        cache.set(GENERATION, GONE, GONE_SECONDS)
        cache.delete_many([cache_key(), cache_key(releases.PREVIOUS_RELEASE)])

    tenancy.on_commit(leave_marker)


def build_status_page(now: datetime | None = None) -> dict[str, Any]:
    """Ten queries at most, however many monitors there are. Only the organization's
    is_public monitors, whatever their team or contact: nothing about a private one is
    read, let alone shown."""
    now = now or timezone.now()

    # Joins through monitor__ are not filtered by its manager: said here.
    public = Q(monitor__is_public=True, monitor__deleted_at__isnull=True)
    figures = status_figures.figures(Q(is_public=True), WINDOW_DAYS, now)
    open_kinds: defaultdict[int, set[str]] = defaultdict(set)
    for monitor_id, kind in Incident.objects.filter(
        public, resolved_at__isnull=True
    ).values_list("monitor_id", "kind"):
        open_kinds[monitor_id].add(kind)
    incidents: defaultdict[int, list[dict[str, Any]]] = defaultdict(list)
    for incident in _recent_incidents():
        ending = incident.ending
        incidents[incident.monitor_id].append(
            {
                "id": incident.pk,
                "kind": incident.kind,
                "cause": incident.cause,
                "opened_at": incident.opened_at,
                "resolved_at": incident.resolved_at,
                "closed_reason": None if ending is None else str(ending),
            }
        )
    # Monitors last: one created or deleted while the queries above ran is then
    # simply absent from them, rather than a key that is missing.
    monitors = [
        {
            "id": monitor.pk,
            "name": monitor.name,
            **_state(monitor, open_kinds[monitor.pk], now),
            **_shown(figures.get(monitor.pk, status_figures.NOTHING)),
            "incidents": incidents.get(monitor.pk, []),
        }
        for monitor in Monitor.objects.filter(is_public=True)
        .order_by("name", "id")
        .only("id", "name", "maintenance_until", "last_checked_at", "interval_s")
    ]
    return {"generated_at": now, "window_days": WINDOW_DAYS, "monitors": monitors}


def _state(monitor: Monitor, open_kinds: set[str], now: datetime) -> dict[str, Any]:
    """No last-check time unless the monitor is unknown or stale, when it no longer
    moves: one on every monitor would change the ETag at every check
    (docs/adr/0025)."""
    status = state.state_of(monitor, open_kinds, now)
    return {
        "state": status.state.value,
        "stale": status.stale,
        "not_checked_since": status.not_checked_since,
    }


def _shown(figures: status_figures.Figures) -> dict[str, Any]:
    p95 = figures.p95_latency_ms
    return {
        **uptime.shares(figures.time),
        "p95_latency_ms": None if p95 is None else round(p95),
    }


def _recent_incidents() -> QuerySet[Incident]:
    """Each monitor's latest incidents opened since it was made public, newest first,
    in one query (a window function). One opened while it was private, whose cause
    a team member may have typed, is never listed; still open, it sets the state."""
    newest_first = Window(
        RowNumber(),
        partition_by=F("monitor_id"),
        order_by=[F("opened_at").desc(), F("id").desc()],
    )
    return (
        Incident.objects.filter(
            monitor__is_public=True,
            monitor__deleted_at__isnull=True,
            opened_at__gte=F("monitor__public_since"),
        )
        .annotate(position=newest_first)
        .filter(position__lte=RECENT_INCIDENTS)
        .order_by("monitor_id", "position")
    )
