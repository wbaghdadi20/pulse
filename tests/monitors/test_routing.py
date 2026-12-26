"""Who an incident's opening goes to (monitors/routing.py, docs/adr/0070): the match
on its own, against a second reading of the rules, then from the database, through a
real opening."""

from dataclasses import replace
from typing import Any

import pytest
from hypothesis import event as counted
from hypothesis import given
from hypothesis import strategies as st

from monitors import incident_rules, routing
from monitors.models import (
    AlertRoute,
    Incident,
    MonitorTag,
    RouteTag,
    Severity,
    Tag,
)
from monitors.routing import Event, Match, NotRouted, Route, Routes
from notifications.models import Delivery, Destination, DestinationStatus, Scope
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
    return [match.destination_id for match in Routes(routes).matched(event)]


# --- the match --------------------------------------------------------------------------


def test_everything_to_general_and_critical_to_on_call():
    general, on_call = route(1, to=1), route(2, to=2, min_severity=CRITICAL)

    assert told(replace(DOWN, severity=WARNING), general, on_call) == [1]
    assert told(DOWN, general, on_call) == [1, 2]


def test_two_routes_to_one_destination_tell_it_once_by_the_oldest():
    matched = Routes([route(9, to=5), route(4, to=5)]).matched(DOWN)

    assert matched == [Match(5, 4, "organization", False)]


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

    assert Routes([fallback]).matched(override) == [Match(1, 1, "organization", True)]
    assert told(override, fallback, replace(own, usable=False)) == [1]
    assert told(override, fallback, replace(own, monitor_id=2)) == [1]


def test_a_route_of_its_own_that_a_filter_leaves_out_does_not_call_the_fallback():
    override = replace(DOWN, mode="override", severity=WARNING)
    own = route(2, to=2, layer="monitor", monitor_id=1, min_severity=CRITICAL)
    routes = Routes([route(1, to=1, is_fallback=True), own])

    assert routes.matched(override) == []
    assert routes.why_none(override) == NotRouted.NO_MATCHING_ROUTE


def test_the_fallback_routes_are_filtered_like_any_other():
    routes = Routes(
        [
            route(1, to=1, is_fallback=True),
            route(2, to=2, is_fallback=True, min_severity=CRITICAL),
            route(3, to=3, is_fallback=True, usable=False),
            route(4, to=4),
        ]
    )

    warning = replace(DOWN, severity=WARNING)
    assert [match.destination_id for match in routes.fallback(warning)] == [1]
    assert [match.destination_id for match in routes.fallback(DOWN)] == [1, 2]


def test_why_nobody_is_told():
    off = route(usable=False, monitor_id=1)

    assert Routes([route()]).why_none(DOWN) is None
    assert Routes([]).why_none(DOWN) == NotRouted.NO_MATCHING_ROUTE
    assert Routes([off]).why_none(DOWN) == NotRouted.DESTINATION_NOT_USABLE
    assert (
        Routes([off]).why_none(replace(DOWN, monitor_id=2))
        == NotRouted.NO_MATCHING_ROUTE
    )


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
    "destination_id": some([1, 2, 3, 4]),
    "usable": some([True, True, False]),
    "tag_ids": few_tags,
    "incident_kind": some(["", "", "availability", "latency"]),
    "min_severity": some(list(Severity)),
}
nothing = st.none()
organization_routes = st.builds(
    Route,
    id=st.just(0),
    layer=st.just("organization"),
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
    member_id=nothing,
    is_fallback=st.just(False),
    monitor_id=some([1, 2]),
    team_id=nothing,
    contact_id=nothing,
    **common,
)
many_routes = st.lists(
    organization_routes | personal_routes | monitor_routes, max_size=8
).map(lambda routes: [replace(r, id=pk) for pk, r in enumerate(routes, start=1)])


def read_plainly(event: Event, routes: list[Route]) -> set[int]:
    """The rules of docs/adr/0070 again, layer by layer."""
    told: dict[str, set[int]] = {
        layer: set() for layer in ("organization", "personal", "monitor", "fallback")
    }
    has_its_own = False
    for r in routes:
        if not r.usable:
            continue
        if r.layer == "monitor" and r.monitor_id == event.monitor_id:
            has_its_own = True
        if r.monitor_id is not None and r.monitor_id != event.monitor_id:
            continue
        if r.team_id is not None and r.team_id != event.team_id:
            continue
        if r.contact_id is not None and r.contact_id != event.contact_id:
            continue
        if r.incident_kind != "" and r.incident_kind != event.kind:
            continue
        if event.severity < r.min_severity:
            continue
        if r.tag_ids and len(r.tag_ids & event.tag_ids) == 0:
            continue
        if r.layer == "personal" and r.member_id != event.contact_id:
            continue
        told["fallback" if r.is_fallback else r.layer].add(r.destination_id)
    always = told["personal"] | told["monitor"]
    if event.mode == "additive":
        return always | told["organization"]
    return always if has_its_own else always | told["fallback"]


@given(event=events, routes=many_routes)
def test_the_match_agrees_with_a_plain_reading_of_the_rules(event, routes):
    matched = Routes(routes).matched(event)

    expected = read_plainly(event, routes)
    counted(f"{event.mode}: {min(len(expected), 2)} told")
    assert [match.destination_id for match in matched] == sorted(expected)
    assert (Routes(routes).why_none(event) is None) == bool(expected)


@given(event=events, routes=many_routes)
def test_a_critical_incident_reaches_everybody_a_lesser_one_does(event, routes):
    """No filter asks for "at most", so a higher severity silences nobody."""
    lesser = set(told(event, *routes))

    assert lesser <= set(told(replace(event, severity=CRITICAL), *routes))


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
        assert len(routes.matched(event)) == 5
        assert routes.why_none(event) is None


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
