"""GET /status: what the public page says, and how many queries it takes to say it."""

import io
import pickle
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from accounts.models import User
from monitors import incident_rules, services, state, status_page
from monitors.models import Check, Incident, Monitor
from orgs import lookup, releases
from tests.conftest import (
    MONITOR_PAYLOAD,
    create_monitor,
    mark_deleted,
    mark_restored,
    membership_of,
)
from tests.monitors.test_daily_figures import alive_from

pytestmark = pytest.mark.django_db


def monitored_for_100_days(monitor: Monitor) -> Monitor:
    return alive_from(monitor, timezone.now() - timedelta(days=100))


def make_monitor(name: str) -> Monitor:
    return monitored_for_100_days(create_monitor(name=name, is_public=True))


@pytest.fixture
def monitor(db) -> Monitor:
    """Public, unlike the suite-wide `monitor`: a private one is never on the page.
    Checked just now: one never checked is `unknown`."""
    return monitored_for_100_days(
        create_monitor(is_public=True, last_checked_at=timezone.now())
    )


def add_check(
    monitor: Monitor,
    *,
    outcome: str,
    latency_ms: int,
    age: timedelta,
    during_maintenance: bool = False,
    now: datetime | None = None,
) -> None:
    Check.objects.create(
        monitor=monitor,
        outcome=outcome,
        status_code=500 if outcome == "down" else 200,
        latency_ms=latency_ms,
        checked_at=(now or timezone.now()) - age,
        during_maintenance=during_maintenance,
    )


def page_entry(api, name: str) -> dict[str, Any]:
    response = api.get("/status")
    assert response.status_code == 200
    entries: list[dict[str, Any]] = response.json()["monitors"]
    (entry,) = [m for m in entries if m["name"] == name]
    return entry


def test_a_monitor_with_no_open_incident_is_up(api, monitor):
    assert page_entry(api, monitor.name)["state"] == "up"


def test_a_monitor_with_an_open_incident_is_down(api, monitor):
    Incident.objects.create(monitor=monitor, cause="3 failed checks in a row")

    assert page_entry(api, monitor.name)["state"] == "down"


def test_a_resolved_incident_does_not_keep_a_monitor_down(api, monitor):
    Incident.objects.create(monitor=monitor, resolved_at=timezone.now())

    assert page_entry(api, monitor.name)["state"] == "up"


def test_uptime_and_p95_cover_the_last_90_days(api, monitor):
    add_check(monitor, outcome="up", latency_ms=100, age=timedelta(days=1))
    add_check(monitor, outcome="up", latency_ms=200, age=timedelta(days=89))
    add_check(monitor, outcome="down", latency_ms=300, age=timedelta(days=30))
    add_check(
        monitor, outcome="down", latency_ms=9000, age=timedelta(days=91)
    )  # too old

    entry = page_entry(api, monitor.name)

    assert entry["uptime_percent"] == 66.67
    assert entry["maintenance_percent"] == 0.0
    assert entry["p95_latency_ms"] == 300  # the 3rd of 3


def test_time_in_maintenance_is_left_out_of_uptime_and_shown(api):
    monitor = alive_from(
        create_monitor(interval_s=86_400, is_public=True),
        timezone.now() - timedelta(days=5),
    )
    for days, outcome in ((5, "up"), (4, "up"), (3, "up"), (2, "down")):
        add_check(monitor, outcome=outcome, latency_ms=10, age=timedelta(days=days))
    add_check(
        monitor,
        outcome="down",
        latency_ms=10,
        age=timedelta(days=1),
        during_maintenance=True,
    )

    entry = page_entry(api, monitor.name)

    assert (entry["uptime_percent"], entry["maintenance_percent"]) == (75.0, 20.0)


def test_a_monitor_never_checked_is_all_unobserved(api, monitor):
    entry = page_entry(api, monitor.name)

    assert entry["uptime_percent"] is None
    assert entry["maintenance_percent"] == 0.0
    assert entry["coverage_percent"] == 0.0
    assert entry["p95_latency_ms"] is None
    assert entry["incidents"] == []


def test_numbers_belong_to_their_own_monitor(api, monitor):
    other = make_monitor("other")
    add_check(monitor, outcome="up", latency_ms=10, age=timedelta(hours=1))
    add_check(other, outcome="down", latency_ms=999, age=timedelta(hours=1))
    Incident.objects.create(monitor=other, cause="theirs")

    mine, theirs = page_entry(api, monitor.name), page_entry(api, "other")

    assert (mine["uptime_percent"], mine["state"], mine["incidents"]) == (100, "up", [])
    assert (theirs["uptime_percent"], theirs["state"]) == (0, "down")
    assert [i["cause"] for i in theirs["incidents"]] == ["theirs"]


def test_only_the_latest_incidents_are_listed_newest_first(api, monitor):
    now = timezone.now()
    for days_ago in [5, 4, 3, 2]:
        opened = now - timedelta(days=days_ago)
        Incident.objects.create(
            monitor=monitor,
            opened_at=opened,
            resolved_at=opened + timedelta(minutes=5),
            cause=f"{days_ago} days ago",
        )
    Incident.objects.create(monitor=monitor, opened_at=now, cause="now")

    incidents = page_entry(api, monitor.name)["incidents"]

    assert [i["cause"] for i in incidents] == ["now", "2 days ago", "3 days ago"]
    assert incidents[0]["resolved_at"] is None
    assert incidents[0]["closed_reason"] is None
    assert incidents[1]["closed_reason"] == "recovered"
    assert set(incidents[0]) == {
        "id",
        "kind",
        "cause",
        "opened_at",
        "resolved_at",
        "closed_reason",
    }


def test_monitors_are_listed_by_name(api, db):
    for name in ["shop", "api", "flaky"]:
        make_monitor(name)

    names = [m["name"] for m in api.get("/status").json()["monitors"]]

    assert names == ["api", "flaky", "shop"]


def test_the_page_does_not_leak_where_a_monitor_points(api, monitor):
    entry = page_entry(api, monitor.name)

    assert set(entry) == {
        "id",
        "name",
        "state",
        "stale",
        "not_checked_since",
        "uptime_percent",
        "maintenance_percent",
        "p95_latency_ms",
        "coverage_percent",
        "unobserved_minutes",
        "incidents",
    }


def test_the_page_is_public(api, monitor):
    api.credentials()  # no Authorization header at all

    assert api.get("/status").status_code == 200


def soft_delete(monitor: Monitor) -> None:
    """As the deletion leaves it, with its incident still open: the page must not
    rely on the deletion having closed it."""
    now = timezone.now()
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=now, purge_after=now + timedelta(days=7)
    )


def test_a_deleted_public_monitor_is_not_on_the_page(api, monitor):
    gone = make_monitor("gone")
    add_check(gone, outcome="down", latency_ms=10, age=timedelta(hours=1))
    Incident.objects.create(monitor=gone, cause="down")
    soft_delete(gone)

    page = status_page.build_status_page()

    assert [m["name"] for m in page["monitors"]] == [monitor.name]


def test_deleting_a_public_monitor_takes_it_off_the_cached_page(
    api, monitor, django_capture_on_commit_callbacks
):
    assert page_entry(api, monitor.name)

    with django_capture_on_commit_callbacks(execute=True):
        assert api.delete(f"/monitors/{monitor.pk}/").status_code == 204

    assert api.get("/status").json()["monitors"] == []


@pytest.mark.parametrize("monitors", [1, 20])
def test_building_the_page_takes_eight_queries_whatever_the_number_of_monitors(
    db, django_assert_num_queries, monitors
):
    for n in range(monitors):
        m = make_monitor(f"m{n}")
        add_check(m, outcome="up", latency_ms=10, age=timedelta(hours=1))
        Incident.objects.create(monitor=m, cause="x")
    deleted = make_monitor("deleted")
    add_check(deleted, outcome="up", latency_ms=10, age=timedelta(hours=1))
    soft_delete(deleted)

    # how far days are stored, how far the roll-up got, the checks, whether an hour
    # waits for its estimate, coverage, the open incidents, the latest incidents, the
    # monitors. Ten once hours are summed up: test_retention.py; once days are stored:
    # test_status_page_figures.py
    with django_assert_num_queries(8):
        page = status_page.build_status_page()

    assert len(page["monitors"]) == monitors


# --- the cache ----------------------------------------------------------------------


def test_a_second_request_is_served_from_the_cache(
    api, monitor, django_assert_num_queries
):
    first = api.get("/status").json()

    with django_assert_num_queries(0):
        second = api.get("/status").json()

    assert second == first


class Recorded:
    """The cache, and what was stored in it and for how long."""

    def __init__(self) -> None:
        self.kept: dict[str, int] = {}
        self.added: list[tuple[Any, int]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(cache, name)

    def set(self, key: str, value: Any, timeout: int) -> None:
        self.kept[key] = timeout
        cache.set(key, value, timeout)

    def add(self, key: str, value: Any, timeout: int) -> bool:
        self.added.append((value, timeout))
        return cache.add(key, value, timeout)


def test_the_page_is_fresh_for_the_configured_seconds_and_kept_for_a_build_longer(
    api, monitor, settings, monkeypatch
):
    settings.PULSE_STATUS_CACHE_SECONDS = 7
    recorded = Recorded()
    monkeypatch.setattr(status_page, "cache", recorded)

    api.get("/status")

    page = status_page.cache_key()
    assert recorded.kept == {page: 7 + 26, f"{page}:fresh": 7}


def test_zero_seconds_turns_the_cache_off(
    api, monitor, settings, django_assert_num_queries
):
    settings.PULSE_STATUS_CACHE_SECONDS = 0
    api.get("/status")

    # SET search_path, the organization's row (docs/adr/0061), its id, the build's lock,
    # the count of withdrawals, a savepoint and the timeout of its own, the page's eight,
    # the timeout back, the organization and the count once more, the lock given back
    with django_assert_num_queries(1 + 1 + 2 + 1 + 2 + 8 + 2 + 2 + 1):
        api.get("/status")


# --- no stale page ------------------------------------------------------------------


def test_an_incident_that_opens_shows_on_the_next_request(
    api, monitor, django_capture_on_commit_callbacks
):
    assert page_entry(api, monitor.name)["state"] == "up"  # and now it is cached

    with django_capture_on_commit_callbacks(execute=True):
        incident_rules.open_incident_for(monitor, cause="3 failed checks in a row")

    entry = page_entry(api, monitor.name)
    assert entry["state"] == "down"
    assert [i["cause"] for i in entry["incidents"]] == ["3 failed checks in a row"]


def test_an_incident_that_resolves_shows_on_the_next_request(
    api, monitor, django_capture_on_commit_callbacks
):
    incident = Incident.objects.create(monitor=monitor)
    assert page_entry(api, monitor.name)["state"] == "down"

    with django_capture_on_commit_callbacks(execute=True):
        incident_rules.resolve_incident(incident)

    entry = page_entry(api, monitor.name)
    assert entry["state"] == "up"
    assert entry["incidents"][0]["resolved_at"] is not None


def test_the_cached_page_is_dropped_at_commit_not_before(
    api, monitor, django_capture_on_commit_callbacks
):
    cached = api.get("/status").json()

    with django_capture_on_commit_callbacks(execute=False):
        incident_rules.open_incident_for(monitor)

        assert api.get("/status").json() == cached


# --- only public monitors -----------------------------------------------------------


def names_on_page(client) -> list[str]:
    return [entry["name"] for entry in client.get("/status").json()["monitors"]]


def test_a_private_monitor_is_not_on_the_page(anon, monitor):
    private = create_monitor(name="internal-billing")
    add_check(private, outcome="down", latency_ms=10, age=timedelta(hours=1))
    Incident.objects.create(monitor=private, cause="secret outage")

    assert names_on_page(anon) == [monitor.name]
    assert "secret outage" not in anon.get("/status").content.decode()


def test_a_new_monitor_is_private_until_someone_says_otherwise(api, anon):
    api.post("/monitors/", {**MONITOR_PAYLOAD, "name": "fresh"}, format="json")

    assert names_on_page(anon) == []


def test_public_monitors_of_every_member_are_on_the_page(anon, monitor):
    someone_else = User.objects.create_user("other@example.com")
    create_monitor(membership_of(someone_else), name="theirs", is_public=True)
    create_monitor(None, name="nobody's", is_public=True)

    assert names_on_page(anon) == [monitor.name, "nobody's", "theirs"]


def test_a_monitor_created_public_is_on_the_page_on_the_next_request(
    api, anon, django_capture_on_commit_callbacks
):
    assert names_on_page(anon) == []  # and now the empty page is cached

    with django_capture_on_commit_callbacks(execute=True):
        api.post("/monitors/", {**MONITOR_PAYLOAD, "is_public": True}, format="json")

    assert names_on_page(anon) == [MONITOR_PAYLOAD["name"]]


def test_a_monitor_made_private_leaves_the_page_on_the_next_request(
    api, anon, monitor, django_capture_on_commit_callbacks
):
    assert names_on_page(anon) == [monitor.name]  # and now it is cached

    with django_capture_on_commit_callbacks(execute=True):
        api.patch(f"/monitors/{monitor.pk}/", {"is_public": False}, format="json")

    assert names_on_page(anon) == []


def test_a_monitor_made_public_joins_the_page_on_the_next_request(
    api, anon, django_capture_on_commit_callbacks
):
    private = create_monitor(name="going-live")
    assert names_on_page(anon) == []

    with django_capture_on_commit_callbacks(execute=True):
        api.patch(f"/monitors/{private.pk}/", {"is_public": True}, format="json")

    assert names_on_page(anon) == ["going-live"]


def test_a_deleted_public_monitor_leaves_the_page_on_the_next_request(
    api, anon, monitor, django_capture_on_commit_callbacks
):
    assert names_on_page(anon) == [monitor.name]

    with django_capture_on_commit_callbacks(execute=True):
        api.delete(f"/monitors/{monitor.pk}/")

    assert names_on_page(anon) == []


def test_a_renamed_public_monitor_shows_its_new_name_on_the_next_request(
    api, anon, monitor, django_capture_on_commit_callbacks
):
    assert names_on_page(anon) == [monitor.name]

    with django_capture_on_commit_callbacks(execute=True):
        api.patch(f"/monitors/{monitor.pk}/", {"name": "renamed"}, format="json")

    assert names_on_page(anon) == ["renamed"]


def opened(client: APIClient, monitor: Monitor) -> None:
    incident_rules.open_incident_for(monitor)


def opened_by_hand(client: APIClient, monitor: Monitor) -> None:
    answer = client.post(f"/monitors/{monitor.pk}/incidents/", {}, format="json")
    assert answer.status_code == 201, answer.json()


def resolved(client: APIClient, monitor: Monitor) -> None:
    incident_rules.resolve_incident(Incident.objects.create(monitor=monitor))


def patched(**changes: Any) -> Callable[[APIClient, Monitor], None]:
    def change(client: APIClient, monitor: Monitor) -> None:
        answer = client.patch(f"/monitors/{monitor.pk}/", changes, format="json")
        assert answer.status_code == 200, answer.json()

    return change


def deleted_and_restored(client: APIClient, monitor: Monitor) -> None:
    assert client.delete(f"/monitors/{monitor.pk}/").status_code == 204
    assert client.post(f"/monitors/{monitor.pk}/restore/").status_code == 200


def created(client: APIClient, monitor: Monitor) -> None:
    body = {**MONITOR_PAYLOAD, "name": "another"}
    assert client.post("/monitors/", body, format="json").status_code == 201


def window_opened(client: APIClient, monitor: Monitor) -> None:
    in_an_hour = (timezone.now() + timedelta(hours=1)).isoformat()
    patched(maintenance_until=in_an_hour)(client, monitor)


def checked_down(client: APIClient, monitor: Monitor) -> None:
    for _ in range(3):
        services.check_monitor(monitor)
    assert Incident.objects.filter(monitor=monitor).exists()


# What nobody outside may notice, whatever the monitor.
OF_NO_VISITORS_CONCERN = {
    "url": patched(url="https://elsewhere.example/"),
    "contact": patched(contact_id=None),
    "slow threshold": patched(degraded_latency_ms=900),
    "target": patched(availability_target="99.5"),
    "nothing": patched(name="erp-login"),
}
PRIVATE_EVENTS = {
    "incident opened": opened,
    "incident opened by hand": opened_by_hand,
    "incident resolved": resolved,
    "checks failing": checked_down,
    "window opened": window_opened,
    "renamed": patched(name="internal-2"),
    "interval": patched(interval_s=600),
    "deleted and restored": deleted_and_restored,
    "created": created,
    **OF_NO_VISITORS_CONCERN,
}


@pytest.mark.parametrize("event", PRIVATE_EVENTS.values(), ids=PRIVATE_EVENTS)
@pytest.mark.parametrize("public_too", [True, False])
def test_nothing_about_a_private_monitor_moves_the_page(
    api, anon, fake_check, django_capture_on_commit_callbacks, event, public_too
):
    """Not even its generated_at: that would tell when something private happened."""
    fake_check(ok=False)
    if public_too:
        create_monitor(name="shop", is_public=True)
    private = create_monitor(name="internal")
    before = anon.get("/status").json()

    with django_capture_on_commit_callbacks(execute=True):
        event(api, private)

    assert anon.get("/status").json() == before


@pytest.mark.parametrize(
    "change", OF_NO_VISITORS_CONCERN.values(), ids=OF_NO_VISITORS_CONCERN
)
def test_a_change_the_page_does_not_show_does_not_move_it(
    api, anon, django_capture_on_commit_callbacks, change
):
    public = create_monitor(name="erp-login", is_public=True)
    before = anon.get("/status").json()

    with django_capture_on_commit_callbacks(execute=True):
        change(api, public)

    assert anon.get("/status").json() == before


def test_a_change_the_page_shows_is_there_on_the_next_request(
    api, monitor, django_capture_on_commit_callbacks
):
    Monitor.objects.filter(pk=monitor.pk).update(
        interval_s=3600, last_checked_at=timezone.now() - timedelta(minutes=30)
    )
    seen = [page_entry(api, monitor.name)["state"]]
    for change in (patched(interval_s=60), window_opened):
        with django_capture_on_commit_callbacks(execute=True):
            change(api, monitor)
        seen.append(page_entry(api, monitor.name)["state"])

    assert seen == ["up", "unknown", "maintenance"]


def test_an_incident_of_a_monitor_published_since_it_was_read_shows_at_once(
    api, anon, django_capture_on_commit_callbacks
):
    as_read_before = create_monitor(name="going-live")
    Monitor.objects.filter(pk=as_read_before.pk).update(
        is_public=True, public_since=timezone.now()
    )

    def state() -> str:
        found: str = anon.get("/status").json()["monitors"][0]["state"]
        return found

    before = state()
    with django_capture_on_commit_callbacks(execute=True):
        incident = incident_rules.open_incident_for(as_read_before)
    assert state() == "down" != before

    with django_capture_on_commit_callbacks(execute=True):
        incident_rules.resolve_incident(incident)
    assert state() == before


def test_changing_a_private_monitor_leaves_the_cached_page_alone(
    api, anon, monitor, django_capture_on_commit_callbacks
):
    private = create_monitor(name="internal")
    anon.get("/status")

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        api.patch(f"/monitors/{private.pk}/", {"name": "internal-2"}, format="json")
        api.delete(f"/monitors/{private.pk}/")

    assert callbacks == []


# --- unknown and stale --------------------------------------------------------------


def checked(monitor: Monitor, ago: timedelta, now: datetime) -> None:
    Monitor.objects.filter(pk=monitor.pk).update(last_checked_at=now - ago)


def test_a_monitor_not_checked_for_four_minutes_is_unknown(api, monitor):
    now = timezone.now()
    checked(monitor, timedelta(minutes=4), now)

    entry = page_entry(api, monitor.name)

    assert (entry["state"], entry["stale"]) == ("unknown", False)
    assert parse_datetime(entry["not_checked_since"]) == now - timedelta(minutes=4)


def test_a_new_monitor_is_unknown_until_its_first_check(api, db):
    entry = page_entry(api, make_monitor("new").name)

    assert (entry["state"], entry["stale"], entry["not_checked_since"]) == (
        "unknown",
        False,
        None,
    )


def test_an_open_incident_no_longer_checked_is_stale(api, monitor):
    now = timezone.now()
    checked(monitor, timedelta(minutes=4), now)
    Incident.objects.create(monitor=monitor)

    entry = page_entry(api, monitor.name)

    assert (entry["state"], entry["stale"]) == ("down", True)
    assert parse_datetime(entry["not_checked_since"]) == now - timedelta(minutes=4)


def etag_at(now: datetime) -> str:
    return status_page.etag_of(status_page.build_status_page(now))


def test_the_etag_changes_when_a_monitor_turns_unknown(monitor):
    now = timezone.now()
    checked(monitor, timedelta(seconds=10), now)

    assert etag_at(now) != etag_at(now + timedelta(minutes=4))


def test_the_etag_changes_when_an_open_incident_turns_stale(monitor):
    now = timezone.now()
    checked(monitor, timedelta(seconds=10), now)
    Incident.objects.create(monitor=monitor)

    assert etag_at(now) != etag_at(now + timedelta(minutes=4))


def test_the_etag_does_not_change_between_two_checks_that_say_the_same(monitor):
    """Half past an hour: two checks in different hours would change the coverage."""
    an_hour_ago = timezone.now() - timedelta(hours=1)
    now = an_hour_ago.replace(minute=30, second=0, microsecond=0)
    Monitor.objects.filter(pk=monitor.pk).update(created_at=now - timedelta(minutes=5))
    add_check(monitor, outcome="up", latency_ms=10, age=timedelta(seconds=40), now=now)
    checked(monitor, timedelta(seconds=40), now)
    before = etag_at(now)

    add_check(monitor, outcome="up", latency_ms=10, age=timedelta(seconds=10), now=now)
    checked(monitor, timedelta(seconds=10), now)

    assert etag_at(now) == before


def test_a_private_monitor_not_checked_changes_nothing_on_the_page(monitor):
    now = timezone.now()
    checked(monitor, timedelta(seconds=10), now)
    before = status_page.build_status_page(now)

    hidden = create_monitor(name="hidden", last_checked_at=now - timedelta(hours=1))
    Incident.objects.create(monitor=hidden)

    assert status_page.build_status_page(now) == before


# --- the cached page across releases ------------------------------------------------

PLAIN = (dict, list, str, bytes, int, float, bool, type(None), datetime)


def plain(value: Any) -> bool:
    if isinstance(value, dict):
        return all(type(k) is str and plain(v) for k, v in value.items())
    if isinstance(value, list):
        return all(plain(item) for item in value)
    return type(value) in PLAIN


class StandardLibraryOnly(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:
        assert module in {"builtins", "datetime"}, f"{module}.{name}"
        return super().find_class(module, name)


def test_the_cached_page_holds_plain_values_only(api, monitor):
    """Another release, whose classes live elsewhere, can read it. One incident is
    open, and one the previous release ended without a reason."""
    Incident.objects.create(monitor=monitor, cause="x")
    Incident.objects.create(
        monitor=monitor,
        cause="y",
        opened_at=timezone.now() - timedelta(hours=2),
        resolved_at=timezone.now() - timedelta(hours=1),
    )
    api.get("/status")

    cached = cache.get(status_page.cache_key())
    pickled = pickle.dumps(cached, pickle.HIGHEST_PROTOCOL)

    assert plain(list(cached))
    assert StandardLibraryOnly(io.BytesIO(pickled)).load() == cached


def test_a_page_the_previous_release_cached_is_still_read(monitor):
    """Its states were members of a State class in monitors.status_page."""
    page = status_page.build_status_page()
    for entry in page["monitors"]:
        entry["state"] = state.State(entry["state"])
    pickled = pickle.dumps(page, protocol=0).replace(
        b"cmonitors.state\nState\n", b"cmonitors.status_page\nState\n"
    )
    assert b"monitors.status_page" in pickled

    assert pickle.loads(pickled)["monitors"][0]["state"] == "up"


def test_the_cache_key_carries_the_release(monkeypatch):
    """A page cached by another release, whose shape may differ, is never served."""
    current = status_page.cache_key()
    monkeypatch.setattr(releases, "RELEASE", "9.9.9")

    assert status_page.cache_key() == "status:page:9.9.9" != current


@pytest.fixture
def next_release(monkeypatch) -> None:
    """The release that ships the release in the key, beside v0.2.0, whose key had
    none."""
    monkeypatch.setattr(releases, "RELEASE", "0.3.0")
    monkeypatch.setattr(releases, "PREVIOUS_RELEASE", "0.2.0")


def test_a_page_the_previous_release_cached_is_not_served(api, monitor, next_release):
    cache.set("status:page", ({"monitors": []}, 'W/"old"'))

    assert [m["name"] for m in api.get("/status").json()["monitors"]] == [monitor.name]


def test_an_ended_incident_reads_recovered_on_the_page_with_or_without_a_reason(
    api, monitor
):
    """One recovered now, and one the previous release ended, writing no reason."""
    old = Incident.objects.create(
        monitor=monitor,
        opened_at=timezone.now() - timedelta(hours=2),
        resolved_at=timezone.now() - timedelta(hours=1),
    )
    new = Incident.objects.create(
        monitor=monitor, opened_at=timezone.now() - timedelta(minutes=5)
    )
    incident_rules.resolve_incident(new)

    reasons = {
        i["id"]: i["closed_reason"] for i in page_entry(api, monitor.name)["incidents"]
    }
    assert reasons == {old.pk: "recovered", new.pk: "recovered"}
    assert Incident.objects.get(pk=old.pk).closed_reason is None


def test_each_release_has_the_key_it_kept_its_page_under():
    assert status_page.cache_key("0.1.0") == "status:page"
    assert status_page.cache_key("0.2.0") == "status:page"
    assert status_page.cache_key("0.3.0") == "status:page:0.3.0"


@pytest.mark.parametrize("change", [status_page.outdate, status_page.withdraw])
def test_a_change_drops_the_previous_releases_page_too(
    django_capture_on_commit_callbacks, next_release, change
):
    """While both serve, a monitor made private or deleted leaves both pages."""
    previous = status_page.cache_key(releases.PREVIOUS_RELEASE)
    assert previous != status_page.cache_key()
    cache.set(previous, "the previous release's page")

    with django_capture_on_commit_callbacks(execute=True):
        change()

    assert cache.get(previous) is None


# --- a deleted organization (docs/adr/0061) -------------------------------------------


def test_the_deletions_commit_replaces_the_cached_page_with_a_marker(
    anon, monitor, acme, django_capture_on_commit_callbacks
):
    assert anon.get("/status").status_code == 200  # cached
    cache.set(status_page.cache_key(releases.PREVIOUS_RELEASE), ({}, "x"), 60)
    mark_deleted(acme)

    with django_capture_on_commit_callbacks(execute=True):
        status_page.forget_for_deletion()

    assert cache.get(status_page.GENERATION) == status_page.GONE
    assert cache.get(status_page.cache_key(releases.PREVIOUS_RELEASE)) is None
    assert anon.get("/status").status_code == 404


def test_on_a_miss_a_deleted_organization_reads_no_tenant_table(anon, monitor, acme):
    mark_deleted(acme)

    with CaptureQueriesContext(connection) as queries:
        assert anon.get("/status").status_code == 404

    statements = [q["sql"] for q in queries.captured_queries]
    assert statements and all(
        '"organizations"' in sql or sql.startswith("SET search_path")
        for sql in statements
    ), statements
    assert cache.get(status_page.GENERATION) == status_page.GONE


def test_a_build_that_straddles_the_deletion_is_not_answered_nor_replaces_its_marker(
    anon, monitor, acme, monkeypatch
):
    build = status_page.build_status_page

    def deleted_meanwhile(*args: Any, **kwargs: Any) -> dict[str, Any]:
        page = build(*args, **kwargs)
        # The deletion commits after this build read the organization's row.
        mark_deleted(acme)
        cache.set(status_page.GENERATION, status_page.GONE, 300)
        return page

    monkeypatch.setattr(status_page, "build_status_page", deleted_meanwhile)

    assert anon.get("/status").status_code == 404
    assert cache.get(status_page.GENERATION) == status_page.GONE
    assert anon.get("/status").status_code == 404


def test_the_restores_commit_drops_the_marker(
    anon, monitor, acme, django_capture_on_commit_callbacks
):
    mark_deleted(acme)
    with django_capture_on_commit_callbacks(execute=True):
        status_page.forget_for_deletion()
    mark_restored(acme)

    with django_capture_on_commit_callbacks(execute=True):
        status_page.withdraw()

    assert anon.get("/status").status_code == 200


def test_a_request_that_read_the_row_before_a_restore_does_not_hide_the_page_after_it(
    anon, monitor, acme, monkeypatch, django_capture_on_commit_callbacks
):
    """It read the row while deleted; the restore committed before its marker."""
    mark_deleted(acme)
    serving = lookup.serving

    def restored_meanwhile(schema: str) -> Any:
        found = serving(schema)
        mark_restored(acme)
        with django_capture_on_commit_callbacks(execute=True):
            status_page.withdraw()
        return found

    with monkeypatch.context() as patch:
        patch.setattr(lookup, "serving", restored_meanwhile)
        assert anon.get("/status").status_code == 404

    assert anon.get("/status").status_code == 200


def test_a_requests_own_marker_lasts_no_longer_than_a_page(
    anon, monitor, acme, monkeypatch, settings
):
    mark_deleted(acme)
    recorded = Recorded()
    monkeypatch.setattr(status_page, "cache", recorded)

    assert anon.get("/status").status_code == 404

    assert recorded.added == [(status_page.GONE, settings.PULSE_STATUS_CACHE_SECONDS)]
