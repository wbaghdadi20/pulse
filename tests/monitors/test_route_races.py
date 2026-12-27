"""Routes on two connections (docs/adr/0070): an opening reads its monitor as it is
once locked; two purges that meet at one route neither deadlock nor leave it half
done; the organization's lock decides who is the first destination and who takes the
last place under a limit; a route is never made to something a purge is removing. The
scene and its cleaning up: test_soft_delete_races."""

from typing import Any

import pytest
from rest_framework.test import APIClient

from core.db import database_clock
from monitors import incident_rules, routes, tags, tasks
from monitors import purge as monitor_purge
from monitors.models import AlertRoute, Incident, Monitor, RouteTag, Severity, Tag
from notifications import purge as destination_purge
from notifications import services as notifications
from notifications.models import Delivery, Destination
from orgs import limits
from orgs.limits import Limits
from orgs.policy import Actor, SecondFactor
from orgs.purge import Purged
from tests.conftest import (
    client_for,
    create_destination,
    create_route,
    create_team,
)
from tests.core.test_mail_limits import mail_rows  # noqa: F401
from tests.monitors.test_alerts import old_alert
from tests.monitors.test_purge import days_stored, deleted
from tests.monitors.test_soft_delete_races import Scene, scene  # noqa: F401
from tests.notifications.test_purge_destinations import past_purge_after
from tests.teams.test_team_delete_race import (
    mail_goes_out_while_a_change_waits,
    while_the_first_holds,
)


def test_an_opening_waits_for_a_move_then_goes_to_the_new_team(scene: Scene):  # noqa: F811
    AlertRoute.objects.all().delete()
    new = create_team(name="new")
    create_route(create_destination("old", routed=False), min_severity=30)
    create_route(create_destination("new", routed=False), team=new)

    def move() -> None:
        Monitor.objects.filter(pk=scene.monitor.pk).update(
            team=new, severity=Severity.WARNING
        )

    incident = while_the_first_holds(
        move, scene.in_org(lambda: incident_rules.open_incident_for(scene.monitor))
    )

    assert incident.severity == Severity.WARNING
    assert [d.destination.name for d in Delivery.objects.all()] == ["new"]


@pytest.mark.parametrize("monitor_first", [True, False], ids=["monitor", "destination"])
def test_two_purges_that_meet_at_one_route_both_end(scene: Scene, monitor_first):  # noqa: F811
    days_stored()
    monitor = deleted(scene.monitor)
    destination = past_purge_after(create_destination("erp", routed=False))
    route = create_route(destination, monitor=monitor)
    before = database_clock()

    def of_monitor() -> object:
        return monitor_purge.purge(monitor.pk)

    def of_destination() -> object:
        return destination_purge.purge(destination.pk)

    first, second = (
        (of_monitor, of_destination) if monitor_first else (of_destination, of_monitor)
    )

    assert isinstance(while_the_first_holds(first, scene.in_org(second)), Purged)

    route.refresh_from_db()
    assert (route.monitor_id, route.enabled, route.disabled_reason) == (
        None,
        False,
        "target_purged",
    )
    assert not Monitor.all_objects.filter(pk=monitor.pk).exists()
    emptied = Destination.objects.get(pk=destination.pk)
    assert emptied.purged_at is not None and emptied.purged_at > before


# --- the organization's lock ---------------------------------------------------------------


HOOK = {"type": "webhook", "url": "https://hooks.example.com/x"}


def owner_of(scene: Scene) -> tuple[Actor, APIClient]:  # noqa: F811
    assert scene.owner.user is not None
    actor = Actor.of(scene.owner, SecondFactor.PROVEN)
    return actor, client_for(scene.owner.user)


def forget_the_scenes_destination() -> None:
    AlertRoute.objects.all().delete()
    Destination.objects.all().delete()


def test_of_two_first_destinations_at_once_one_gets_the_default_route(scene: Scene):  # noqa: F811
    forget_the_scenes_destination()
    actor, client = owner_of(scene)

    answer = while_the_first_holds(
        lambda: notifications.create_destination(actor, {"name": "first", **HOOK}),
        lambda: client.post(
            "/destinations/", {"name": "second", **HOOK}, format="json"
        ),
    )

    assert answer.status_code == 201
    assert [route.destination.name for route in AlertRoute.objects.all()] == ["first"]


def test_of_two_destinations_at_the_limit_one_is_refused(scene: Scene, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        limits, "limits_of", lambda org: Limits(max_organization_destinations=2)
    )
    actor, client = owner_of(scene)

    answer = while_the_first_holds(
        lambda: notifications.create_destination(actor, {"name": "second", **HOOK}),
        lambda: client.post("/destinations/", {"name": "third", **HOOK}, format="json"),
    )

    assert answer.status_code == 409
    assert answer.json()["limit"] == "max_organization_destinations"
    assert Destination.objects.count() == 2


def test_of_two_restores_at_the_limit_one_is_refused(scene: Scene, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        limits, "limits_of", lambda org: Limits(max_organization_destinations=2)
    )
    actor, client = owner_of(scene)
    one, other = (create_destination(name, deleted=True) for name in ("a", "b"))

    answer = while_the_first_holds(
        lambda: notifications.restore_destination(actor, one.pk),
        lambda: client.post(f"/destinations/{other.pk}/restore/"),
    )

    assert answer.status_code == 409
    assert Destination.objects.alive().count() == 2


def test_of_two_routes_at_the_limit_one_is_refused(scene: Scene, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        limits, "limits_of", lambda org: Limits(max_organization_routes=2)
    )
    actor, client = owner_of(scene)
    body = {"destination_id": Destination.objects.get().pk}

    answer = while_the_first_holds(
        lambda: routes.create_route(actor, body),
        lambda: client.post("/routes/", body, format="json"),
    )

    assert (answer.status_code, answer.json()["limit"]) == (
        409,
        "max_organization_routes",
    )
    assert AlertRoute.objects.count() == 2


# --- a route and its team ------------------------------------------------------------------


@pytest.mark.parametrize("change", [False, True], ids=["create", "change"])
def test_a_route_named_after_a_team_being_deleted_is_a_400(scene: Scene, change):  # noqa: F811
    _, client = owner_of(scene)
    team = create_team("ERP")
    existing = AlertRoute.objects.get()

    def delete() -> None:
        assert client.delete(f"/teams/{team.pk}/").status_code == 204

    def named() -> Any:
        if change:
            return client.patch(
                f"/routes/{existing.pk}/", {"team_id": team.pk}, format="json"
            )
        body = {"destination_id": existing.destination_id, "team_id": team.pk}
        return client.post("/routes/", body, format="json")

    answer = while_the_first_holds(delete, named)

    assert (answer.status_code, list(answer.json())) == (400, ["team_id"])
    assert [route.team_id for route in AlertRoute.objects.all()] == [None]


@pytest.mark.parametrize("change", [False, True], ids=["create", "change"])
def test_a_team_deleted_while_a_route_is_made_for_it_stays(scene: Scene, change):  # noqa: F811
    actor, client = owner_of(scene)
    team = create_team("ERP")
    existing = AlertRoute.objects.get()

    def name_it() -> None:
        if change:
            routes.change_route(actor, existing.pk, {"team_id": team.pk})
        else:
            body = {"destination_id": existing.destination_id, "team_id": team.pk}
            routes.create_route(actor, body)

    answer = while_the_first_holds(name_it, lambda: client.delete(f"/teams/{team.pk}/"))

    assert (answer.status_code, answer.json()) == (
        409,
        {"detail": "1 route filters on this team. Change or delete it first."},
    )
    assert AlertRoute.objects.filter(team=team).count() == 1


def test_a_team_left_and_deleted_while_an_incident_opens(scene: Scene):  # noqa: F811
    """The opening holds the monitor, so its move out of the team waits: the alert
    names the team and goes where the team's route says, though both are gone next."""
    _, client = owner_of(scene)
    team = create_team("ERP")
    Monitor.objects.filter(pk=scene.monitor.pk).update(team=team)
    route = AlertRoute.objects.get()
    AlertRoute.objects.filter(pk=route.pk).update(team=team)

    def leave_and_delete() -> list[int]:
        out = client.put(
            f"/monitors/{scene.monitor.pk}/team/", {"team_id": None}, format="json"
        )
        unrouted = client.delete(f"/routes/{route.pk}/")
        gone = client.delete(f"/teams/{team.pk}/")
        return [out.status_code, unrouted.status_code, gone.status_code]

    answers = while_the_first_holds(
        lambda: incident_rules.open_incident_for(scene.monitor), leave_and_delete
    )

    assert answers == [200, 204, 204]
    delivery = Delivery.objects.get()
    assert delivery.destination_id == route.destination_id
    team_told = delivery.notification.payload["body"]["team"]
    assert team_told == {"id": team.pk, "name": "ERP"}


def test_an_earlier_releases_alert_waits_for_a_move_and_names_the_team_it_goes_to(
    scene: Scene,  # noqa: F811
):
    old, new = create_team("ERP"), create_team("Payroll")
    AlertRoute.objects.all().delete()
    for team in (old, new):
        create_route(create_destination(team.name, routed=False), team=team)
    Monitor.objects.filter(pk=scene.monitor.pk).update(team=old)
    alert = old_alert(Incident.objects.create(monitor=scene.monitor))

    def move() -> None:
        Monitor.objects.filter(pk=scene.monitor.pk).update(team=new)

    while_the_first_holds(move, scene.in_org(lambda: tasks.send_alert(alert.pk)))

    delivery = Delivery.objects.get()
    assert delivery.destination.name == "Payroll"
    assert delivery.notification.payload["body"]["team"]["name"] == "Payroll"


def test_an_incident_that_ends_during_a_move_names_the_team_before_it(scene: Scene):  # noqa: F811
    """The ending does not wait for the monitor's row."""
    old, new = create_team("ERP"), create_team("Payroll")
    Monitor.objects.filter(pk=scene.monitor.pk).update(team=old)
    incident = incident_rules.open_incident_for(scene.monitor)

    def move() -> None:
        Monitor.objects.filter(pk=scene.monitor.pk).update(team=new)

    while_the_first_holds(
        move,
        scene.in_org(lambda: incident_rules.resolve_incident(incident)),
        second_waits=False,
    )

    ending = Delivery.objects.get(sequence=2)
    assert ending.notification.payload["body"]["team"]["name"] == "ERP"


# --- a route and what a purge removes ------------------------------------------------------


@pytest.mark.parametrize("change", [False, True], ids=["create", "change"])
def test_a_route_is_not_made_to_a_monitor_a_purge_is_removing(scene: Scene, change):  # noqa: F811
    """Deleted and due since the route's request read it alive, as a clock set wrong
    or a long wait can make it: the purge holds the row, and the route waits for it."""
    days_stored()
    _, client = owner_of(scene)
    destination = Destination.objects.get()
    existing = AlertRoute.objects.get()
    body: dict[str, Any] = {"monitor_id": scene.monitor.pk}

    def purged() -> None:
        assert isinstance(monitor_purge.purge(deleted(scene.monitor).pk), Purged)

    def named() -> Any:
        if change:
            return client.patch(f"/routes/{existing.pk}/", body, format="json")
        return client.post(
            "/routes/", {"destination_id": destination.pk, **body}, format="json"
        )

    answer = while_the_first_holds(purged, named)

    assert (answer.status_code, list(answer.json())) == (400, ["monitor_id"])
    assert AlertRoute.objects.count() == 1


def test_a_route_waits_for_its_destinations_deletion_and_is_refused(scene: Scene):  # noqa: F811
    actor, client = owner_of(scene)
    destination = Destination.objects.get()

    answer = while_the_first_holds(
        lambda: notifications.delete_destination(actor, destination.pk, confirm=True),
        lambda: client.post(
            "/routes/", {"destination_id": destination.pk}, format="json"
        ),
    )

    assert (answer.status_code, list(answer.json())) == (400, ["destination_id"])


def test_a_deletion_waits_for_a_new_route_and_counts_it(scene: Scene):  # noqa: F811
    actor, client = owner_of(scene)
    destination = create_destination("erp", routed=False)

    answer = while_the_first_holds(
        lambda: routes.create_route(actor, {"destination_id": destination.pk}),
        lambda: client.delete(f"/destinations/{destination.pk}/"),
    )

    assert (answer.status_code, answer.json()["code"], answer.json()["routes"]) == (
        409,
        "destination_in_use",
        1,
    )
    destination.refresh_from_db()
    assert destination.deleted_at is None


@pytest.mark.parametrize("purge_first", [True, False], ids=["purge", "change"])
def test_a_route_changed_while_its_destination_is_purged(scene: Scene, purge_first):  # noqa: F811
    """Neither deadlocks, and the route ends changed and enabled whichever came first."""
    _, client = owner_of(scene)
    actor, _ = owner_of(scene)
    destination = past_purge_after(create_destination("erp", routed=False))
    route = create_route(destination)

    def purge() -> object:
        return destination_purge.purge(destination.pk)

    def change() -> Any:
        return client.patch(
            f"/routes/{route.pk}/", {"min_severity": "warning"}, format="json"
        )

    if purge_first:
        assert while_the_first_holds(purge, change).status_code == 200
    else:
        while_the_first_holds(
            lambda: routes.change_route(actor, route.pk, {"min_severity": 20}),
            scene.in_org(purge),
        )

    route.refresh_from_db()
    assert (route.min_severity, route.enabled) == (20, True)
    assert route.disabled_reason == ""


@pytest.mark.parametrize("what", ["create", "change", "delete"])
def test_a_route_change_that_waits_for_a_purge_holds_up_no_mail(
    scene: Scene,  # noqa: F811
    mail_rows,  # noqa: F811
    what,
):
    """Not its own organization's, nor another's."""
    days_stored()
    _, client = owner_of(scene)
    destination = Destination.objects.get()
    monitor = deleted(scene.monitor)
    place = f"/routes/{create_route(destination, monitor=monitor).pk}/"
    names_it = {"destination_id": destination.pk, "monitor_id": monitor.pk}
    act, status = {
        "create": (lambda: client.post("/routes/", names_it, format="json"), 400),
        "change": (lambda: client.patch(place, names_it, format="json"), 400),
        "delete": (lambda: client.delete(place), 204),
    }[what]

    answer = mail_goes_out_while_a_change_waits(
        lambda: monitor_purge.purge(monitor.pk), act
    )

    assert answer.status_code == status


# --- a route and the deletion of a tag -----------------------------------------------------


@pytest.mark.parametrize("change", [False, True], ids=["create", "change"])
@pytest.mark.parametrize("deletion_first", [True, False], ids=["deletion", "route"])
def test_a_tag_deleted_while_a_route_takes_it_never_leaves_it_wider(
    scene: Scene,  # noqa: F811
    change,
    deletion_first,
):
    actor, client = owner_of(scene)
    tag = Tag.objects.create(name="payments")
    route = AlertRoute.objects.get()
    body = {"destination_id": route.destination_id, "tag_ids": [tag.pk]}

    if deletion_first:
        answer = while_the_first_holds(
            lambda: tags.delete_tag(actor, tag.pk),
            lambda: (
                client.patch(f"/routes/{route.pk}/", body, format="json")
                if change
                else client.post("/routes/", body, format="json")
            ),
        )
        assert (answer.status_code, list(answer.json())) == (400, ["tag_ids"])
        assert AlertRoute.objects.count() == 1
    else:
        answer = while_the_first_holds(
            lambda: (
                routes.change_route(actor, route.pk, body)
                if change
                else routes.create_route(actor, body)
            ),
            lambda: client.delete(f"/tags/{tag.pk}/"),
        )
        assert (answer.status_code, answer.json()["code"]) == (409, "tag_in_use")
        assert RouteTag.objects.count() == 1
