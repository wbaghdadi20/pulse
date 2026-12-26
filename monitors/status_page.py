"""The public status page: each public monitor's state, 90-day uptime and latest incidents.

Why it is cached this way: docs/adr/0009-status-page-cache.md
"""

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.cache import cache, caches
from django.db.models import F, Q, QuerySet, Window
from django.db.models.functions import RowNumber
from django.utils import timezone
from django.utils.connection import ConnectionProxy
from packaging.version import Version
from redis.exceptions import RedisError

from core.redis_guard import Fallback
from core.system_checks import MAX_STATUS_CACHE_SECONDS
from orgs import lookup, releases, tenancy
from orgs.errors import OrganizationGone

from . import state, uptime
from .models import Incident, Monitor

WINDOW_DAYS = 90
RECENT_INCIDENTS = 3
# The last release whose key had no release in it.
LAST_RELEASE_WITHOUT_KEY = "0.2.0"
# Left by a deletion's commit in place of its page, as long as any page is kept.
GONE = "organization_deleted"
GONE_SECONDS = MAX_STATUS_CACHE_SECONDS
CachedPage = tuple[dict[str, Any], str]
# This process's own copies, kept and read only while Redis fails: no other process
# can drop one, so they are short-lived (docs/adr/0067).
local_copies = ConnectionProxy(caches, "status-local")
LOCAL_SECONDS = 5
built_here = Fallback("status pages are built from Postgres")
# Pages the previous release cached hold members of State pickled under this path
# (docs/adr/0041): reading one must not fail while both releases share the cache.
State = state.State


def served_page() -> CachedPage | None:
    """The cached page and its ETag, or None on a miss. OrganizationGone when the
    organization is deleted: told by the marker on a hit, and on a miss by its row,
    read before any table of its schema (docs/adr/0061)."""
    cached = _kept()
    if _gone(cached):
        raise OrganizationGone
    assert not isinstance(cached, str)
    return cached


def is_served() -> bool:
    """As served_page, for a view outside DRF."""
    return not _gone(_kept())


def _kept() -> CachedPage | str | None:
    """What the cache holds; while Redis fails, what this process does."""
    kept: CachedPage | str | None
    try:
        kept = cache.get(cache_key())
    except RedisError as exc:
        built_here.used(exc)
        kept = local_copies.get(cache_key())
    else:
        built_here.over()
    return kept


def _keep(value: CachedPage | str) -> None:
    seconds = settings.PULSE_STATUS_CACHE_SECONDS
    try:
        cache.add(cache_key(), value, seconds)
    except RedisError:
        local_copies.add(cache_key(), value, min(seconds, LOCAL_SECONDS))


def _gone(cached: CachedPage | str | None) -> bool:
    if cached == GONE:
        return True
    if cached is None and lookup.serving(tenancy.current_schema()) is None:
        # A page's lifetime: a restore that commits after the read shows within it.
        _keep(GONE)
        return True
    return False


def get_status_page(cached: CachedPage | None = None) -> CachedPage:
    """The page and its ETag: `cached`, the pair served_page() read, else built now
    and kept a while. The page holds plain values only: a Pulse class
    in it would tie the cached entry to one release's module paths. Added, never
    set: a page built from rows read before a deletion's commit must not replace the
    marker that commit left."""
    if cached is None:
        page = build_status_page()
        cached = (page, etag_of(page))
        _keep(cached)
    return cached


def cache_key(release: str | None = None) -> str:
    """The key `release` (this one by default) keeps its page under. With the
    release: while two releases serve, neither serves a page the other built, whose
    shape may differ (docs/adr/0048). The schema is added by the cache's key
    function."""
    release = release or releases.RELEASE
    if Version(release) <= Version(LAST_RELEASE_WITHOUT_KEY):
        return "status:page"
    return f"status:page:{release}"


def etag_of(page: dict[str, Any]) -> str:
    """The same for two pages that say the same about the monitors.

    generated_at is left out: it changes every time the page is rebuilt, and a
    rebuilt page that says nothing new should still be "not modified". Two such
    pages are equivalent, not byte for byte identical, which is what a weak
    validator (W/) means.
    """
    monitors = json.dumps(page["monitors"], sort_keys=True, default=str)
    return f'W/"{hashlib.sha256(monitors.encode()).hexdigest()[:32]}"'


def invalidate() -> None:
    """Drop the cached page once the current transaction has committed.

    Not before: a request arriving in between would rebuild the page from the old
    rows and cache that for a full TTL. The page of the organization that changed:
    the key is the schema's. The previous release's page too: while both serve, a
    monitor made private or deleted must leave both.
    """
    keys = [cache_key(), cache_key(releases.PREVIOUS_RELEASE)]

    def drop() -> None:
        # First: Redis may fail.
        local_copies.delete_many(keys)
        cache.delete_many(keys)

    tenancy.on_commit(drop)


def forget_for_deletion() -> None:
    """Once the organization's deletion has committed: the marker in place of this
    release's page, so every process answers 404 from then on, and the previous
    release's page dropped."""
    current, previous = cache_key(), cache_key(releases.PREVIOUS_RELEASE)

    def leave_marker() -> None:
        local_copies.set(current, GONE, LOCAL_SECONDS)
        cache.set(current, GONE, GONE_SECONDS)
        cache.delete(previous)

    tenancy.on_commit(leave_marker)


def build_status_page(now: datetime | None = None) -> dict[str, Any]:
    """Eight queries at most, however many monitors there are. Only the organization's
    is_public monitors, whatever their team or contact: nothing about a private one is
    read, let alone shown."""
    now = now or timezone.now()

    # Joins through monitor__ are not filtered by its manager: said here.
    public = Q(monitor__is_public=True, monitor__deleted_at__isnull=True)
    stats = uptime.totals(public, WINDOW_DAYS, now)
    since = now - timedelta(days=WINDOW_DAYS)
    covered = uptime.coverage(Q(is_public=True), since, now)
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
            **_uptime(stats.get(monitor.pk), covered.get(monitor.pk, {})),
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


def _uptime(
    totals: uptime.Totals | None, covered: Mapping[date, uptime.Coverage]
) -> dict[str, Any]:
    summary = uptime.summarise(totals, uptime.in_all(covered))
    return {
        "uptime_percent": summary["uptime_percent"],
        "maintenance_percent": summary["maintenance_percent"],
        "p95_latency_ms": summary["p95_latency_ms"],
        "coverage_percent": summary["coverage_percent"],
        "hours_without_checks": summary["hours_without_checks"],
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
