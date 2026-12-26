"""From which UTC day each availability target applies, of monitors and of teams
(docs/adr/0065). A day belongs to the version with the newest `effective_from` on or
before it; nothing runs at midnight."""

from datetime import UTC, date, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Exists, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Now, TruncDate

from core.db import database_clock, delete_at_once
from teams.models import Team, TeamTargetVersion

from .models import Monitor, MonitorTargetVersion, MonitorTeamPeriod, PurgedMonitor

type Versions = type[MonitorTargetVersion] | type[TeamTargetVersion]


def start(monitor: Monitor) -> None:
    """A target given at a monitor's creation applies from that day: no figure of the
    monitor is older."""
    MonitorTargetVersion.objects.create(
        monitor_id=monitor.pk,
        effective_from=monitor.created_at.astimezone(UTC).date(),
        availability_target=monitor.availability_target,
    )


def change(versions: Versions, target: Decimal | None, **owner: int) -> None:
    """The target of `owner` (`monitor_id=` or `team_id=`) from the next UTC day on,
    in the transaction that changes its column and holds its row's lock. Replaces what
    was to apply later than today, which is more than tomorrow's version when the
    clock stepped back; the target in force again leaves none."""
    now = database_clock()
    today = now.astimezone(UTC).date()
    history = versions.objects.filter(**owner)
    delete_at_once(history.filter(effective_from__gt=today))
    newest = history.order_by("-effective_from").first()
    if target != (newest and newest.availability_target):
        versions.objects.create(
            **owner,
            effective_from=today + timedelta(days=1),
            availability_target=target,
            set_at=now,
        )


def dates(versions: QuerySet[Any]) -> dict[str, Subquery]:
    """What a read annotates each monitor or team with: the first day of its newest
    version and the target of today. `versions`: the row's own, by OuterRef."""
    newest_first = versions.order_by("-effective_from")
    in_force = newest_first.filter(effective_from__lte=TruncDate(Now(), tzinfo=UTC))
    return {
        "availability_target_from": Subquery(newest_first.values("effective_from")[:1]),
        "availability_target_in_force": Subquery(
            in_force.values("availability_target")[:1]
        ),
    }


def forget(oldest_kept: date) -> None:
    """Delete the versions no day from `oldest_kept` on needs: those replaced by then,
    and those of a monitor or team that no longer has a row or a day kept."""
    monitor = OuterRef("monitor_id")
    has_figures = Exists(Monitor.all_objects.filter(pk=monitor)) | Exists(
        PurgedMonitor.objects.filter(pk=monitor)
    )
    delete_at_once(
        MonitorTargetVersion.objects.filter(
            _replaced(MonitorTargetVersion, "monitor_id", oldest_kept) | ~has_figures
        )
    )
    team = OuterRef("team_id")
    has_figures = Exists(Team.objects.filter(pk=team)) | Exists(
        MonitorTeamPeriod.objects.filter(team_id=team)
    )
    delete_at_once(
        TeamTargetVersion.objects.filter(
            _replaced(TeamTargetVersion, "team_id", oldest_kept) | ~has_figures
        )
    )


def _replaced(versions: Versions, owner: str, by: date) -> Q:
    """Another version of the same `owner` applied after this one, on day `by` at
    the latest."""
    return Q(
        Exists(
            versions.objects.filter(
                **{owner: OuterRef(owner)},
                effective_from__gt=OuterRef("effective_from"),
                effective_from__lte=by,
            )
        )
    )
