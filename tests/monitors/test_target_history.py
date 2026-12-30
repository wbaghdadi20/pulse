"""From which UTC day each availability target applies, for a monitor and for a team
(docs/adr/0065, part 3). Two changes at once: test_target_history_race.py."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from audit.models import AuditEvent
from core.db import database_clock, violated_constraint
from monitors import daily, target_history
from monitors.models import (
    Monitor,
    MonitorTargetVersion,
    MonitorTeamPeriod,
    PurgedMonitor,
)
from orgs import services as orgs
from teams.models import Team, TeamTargetVersion
from tests.conftest import MONITOR_PAYLOAD, create_monitor, create_team

pytestmark = pytest.mark.django_db

DAY = timedelta(days=1)
NOON = datetime(2026, 11, 10, 12, tzinfo=UTC)
TODAY = NOON.date()

History = list[tuple[date, Decimal | None]]


@dataclass(frozen=True)
class Kind:
    """A monitor or a team: what has a target."""

    name: str
    create: Callable[..., Monitor | Team]
    path: str
    versions: type[MonitorTargetVersion] | type[TeamTargetVersion]
    constraint: str

    def history(self, pk: int) -> History:
        rows = self.versions.objects.filter(**{f"{self.name}_id": pk})
        return list(
            rows.order_by("effective_from").values_list(
                "effective_from", "availability_target"
            )
        )

    def keep(self, pk: int, effective_from: date, target: str | None) -> None:
        """A version as an earlier change left it."""
        self.versions.objects.create(
            **{f"{self.name}_id": pk},
            effective_from=effective_from,
            availability_target=target and Decimal(target),
        )


MONITOR = Kind(
    "monitor", create_monitor, "monitors", MonitorTargetVersion, "monitor_target"
)
TEAM = Kind("team", create_team, "teams", TeamTargetVersion, "team_target")
each_kind = pytest.mark.parametrize("kind", [MONITOR, TEAM], ids=lambda k: k.name)


@pytest.fixture
def clock(monkeypatch) -> Callable[[datetime], None]:
    """Sets the database clock a change of target reads."""

    def at(moment: datetime) -> None:
        monkeypatch.setattr(target_history, "database_clock", lambda: moment)

    at(NOON)
    return at


def patch(api: Any, kind: Kind, pk: int, body: dict[str, Any]) -> dict[str, Any]:
    response = api.patch(f"/{kind.path}/{pk}/", body, format="json")
    assert response.status_code == 200, response.content
    answer: dict[str, Any] = response.json()
    return answer


def set_target(api: Any, kind: Kind, pk: int, target: str | None) -> dict[str, Any]:
    return patch(api, kind, pk, {"availability_target": target})


# --- a change -------------------------------------------------------------------------


@each_kind
@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 11, 10, 0, 0, tzinfo=UTC),
        datetime(2026, 11, 10, 23, 59, 59, 999999, tzinfo=UTC),
        # 01:30 on the 11th in Beirut is still the 10th in UTC.
        datetime(2026, 11, 11, 1, 30, tzinfo=timezone(timedelta(hours=2))),
    ],
    ids=["at midnight", "just before midnight", "another day elsewhere"],
)
def test_a_change_applies_from_the_next_utc_day(api, clock, kind, moment):
    clock(moment)
    row = kind.create()

    set_target(api, kind, row.pk, "99.9")

    assert kind.history(row.pk) == [(TODAY + DAY, Decimal("99.9"))]


@each_kind
def test_a_version_says_when_it_was_set(api, clock, kind):
    row = kind.create()

    set_target(api, kind, row.pk, "99.9")

    assert kind.versions.objects.get().set_at == NOON


@each_kind
def test_the_last_change_of_a_day_wins(api, clock, kind):
    row = kind.create()
    set_target(api, kind, row.pk, "99.9")
    clock(NOON + timedelta(hours=3))

    set_target(api, kind, row.pk, "99.5")

    assert kind.history(row.pk) == [(TODAY + DAY, Decimal("99.5"))]
    assert kind.versions.objects.get().set_at == NOON + timedelta(hours=3)


@each_kind
def test_a_change_on_a_later_day_leaves_the_earlier_days_theirs(api, clock, kind):
    row = kind.create()
    set_target(api, kind, row.pk, "99.9")
    clock(NOON + 5 * DAY)

    set_target(api, kind, row.pk, "99.5")

    assert kind.history(row.pk) == [
        (TODAY + DAY, Decimal("99.9")),
        (TODAY + 6 * DAY, Decimal("99.5")),
    ]


@each_kind
def test_setting_back_the_target_in_force_cancels_the_pending_change(api, clock, kind):
    row = kind.create()
    set_target(api, kind, row.pk, "99.9")
    clock(NOON + 5 * DAY)
    set_target(api, kind, row.pk, "99.5")

    set_target(api, kind, row.pk, "99.9")

    assert kind.history(row.pk) == [(TODAY + DAY, Decimal("99.9"))]


@each_kind
def test_a_first_target_removed_the_same_day_leaves_no_version(api, clock, kind):
    row = kind.create()
    set_target(api, kind, row.pk, "99.9")

    set_target(api, kind, row.pk, None)

    assert kind.history(row.pk) == []


@each_kind
def test_a_removal_is_a_version_too_and_the_target_can_come_back(api, clock, kind):
    row = kind.create()
    for days, target in ((0, "99.9"), (3, None), (6, "99.9")):
        clock(NOON + days * DAY)
        set_target(api, kind, row.pk, target)

    assert kind.history(row.pk) == [
        (TODAY + DAY, Decimal("99.9")),
        (TODAY + 4 * DAY, None),
        (TODAY + 7 * DAY, Decimal("99.9")),
    ]


@each_kind
def test_the_stored_target_again_writes_no_version_and_no_audit_entry(api, clock, kind):
    row = kind.create()
    set_target(api, kind, row.pk, "99.9")
    before = kind.versions.objects.values().get()
    entries = AuditEvent.objects.count()

    for later in (timedelta(hours=1), 5 * DAY):
        clock(NOON + later)
        set_target(api, kind, row.pk, "99.900")
        assert kind.versions.objects.values().get() == before

    assert AuditEvent.objects.count() == entries


@each_kind
def test_a_refused_change_writes_no_version(api, clock, kind):
    kind.create(name="taken")
    row = kind.create(name="shop")

    refused = api.patch(
        f"/{kind.path}/{row.pk}/",
        {"availability_target": "99.9", "name": "taken"},
        format="json",
    )

    assert refused.status_code == 409
    assert kind.history(row.pk) == []


# --- a clock that steps back ----------------------------------------------------------


@each_kind
def test_after_the_clock_stepped_back_a_day_the_last_change_still_wins(
    api, clock, kind
):
    """Set on the 10th and on the 11th, then the clock says the 10th again."""
    row = kind.create()
    set_target(api, kind, row.pk, "99.9")
    clock(NOON + DAY)
    set_target(api, kind, row.pk, "99.5")
    clock(NOON)

    set_target(api, kind, row.pk, "99")

    assert kind.history(row.pk) == [(TODAY + DAY, Decimal("99"))]


def test_a_monitor_created_before_the_clock_stepped_back_takes_the_change(api, clock):
    monitor = create_monitor(availability_target=Decimal("99.9"))
    MONITOR.keep(monitor.pk, TODAY + DAY, "99.9")

    set_target(api, MONITOR, monitor.pk, None)

    assert MONITOR.history(monitor.pk) == []


targets = st.sampled_from([None, Decimal("90"), Decimal("99.5"), Decimal("99.999")])
steps = st.integers(min_value=-2, max_value=3)


def on(history: History, day: date) -> Decimal | None:
    """The target of that day: the newest version from it or before."""
    earlier = [target for start, target in history if start <= day]
    return earlier[-1] if earlier else None


@each_kind
@hypothesis_settings(deadline=None)
@given(changes=st.lists(st.tuples(steps, targets), max_size=8))
def test_whatever_the_dates_a_change_moves_no_day_up_to_its_own(kind, changes):
    """`steps` moves the clock by days, back too."""
    today = TODAY
    owner = {f"{kind.name}_id": 1}
    with transaction.atomic(), pytest.MonkeyPatch.context() as patched:
        for days, target in changes:
            today += days * DAY
            moment = datetime.combine(today, NOON.timetz())
            patched.setattr(target_history, "database_clock", lambda at=moment: at)
            before = kind.history(1)

            target_history.change(kind.versions, target, **owner)

            after = kind.history(1)
            for back in range(30):
                day = today - back * DAY
                assert on(after, day) == on(before, day)
            assert on(after, today + DAY) == target
            assert on(after, date.max) == target
        transaction.set_rollback(True)


# --- a creation -----------------------------------------------------------------------


def test_a_target_given_at_creation_applies_from_that_day(api):
    created = api.post(
        "/monitors/", {**MONITOR_PAYLOAD, "availability_target": "99.9"}, format="json"
    )

    assert created.status_code == 201, created.content
    monitor = Monitor.objects.get()
    first_day = monitor.created_at.astimezone(UTC).date()
    assert MONITOR.history(monitor.pk) == [(first_day, Decimal("99.9"))]
    shown = created.json()
    assert shown["availability_target_from"] == first_day.isoformat()
    assert shown["availability_target_in_force"] == "99.900"


def test_a_target_changed_on_the_creation_day_applies_from_the_next(api, clock):
    monitor = create_monitor(availability_target=Decimal("99.9"))
    MONITOR.keep(monitor.pk, TODAY, "99.9")

    set_target(api, MONITOR, monitor.pk, "99.5")

    assert MONITOR.history(monitor.pk) == [
        (TODAY, Decimal("99.9")),
        (TODAY + DAY, Decimal("99.5")),
    ]


def test_a_monitor_and_a_team_created_without_a_target_have_no_version(api):
    monitor = api.post("/monitors/", MONITOR_PAYLOAD, format="json").json()
    team = api.post("/teams/", {"name": "ERP"}, format="json").json()

    for shown in (monitor, team):
        assert shown["availability_target_from"] is None
        assert shown["availability_target_in_force"] is None
    assert not MonitorTargetVersion.objects.exists()
    assert not TeamTargetVersion.objects.exists()


# --- what the API shows ---------------------------------------------------------------


def utc_today() -> date:
    return database_clock().astimezone(UTC).date()


def shown_target(answer: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """As last set, from which day, and the one in force."""
    return (
        answer["availability_target"],
        answer["availability_target_from"],
        answer["availability_target_in_force"],
    )


@each_kind
def test_a_pending_change_is_shown_beside_the_target_in_force(api, kind):
    row = kind.create(availability_target=Decimal("99.9"))
    today = utc_today()
    kind.keep(row.pk, today, "99.9")

    changed = set_target(api, kind, row.pk, "99.5")

    pending = ("99.500", (today + DAY).isoformat(), "99.900")
    assert shown_target(changed) == pending
    assert shown_target(api.get(f"/{kind.path}/{row.pk}/").json()) == pending
    (listed,) = api.get(f"/{kind.path}/").json()["results"]
    assert shown_target(listed) == pending


@each_kind
def test_a_pending_removal_shows_when_it_applies(api, kind):
    row = kind.create(availability_target=Decimal("99.9"))
    today = utc_today()
    kind.keep(row.pk, today - DAY, "99.9")

    removed = set_target(api, kind, row.pk, None)

    assert shown_target(removed) == (None, (today + DAY).isoformat(), "99.900")


@each_kind
def test_a_target_is_in_force_from_its_day_on(api, kind):
    row = kind.create(availability_target=Decimal("99.5"))
    today = utc_today()
    kind.keep(row.pk, today - 9 * DAY, "99.9")
    kind.keep(row.pk, today, "99.5")

    shown = api.get(f"/{kind.path}/{row.pk}/").json()

    assert shown_target(shown) == ("99.500", today.isoformat(), "99.500")


@each_kind
def test_a_day_sent_in_the_body_is_ignored(api, clock, kind):
    row = kind.create()

    patch(
        api,
        kind,
        row.pk,
        {
            "availability_target": "99.9",
            "effective_from": "2026-01-01",
            "availability_target_from": "2026-01-01",
            "availability_target_in_force": "90",
        },
    )

    assert kind.history(row.pk) == [(TODAY + DAY, Decimal("99.9"))]


def test_every_other_answer_about_a_monitor_shows_its_target_too(api, team):
    monitor = create_monitor(availability_target=Decimal("99.9"))
    today = utc_today()
    MONITOR.keep(monitor.pk, today, "99.9")
    expected = ("99.900", today.isoformat(), "99.900")
    path = f"/monitors/{monitor.pk}/"

    renamed = api.patch(path, {"name": "Till"}, format="json")
    moved = api.put(f"{path}team/", {"team_id": team.pk}, format="json")
    contact = api.put(f"{path}contact/", {"contact_id": None}, format="json")
    api.delete(path)
    (deleted,) = api.get("/monitors/deleted/").json()["results"]
    restored = api.post(f"{path}restore/")

    for answer in (renamed.json(), moved.json(), contact.json(), deleted):
        assert shown_target(answer) == expected
    assert shown_target(restored.json()) == expected
    assert MONITOR.history(monitor.pk) == [(today, Decimal("99.9"))]


@each_kind
def test_a_list_takes_the_same_queries_however_many_rows_and_versions(api, kind):
    def queries() -> int:
        with CaptureQueriesContext(connection) as seen:
            assert api.get(f"/{kind.path}/").status_code == 200
        return len(seen)

    first = kind.create(name="first")
    kind.keep(first.pk, TODAY, "99.9")
    alone = queries()
    for number in range(5):
        row = kind.create(name=f"row {number}")
        for days in range(4):
            kind.keep(row.pk, TODAY + days * DAY, "99.9")

    assert queries() == alone


# --- the database's rules -------------------------------------------------------------


@each_kind
def test_two_versions_of_one_day_are_refused_by_name(kind):
    kind.keep(1, TODAY, "99.9")

    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        kind.keep(1, TODAY, None)

    assert violated_constraint(refused.value) == f"uq_{kind.constraint}_version"


@each_kind
@pytest.mark.parametrize("target", ["89.999", "100"])
def test_a_target_out_of_range_is_refused_by_name(kind, target):
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        kind.keep(1, TODAY, target)

    assert violated_constraint(refused.value) == f"ck_{kind.constraint}_version_range"


@each_kind
def test_one_organizations_targets_are_not_in_another(api, globex, clock, kind):
    row = kind.create()

    set_target(api, kind, row.pk, "99.9")

    assert kind.versions.objects.count() == 1
    with globex:
        assert not kind.versions.objects.exists()


def test_a_new_organization_records_targets():
    """Its schema is cloned from the template: the tables come with it."""
    org = orgs.create_organization("Initech", "initech", by="test")

    with org:
        target_history.change(MonitorTargetVersion, Decimal("99.9"), monitor_id=1)
        target_history.change(TeamTargetVersion, Decimal("99.9"), team_id=1)

        assert MonitorTargetVersion.objects.count() == 1
        assert TeamTargetVersion.objects.count() == 1


# --- what is kept ---------------------------------------------------------------------

OLDEST_KEPT = TODAY - timedelta(days=100)


@pytest.fixture
def keeps_100_days(settings) -> None:
    settings.PULSE_DAILY_ROLLUP_DAYS = 100


@each_kind
@pytest.mark.usefixtures("keeps_100_days")
def test_the_version_in_force_on_the_oldest_day_kept_stays(kind):
    row = kind.create()
    kind.keep(row.pk, OLDEST_KEPT - 900 * DAY, "99.9")
    kind.keep(row.pk, OLDEST_KEPT - 500 * DAY, None)
    kind.keep(row.pk, OLDEST_KEPT + DAY, "99.5")

    daily.forget_days(NOON)

    assert kind.history(row.pk) == [
        (OLDEST_KEPT - 500 * DAY, None),
        (OLDEST_KEPT + DAY, Decimal("99.5")),
    ]


@each_kind
@pytest.mark.usefixtures("keeps_100_days")
def test_a_version_that_starts_on_the_oldest_day_kept_replaces_the_one_before(kind):
    row, other = kind.create(name="one"), kind.create(name="other")
    kind.keep(row.pk, OLDEST_KEPT - DAY, "99.9")
    kind.keep(row.pk, OLDEST_KEPT, "99.5")
    kind.keep(other.pk, OLDEST_KEPT - DAY, "99")

    daily.forget_days(NOON)

    assert kind.history(row.pk) == [(OLDEST_KEPT, Decimal("99.5"))]
    assert kind.history(other.pk) == [(OLDEST_KEPT - DAY, Decimal("99"))]


@pytest.mark.usefixtures("keeps_100_days")
def test_a_deleted_and_a_purged_monitors_targets_stay_as_long_as_their_days(api):
    deleted = create_monitor(name="deleted")
    api.delete(f"/monitors/{deleted.pk}/")
    within, past = deleted.pk + 1, deleted.pk + 2
    for pk, day in ((within, OLDEST_KEPT), (past, OLDEST_KEPT - DAY)):
        at = datetime.combine(day, NOON.timetz())
        PurgedMonitor.objects.create(
            id=pk, team_id=None, deleted_at=at, purge_after=at, purged_at=at
        )
    for pk in (deleted.pk, within, past, past + 1):
        MONITOR.keep(pk, OLDEST_KEPT - DAY, "99.9")

    daily.forget_days(NOON)

    kept = MonitorTargetVersion.objects.values_list("monitor_id", flat=True)
    assert set(kept) == {deleted.pk, within}


@pytest.mark.usefixtures("keeps_100_days")
def test_a_deleted_teams_targets_stay_while_a_day_kept_had_a_monitor_in_it():
    live = create_team("ERP")
    within, past = live.pk + 1, live.pk + 2
    start = datetime.combine(OLDEST_KEPT, datetime.min.time(), UTC)
    for pk, until in ((within, start), (past, start - timedelta(seconds=1))):
        MonitorTeamPeriod.objects.create(
            monitor_id=1, team_id=pk, since=start - 9 * DAY, until=until
        )
    for pk in (live.pk, within, past):
        TEAM.keep(pk, OLDEST_KEPT - DAY, "99.9")

    daily.forget_days(NOON)

    kept = TeamTargetVersion.objects.values_list("team_id", flat=True)
    assert set(kept) == {live.pk, within}
