"""GET /t/<slug>/reliability/: its query string, who reads it, and one
organization's report never showing another's monitors or teams."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from accounts.models import User
from monitors import reliability
from monitors.errors import DaysNotStoredYet
from monitors.models import CheckDay
from monitors.serializers import DAYS_OR_MONTH, NOT_A_TEAM_FILTER
from orgs.models import Membership
from tests.conftest import (
    client_for,
    create_api_key,
    create_monitor,
    create_team,
    membership_of,
)

pytestmark = pytest.mark.django_db

UNKNOWN_TEAM = "No team of this organization has this id."


def months_allowed() -> str:
    today = datetime.now(UTC).date()
    newest = today.replace(day=1)
    oldest = newest.replace(year=newest.year - 1)
    return f"Give a month from {oldest:%Y-%m} to {newest:%Y-%m}, as YYYY-MM."


def test_with_no_query_it_reports_the_last_30_days(api):
    answer = api.get("/reliability/")

    assert answer.status_code == 200
    assert answer.json()["period"]["days"] == 30


def test_a_month_in_range_is_reported(api):
    month = f"{datetime.now(UTC).date():%Y-%m}"

    answer = api.get("/reliability/", {"month": month})

    assert answer.status_code == 200
    assert answer.json()["period"]["month"] == month


@pytest.mark.parametrize(
    ("query", "errors"),
    [
        ({"days": "14"}, {"days": ['"14" is not a valid choice.']}),
        ({"days": ""}, {"days": ['"" is not a valid choice.']}),
        ({"month": "11-2026"}, None),
        ({"month": "2099-01"}, None),
        ({"month": ""}, None),
        ({"days": "7", "month": "2026-11"}, {"month": [DAYS_OR_MONTH]}),
        ({"team": "abc"}, {"team": [NOT_A_TEAM_FILTER]}),
        ({"team": ""}, {"team": [NOT_A_TEAM_FILTER]}),
        ({"team": "999999"}, {"team": [UNKNOWN_TEAM]}),
    ],
)
def test_a_bad_query_is_a_400_on_its_field(api, query, errors):
    answer = api.get("/reliability/", query)

    assert answer.status_code == 400
    assert answer.json() == (errors or {"month": [months_allowed()]})


def test_a_team_or_none_narrows_it(api):
    erp = create_team("ERP")
    create_monitor(name="erp-api", team=erp)
    create_monitor(name="intranet")

    teams = api.get("/reliability/", {"team": erp.pk}).json()
    none = api.get("/reliability/", {"team": "none"}).json()

    assert [each["name"] for each in teams["monitors"]] == ["erp-api"]
    assert [each["id"] for each in teams["teams"]] == [erp.pk]
    assert [each["name"] for each in none["monitors"]] == ["intranet"]
    assert none["teams"] == []


def test_a_member_in_no_team_reads_it():
    reader = User.objects.create_user("carol@example.com")
    membership_of(reader, role=Membership.Role.MEMBER)
    create_monitor(name="erp-api", team=create_team("ERP"))

    answer = client_for(reader).get("/reliability/")

    assert answer.status_code == 200
    assert [each["name"] for each in answer.json()["monitors"]] == ["erp-api"]


@pytest.mark.parametrize("role", ["member", "admin"])
def test_an_api_key_reads_it(anon, role):
    _, secret = create_api_key(role=role)
    create_monitor(name="erp-api")

    answer = anon.get("/reliability/", HTTP_AUTHORIZATION=f"Bearer {secret}")

    assert answer.status_code == 200
    assert answer.json()["organization"]["monitors"] == 1


def test_another_organizations_team_is_unknown_and_its_monitors_never_appear(
    api, globex
):
    create_monitor(name="acme-shop")
    with globex:
        theirs = create_team("Globex ERP", availability_target=Decimal("99.456"))
        create_monitor(
            None,
            name="globex-erp",
            team=theirs,
            availability_target=Decimal("99.123"),
        )
        CheckDay.objects.create(
            monitor_id=1_000_000,
            day=datetime.now(UTC).date().replace(day=1),
            checks=0,
            failures=0,
            degraded=0,
            maintenance_checks=0,
            maintenance_failures=0,
            maintenance_degraded=0,
            hours_counted=24,
            hours_maintenance=0,
            hours_covered=0,
        )

    refused = api.get("/reliability/", {"team": theirs.pk})
    answer = api.get("/reliability/").json()

    assert refused.status_code == 400
    assert refused.json() == {"team": [UNKNOWN_TEAM]}
    assert [each["name"] for each in answer["monitors"]] == ["acme-shop"]
    assert answer["monitors"][0]["target"] is None
    assert answer["teams"] == []
    assert "99.123" not in str(answer) and "99.456" not in str(answer)


def test_days_not_stored_yet_answer_503_with_retry_after(api, monkeypatch):
    monkeypatch.setattr(reliability, "LIVE_DAYS", 0)
    create_monitor(name="erp-api")

    answer = api.get("/reliability/", {"days": "7"})

    assert answer.status_code == 503
    assert answer["Retry-After"] == "900"
    assert answer.json() == {"detail": DaysNotStoredYet().args[0]}
