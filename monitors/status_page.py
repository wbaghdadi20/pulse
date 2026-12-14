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
from django.core.cache import cache
from django.db.models import F, Q, QuerySet, Window
from django.db.models.functions import RowNumber
from django.utils import timezone
from packaging.version import Version

from orgs import releases, tenancy

from . import state, uptime
from .models import Incident, Monitor

WINDOW_DAYS = 90
RECENT_INCIDENTS = 3
# The last release whose key had no release in it.
LAST_RELEASE_WITHOUT_KEY = "0.2.0"
# Pages the previous release cached hold members of State pickled under this path
# (docs/adr/0041): reading one must not fail while both releases share the cache.
State = state.State


def get_status_page() -> tuple[dict[str, Any], str]:
    """The page and its ETag. Cache-aside: the cached pair if there is one, else
    build it and keep it a while. The page holds plain values only: a Pulse class
    in it would tie the cached entry to one release's module paths."""
    cached: tuple[dict[str, Any], str] | None = cache.get(cache_key())
    if cached is None:
        page = build_status_page()
        cached = (page, etag_of(page))
        cache.set(cache_key(), cached, settings.PULSE_STATUS_CACHE_SECONDS)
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
    tenancy.on_commit(lambda: cache.delete_many(keys))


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
