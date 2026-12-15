"""What the purge keeps of a monitor (docs/adr/0059): one purged_monitors row and one
incident_summaries row per incident, ids and times only, forgotten with the daily
figures at their horizon."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction

from monitors import daily
from monitors.models import IncidentSummary, PurgedMonitor
from orgs.template import TEMPLATE_SCHEMA

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 11, 10, 0, 30, tzinfo=UTC)


def summary(
    pk: int,
    resolved_at: datetime,
    kind: str = "availability",
    closed_reason: str = "recovered",
) -> IncidentSummary:
    return IncidentSummary.objects.create(
        id=pk,
        monitor_id=7,
        kind=kind,
        opened_at=resolved_at - timedelta(hours=1),
        resolved_at=resolved_at,
        closed_reason=closed_reason,
    )


def purged(pk: int, deleted_at: datetime) -> PurgedMonitor:
    return PurgedMonitor.objects.create(
        id=pk,
        team_id=None,
        deleted_at=deleted_at,
        purge_after=deleted_at + timedelta(days=30),
        purged_at=deleted_at + timedelta(days=30),
    )


def test_the_template_and_each_organization_have_both_tables(acme):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_schema, table_name FROM information_schema.tables"
            " WHERE table_name IN ('purged_monitors', 'incident_summaries')",
        )
        found = set(cursor.fetchall())

    for schema in (TEMPLATE_SCHEMA, acme.schema_name):
        assert {(schema, "purged_monitors"), (schema, "incident_summaries")} <= found


def test_the_kept_rows_hold_ids_times_kinds_and_endings_only():
    assert [field.name for field in PurgedMonitor._meta.fields] == [
        "id",
        "team_id",
        "deleted_at",
        "purge_after",
        "purged_at",
    ]
    assert [field.name for field in IncidentSummary._meta.fields] == [
        "id",
        "monitor_id",
        "kind",
        "opened_at",
        "resolved_at",
        "closed_reason",
    ]


@pytest.mark.parametrize(
    "fields",
    [{"kind": "outage"}, {"closed_reason": "forgotten"}],
)
def test_a_summary_holds_a_known_kind_and_ending_only(fields: dict[str, str]):
    with pytest.raises(IntegrityError), transaction.atomic():
        summary(1, NOW, **fields)


def test_a_summary_is_of_an_ended_incident():
    still_open: dict[str, Any] = {"resolved_at": None}
    with pytest.raises(IntegrityError), transaction.atomic():
        IncidentSummary.objects.create(
            id=1,
            monitor_id=7,
            kind="availability",
            opened_at=NOW,
            closed_reason="recovered",
            **still_open,
        )


def test_the_horizon_forgets_summaries_ended_and_monitors_deleted_before_it(settings):
    settings.PULSE_DAILY_ROLLUP_DAYS = 100
    start = daily.start_of(NOW.date() - timedelta(days=100))
    summary(1, start - timedelta(seconds=1))
    summary(2, start)
    purged(10, start - timedelta(seconds=1))
    purged(11, start)

    daily.forget_days(NOW)

    assert list(IncidentSummary.objects.values_list("id", flat=True)) == [2]
    assert list(PurgedMonitor.objects.values_list("id", flat=True)) == [11]


def test_the_horizon_keeps_an_incident_that_opened_before_it_and_ended_after(
    settings,
):
    settings.PULSE_DAILY_ROLLUP_DAYS = 100
    start = daily.start_of(date(2026, 8, 2))
    summary(1, start + timedelta(minutes=30))

    daily.forget_days(NOW)

    assert IncidentSummary.objects.filter(pk=1).exists()
