"""Who an incident's opening goes to (monitors/routing.py, docs/adr/0070): the match
on its own, against a second reading of the rules, then from the database, through a
real opening."""

from dataclasses import replace
from typing import Any

import pytest
from hypothesis import event as counted
from hypothesis import given
from hypothesis import strategies as st

from core.db import database_clock
from monitors import incident_rules, routing
from monitors.models import (
    AlertRoute,
    Incident,
    Monitor,
    MonitorTag,
    RouteTag,
    Severity,
    Tag,
)
from monitors.routing import Decision, Event, Match, NotRouted, Route, Routes
from notifications import purge as destination_purge
from notifications.models import Delivery, Destination, DestinationStatus, Scope
from orgs.purge import Purged
from tests.conftest import (
    create_destination,
    create_monitor,
    create_route,
    create_team,
)

INFO, WARNING, CRITICAL = Severity.INFO, Severity.WARNING, Severity.CRITICAL
ALICE, CAROL = 101, 102

DOWN = Event(
    monitor_id=1,
    team_id=None,
    contact_id=None,
    tag_ids=frozenset(),
    severity=CRITICAL,
    kind="availability",
    mode="additive",
)


def route(
    pk: int = 1, to: int = 1, layer: str = "organization", **fields: Any
) -> Route:
    values: dict[str, Any] = {
        "usable": True,
        "member_id": None,
        "is_fallback": False,
        "monitor_id": None,
        "team_id": None,
        "contact_id": None,
        "tag_ids": frozenset(),
        "incident_kind": "",
        "min_severity": INFO,
    } | fields
    return Route(id=pk, layer=layer, destination_id=to, **values)


def told(event: Event, *routes: Route) -> list[int]:
    return receivers(Routes(routes).decide(event).told)


def receivers(matches: list[Match]) -> list[int]:
    return [match.destination_id for match in matches]


# --- the match --------------------------------------------------------------------------


def test_everything_to_general_and_critical_to_on_call():
    general, on_call = route(1, to=1), route(2, to=2, min_severity=CRITICAL)

    assert told(replace(DOWN, severity=WARNING), general, on_call) == [1]
    assert told(DOWN, general, on_call) == [1, 2]


def test_two_routes_to_one_destination_tell_it_once_by_the_oldest():
    decision = Routes([route(9, to=5), route(4, to=5)]).decide(DOWN)

    assert decision.told == [Match(5, 4, "organization", False)]


@pytest.mark.parametrize(
    ("filters", "matching", "other"),
    [
        ({"monitor_id": 1}, {}, {"monitor_id": 2}),
        ({"team_id": 7}, {"team_id": 7}, {"team_id": 8}),
        ({"team_id": 7}, {"team_id": 7}, {"team_id": None}),
        ({"contact_id": ALICE}, {"contact_id": ALICE}, {"contact_id": CAROL}),
        ({"contact_id": ALICE}, {"contact_id": ALICE}, {"contact_id": None}),
        ({"incident_kind": "latency"}, {"kind": "latency"}, {}),
        ({"min_severity": WARNING}, {"severity": WARNING}, {"severity": INFO}),
        ({"tag_ids": {3, 4}}, {"tag_ids": {4, 5}}, {"tag_ids": {5}}),
        ({"tag_ids": {3}}, {"tag_ids": {3}}, {"tag_ids": set()}),
    ],
)
def test_a_filter_matches_its_value_only(filters, matching, other):
    filtered = route(**filters)

    assert told(replace(DOWN, **matching), filtered) == [1]
    assert told(replace(DOWN, **other), filtered) == []


def test_every_filter_must_match():
    both = route(monitor_id=5, min_severity=CRITICAL)

    assert told(replace(DOWN, monitor_id=5), both) == [1]
    assert told(replace(DOWN, monitor_id=5, severity=WARNING), both) == []
    assert told(replace(DOWN, monitor_id=6), both) == []


def test_a_personal_route_follows_the_contact():
    hers = route(layer="personal", member_id=ALICE)

    assert told(replace(DOWN, contact_id=ALICE), hers) == [1]
    assert told(replace(DOWN, contact_id=CAROL), hers) == []
    assert told(DOWN, hers) == []


def test_an_override_leaves_out_the_organizations_routes_only():
    override = replace(DOWN, mode="override", contact_id=ALICE)
    routes = [
        route(1, to=1),
        route(2, to=2, layer="monitor", monitor_id=1),
        route(3, to=3, layer="personal", member_id=ALICE),
        route(4, to=4, is_fallback=True),
    ]

    assert told(override, *routes) == [2, 3]
    assert told(replace(override, mode="additive"), *routes) == [1, 2, 3]


def test_the_fallback_stands_in_for_an_override_without_a_usable_route_of_its_own():
    override = replace(DOWN, mode="override")
    fallback = route(1, to=1, is_fallback=True)
    own = route(2, to=2, layer="monitor", monitor_id=1)

    assert Routes([fallback]).decide(override).told == [
        Match(1, 1, "organization", True)
    ]
    assert told(override, fallback, replace(own, usable=False)) == [1]
    assert told(override, fallback, replace(own, monitor_id=2)) == [1]


def test_a_route_of_its_own_that_a_filter_leaves_out_does_not_call_the_fallback():
    override = replace(DOWN, mode="override", severity=WARNING)
    own = route(2, to=2, layer="monitor", monitor_id=1, min_severity=CRITICAL)
    routes = Routes([route(1, to=1, is_fallback=True), own])

    assert routes.decide(override) == Decision([], NotRouted.NO_MATCHING_ROUTE, [])


def test_the_fallback_routes_are_filtered_like_any_other():
    routes = Routes(
        [
            route(1, to=1, is_fallback=True),
            route(2, to=2, is_fallback=True, min_severity=CRITICAL),
            route(3, to=3, is_fallback=True, usable=False),
            route(4, to=4),
        ]
    )

    critical = replace(DOWN, mode="override")
    warning = replace(critical, severity=WARNING)
    assert receivers(routes.decide(warning).told) == [1]
    assert receivers(routes.decide(critical).told) == [1, 2]


def test_why_nobody_is_told():
    off = route(usable=False, monitor_id=1)

    assert Routes([route()]).decide(DOWN).reason is None
    assert Routes([]).decide(DOWN).reason == NotRouted.NO_MATCHING_ROUTE
    assert Routes([off]).decide(DOWN).reason == NotRouted.DESTINATION_NOT_USABLE
    assert (
        Routes([off]).decide(replace(DOWN, monitor_id=2)).reason
        == NotRouted.NO_MATCHING_ROUTE
    )


def test_a_monitors_own_route_left_out_by_a_filter_is_the_reason_nobody_is_told():
    """Its destination is switched off, and so is the backup's: neither is the reason."""
    warning = replace(DOWN, mode="override", severity=WARNING)
    routes = Routes(
        [
            route(1, to=1, is_fallback=True, usable=False),
            route(
                2,
                to=2,
                layer="monitor",
                monitor_id=1,
                min_severity=CRITICAL,
                usable=False,
            ),
        ]
    )

    assert routes.decide(warning) == Decision([], NotRouted.NO_MATCHING_ROUTE, [])


def test_the_backups_stand_by_while_a_primary_is_told():
    """By route: one of two to the same destination can go, and the other stands."""
    decision = Routes(
        [
            route(1, to=1),
            route(2, to=1, is_fallback=True),
            route(3, to=3, is_fallback=True),
            route(4, to=3, is_fallback=True),
            route(5, to=5, is_fallback=True, usable=False),
            route(6, to=6, is_fallback=True, min_severity=CRITICAL),
        ]
    ).decide(replace(DOWN, severity=WARNING))

    assert decision == Decision(
        told=[Match(1, 1, "organization", False)],
        reason=None,
        standby=[
            Match(3, 3, "organization", True),
            Match(3, 4, "organization", True),
            Match(5, 5, "organization", True),
        ],
    )


def test_a_backup_told_at_the_opening_does_not_stand_by():
    routes = Routes(
        [
            route(1, to=1, usable=False),
            route(2, to=2, is_fallback=True),
            route(3, to=2, is_fallback=True),
            route(4, to=4, is_fallback=True, usable=False),
        ]
    )

    assert routes.decide(DOWN) == Decision(
        told=[Match(2, 2, "organization", True)],
        reason=NotRouted.DESTINATION_NOT_USABLE,
        standby=[Match(4, 4, "organization", True)],
    )


def test_an_alert_no_route_matches_goes_to_no_backup_now_or_later():
    backup = route(1, to=1, is_fallback=True)

    assert Routes([backup]).decide(DOWN) == Decision(
        [], NotRouted.NO_MATCHING_ROUTE, []
    )


def test_an_override_with_no_route_of_its_own_has_its_own_reason():
    override = replace(DOWN, mode="override")
    backup, general = route(1, to=1, is_fallback=True), route(2, to=2)

    assert Routes([backup, general]).decide(override) == Decision(
        [Match(1, 1, "organization", True)], NotRouted.NO_OWN_ROUTE, []
    )
    assert Routes([general]).decide(override) == Decision(
        [], NotRouted.NO_OWN_ROUTE, []
    )


def test_the_contacts_own_copy_covers_nothing_and_stops_no_backup():
    event = replace(DOWN, contact_id=ALICE)
    hers = route(1, to=1, layer="personal", member_id=ALICE)
    off, backup = route(2, to=2, usable=False), route(3, to=3, is_fallback=True)

    alone = Routes([hers]).decide(event)
    assert (receivers(alone.told), alone.covered) == ([1], False)
    assert alone.reason == NotRouted.NO_MATCHING_ROUTE
    with_backup = Routes([hers, off, backup]).decide(event)
    assert (receivers(with_backup.told), with_backup.covered) == ([1, 3], True)
    assert with_backup.reason == NotRouted.DESTINATION_NOT_USABLE


@pytest.mark.parametrize("mode", ["additive", "override"])
def test_an_incident_is_compared_with_no_other_monitors_or_persons_routes(mode):
    """However many there are: matching every monitor of an organization would
    otherwise cost monitors times their routes. Touching a route at all counts."""
    touched: set[int] = set()

    class Watched(Route):
        def __getattribute__(self, name: str) -> Any:
            touched.add(object.__getattribute__(self, "id"))
            return object.__getattribute__(self, name)

    def watched(*args: Any, **fields: Any) -> Route:
        # Both states: neither a usable one of others nor an unusable one is read.
        made = route(*args, usable=args[0] % 2 == 0, **fields)
        return Watched(**{name: getattr(made, name) for name in Route.__slots__})

    of_others = [
        watched(100 + n, layer="monitor", monitor_id=n) for n in range(2, 50)
    ] + [watched(200 + n, layer="personal", member_id=ALICE + n) for n in range(1, 50)]
    routes = Routes(
        [
            watched(1, monitor_id=2),
            watched(2, is_fallback=True, monitor_id=2),
            watched(3, layer="monitor", monitor_id=1, incident_kind="latency"),
            watched(4, layer="personal", member_id=ALICE, incident_kind="latency"),
            *of_others,
        ]
    )
    event = replace(DOWN, mode=mode, contact_id=ALICE)

    touched.clear()
    assert routes.decide(event).reason == NotRouted.NO_MATCHING_ROUTE

    assert touched <= {1, 2, 3, 4}


# --- against a second reading of the rules -----------------------------------------------

some = st.sampled_from
few_tags = st.frozensets(some([1, 2, 3]), max_size=2)
events = st.builds(
    Event,
    monitor_id=some([1, 2]),
    team_id=some([None, 7, 8]),
    contact_id=some([None, ALICE, CAROL]),
    tag_ids=few_tags,
    severity=some(list(Severity)),
    kind=some(["availability", "latency"]),
    mode=some(["additive", "override"]),
)
common = {
    "usable": st.just(True),
    "tag_ids": few_tags,
    "incident_kind": some(["", "", "availability", "latency"]),
    "min_severity": some(list(Severity)),
}
nothing = st.none()
organization_routes = st.builds(
    Route,
    id=st.just(0),
    layer=st.just("organization"),
    destination_id=some([1, 2, 3]),
    member_id=nothing,
    is_fallback=st.booleans(),
    monitor_id=some([None, None, 1, 2]),
    team_id=some([None, None, 7, 8]),
    contact_id=some([None, None, ALICE]),
    **common,
)
personal_routes = st.builds(
    Route,
    id=st.just(0),
    layer=st.just("personal"),
    destination_id=some([11, 12]),
    member_id=some([ALICE, CAROL]),
    is_fallback=st.just(False),
    monitor_id=some([None, None, 1, 2]),
    team_id=nothing,
    contact_id=nothing,
    **common,
)
monitor_routes = st.builds(
    Route,
    id=st.just(0),
    layer=st.just("monitor"),
    destination_id=some([21, 22]),
    member_id=nothing,
    is_fallback=st.just(False),
    monitor_id=some([1, 2]),
    team_id=nothing,
    contact_id=nothing,
    **common,
)
DESTINATIONS = [1, 2, 3, 11, 12, 21, 22]


def numbered(routes: list[Route], off: frozenset[int]) -> list[Route]:
    """Whether a destination can be used is the same for each of its routes."""
    return [
        replace(r, id=pk, usable=r.destination_id not in off)
        for pk, r in enumerate(routes, start=1)
    ]


# No destination is in two layers, as none is in the database.
many_routes = st.builds(
    numbered,
    st.lists(organization_routes | personal_routes | monitor_routes, max_size=8),
    st.frozensets(some(DESTINATIONS), max_size=5),
)


def lets_through(r: Route, event: Event) -> bool:
    if r.monitor_id is not None and r.monitor_id != event.monitor_id:
        return False
    if r.team_id is not None and r.team_id != event.team_id:
        return False
    if r.contact_id is not None and r.contact_id != event.contact_id:
        return False
    if r.incident_kind != "" and r.incident_kind != event.kind:
        return False
    if event.severity < r.min_severity:
        return False
    if r.tag_ids and len(r.tag_ids & event.tag_ids) == 0:
        return False
    return not (r.layer == "personal" and r.member_id != event.contact_id)


def read_plainly(
    event: Event, routes: list[Route]
) -> tuple[set[int], str | None, set[int]]:
    """The rules of docs/adr/0070 again: who is told, why no primary is, and the routes
    that stand by."""
    matching = [r for r in routes if lets_through(r, event)]
    usable = {r.destination_id for r in routes if r.usable}
    hers = {r.destination_id for r in matching if r.layer == "personal"} & usable
    backups = [r for r in matching if r.is_fallback]
    layers = {"monitor"} if event.mode == "override" else {"monitor", "organization"}
    primaries = {
        r.destination_id for r in matching if r.layer in layers and not r.is_fallback
    }
    if primaries & usable:
        told, reason = primaries & usable, None
    elif primaries:
        told = {r.destination_id for r in backups} & usable
        reason = "destination_not_usable"
    elif event.mode == "override" and not any(
        r.layer == "monitor" and r.monitor_id == event.monitor_id for r in routes
    ):
        told, reason = {r.destination_id for r in backups} & usable, "no_own_route"
    else:
        return hers, "no_matching_route", set()
    return told | hers, reason, {r.id for r in backups if r.destination_id not in told}


@given(event=events, routes=many_routes)
def test_the_match_agrees_with_a_plain_reading_of_the_rules(event, routes):
    decision = Routes(routes).decide(event)

    told, reason, standby = read_plainly(event, routes)
    counted(f"{event.mode}: {reason}, {min(len(told), 2)} told")
    assert receivers(decision.told) == sorted(told)
    assert decision.reason == reason
    assert [match.route_id for match in decision.standby] == sorted(standby)


@given(event=events, routes=many_routes)
def test_a_critical_incident_is_covered_whenever_a_lesser_one_is(event, routes):
    """No filter asks for "at most". By others, perhaps: a lesser one whose primary is
    off goes to the backup, a critical one to a second primary that can be used."""
    if Routes(routes).decide(event).covered:
        assert Routes(routes).decide(replace(event, severity=CRITICAL)).covered


@given(event=events, routes=many_routes, off=st.frozensets(some(DESTINATIONS)))
def test_a_destinations_state_never_decides_whether_a_filter_left_an_alert_out(
    event, routes, off
):
    before, after = (
        Routes(them).decide(event).reason for them in (routes, numbered(routes, off))
    )

    unmatched = NotRouted.NO_MATCHING_ROUTE
    assert (before == unmatched) == (after == unmatched)


@given(event=events, routes=many_routes)
def test_somebodys_own_destination_changes_nothing_for_the_others(event, routes):
    with_them = Routes(routes).decide(event)
    without = Routes([r for r in routes if r.layer != "personal"]).decide(event)

    assert [m for m in with_them.told if m.layer != "personal"] == without.told
    assert (with_them.reason, with_them.standby, with_them.covered) == (
        without.reason,
        without.standby,
        without.covered,
    )


@given(event=events, routes=many_routes)
def test_an_alert_that_covers_nobody_always_has_a_reason(event, routes):
    decision = Routes(routes).decide(event)

    assert decision.covered or decision.reason is not None


# --- from the database --------------------------------------------------------------------


@pytest.fixture
def database(db) -> None:
    pass


def opened(monitor, kind: str = "availability") -> list[str]:
    """The names of the destinations a real opening goes to."""
    incident = incident_rules.open_incident_for(monitor, kind=kind)
    return names_told(incident)


def names_told(incident: Incident) -> list[str]:
    return list(
        Delivery.objects.filter(notification__alerts__incident=incident)
        .order_by("destination__name")
        .values_list("destination__name", flat=True)
    )


def somebodys(name: str, membership_id: int) -> Destination:
    return Destination.objects.create(
        scope=Scope.PERSONAL,
        membership_id=membership_id,
        name=name,
        type="email",
        config={"to": "alice@example.com"},
    )


def override(monitor: Monitor, **fields: Any) -> None:
    Monitor.objects.filter(pk=monitor.pk).update(alert_mode="override", **fields)


def of_a_monitor(name: str) -> Destination:
    return Destination.objects.create(
        scope=Scope.RESOURCE, name=name, type="email", config={"to": "erp@example.com"}
    )


def test_a_real_opening_reads_every_filter(database, monitor):
    team = create_team()
    monitor.team = team
    monitor.save()
    production, staging = (
        Tag.objects.create(name=name) for name in ("production", "staging")
    )
    MonitorTag.objects.create(monitor=monitor, tag=production)
    other = create_monitor(name="other")

    def routed(name: str, tag: Tag | None = None, **filters: Any) -> None:
        made = create_route(create_destination(name, routed=False), **filters)
        if tag is not None:
            RouteTag.objects.create(route=made, tag=tag)

    routed("its contact", contact_id=monitor.contact_id)
    routed("its kind", incident_kind="availability")
    routed("its monitor", monitor=monitor)
    routed("its tag", tag=production)
    routed("its team", team=team)
    routed("not its contact", contact_id=monitor.contact_id + 1)
    routed("not its kind", incident_kind="latency")
    routed("not its monitor", monitor=other)
    routed("not its tag", tag=staging)
    routed("not its team", team=create_team(name="other"))
    routed("switched off", enabled=False)
    routed("fallback", is_fallback=True)

    assert opened(monitor) == [
        "its contact",
        "its kind",
        "its monitor",
        "its tag",
        "its team",
    ]


def test_each_layer_sends_to_its_own_destinations_only(database, monitor):
    contact = monitor.contact_id
    create_route(somebodys("hers", contact), "personal")
    create_route(somebodys("somebody else's", contact + 1), "personal")
    create_route(of_a_monitor("the monitor's"), "monitor", monitor=monitor)
    create_route(
        of_a_monitor("another monitor's"), "monitor", monitor=create_monitor(name="b")
    )
    # What no service writes: a route across layers sends nothing.
    create_route(somebodys("crossed", contact), "organization")

    assert opened(monitor) == ["hers", "the monitor's"]


def switched_off(destination: Destination) -> None:
    Destination.objects.filter(pk=destination.pk).update(
        status=DestinationStatus.INACTIVE
    )


def deleted_since(destination: Destination) -> None:
    now = database_clock()
    Destination.objects.filter(pk=destination.pk).update(
        deleted_at=now, purge_after=now
    )


def purged(destination: Destination) -> None:
    deleted_since(destination)
    assert isinstance(destination_purge.purge(destination.pk), Purged)


@pytest.fixture
def backup(database) -> AlertRoute:
    return create_route(create_destination("backup", routed=False), is_fallback=True)


@pytest.mark.parametrize("gone", [switched_off, deleted_since, purged])
def test_an_opening_whose_only_destination_is_gone_goes_to_the_backup(
    backup, monitor, gone
):
    """The night of its purge changes nothing."""
    primary = create_destination("on-call", routed=False)
    create_route(primary)
    gone(primary)

    assert opened(monitor) == ["backup"]


def test_one_usable_destination_is_enough_to_leave_the_backup_out(backup, monitor):
    create_route(create_destination("general", routed=False))
    off = create_destination("on-call", routed=False)
    create_route(off)
    switched_off(off)

    assert opened(monitor) == ["general"]


@pytest.mark.parametrize("off", [False, True], ids=["usable", "switched off"])
def test_a_filter_that_leaves_an_alert_out_does_so_whatever_its_destinations_state(
    backup, monitor, off
):
    """An override monitor whose only route asks for critical, and a warning."""
    own = of_a_monitor("its own")
    create_route(own, "monitor", monitor=monitor, min_severity=CRITICAL)
    if off:
        switched_off(own)
    override(monitor, severity=WARNING)

    assert opened(monitor) == []


def test_a_route_left_out_by_its_filter_does_not_stand_in_for_one_that_is_off(
    backup, monitor
):
    matching, critical_only = of_a_monitor("matching"), of_a_monitor("critical only")
    create_route(matching, "monitor", monitor=monitor)
    create_route(critical_only, "monitor", monitor=monitor, min_severity=CRITICAL)
    switched_off(matching)
    override(monitor, severity=WARNING)

    assert opened(monitor) == ["backup"]


def test_an_override_whose_own_routes_are_all_disabled_has_none(backup, monitor):
    create_route(of_a_monitor("its own"), "monitor", monitor=monitor, enabled=False)
    override(monitor)

    assert opened(monitor) == ["backup"]


def test_an_alert_only_its_contact_hears_of_is_said_to_be_routed_nowhere(
    database, monitor, caplog, django_capture_on_commit_callbacks
):
    create_route(somebodys("hers", monitor.contact_id), "personal")
    caplog.set_level("INFO", logger="monitors.alerting")

    with django_capture_on_commit_callbacks(execute=True):
        assert opened(monitor) == ["hers"]

    (record,) = [r for r in caplog.records if "alert_not_routed" in r.getMessage()]
    assert vars(record)["reason"] == "no_matching_route"


def test_an_unusable_destination_is_used_again_once_it_is_back(database, monitor):
    destination = create_destination("on-call")
    pks = Destination.objects.filter(pk=destination.pk)
    pks.update(status=DestinationStatus.INACTIVE)
    first = incident_rules.open_incident_for(monitor)
    assert names_told(first) == []
    incident_rules.resolve_incident(first)

    pks.update(status=DestinationStatus.ACTIVE)

    assert opened(monitor) == ["on-call"]


def test_reading_the_routes_takes_one_query_however_many(
    database, monitor, django_assert_num_queries
):
    for number in range(5):
        create_destination(f"destination {number}")
    event = routing.event_of(Incident(monitor=monitor, severity=CRITICAL))

    with django_assert_num_queries(1):
        routes = Routes.for_events([event, replace(event, monitor_id=2)])
    with django_assert_num_queries(0):
        decision = routes.decide(event)
        assert (len(decision.told), decision.reason) == (5, None)


# --- the event is the monitor's as it is locked -------------------------------------------


def test_a_monitor_moved_while_its_check_ran_is_routed_by_its_new_team(
    database, monitor
):
    old, new = create_team(name="old"), create_team(name="new")
    monitor.team = old
    monitor.save()
    create_route(create_destination("old team", routed=False), team=old)
    create_route(create_destination("new team", routed=False), team=new)
    type(monitor).objects.filter(pk=monitor.pk).update(team=new)

    assert opened(monitor) == ["new team"]


def test_a_monitor_whose_contact_changed_while_its_check_ran_tells_the_new_one(
    database, monitor
):
    create_route(create_destination("alice's", routed=False), contact_id=ALICE)
    create_route(create_destination("carol's", routed=False), contact_id=CAROL)
    monitor.contact_id = ALICE
    type(monitor).objects.filter(pk=monitor.pk).update(contact_id=CAROL)

    assert opened(monitor) == ["carol's"]


def test_an_incident_takes_the_severity_its_monitor_has_when_it_opens(
    database, monitor
):
    type(monitor).objects.filter(pk=monitor.pk).update(severity=WARNING)

    incident = incident_rules.open_incident_for(monitor)

    assert Incident.objects.get(pk=incident.pk).severity == WARNING


def test_a_route_goes_with_the_organization_it_is_in(database, monitor, globex):
    with globex:
        create_destination("globex's")

    assert opened(monitor) == []
    assert not AlertRoute.objects.exists()
