"""How much of an incident no check stands for (docs/adr/0065): Pulse was not looking,
so nobody knows what the monitor did then. Read from the checks and the hourly sums,
never stored: not known any more once the checks around its two ends are gone."""

from datetime import datetime, timedelta

from django.db import connection
from django.db.models import Count, F, Min, Q, Sum

from . import estimates, retention, timeline
from .models import Check, CheckHour, FoldedHour, Incident, MonitorIntervalPeriod

# The time checks stand for between two moments, whatever they found: maintenance too.
# From the raw checks alone, so for a stretch of a few hours.
OBSERVED = f"""
    WITH picked AS (
        SELECT id, created_at FROM monitors WHERE id = %(monitor)s
    ),
    cut AS (
        SELECT %(start)s::timestamptz AS raw_from,
               %(start)s::timestamptz
                   - interval '{timeline.LONGEST_SLOT.total_seconds():.0f} seconds'
                   AS periods_from
    ),
    {timeline.ALIVE},
    {timeline.MEASURED}
    SELECT coalesce(sum(judged_ms + maintenance_ms), 0)::bigint FROM measured
"""


# An hour or two while the hourly job runs. Without it nothing else ends the reading.
RAW_AT_MOST = timedelta(days=1)


def unobserved_ms(incident: Incident, now: datetime) -> int | None:
    """Of the time from its opening to its end, or to `now` while it is open. The part
    of the hours at its two ends comes from raw checks, the whole hours between them
    from their sums. None: not known for sure."""
    # What is compared with the slots, which are cut to the millisecond.
    start = _to_the_millisecond(incident.opened_at)
    end = _to_the_millisecond(incident.resolved_at or now)
    monitor_id = incident.monitor_id
    rolled = retention.rolled_up_until()
    # Before the hours are read: the hourly job can end in between.
    waiting = estimates.first_missing() is not None

    first_hour = retention.start_of_hour(start) + retention.HOUR
    last_hour = retention.start_of_hour(end)
    if rolled is not None:
        last_hour = min(last_hour, rolled)
    if rolled is None or last_hour <= first_hour:
        first_hour = last_hour = end  # from raw checks alone

    if max(first_hour - start, end - last_hour) > RAW_AT_MOST:
        return None
    # Any monitor's: an hour without a check has no row to say that it waits.
    if waiting and first_hour < last_hour:
        return None

    standing = _check_standing_at(monitor_id, start)
    if not _interval_known_from(monitor_id, min(start, standing or start)):
        return None
    raw_from = _first_hour_needed(start, standing)
    if raw_from < retention.start_of_hour(now - retention.HOURS_KEPT):
        return None
    between = _summed(monitor_id, first_hour, last_hour)
    if between is None:
        return None
    observed = (
        _measured(monitor_id, start, first_hour)
        + between
        + _measured(monitor_id, last_hour, end)
    )
    # After the reading: what was there after it was there during it. Each stretch from
    # the check that stands for its start, which can be a day older.
    stretches = [
        (raw_from, first_hour),
        (
            _first_hour_needed(last_hour, _check_standing_at(monitor_id, last_hour)),
            end,
        ),
    ]
    if not _all_there(monitor_id, stretches, rolled):
        return None
    return max(0, _ms(end - start) - observed)


def _check_standing_at(monitor_id: int, moment: datetime) -> datetime | None:
    """The newest check that can stand for `moment`."""
    return (
        Check.objects.filter(
            monitor=monitor_id,
            checked_at__gt=moment - timeline.LONGEST_SLOT,
            checked_at__lte=moment,
        )
        .order_by("-checked_at")
        .values_list("checked_at", flat=True)
        .first()
    )


def _first_hour_needed(moment: datetime, standing: datetime | None) -> datetime:
    return retention.start_of_hour(standing or moment - timeline.LONGEST_SLOT)


def _interval_known_from(monitor_id: int, moment: datetime) -> bool:
    """The history of a monitor that v0.2.0 made begins at the upgrade."""
    since = MonitorIntervalPeriod.objects.filter(monitor_id=monitor_id).aggregate(
        first=Min("since")
    )["first"]
    return since is not None and since <= moment


def _summed(monitor_id: int, start: datetime, until: datetime) -> int | None:
    """The time observed in whole hours summed up. None: one kept no time, or only an
    estimate. An hour no check stands for has no row."""
    if start >= until:
        return 0
    found = CheckHour.objects.filter(
        monitor=monitor_id, hour__gte=start, hour__lt=until
    ).aggregate(
        observed=Sum(F("judged_ms") + F("maintenance_ms"), default=0),
        unknown=Count("id", filter=Q(judged_ms__isnull=True) | Q(time_estimated=True)),
    )
    return None if found["unknown"] else int(found["observed"])


def _measured(monitor_id: int, start: datetime, until: datetime) -> int:
    if start >= until:
        return 0
    with connection.cursor() as cursor:
        cursor.execute(
            OBSERVED, {"monitor": monitor_id, "start": start, "until": until}
        )
        ((observed,),) = cursor.fetchall()
    return int(observed)


def _all_there(
    monitor_id: int,
    stretches: list[tuple[datetime, datetime]],
    rolled: datetime | None,
) -> bool:
    """Whether the hours of these stretches still have every check that was summed up,
    each with the interval period it began in: the prune keeps a few checks of an hour
    (an open incident's), and the fold makes one row of an hour's periods."""
    if rolled is None:
        return True
    hours, checks = Q(), Q()
    for start, until in stretches:
        if start < until:
            top = retention.start_of_hour(start)
            hours |= Q(hour__gte=top, hour__lt=until)
            whole = retention.start_of_hour(until - timedelta(microseconds=1))
            checks |= Q(checked_at__gte=top, checked_at__lt=whole + retention.HOUR)
    summed_up = CheckHour.objects.filter(hours, monitor=monitor_id).aggregate(
        n=Sum(F("checks") + F("invalid_checks"), default=0)
    )["n"]
    left = Check.objects.filter(
        checks, monitor=monitor_id, checked_at__lt=rolled
    ).count()
    folded = FoldedHour.objects.filter(hours, monitor_id=monitor_id)
    return left >= summed_up and not folded.exists()


def _to_the_millisecond(moment: datetime) -> datetime:
    return moment.replace(microsecond=moment.microsecond // 1000 * 1000)


def _ms(length: timedelta) -> int:
    return length // timedelta(milliseconds=1)
