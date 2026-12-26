"""Who would be told if an incident of a monitor opened now (monitors/preview.py,
docs/adr/0070): GET /monitors/<id>/routing/, `routed` on every monitor and
?routed=true|false. What they say is held against real openings."""

import random
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from django.db import transaction
from django.utils import timezone
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from core import ratelimit
from monitors import (
    incident_rules,
    preview,
    report_time,
    routes,
    services,
    tags,
)
from monitors.models import (
    Alert,
    AlertMode,
    Incident,
    IncidentKind,
    Monitor,
    MonitorTag,
    RouteTag,
    Severity,
    Tag,
)
from notifications.models import (
    Delivery,
    Destination,
    DestinationStatus,
    DestinationType,
    Observed,
    Scope,
)
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from tests.conftest import (
    client_with_key,
    create_api_key,
    create_destination,
    create_monitor,
    create_route,
    create_team,
)
from tests.monitors.test_report_time import (
    HELD,
    a_place_held,
    clock,  # noqa: F401
    query,
    spend_the_free_time,
)
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

INFO, WARNING, CRITICAL = Severity.INFO, Severity.WARNING, Severity.CRITICAL
KINDS = [kind.value for kind in IncidentKind]


@pytest.fixture
def carol(acme) -> Membership:
    return person("carol@example.com", Membership.Role.MEMBER)


def routing_of(client, monitor: Monitor) -> dict[str, Any]:
    response = client.get(f"/monitors/{monitor.pk}/routing/")
    assert response.status_code == 200, response.content
    answer: dict[str, Any] = response.json()
    return answer


def availability(client, monitor: Monitor) -> dict[str, Any]:
    kind: dict[str, Any]
    (kind,) = [
        kind
        for kind in routing_of(client, monitor)["kinds"]
        if kind["incident_kind"] == "availability"
    ]
    return kind


def told_by(monitor: Monitor, kind: str = "availability") -> list[int]:
    """The destinations a real opening goes to."""
    return opened(monitor, kind)[0]


def opened(monitor: Monitor, kind: str) -> tuple[list[int], Alert]:
    """Those, and its alert with what the opening decided. Undone: a monitor has one open
    incident of a kind, and the next question is about the same rows."""
    with transaction.atomic():
        incident = incident_rules.open_incident_for(monitor, kind=kind)
        alert = Alert.objects.get(incident=incident)
        told = list(
            Delivery.objects.filter(notification__alerts__incident=incident)
            .order_by("destination")
            .values_list("destination", flat=True)
        )
        transaction.set_rollback(True)
    return told, alert


def personal(name: str, membership_id: int) -> Destination:
    return Destination.objects.create(
        scope=Scope.PERSONAL,
        membership_id=membership_id,
        name=name,
        type=DestinationType.EMAIL,
        config={"to": "private@mail.example"},
    )


def listed(client, query: str = "") -> list[str]:
    response = client.get(f"/monitors/{query}")
    assert response.status_code == 200, response.content
    return [row["name"] for row in response.json()["results"]]


# --- the answer ---------------------------------------------------------------------------


def test_the_preview_names_who_would_be_told_and_by_which_route(api, monitor):
    since = timezone.now()
    general = create_destination("general", routed=False)
    on_call = create_destination("on-call", routed=False)
    Destination.objects.filter(pk=on_call.pk).update(
        last_outcome=Observed.FAILED,
        last_outcome_at=since,
        last_outcome_reason="timeout",
        health_since=since,
    )
    everything = create_route(general)
    outages = create_route(on_call, incident_kind="availability", min_severity=CRITICAL)

    answer = routing_of(api, monitor)

    shown = since.isoformat().replace("+00:00", "Z")
    to_general = {
        "id": general.pk,
        "name": "general",
        "type": "webhook",
        "layer": "organization",
        "route_id": everything.pk,
        "fallback": False,
        "health": {
            "state": "untested",
            "since": None,
            "observed_at": None,
            "reason": None,
        },
    }
    to_on_call = {
        "id": on_call.pk,
        "name": "on-call",
        "type": "webhook",
        "layer": "organization",
        "route_id": outages.pk,
        "fallback": False,
        "health": {
            "state": "failing",
            "since": shown,
            "observed_at": shown,
            "reason": "timeout",
        },
    }
    assert answer == {
        "severity": "critical",
        "open_incidents": 0,
        "kinds": [
            {
                "incident_kind": "availability",
                "coverage": "primary",
                "reason": None,
                "destinations": [to_general, to_on_call],
                "standby": [],
                "personal_not_shown": 0,
            },
            {
                "incident_kind": "latency",
                "coverage": "primary",
                "reason": None,
                "destinations": [to_general],
                "standby": [],
                "personal_not_shown": 0,
            },
        ],
    }


def test_the_preview_is_at_the_monitors_own_severity(api, monitor):
    create_route(create_destination("on-call", routed=False), min_severity=CRITICAL)
    Monitor.objects.filter(pk=monitor.pk).update(severity=WARNING)

    answer = routing_of(api, monitor)

    assert answer["severity"] == "warning"
    assert [kind["coverage"] for kind in answer["kinds"]] == ["none", "none"]


def test_a_teams_route_is_in_the_preview_of_its_monitors_only(api, monitor, team):
    general = create_destination("general", routed=False)
    channel = create_destination("on-call", routed=False)
    for body in (
        {"destination_id": general.pk, "min_severity": "info"},
        {"destination_id": channel.pk, "team_id": team.pk},
    ):
        assert api.post("/routes/", body, format="json").status_code == 201

    def move(team_id: int | None) -> list[str]:
        path = f"/monitors/{monitor.pk}/team/"
        moved = api.put(path, {"team_id": team_id}, format="json")
        assert moved.status_code == 200
        shown = availability(api, monitor)["destinations"]
        assert [each["id"] for each in shown] == told_by(monitor)
        return [each["name"] for each in shown]

    assert move(None) == ["general"]
    assert move(team.pk) == ["general", "on-call"]
    assert move(create_team("Payroll").pk) == ["general"]


def switched_off() -> None:
    destination = create_destination()
    Destination.objects.filter(pk=destination.pk).update(
        status=DestinationStatus.INACTIVE
    )


def deleted() -> None:
    create_destination(deleted=True)


def for_critical_only() -> None:
    create_route(create_destination(routed=False), min_severity=CRITICAL)
    Monitor.objects.update(severity=WARNING)


@pytest.mark.parametrize(
    ("arrange", "reason"),
    [
        (lambda: None, "no_matching_route"),
        (for_critical_only, "no_matching_route"),
        (switched_off, "destination_not_usable"),
        (deleted, "destination_not_usable"),
    ],
    ids=["no route", "a severity filter", "switched off", "deleted"],
)
def test_nobody_would_be_told_and_nobody_is(api, monitor, arrange, reason):
    arrange()

    found = availability(api, monitor)

    assert found == {
        "incident_kind": "availability",
        "coverage": "none",
        "reason": reason,
        "destinations": [],
        "standby": [],
        "personal_not_shown": 0,
    }
    assert api.get(f"/monitors/{monitor.pk}/").json()["routed"] is False
    monitor.refresh_from_db()
    assert told_by(monitor) == []


def test_two_routes_to_one_destination_name_it_once_by_the_oldest(api, monitor):
    destination = create_destination(routed=False)
    oldest = create_route(destination)
    create_route(destination, monitor=monitor)

    (named,) = availability(api, monitor)["destinations"]

    assert (named["id"], named["route_id"]) == (destination.pk, oldest.pk)


# --- backups --------------------------------------------------------------------------------


@pytest.fixture
def backed_up(monitor: Monitor) -> Destination:
    """A primary, which is answered, and three backups: one with two routes, one that a
    filter leaves out and one switched off."""
    primary = create_destination("primary", routed=False)
    create_route(primary)
    managers = create_destination("managers", routed=False)
    create_route(managers, is_fallback=True)
    create_route(managers, is_fallback=True, monitor=monitor)
    slow = create_destination("slow", routed=False)
    create_route(slow, is_fallback=True, incident_kind="latency")
    off = create_destination("off", routed=False)
    create_route(off, is_fallback=True)
    Destination.objects.filter(pk=off.pk).update(status=DestinationStatus.INACTIVE)
    return primary


def in_short(rows: list[dict[str, Any]]) -> list[tuple[str, bool]]:
    return [(row["name"], row["fallback"]) for row in rows]


def test_the_usable_backups_stand_by_while_a_primary_is_told(api, monitor, backed_up):
    found = availability(api, monitor)

    assert (found["coverage"], found["reason"]) == ("primary", None)
    assert in_short(found["destinations"]) == [("primary", False)]
    assert in_short(found["standby"]) == [("managers", True)]


def test_the_backups_take_the_place_of_primaries_that_are_off(api, monitor, backed_up):
    Destination.objects.filter(pk=backed_up.pk).update(
        status=DestinationStatus.INACTIVE
    )

    found = availability(api, monitor)

    assert (found["coverage"], found["reason"]) == (
        "fallback",
        "destination_not_usable",
    )
    assert in_short(found["destinations"]) == [("managers", True)]
    assert found["standby"] == []
    assert api.get(f"/monitors/{monitor.pk}/").json()["routed"] is True


def test_an_override_without_a_route_of_its_own_says_so(api, monitor, backed_up):
    Monitor.objects.filter(pk=monitor.pk).update(alert_mode=AlertMode.OVERRIDE)

    found = availability(api, monitor)

    assert (found["coverage"], found["reason"]) == ("fallback", "no_own_route")
    assert in_short(found["destinations"]) == [("managers", True)]


# --- an open incident and a maintenance window ----------------------------------------------


def test_an_open_incident_changes_nothing_and_the_preview_is_of_the_next_one(
    api, monitor
):
    """The open one keeps its severity, and its ending goes to those told it opened."""
    on_call = create_destination("on-call", routed=False)
    create_route(on_call, min_severity=CRITICAL)
    incident = incident_rules.open_incident_for(monitor)
    Monitor.objects.filter(pk=monitor.pk).update(severity=WARNING)

    assert availability(api, monitor)["coverage"] == "none"
    assert api.get(f"/monitors/{monitor.pk}/").json()["routed"] is False
    assert routing_of(api, monitor)["open_incidents"] == 1
    assert Incident.objects.get(pk=incident.pk).severity == CRITICAL


def test_a_maintenance_window_changes_nothing(api, monitor):
    """No incident opens in it; what the preview says holds again after it."""
    create_destination()
    now = timezone.now()
    Monitor.objects.filter(pk=monitor.pk).update(
        maintenance_started_at=now, maintenance_until=now + timedelta(hours=1)
    )

    assert availability(api, monitor)["coverage"] == "primary"
    assert listed(api, "?routed=true&in_maintenance=true") == [monitor.name]


# --- what it shows to whom ------------------------------------------------------------------


@pytest.fixture
def everywhere(monitor: Monitor, carol: Membership) -> Monitor:
    """A destination in each layer; the monitor's contact is its owner."""
    create_destination("on-call", url="https://hooks.example.com/T0/secret-path")
    assert monitor.contact_id is not None
    create_route(personal("owner's phone", monitor.contact_id), "personal")
    create_route(personal("carol's phone", carol.pk), "personal")
    own = Destination.objects.create(
        scope=Scope.RESOURCE,
        name="erp desk",
        type=DestinationType.EMAIL,
        config={"to": "erp-desk@mail.example"},
    )
    create_route(own, "monitor", monitor=monitor)
    return monitor


def names_shown(client, monitor: Monitor) -> tuple[list[str], int]:
    found = availability(client, monitor)
    names = [destination["name"] for destination in found["destinations"]]
    return names, found["personal_not_shown"]


def test_an_admin_sees_somebody_elses_personal_destination(everywhere):
    admin = client_of(person("admin@example.com"))

    assert names_shown(admin, everywhere) == (
        ["on-call", "owner's phone", "erp desk"],
        0,
    )


def test_a_member_sees_that_there_is_one_and_not_which(everywhere, carol):
    client = client_of(carol)

    assert names_shown(client, everywhere) == (["on-call", "erp desk"], 1)
    assert "phone" not in str(routing_of(client, everywhere))


def test_a_member_sees_their_own(everywhere, carol):
    Monitor.objects.filter(pk=everywhere.pk).update(contact=carol)

    assert names_shown(client_of(carol), everywhere) == (
        ["on-call", "carol's phone", "erp desk"],
        0,
    )


@pytest.mark.parametrize("role", ["admin", "member"])
def test_a_key_sees_nobodys_personal_destination_whatever_its_role(everywhere, role):
    _, secret = create_api_key(role)

    assert names_shown(client_with_key(secret), everywhere) == (
        ["on-call", "erp desk"],
        1,
    )


def test_an_admin_without_a_second_factor_sees_what_a_member_does(everywhere):
    """As on /destinations/, which refuses them."""
    admin = person("admin@example.com")
    unproven = Actor.of(admin, SecondFactor.NOT_PROVEN)

    found = preview.who_is_told(everywhere, unproven)[0]

    assert [told.destination.name for told in found.destinations] == [
        "on-call",
        "erp desk",
    ]
    assert found.personal_not_shown == 1


def test_a_monitor_only_a_colleague_hears_of_is_not_routed_for_any_reader(
    monitor, carol
):
    """The count is the one way a member learns of it."""
    hers = personal("owner's phone", monitor.contact_id)
    create_route(hers, "personal")
    client = client_of(carol)

    found = availability(client, monitor)

    assert names_shown(client, monitor) == ([], 1)
    assert (found["coverage"], found["reason"]) == ("none", "no_matching_route")
    assert client.get(f"/monitors/{monitor.pk}/").json()["routed"] is False


def test_a_reader_cannot_tell_that_a_colleagues_destination_is_off(monitor, carol):
    hers = personal("owner's phone", monitor.contact_id)
    create_route(hers, "personal")
    Destination.objects.filter(pk=hers.pk).update(status=DestinationStatus.INACTIVE)

    found = availability(client_of(carol), monitor)

    assert (found["reason"], found["personal_not_shown"]) == ("no_matching_route", 0)


def test_nobody_is_shown_where_a_destination_points(everywhere, carol):
    _, secret = create_api_key("admin")
    admin = client_of(person("admin@example.com"))

    for client in (admin, client_of(carol), client_with_key(secret)):
        answer = str(routing_of(client, everywhere))
        for pointing in ("hooks.example.com", "secret-path", "mail.example", "whsec"):
            assert pointing not in answer


def test_a_deleted_monitor_has_no_preview(api, monitor):
    api.delete(f"/monitors/{monitor.pk}/")

    assert api.get(f"/monitors/{monitor.pk}/routing/").status_code == 404


# --- `routed` and ?routed= --------------------------------------------------------------------


@pytest.fixture
def two_of_four(db) -> None:
    """An availability route for "web", one for the team's, and one for slow
    answers only, which `routed` does not count."""
    erp = create_team()
    web = create_monitor(name="web")
    create_monitor(name="erp-login", team=erp)
    create_monitor(name="erp-info", team=erp, severity=INFO)
    slow = create_monitor(name="slow")
    create_route(create_destination("web", routed=False), monitor=web)
    create_route(
        create_destination("erp", routed=False), team=erp, min_severity=WARNING
    )
    create_route(
        create_destination("slow", routed=False), monitor=slow, incident_kind="latency"
    )


def test_each_monitor_says_whether_an_outage_would_reach_anybody(api, two_of_four):
    rows = api.get("/monitors/").json()["results"]

    assert {row["name"]: row["routed"] for row in rows} == {
        "web": True,
        "erp-login": True,
        "erp-info": False,
        "slow": False,
    }


@pytest.mark.parametrize("page", ["", "&after=0"], ids=["offset", "keyset"])
def test_routed_filters_the_list(api, two_of_four, page):
    assert listed(api, f"?routed=false{page}") == ["erp-info", "slow"]
    assert listed(api, f"?routed=true{page}") == ["web", "erp-login"]


def test_the_unrouted_are_counted_and_the_filters_combine(api, two_of_four):
    team = Monitor.objects.get(name="erp-login").team_id

    assert api.get("/monitors/?routed=false&limit=1").json()["count"] == 2
    assert listed(api, f"?routed=false&team={team}") == ["erp-info"]
    assert listed(api, "?routed=false&team=none") == ["slow"]


@pytest.mark.parametrize("value", ["", "no", "1", "True"])
def test_routed_is_true_or_false(api, value):
    response = api.get(f"/monitors/?routed={value}")

    assert response.status_code == 400
    assert list(response.json()) == ["routed"]


def test_every_answer_with_a_monitor_says_it(api, team):
    create_route(create_destination(routed=False), team=team)
    body = {
        "name": "web",
        "url": "https://web.example.com",
        "timeout_s": 5,
        "interval_s": 60,
        "team_id": None,
    }

    made = api.post("/monitors/", body, format="json").json()
    path = f"/monitors/{made['id']}/"
    moved = api.put(f"{path}team/", {"team_id": team.pk}, format="json").json()
    changed = api.patch(path, {"name": "shop"}, format="json").json()
    handed = api.put(f"{path}contact/", {"contact_id": None}, format="json").json()
    api.delete(path)
    (deleted,) = api.get("/monitors/deleted/").json()["results"]
    restored = api.post(f"{path}restore/").json()

    assert made["routed"] is False
    assert [shown["routed"] for shown in (moved, changed, handed)] == [True] * 3
    assert deleted["routed"] is False
    assert restored["routed"] is True


def test_a_monitor_just_made_is_routed_at_its_default_severity(api):
    create_route(create_destination(routed=False), min_severity=CRITICAL)
    body = {
        "name": "web",
        "url": "https://web.example.com",
        "timeout_s": 5,
        "interval_s": 60,
        "team_id": None,
    }

    assert api.post("/monitors/", body, format="json").json()["routed"] is True


# --- how long ?routed= may keep an API process (docs/adr/0065, part 6) --------------------


@pytest.fixture
def one_place(settings, clock) -> None:  # noqa: F811
    settings.WEB_CONCURRENCY = 2


def test_a_short_filter_is_answered_while_every_place_is_held(
    api, two_of_four, one_place
):
    with a_place_held():
        assert listed(api, "?routed=false") == ["erp-info", "slow"]


@pytest.mark.parametrize("page", ["", "&after=0"], ids=["offset", "keyset"])
def test_past_the_organizations_free_time_the_filter_waits_for_a_place(
    api, acme, two_of_four, one_place, page
):
    spend_the_free_time(acme)

    with a_place_held():
        refused = api.get(f"/monitors/?routed=false{page}")
        unfiltered = listed(api)

    assert refused.status_code == 429
    assert refused["Retry-After"] == "5"
    assert refused.json()["limit"] == "long_reports_at_once"
    assert len(unfiltered) == 4, "only the filter matches every monitor"
    assert listed(api, f"?routed=false{page}") == ["erp-info", "slow"]
    assert query(HELD) == 0


def test_the_filter_spends_the_time_of_the_reports(api, acme, two_of_four, one_place):
    def some_spent() -> bool:
        return not ratelimit.peek(
            f"reports:{acme.schema_name}", 1, window_s=report_time.FREE_WINDOW_S
        ).allowed

    listed(api)
    assert not some_spent()
    listed(api, "?routed=false")
    assert some_spent()


def test_a_filter_past_the_deadline_is_a_503(api, two_of_four, one_place, monkeypatch):
    monkeypatch.setattr(report_time, "FREE_S", 0.02)
    monkeypatch.setattr(report_time, "DEADLINE_S", 0.1)
    first = preview.unrouted

    def slowly(monitors: Any) -> set[int]:
        query("SELECT 1 FROM pg_sleep(5)")
        return first(monitors)

    monkeypatch.setattr(preview, "unrouted", slowly)

    answer = api.get("/monitors/?routed=false")

    assert answer.status_code == 503
    assert answer["Retry-After"] == "60"
    assert "one team" in answer.json()["detail"]
    assert query(HELD) == 0


# --- against real openings ----------------------------------------------------------------------


def any_organization(r: random.Random) -> list[Monitor]:
    """Monitors, destinations of every layer and routes with random filters."""
    contacts = [
        person(f"{name}-{r.random()}@example.com", Membership.Role.MEMBER)
        for name in ("alice", "carol")
    ]
    teams = [create_team(name=f"team {r.random()}") for _ in range(2)]
    tags = [Tag.objects.create(name=f"tag-{n}-{r.randrange(10**9)}") for n in range(3)]
    monitors = []
    for number in range(4):
        monitor = create_monitor(
            r.choice([None, *contacts]),
            name=f"monitor {number}",
            team=r.choice([None, *teams]),
            severity=r.choice(Severity.values),
            alert_mode=r.choice(AlertMode.values),
        )
        for tag in r.sample(tags, r.randrange(3)):
            MonitorTag.objects.create(monitor=monitor, tag=tag)
        monitors.append(monitor)

    for number in range(r.randrange(9)):
        layer = r.choice(["organization", "organization", "personal", "monitor"])
        filters: dict[str, Any] = {
            "incident_kind": r.choice(["", *KINDS]),
            "min_severity": r.choice(Severity.values),
            "enabled": r.random() < 0.9,
        }
        name = f"destination {number}"
        if layer == "organization":
            destination = create_destination(name, routed=False)
            filters |= {
                "monitor": r.choice([None, None, *monitors]),
                "team": r.choice([None, None, *teams]),
                "contact_id": r.choice([None, None, contacts[0].pk]),
                "is_fallback": r.random() < 0.3,
            }
        elif layer == "personal":
            destination = personal(name, r.choice(contacts).pk)
            filters |= {"monitor": r.choice([None, None, *monitors])}
        else:
            destination = Destination.objects.create(
                scope=Scope.RESOURCE, name=name, type="email", config={}
            )
            filters |= {"monitor": r.choice(monitors)}
        gone = r.random()
        if gone < 0.1:
            destination.status = DestinationStatus.INACTIVE
        elif gone < 0.2:
            destination.deleted_at = timezone.now()
            destination.purge_after = timezone.now() + timedelta(days=30)
        destination.save()
        for _ in range(r.choice([1, 1, 2])):
            route = create_route(destination, layer, **filters)
            for tag in r.sample(tags, r.choice([0, 0, 1, 2])):
                RouteTag.objects.create(route=route, tag=tag)
    return monitors


def preview_is_the_opening(monitors: list[Monitor], admin: Actor, dan: Actor) -> None:
    """For every monitor and kind of incident, and for `?routed=`."""
    covered = set()
    for monitor in monitors:
        for shown, seen in zip(
            preview.who_is_told(monitor, admin),
            preview.who_is_told(monitor, dan),
            strict=True,
        ):
            told, alert = opened(monitor, shown.incident_kind)
            shared = [
                pk
                for pk in told
                if Destination.objects.get(pk=pk).scope != Scope.PERSONAL
            ]
            named = [each.destination.pk for each in seen.destinations]
            assert [each.destination.pk for each in shown.destinations] == told
            assert (shown.coverage == "none") == (not shared)
            assert (shown.coverage == "primary") == (shown.reason is None)
            assert shown.reason == alert.routing_reason
            assert [
                each.destination.pk for each in shown.destinations if each.fallback
            ] == (shared if shown.coverage == "fallback" else [])
            assert {each.destination.pk for each in shown.standby} == {
                backup["destination"]
                for backup in alert.backups or []
                if Destination.objects.get(pk=backup["destination"]).usable
            }
            assert set(named) <= set(told)
            assert len(named) + seen.personal_not_shown == len(told)
            assert replace(seen, destinations=[], personal_not_shown=0) == replace(
                shown, destinations=[], personal_not_shown=0
            ), "nobody is shown less than another but for the personal ones"
            if shared and shown.incident_kind == IncidentKind.AVAILABILITY:
                covered.add(monitor.pk)

    for routed in (True, False):
        rows = services.list_monitors(admin, routed=routed)
        assert {row.pk for row in rows} == {
            monitor.pk for monitor in monitors if (monitor.pk in covered) == routed
        }


def change_tags(r: random.Random, monitors: list[Monitor], admin: Actor) -> None:
    """As the API does, on every monitor and every route of the organization."""
    every = list(Tag.objects.all())
    for monitor in monitors:
        had = set(
            MonitorTag.objects.filter(monitor=monitor).values_list("tag", flat=True)
        )
        for tag in r.sample(every, r.choice([0, 1, 2])):
            (tags.detach if tag.pk in had else tags.attach)(admin, monitor, tag.pk)
    for route in routes.list_routes():
        named = [tag.pk for tag in r.sample(every, r.choice([0, 1, 1, 2]))]
        routes.change_route(admin, route.pk, {"tag_ids": named})


@hypothesis_settings(deadline=None, max_examples=60)
@given(seed=st.integers(0, 2**32))
def test_the_preview_is_what_a_real_opening_does(seed):
    with transaction.atomic():
        r = random.Random(seed)
        monitors = any_organization(r)
        admin = Actor.of(person("admin@example.com"), SecondFactor.PROVEN)
        dan = Actor.of(
            person("dan@example.com", Membership.Role.MEMBER), SecondFactor.PROVEN
        )

        preview_is_the_opening(monitors, admin, dan)
        change_tags(r, monitors, admin)
        preview_is_the_opening(monitors, admin, dan)
        transaction.set_rollback(True)


@hypothesis_settings(deadline=None, max_examples=30)
@given(seed=st.integers(0, 2**32))
def test_the_monitors_a_destination_alone_covers_are_those_its_switch_off_uncovers(
    seed,
):
    def covered() -> set[int]:
        return {row.pk for row in services.list_monitors(admin, routed=True)}

    with transaction.atomic():
        any_organization(random.Random(seed))
        admin = Actor.of(person("admin@example.com"), SecondFactor.PROVEN)
        before = covered()
        for destination in Destination.objects.all():
            said = routes.uncovered_without(destination.pk)
            was = destination.status
            Destination.objects.filter(pk=destination.pk).update(
                status=DestinationStatus.INACTIVE
            )
            after = covered()
            Destination.objects.filter(pk=destination.pk).update(status=was)
            assert after <= before
            assert said == len(before - after)
        transaction.set_rollback(True)


# --- what it costs --------------------------------------------------------------------------------


def with_routes(monitors: int, routes: int) -> None:
    """The worst case: every monitor has a tag, and no route matches one."""
    unused = Tag.objects.create(name="unused")
    used = Tag.objects.create(name="used")
    for number in range(monitors):
        monitor = create_monitor(name=f"monitor {number}")
        MonitorTag.objects.create(monitor=monitor, tag=used)
    for number in range(routes):
        route = create_route(create_destination(f"to {number}", routed=False))
        RouteTag.objects.create(route=route, tag=unused)


@pytest.mark.parametrize(("monitors", "routes"), [(1, 1), (100, 5)])
def test_a_page_costs_two_queries_more_however_many_monitors_or_routes(
    api, django_assert_num_queries, monitors, routes
):
    """SET search_path, the caller, COUNT, the page; the page's tags, the routes."""
    with_routes(monitors, routes)

    with django_assert_num_queries(6):
        rows = api.get("/monitors/?limit=100").json()["results"]

    assert [row["routed"] for row in rows] == [False] * monitors


@pytest.mark.parametrize(("monitors", "routes"), [(1, 1), (50, 5)])
def test_filtering_costs_the_same_however_many_monitors(
    api, django_assert_num_queries, monitors, routes
):
    """What is matched of every monitor, their tags, the routes; and four that hold it
    to its time (monitors/report_time.py)."""
    with_routes(monitors, routes)

    with django_assert_num_queries(13):
        answer = api.get("/monitors/?routed=false&limit=100").json()

    assert answer["count"] == len(answer["results"]) == monitors


@pytest.mark.parametrize("destinations", [1, 5])
def test_the_preview_costs_the_same_however_many_destinations(
    api, monitor, django_assert_num_queries, destinations
):
    """SET search_path, the caller, the monitor, its tags, the routes, the
    destinations."""
    for number in range(destinations):
        create_destination(f"to {number}")

    with django_assert_num_queries(6):
        found = routing_of(api, monitor)

    assert [len(kind["destinations"]) for kind in found["kinds"]] == [destinations] * 2
