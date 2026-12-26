"""The organization's alert routes through the API (docs/adr/0070): /t/<slug>/routes/
and its detail, the route its first destination gets, and the warning while nothing takes
every alert. The route lists (tests/orgs/test_every_route.py,
test_route_actions.py) hold every route against every caller; what a route matches:
test_routing.py."""

from typing import Any

import pytest
from django.db import transaction
from django.utils import timezone
from rest_framework.fields import Field
from rest_framework.test import APIClient

from accounts.models import User
from audit.models import AuditEvent
from monitors import incident_rules, routes
from monitors.models import (
    AlertRoute,
    Incident,
    Monitor,
    RouteDisabled,
    RouteTag,
    Severity,
    Tag,
)
from notifications import purge as destination_purge
from notifications.models import Delivery, Destination, Scope
from orgs import limits
from orgs.limits import Limits
from orgs.models import Membership
from orgs.purge import Purged
from teams.models import Team, TeamRole
from tests.conftest import (
    TenantClient,
    client_for,
    client_with_key,
    create_api_key,
    create_destination,
    create_monitor,
    create_route,
    create_team,
    membership_of,
    route_contact_problems,
)
from tests.notifications.test_destinations import demoted_when_the_lock_is_taken
from tests.notifications.test_purge_destinations import past_purge_after

pytestmark = pytest.mark.django_db

ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}
KEY_NOT_ALLOWED = {"detail": "An API key cannot do this.", "code": "key_not_allowed"}
NO_DEFAULT = {
    "code": "no_default_destination",
    "detail": "Alerts that match no route are not delivered.",
}
NO_SUCH_DESTINATION = {
    "destination_id": ["No destination of this organization has this id."]
}
NO_SUCH_MONITOR = {"monitor_id": ["No monitor of this organization has this id."]}
NO_SUCH_TEAM = {"team_id": ["No team of this organization has this id."]}
NO_SUCH_TAG = {"tag_ids": ["No tag of this organization has one of these ids."]}


def person(email: str, role: Membership.Role = Membership.Role.ADMIN) -> Membership:
    return membership_of(User.objects.create_user(email), role=role)


def client_of(membership: Membership) -> TenantClient:
    assert membership.user is not None
    client = client_for(membership.user)
    assert isinstance(client, TenantClient)
    return client


@pytest.fixture
def admin(acme) -> TenantClient:
    return client_of(person("admin@example.com"))


@pytest.fixture
def general(acme) -> Destination:
    return create_destination("general", routed=False)


def create(client: TenantClient, destination: Destination, **body: Any):
    return client.post(
        "/routes/", {"destination_id": destination.pk, **body}, format="json"
    )


def change(client: TenantClient, route: AlertRoute, **body: Any):
    return client.patch(f"/routes/{route.pk}/", body, format="json")


def add_destination(client: TenantClient, name: str) -> dict[str, Any]:
    response = client.post(
        "/destinations/",
        {"name": name, "type": "webhook", "url": "https://hooks.example.com/x"},
        format="json",
    )
    assert response.status_code == 201, response.json()
    made: dict[str, Any] = response.json()
    return made


def warnings_of(client: APIClient) -> list[dict[str, str]]:
    response = client.get("/")
    assert response.status_code == 200
    shown: list[dict[str, str]] = response.json()["warnings"]
    return shown


def told(incident: Incident) -> list[str]:
    rows = Delivery.objects.filter(notification__alerts__incident=incident)
    return sorted(rows.values_list("destination__name", flat=True))


def tags_named(*names: str) -> list[int]:
    return [Tag.objects.create(name=name).pk for name in names]


def entries() -> list[AuditEvent]:
    return list(AuditEvent.objects.filter(target_type="route").order_by("id"))


# --- the routes --------------------------------------------------------------------------


def test_a_route_without_filters_takes_everything_and_is_a_default(admin, general):
    response = create(admin, general)

    route = AlertRoute.objects.get()
    assert response.status_code == 201
    assert response.json() == {
        "id": route.pk,
        "layer": "organization",
        "destination": {"id": general.pk, "name": "general", "usable": True},
        "monitor_id": None,
        "team_id": None,
        "contact_id": None,
        "tag_ids": [],
        "incident_kind": None,
        "min_severity": "info",
        "enabled": True,
        "disabled_reason": None,
        "is_default": True,
        "created_at": response.json()["created_at"],
    }
    assert admin.get(f"/routes/{route.pk}/").json() == response.json()
    assert admin.get("/routes/").json() == {"next": None, "results": [response.json()]}


def test_a_route_with_every_filter(admin, general, monitor):
    carol = person("carol@example.com", Membership.Role.MEMBER)
    erp = create_team("ERP")
    staging, payments = tags_named("staging", "payments")

    response = create(
        admin,
        general,
        monitor_id=monitor.pk,
        team_id=erp.pk,
        contact_id=carol.pk,
        tag_ids=[payments, staging, payments],
        incident_kind="latency",
        min_severity="critical",
        enabled=False,
    )

    assert response.status_code == 201
    shown = response.json()
    assert (shown["monitor_id"], shown["contact_id"]) == (monitor.pk, carol.pk)
    assert shown["team_id"] == erp.pk
    assert route_contact_problems() == []
    assert shown["tag_ids"] == [staging, payments]
    assert (shown["incident_kind"], shown["min_severity"]) == ("latency", "critical")
    assert (shown["enabled"], shown["is_default"]) == (False, False)


def test_a_change_sets_what_is_sent_and_keeps_the_rest(admin, general, monitor):
    route = create_route(general, monitor=monitor, min_severity=Severity.WARNING)
    pager = create_destination("pager", routed=False)

    response = change(admin, route, destination_id=pager.pk, monitor_id=None)

    assert response.status_code == 200
    shown = response.json()
    assert shown["destination"] == {
        "id": pager.pk,
        "name": "pager",
        "usable": True,
    }
    assert (shown["monitor_id"], shown["min_severity"]) == (None, "warning")
    assert admin.get(f"/routes/{route.pk}/").json() == shown


def test_the_layer_is_the_organizations_whatever_is_sent(admin, general):
    made = create(admin, general, layer="personal", is_fallback=True)

    route = AlertRoute.objects.get(pk=made.json()["id"])
    assert (route.layer, route.is_fallback) == ("organization", False)


def test_a_deleted_route_is_gone_and_sends_nothing(admin, general, monitor):
    route = create_route(general)

    assert admin.delete(f"/routes/{route.pk}/").status_code == 204

    assert admin.get(f"/routes/{route.pk}/").status_code == 404
    assert admin.delete(f"/routes/{route.pk}/").status_code == 404
    assert told(incident_rules.open_incident_for(monitor)) == []


def test_a_route_with_tags_can_be_deleted(admin, general):
    route = AlertRoute.objects.get(
        pk=create(admin, general, tag_ids=tags_named("erp")).json()["id"]
    )

    assert admin.get(f"/routes/{route.pk}/").json()["is_default"] is False
    assert admin.delete(f"/routes/{route.pk}/").status_code == 204
    assert not RouteTag.objects.exists()


def test_the_list_pages_after_the_last_id(admin, general):
    routes = [create_route(general).pk for _ in range(3)]

    first = admin.get("/routes/?limit=2").json()
    second = admin.get(f"/routes/?limit=2&after={routes[1]}").json()

    assert [row["id"] for row in first["results"]] == routes[:2]
    assert f"after={routes[1]}&" in first["next"]
    assert [row["id"] for row in second["results"]] == routes[2:]
    assert second["next"] is None
    assert admin.get("/routes/?after=-1").status_code == 400


def test_the_list_and_the_detail_take_as_many_queries_however_many_routes(
    admin, general, django_assert_max_num_queries
):
    create_route(general)
    with django_assert_max_num_queries(30) as one:
        assert len(admin.get("/routes/?limit=30").json()["results"]) == 1
    tag = Tag.objects.create(name="erp")
    for number in range(20):
        route = create_route(create_destination(f"d{number}", routed=False))
        RouteTag.objects.create(route=route, tag=tag)

    with django_assert_max_num_queries(len(one)):
        assert len(admin.get("/routes/?limit=30").json()["results"]) == 21


def test_only_the_organizations_layer_is_listed_or_found(admin, monitor):
    """The other layers get endpoints of their own."""
    hers = create_destination("hers", routed=False)
    Destination.objects.filter(pk=hers.pk).update(
        scope=Scope.PERSONAL, membership_id=monitor.contact_id
    )
    personal = create_route(hers, "personal")

    assert admin.get("/routes/").json()["results"] == []
    for method in ("get", "patch", "delete"):
        assert getattr(admin, method)(f"/routes/{personal.pk}/").status_code == 404
    assert create(admin, hers).json() == NO_SUCH_DESTINATION


# --- what is refused, and in which order -------------------------------------------------


def test_a_destination_that_cannot_be_named_is_a_400_on_it(admin, globex):
    """Another organization's reads as one that never existed."""
    deleted = create_destination("gone", deleted=True, routed=False)
    with globex:
        theirs = create_destination("theirs", routed=False)
        Destination.objects.filter(pk=theirs.pk).update(id=777_777)

    for pk in (deleted.pk, 777_777, 999_999, 2**63, -1):
        response = admin.post("/routes/", {"destination_id": pk}, format="json")
        assert (response.status_code, response.json()) == (400, NO_SUCH_DESTINATION)
    assert not AlertRoute.objects.exists()


def test_a_monitor_that_cannot_be_named_is_a_400_on_it(admin, general, monitor):
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=timezone.now(), purge_after=timezone.now()
    )

    for pk in (monitor.pk, 999_999, 2**63):
        response = create(admin, general, monitor_id=pk)
        assert (response.status_code, response.json()) == (400, NO_SUCH_MONITOR)


def test_a_team_that_cannot_be_named_is_a_400_on_it(admin, general, globex):
    """Another organization's reads as one that never existed."""
    route = create_route(general, team=create_team("ERP"))
    with globex:
        theirs = create_team("theirs")
        Team.objects.filter(pk=theirs.pk).update(id=777_777)

    for pk in (777_777, 999_999, 2**63):
        for response in (
            create(admin, general, team_id=pk),
            change(admin, route, team_id=pk),
        ):
            assert (response.status_code, response.json()) == (400, NO_SUCH_TEAM)


def test_a_contact_that_is_no_active_member_is_a_400_on_it(admin, general, globex):
    ended = person("ended@example.com", Membership.Role.MEMBER)
    Membership.objects.filter(pk=ended.pk).update(user=None)
    theirs = membership_of(User.objects.create_user("theirs@example.com"), globex)

    for pk in (ended.pk, theirs.pk, 2**63):
        response = create(admin, general, contact_id=pk)
        assert response.status_code == 400
        assert response.json() == {
            "contact_id": [
                f"Membership {pk} is not an active member of this organization."
            ]
        }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("incident_kind", "certificate"),
        ("incident_kind", ""),
        ("min_severity", "fatal"),
        ("min_severity", 30),
        ("min_severity", ""),
        ("min_severity", None),
        ("enabled", None),
        ("monitor_id", "all"),
        ("team_id", "ERP"),
    ],
)
def test_an_unknown_value_is_a_400_on_its_field(admin, general, field, value):
    route = create_route(general)

    made = create(admin, general, **{field: value})
    changed = change(admin, route, **{field: value})

    assert (made.status_code, list(made.json())) == (400, [field])
    assert (changed.status_code, list(changed.json())) == (400, [field])


def test_the_destination_is_required_to_create(admin):
    response = admin.post("/routes/", {}, format="json")

    assert response.json() == {"destination_id": ["This field is required."]}


ROUTES = [
    ("get", "/routes/", None),
    ("get", "/routes/?after=nope", None),
    ("post", "/routes/", {"destination_id": "nope"}),
    ("get", "/routes/999999/", None),
    ("patch", "/routes/999999/", {"min_severity": "nope"}),
    ("delete", "/routes/999999/", None),
]


@pytest.mark.parametrize("who", ["member in no team", "lead"])
@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_a_member_hears_about_the_role_before_anything_else(
    acme, who, method, path, body
):
    member = person("member@example.com", Membership.Role.MEMBER)
    if who == "lead":
        create_team("ERP", {member: TeamRole.LEAD})

    response = getattr(client_of(member), method)(path, body, format="json")

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("post", {"min_severity": "warning"}),
        ("patch", {"enabled": False}),
        ("delete", None),
    ],
)
def test_an_admin_demoted_while_the_change_waits_changes_nothing(
    acme, general, monkeypatch, method, body
):
    demoted = person("demoted@example.com")
    client = client_of(demoted)
    route = create_route(general)
    if method == "post":
        path, body = "/routes/", {"destination_id": general.pk, **body}
    else:
        path = f"/routes/{route.pk}/"
    demoted_when_the_lock_is_taken(monkeypatch, demoted)

    response = getattr(client, method)(path, body, format="json")

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
    (kept,) = AlertRoute.objects.all()
    assert (kept.pk, kept.enabled) == (route.pk, True)
    assert entries() == []


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_an_admin_api_key_is_refused_every_route(acme, method, path, body):
    _, secret = create_api_key("admin")

    response = getattr(client_with_key(secret), method)(path, body, format="json")

    assert (response.status_code, response.json()) == (403, KEY_NOT_ALLOWED)


def test_an_unknown_route_is_a_404_before_its_body_is_read(admin):
    response = admin.patch("/routes/999999/", {"min_severity": "x"}, format="json")

    assert (response.status_code, response.json()) == (
        404,
        {"detail": "Route 999999 not found."},
    )


def test_each_organization_has_its_own_routes(admin, general, globex):
    ours = create_route(general)
    with globex:
        create_route(create_destination("theirs", routed=False), pk=777_777)

    assert [row["id"] for row in admin.get("/routes/").json()["results"]] == [ours.pk]
    for method in ("get", "patch", "delete"):
        answer = getattr(admin, method)("/routes/777777/")
        assert (answer.status_code, answer.json()) == (
            404,
            {"detail": "Route 777777 not found."},
        )
    with globex:
        assert AlertRoute.objects.filter(pk=777_777).exists()


# --- a route Pulse switched off ----------------------------------------------------------


@pytest.fixture
def lost_its_monitor(general) -> AlertRoute:
    return create_route(
        general, enabled=False, disabled_reason=RouteDisabled.TARGET_PURGED
    )


def test_a_route_that_lost_its_monitor_is_not_enabled_without_saying_which(
    admin, lost_its_monitor
):
    """Enabled as it is, it would send every monitor's alerts there."""
    response = change(admin, lost_its_monitor, enabled=True)

    assert response.status_code == 400
    assert list(response.json()) == ["monitor_id"]
    lost_its_monitor.refresh_from_db()
    assert (lost_its_monitor.enabled, lost_its_monitor.disabled_reason) == (
        False,
        "target_purged",
    )


@pytest.mark.parametrize("which", ["another", "every"])
def test_it_is_enabled_for_the_monitor_named_or_for_every_one(
    admin, lost_its_monitor, monitor, which
):
    monitor_id = monitor.pk if which == "another" else None

    response = change(admin, lost_its_monitor, enabled=True, monitor_id=monitor_id)

    assert response.status_code == 200
    shown = response.json()
    assert (shown["enabled"], shown["disabled_reason"]) == (True, None)
    assert shown["monitor_id"] == monitor_id
    assert shown["is_default"] is (which == "every")


def test_a_route_that_lost_its_monitor_keeps_its_team(admin, general, monitor):
    """Enabled for every monitor, it is for every one of the team."""
    erp = create_team("ERP")
    route = create_route(general, monitor=monitor, team=erp)
    routes.monitor_leaving(monitor)

    shown = change(admin, route, enabled=True, monitor_id=None).json()

    assert (shown["monitor_id"], shown["team_id"]) == (None, erp.pk)
    assert (shown["enabled"], shown["is_default"]) == (True, False)


def test_null_widens_a_route_to_any_kind(admin, general):
    route = create_route(general, incident_kind="latency")

    shown = change(admin, route, incident_kind=None).json()

    assert (shown["incident_kind"], shown["is_default"]) == (None, True)


def test_other_changes_leave_it_disabled_with_its_reason(admin, lost_its_monitor):
    shown = change(admin, lost_its_monitor, min_severity="warning").json()

    assert (shown["enabled"], shown["disabled_reason"]) == (False, "target_purged")


@pytest.mark.parametrize("why", ["inactive", "deleted", "purged"])
def test_a_route_says_that_its_destination_cannot_be_used(admin, general, why):
    route = create_route(general)
    if why == "inactive":
        admin.patch(
            f"/destinations/{general.pk}/", {"status": "inactive"}, format="json"
        )
    else:
        admin.delete(f"/destinations/{general.pk}/?confirm=true")
    if why == "purged":
        assert isinstance(destination_purge.purge(past_purge_after(general).pk), Purged)

    shown = admin.get(f"/routes/{route.pk}/").json()

    assert shown["destination"] == {
        "id": general.pk,
        "name": "general",
        "usable": False,
    }
    assert (shown["enabled"], shown["is_default"]) == (True, False)
    assert admin.get("/routes/").json()["results"] == [shown]


def test_a_route_to_a_purged_destination_is_changed_like_any_other(admin, general):
    route = create_route(general)
    assert isinstance(destination_purge.purge(past_purge_after(general).pk), Purged)

    kept = admin.get(f"/routes/{route.pk}/").json()
    off = change(admin, route, enabled=False)
    on = change(admin, route, enabled=True)
    named = change(admin, route, destination_id=general.pk)
    moved = change(
        admin, route, destination_id=create_destination("new", routed=False).pk
    )

    assert (kept["enabled"], kept["disabled_reason"]) == (True, None)
    assert (off.json()["enabled"], on.json()["enabled"]) == (False, True)
    assert (named.status_code, named.json()) == (400, NO_SUCH_DESTINATION)
    assert (moved.status_code, moved.json()["destination"]["name"]) == (200, "new")


def test_a_route_to_a_purged_destination_never_sends_nor_reaches_a_new_one(
    admin, general, monitor
):
    """Its row, and so its id, stays until the route is gone."""
    route = create_route(general)
    assert isinstance(destination_purge.purge(past_purge_after(general).pk), Purged)
    assert destination_purge.due() == []

    new = create_destination("general", routed=False)
    incident = incident_rules.open_incident_for(monitor)

    assert new.pk != general.pk
    assert told(incident) == []
    route.refresh_from_db()
    assert (route.enabled, route.destination_id) == (True, general.pk)


def test_a_disabled_route_is_not_enabled_for_a_contact_who_left(admin, general):
    carol = person("carol@example.com", Membership.Role.MEMBER)
    route = create_route(general, contact_id=carol.pk, enabled=False)
    Membership.objects.filter(pk=carol.pk).update(user=None)

    assert list(change(admin, route, enabled=True).json()) == ["contact_id"]
    assert change(admin, route, enabled=True, contact_id=None).status_code == 200


def test_the_last_route_deleted_frees_the_row_of_a_purged_destination(admin, general):
    route = create_route(general)
    assert isinstance(destination_purge.purge(past_purge_after(general).pk), Purged)
    assert Destination.objects.get(pk=general.pk).purged_at is not None
    assert destination_purge.due() == []

    assert admin.delete(f"/routes/{route.pk}/").status_code == 204

    assert destination_purge.due() == [general.pk]
    assert isinstance(destination_purge.purge(general.pk), Purged)
    assert not Destination.objects.filter(pk=general.pk).exists()


# --- whether a destination hears anything --------------------------------------------------


def shown_routed(client: TenantClient, pk: int) -> bool:
    (listed,) = [
        row for row in client.get("/destinations/").json()["results"] if row["id"] == pk
    ]
    shown: bool = client.get(f"/destinations/{pk}/").json()["routed"]
    assert listed["routed"] == shown
    return shown


def test_a_new_destination_says_whether_a_route_sends_it_alerts(admin):
    first = add_destination(admin, "general")
    second = add_destination(admin, "on-call")

    assert (first["routed"], second["routed"]) == (True, False)
    assert shown_routed(admin, first["id"]) is True
    assert shown_routed(admin, second["id"]) is False


def test_it_says_so_until_an_enabled_route_names_it(admin):
    add_destination(admin, "general")
    pk = add_destination(admin, "on-call")["id"]

    body = {"destination_id": pk, "min_severity": "critical"}
    route = admin.post("/routes/", body, format="json").json()
    assert shown_routed(admin, pk) is True

    admin.patch(f"/routes/{route['id']}/", {"enabled": False}, format="json")
    assert shown_routed(admin, pk) is False


def test_a_restored_destination_and_a_deleted_one_say_it_too(admin, general):
    unrouted = create_destination("on-call", routed=False)
    create_route(general)
    for destination in (general, unrouted):
        admin.delete(f"/destinations/{destination.pk}/?confirm=true")

    deleted = admin.get("/destinations/deleted/").json()["results"]
    restored = [
        admin.post(f"/destinations/{destination.pk}/restore/").json()
        for destination in (general, unrouted)
    ]

    assert [row["routed"] for row in deleted] == [True, False]
    assert [row["routed"] for row in restored] == [True, False]


# --- the default destination -------------------------------------------------------------


def test_the_first_destination_gets_a_route_that_takes_everything(admin, monitor):
    assert warnings_of(admin) == [NO_DEFAULT]

    first = add_destination(admin, "general")

    (route,) = admin.get("/routes/").json()["results"]
    assert (route["destination"]["id"], route["is_default"]) == (first["id"], True)
    assert warnings_of(admin) == []
    assert told(incident_rules.open_incident_for(monitor)) == ["general"]


def test_a_later_destination_gets_none_and_hears_nothing_until_a_route_names_it(
    admin, monitor
):
    """And the database adds none either: what it adds is for the previous release."""
    add_destination(admin, "general")
    second = add_destination(admin, "on-call")
    first = incident_rules.open_incident_for(monitor)

    assert AlertRoute.objects.count() == 1
    assert told(first) == ["general"]
    incident_rules.resolve_incident(first)

    body = {"destination_id": second["id"], "min_severity": "critical"}
    assert admin.post("/routes/", body, format="json").status_code == 201
    assert told(incident_rules.open_incident_for(monitor)) == ["general", "on-call"]


def test_after_the_upgrade_the_same_destinations_hear_until_a_route_changes(
    admin, monitor
):
    """`create_destination` writes what the migration leaves, or the previous release
    adds: a destination with a route that takes everything."""
    general, pager = create_destination("general"), create_destination("pager")
    before = incident_rules.open_incident_for(monitor)
    assert told(before) == ["general", "pager"]
    incident_rules.resolve_incident(before)

    add_destination(admin, "new")
    change_nothing = admin.patch(
        f"/destinations/{general.pk}/", {"name": "general 2"}, format="json"
    )
    assert change_nothing.status_code == 200
    since = incident_rules.open_incident_for(monitor)
    assert told(since) == ["general 2", "pager"]
    incident_rules.resolve_incident(since)

    route = AlertRoute.objects.get(destination=pager)
    assert change(admin, route, enabled=False).status_code == 200
    assert told(incident_rules.open_incident_for(monitor)) == ["general 2"]


def test_the_next_one_after_all_were_deleted_is_a_first_one_again(admin):
    first = add_destination(admin, "general")
    assert admin.delete(f"/destinations/{first['id']}/?confirm=true").status_code == 204
    assert warnings_of(admin) == [NO_DEFAULT]

    second = add_destination(admin, "pager")

    assert warnings_of(admin) == []
    assert AlertRoute.objects.filter(destination=second["id"]).count() == 1
    assert admin.post(f"/destinations/{first['id']}/restore/").status_code == 200
    assert AlertRoute.objects.filter(destination=first["id"]).count() == 1


def test_the_last_default_goes_like_any_other_and_the_monitor_is_still_checked(
    admin, monitor
):
    first = add_destination(admin, "general")

    assert admin.delete(f"/destinations/{first['id']}/?confirm=true").status_code == 204

    assert warnings_of(admin) == [NO_DEFAULT]
    incident = incident_rules.open_incident_for(monitor)
    assert told(incident) == []
    (alert,) = admin.get(f"/monitors/{monitor.pk}/alerts/").json()["results"]
    assert alert["routed"] is False
    assert Monitor.objects.get(pk=monitor.pk).next_check_at is not None


# --- tags as a filter ---------------------------------------------------------------------


def tag(client: TenantClient, monitor: Monitor, tag_id: int) -> None:
    response = client.put(f"/monitors/{monitor.pk}/tags/{tag_id}/")
    assert response.status_code == 204, response.content


def told_of_the_next(monitor: Monitor) -> list[str]:
    """The destinations told that an incident of the monitor opened."""
    incident = incident_rules.open_incident_for(monitor)
    names = told(incident)
    incident_rules.resolve_incident(incident)
    return names


def test_a_route_with_a_tag_follows_the_monitors_that_have_it(admin, general, monitor):
    (payments,) = tags_named("payments")
    create(admin, general, tag_ids=[payments])
    assert told_of_the_next(monitor) == []

    tag(admin, monitor, payments)
    assert told_of_the_next(monitor) == ["general"]
    admin.patch(f"/tags/{payments}/", {"name": "billing"}, format="json")
    assert told_of_the_next(monitor) == ["general"]

    admin.delete(f"/monitors/{monitor.pk}/tags/{payments}/")
    assert told_of_the_next(monitor) == []


def test_any_of_a_routes_tags_is_enough_and_its_other_filters_still_hold(
    admin, general, monitor
):
    erp, payments, staging = tags_named("erp", "payments", "staging")
    create(admin, general, tag_ids=[erp, payments])
    pager = create_destination("pager", routed=False)
    create(admin, pager, tag_ids=[payments], min_severity="critical")
    archive = create_destination("archive", routed=False)
    create(admin, archive, tag_ids=[staging])
    tag(admin, monitor, payments)

    assert told_of_the_next(monitor) == ["general", "pager"]
    admin.patch(f"/monitors/{monitor.pk}/", {"severity": "warning"}, format="json")
    assert told_of_the_next(monitor) == ["general"]


def test_the_tags_sent_replace_those_of_the_route_and_none_is_no_filter(
    admin, general, monitor
):
    erp, payments = tags_named("erp", "payments")
    made = create(admin, general, tag_ids=[erp]).json()
    route = AlertRoute.objects.get(pk=made["id"])

    assert change(admin, route, tag_ids=[payments]).json()["tag_ids"] == [payments]
    kept = change(admin, route, min_severity="warning").json()
    assert (kept["tag_ids"], kept["is_default"]) == ([payments], False)
    change(admin, route, min_severity="info")

    widened = change(admin, route, tag_ids=[]).json()
    assert (widened["tag_ids"], widened["is_default"]) == ([], True)
    assert told_of_the_next(monitor) == ["general"]


@pytest.mark.parametrize("unknown", ["none", "globex's", "beyond any id"])
def test_a_tag_that_cannot_be_named_is_a_400_on_it(admin, general, globex, unknown):
    (erp,) = tags_named("erp")
    with globex:
        theirs = max(tags_named(*(f"t{number}" for number in range(5))))
    wrong = {"none": erp + 1_000_000, "globex's": theirs, "beyond any id": 2**63}
    if unknown == "globex's":
        assert not Tag.objects.filter(pk=theirs).exists()
    route = create_route(general, min_severity=Severity.WARNING)

    for response in (
        create(admin, general, tag_ids=[erp, wrong[unknown]]),
        change(admin, route, tag_ids=[erp, wrong[unknown]], min_severity="info"),
    ):
        assert (response.status_code, response.json()) == (400, NO_SUCH_TAG)

    assert AlertRoute.objects.get().min_severity == Severity.WARNING
    assert not RouteTag.objects.exists()


@pytest.mark.parametrize("value", [None, 4, "4", ["erp"], [None], {"id": 4}])
def test_tag_ids_that_are_no_list_of_ids_are_a_400_on_them(admin, general, value):
    response = create(admin, general, tag_ids=value)

    assert (response.status_code, list(response.json())) == (400, ["tag_ids"])


def test_a_route_takes_100_tags_and_a_longer_list_is_refused_unread(admin, general):
    ids = tags_named(*(f"t{number}" for number in range(100)))
    route = AlertRoute.objects.get(pk=create(admin, general, tag_ids=ids).json()["id"])
    assert RouteTag.objects.filter(route=route).count() == 100

    too_many = {"tag_ids": ["Ensure this field has no more than 100 elements."]}
    for refused in (
        create(admin, general, tag_ids=[*ids, 1]),
        change(admin, route, tag_ids=list(range(100_000))),
    ):
        assert (refused.status_code, refused.json()) == (400, too_many)


def test_the_tags_of_a_long_list_are_counted_before_any_is_looked_at(
    admin, general, monkeypatch
):
    """64 KiB hold 21,000 items that are no ids: each cost a message of its own."""
    looked_at = []
    original = Field.validate_empty_values

    def counted(field, data):
        looked_at.append(field)
        return original(field, data)

    monkeypatch.setattr(Field, "validate_empty_values", counted)

    assert create(admin, general, tag_ids=[[]] * 21_000).status_code == 400
    assert len(looked_at) < 50


def test_a_tag_of_a_route_is_deleted_once_the_route_leaves_it(admin, general):
    (payments,) = tags_named("payments")
    route = AlertRoute.objects.get(
        pk=create(admin, general, tag_ids=[payments]).json()["id"]
    )

    refused = admin.delete(f"/tags/{payments}/")
    assert (refused.status_code, refused.json()["routes"]) == (409, [route.pk])

    change(admin, route, tag_ids=[], enabled=False)
    assert admin.delete(f"/tags/{payments}/").status_code == 204


def test_a_route_switched_off_by_a_purge_keeps_its_tags(admin, general, monitor):
    (payments,) = tags_named("payments")
    made = create(admin, general, monitor_id=monitor.pk, tag_ids=[payments]).json()
    with transaction.atomic():
        routes.monitor_leaving(monitor)
    route = AlertRoute.objects.get(pk=made["id"])

    refused = change(admin, route, enabled=True, tag_ids=[payments])
    assert refused.status_code == 400
    enabled = change(admin, route, enabled=True, monitor_id=None).json()

    assert (enabled["tag_ids"], enabled["is_default"]) == ([payments], False)


@pytest.mark.parametrize(
    "narrowed",
    [
        {"enabled": False},
        {"min_severity": Severity.WARNING},
        {"incident_kind": "availability"},
        {"contact_id": 1},
        {"is_fallback": True},
        {"monitor": True},
        {"team": True},
        {"status": "inactive"},
    ],
    ids=lambda fields: next(iter(fields)),
)
def test_a_route_that_leaves_something_out_is_no_default(
    admin, general, monitor, narrowed
):
    fields = dict(narrowed)
    if "status" in fields:
        Destination.objects.filter(pk=general.pk).update(status=fields.pop("status"))
    if "monitor" in fields:
        fields["monitor"] = monitor
    if "team" in fields:
        fields["team"] = create_team(name="ERP")
    route = create_route(general, **fields)

    assert admin.get(f"/routes/{route.pk}/").json()["is_default"] is False
    assert warnings_of(admin) == [NO_DEFAULT]


def test_every_member_and_key_sees_the_warning(acme):
    _, organization_key = create_api_key("member")
    _, team_key = create_api_key("member", team=create_team(name="ERP"))
    member = client_of(person("member@example.com", Membership.Role.MEMBER))
    clients = [member, client_with_key(organization_key), client_with_key(team_key)]

    assert [warnings_of(client) for client in clients] == [[NO_DEFAULT]] * 3
    create_destination("general")
    assert [warnings_of(client) for client in clients] == [[]] * 3


def test_one_organizations_default_is_not_anothers(admin, globex):
    with globex:
        create_destination("theirs")

    assert warnings_of(admin) == [NO_DEFAULT]


# --- limits -------------------------------------------------------------------------------


def limited(monkeypatch, **values: int) -> None:
    monkeypatch.setattr(limits, "limits_of", lambda org: Limits(**values))


def reached(limit: str, value: int) -> dict[str, Any]:
    return {
        "detail": f"This organization has reached its limit of {value} for {limit}.",
        "code": "limit_reached",
        "limit": limit,
        "value": value,
    }


def test_a_route_over_the_limit_is_a_409(admin, general, monitor, monkeypatch):
    limited(monkeypatch, max_organization_routes=2)
    create_route(general, "monitor", monitor=monitor)  # another layer's: not counted

    assert [create(admin, general).status_code for _ in range(2)] == [201, 201]
    third = create(admin, general)

    assert (third.status_code, third.json()) == (
        409,
        reached("max_organization_routes", 2),
    )
    assert create(admin, general, min_severity="x").status_code == 400
    assert admin.get("/routes/").json()["next"] is None
    route = AlertRoute.objects.filter(layer="organization").first()
    assert route is not None
    assert change(admin, route, min_severity="warning").status_code == 200


def test_a_destination_over_the_limit_is_not_made_nor_restored(admin, monkeypatch):
    limited(monkeypatch, max_organization_destinations=2)
    gone = create_destination("gone", deleted=True)
    add_destination(admin, "general")
    add_destination(admin, "pager")
    body = {"name": "third", "type": "webhook", "url": "https://hooks.example.com/x"}

    made = admin.post("/destinations/", body, format="json")
    restored = admin.post(f"/destinations/{gone.pk}/restore/")

    refused = reached("max_organization_destinations", 2)
    assert (made.status_code, made.json()) == (409, refused)
    assert (restored.status_code, restored.json()) == (409, refused)
    assert Destination.objects.alive().count() == 2


def test_a_first_destination_whose_route_would_be_over_the_limit_is_refused(
    admin, monkeypatch
):
    """Deleting the only destination and making it again adds a route each time:
    the routes of the deleted ones count."""
    limited(monkeypatch, max_organization_routes=1)
    create_destination("gone", deleted=True)
    body = {"name": "again", "type": "webhook", "url": "https://hooks.example.com/x"}

    response = admin.post("/destinations/", body, format="json")

    assert (response.status_code, response.json()) == (
        409,
        reached("max_organization_routes", 1),
    )
    assert not Destination.objects.alive().exists()


# --- the audit log -----------------------------------------------------------------------


def test_each_change_of_a_route_writes_one_entry(admin, general):
    made = create(admin, general, min_severity="warning").json()
    route = AlertRoute.objects.get(pk=made["id"])
    change(admin, route, min_severity="critical")
    change(admin, route, min_severity="critical")
    admin.delete(f"/routes/{route.pk}/")

    created, updated, deleted = entries()
    assert [e.action for e in (created, updated, deleted)] == [
        "route.created",
        "route.updated",
        "route.deleted",
    ]
    assert {e.actor_email for e in entries()} == {"admin@example.com"}
    assert {e.target_id for e in entries()} == {route.pk}
    assert created.changes["min_severity"] == {"after": 20}
    assert created.changes["destination_id"] == {"after": general.pk}
    assert updated.changes == {"min_severity": {"before": 20, "after": 30}}
    assert deleted.changes["min_severity"] == {"before": 30}


def test_a_routes_tags_are_recorded_before_and_after(admin, general):
    erp, payments = tags_named("erp", "payments")
    made = create(admin, general, tag_ids=[erp]).json()
    route = AlertRoute.objects.get(pk=made["id"])
    change(admin, route, tag_ids=[payments, erp])
    change(admin, route, tag_ids=[erp, payments, erp])
    admin.delete(f"/routes/{route.pk}/")

    assert [(e.action, e.changes["tag_ids"]) for e in entries()] == [
        ("route.created", {"after": [erp]}),
        ("route.updated", {"before": [erp], "after": [erp, payments]}),
        ("route.deleted", {"before": [erp, payments]}),
    ]


def test_the_first_destinations_route_is_recorded_as_its_makers(admin):
    add_destination(admin, "general")
    add_destination(admin, "pager")

    (entry,) = entries()
    assert (entry.action, entry.actor_email) == ("route.created", "admin@example.com")


def test_a_refused_request_writes_no_entry(admin, general, lost_its_monitor):
    create(admin, general, monitor_id=999_999)
    change(admin, lost_its_monitor, enabled=True)

    assert entries() == []


# --- severity and routes together ---------------------------------------------------------


def test_a_warning_reaches_the_general_channel_only_a_critical_one_both(
    admin, general, monitor
):
    on_call = create_destination("on-call", routed=False)
    create(admin, general)
    create(admin, on_call, min_severity="critical")
    place = f"/monitors/{monitor.pk}/"

    admin.patch(place, {"severity": "warning"}, format="json")
    warning = incident_rules.open_incident_for(monitor)
    incident_rules.resolve_incident(warning)
    admin.patch(place, {"severity": "critical"}, format="json")
    critical = incident_rules.open_incident_for(monitor)

    assert told(warning) == ["general", "general"]  # opened, then resolved
    assert told(critical) == ["general", "on-call"]


# --- by team -----------------------------------------------------------------------------


@pytest.fixture
def erp(acme) -> Team:
    return create_team("ERP")


def opened(monitor: Monitor) -> Incident:
    return incident_rules.open_incident_for(monitor)


def move(client: TenantClient, monitor: Monitor, team: Team | None) -> None:
    body = {"team_id": None if team is None else team.pk}
    response = client.put(f"/monitors/{monitor.pk}/team/", body, format="json")
    assert response.status_code == 200


def test_a_teams_route_hears_of_its_monitors_only(admin, general, erp):
    erp_channel = create_destination("erp", routed=False)
    create(admin, general)
    create(admin, erp_channel, team_id=erp.pk)

    of_erp = create_monitor(name="erp-login", team=erp)
    of_payroll = create_monitor(name="payroll", team=create_team("Payroll"))
    of_nobody = create_monitor(name="wiki")

    assert told(opened(of_erp)) == ["erp", "general"]
    assert told(opened(of_payroll)) == ["general"]
    assert told(opened(of_nobody)) == ["general"]


def test_a_teams_critical_alerts_only(admin, erp):
    """Each filter alone would let one of the others through."""
    on_call = create_destination("erp-on-call", routed=False)
    create(admin, on_call, team_id=erp.pk, min_severity="critical")

    critical = create_monitor(name="erp-login", team=erp)
    minor = create_monitor(name="erp-docs", team=erp, severity=Severity.WARNING)
    elsewhere = create_monitor(name="payroll", team=create_team("Payroll"))

    assert told(opened(critical)) == ["erp-on-call"]
    assert told(opened(minor)) == []
    assert told(opened(elsewhere)) == []


def test_a_moved_monitors_next_incident_goes_by_its_new_team(admin, general, erp):
    """The ending of the one open meanwhile still goes to those told it opened."""
    create(admin, general, team_id=erp.pk)
    monitor = create_monitor(name="login", team=erp)
    before = opened(monitor)

    move(admin, monitor, None)
    incident_rules.resolve_incident(before)
    after = opened(monitor)

    assert told(before) == ["general", "general"]
    assert told(after) == []


def test_a_routes_team_is_changed_and_taken_off_and_recorded(admin, general, erp):
    payroll = create_team("Payroll")
    route = AlertRoute.objects.get(
        pk=create(admin, general, team_id=erp.pk).json()["id"]
    )

    moved = change(admin, route, team_id=payroll.pk).json()
    widened = change(admin, route, team_id=None).json()

    assert (moved["team_id"], moved["is_default"]) == (payroll.pk, False)
    assert (widened["team_id"], widened["is_default"]) == (None, True)
    created, first, second = entries()
    assert created.changes["team_id"] == {"after": erp.pk}
    assert first.changes == {"team_id": {"before": erp.pk, "after": payroll.pk}}
    assert second.changes == {"team_id": {"before": payroll.pk, "after": None}}
