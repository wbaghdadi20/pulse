"""Tags on two connections (docs/adr/0070): one place left under a limit goes to one
of two people, one name to one tag, and a tag is never deleted from under what takes
it. The scene and its cleaning up: test_soft_delete_races."""

import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from core.db import delete_at_once
from monitors import incident_rules, purge, routes, tags
from monitors.models import (
    AlertRoute,
    Incident,
    Monitor,
    MonitorTag,
    RouteTag,
    Tag,
)
from notifications.models import Delivery, Destination, Scope
from orgs import limits
from orgs.limits import Limits
from orgs.models import Membership, Organization
from orgs.policy import Actor, SecondFactor
from orgs.purge import Purged
from teams.models import TeamRole
from tests.conftest import (
    client_for,
    create_destination,
    create_route,
    create_team,
    membership_of,
)
from tests.monitors.test_purge import days_stored, deleted
from tests.monitors.test_soft_delete_races import Scene, scene  # noqa: F401
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us
from tests.teams.test_team_delete_race import while_the_first_holds


def owner_of(scene: Scene) -> tuple[Actor, APIClient]:  # noqa: F811
    assert scene.owner.user is not None
    actor = Actor.of(scene.owner, SecondFactor.PROVEN)
    return actor, client_for(scene.owner.user)


def limited(monkeypatch, **values: int) -> None:
    monkeypatch.setattr(limits, "limits_of", lambda org: Limits(**values))


def refusal(answer: Any) -> tuple[int, str]:
    return answer.status_code, answer.json()["code"]


def test_of_two_tags_made_at_the_limit_one_is_refused(scene: Scene, monkeypatch):  # noqa: F811
    limited(monkeypatch, max_tags=1)
    actor, client = owner_of(scene)

    answer = while_the_first_holds(
        lambda: tags.create_tag(actor, "first"),
        lambda: client.post("/tags/", {"name": "second"}, format="json"),
    )

    assert refusal(answer) == (409, "limit_reached")
    assert [tag.name for tag in Tag.objects.all()] == ["first"]


@pytest.mark.parametrize("method", ["post", "patch"])
def test_of_two_that_take_one_name_one_is_refused(scene: Scene, method):  # noqa: F811
    actor, client = owner_of(scene)
    other = Tag.objects.create(name="other")
    path = "/tags/" if method == "post" else f"/tags/{other.pk}/"

    answer = while_the_first_holds(
        lambda: tags.create_tag(actor, "payments"),
        lambda: getattr(client, method)(path, {"name": "payments"}, format="json"),
    )

    assert refusal(answer) == (409, "name_taken")
    assert Tag.objects.filter(name="payments").count() == 1


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_a_tag_deleted_while_another_change_to_it_waits_is_a_404(scene: Scene, method):  # noqa: F811
    actor, client = owner_of(scene)
    tag = Tag.objects.create(name="payments")

    answer = while_the_first_holds(
        lambda: tags.delete_tag(actor, tag.pk),
        lambda: getattr(client, method)(
            f"/tags/{tag.pk}/", {"name": "pay"}, format="json"
        ),
    )

    assert answer.status_code == 404


def test_of_two_tags_put_on_at_19_one_is_refused(scene: Scene):  # noqa: F811
    actor, client = owner_of(scene)
    made = Tag.objects.bulk_create(Tag(name=f"t{n}") for n in range(21))
    MonitorTag.objects.bulk_create(
        MonitorTag(monitor=scene.monitor, tag=tag) for tag in made[:19]
    )

    answer = while_the_first_holds(
        lambda: tags.attach(actor, scene.monitor, made[19].pk),
        lambda: client.put(f"/monitors/{scene.monitor.pk}/tags/{made[20].pk}/"),
    )

    assert refusal(answer) == (409, "limit_reached")
    assert MonitorTag.objects.filter(monitor=scene.monitor).count() == 20


def test_two_who_put_the_same_tag_on_both_succeed(scene: Scene):  # noqa: F811
    actor, client = owner_of(scene)
    tag = Tag.objects.create(name="payments")

    answer = while_the_first_holds(
        lambda: tags.attach(actor, scene.monitor, tag.pk),
        lambda: client.put(f"/monitors/{scene.monitor.pk}/tags/{tag.pk}/"),
    )

    assert answer.status_code == 204
    assert MonitorTag.objects.count() == 1


@pytest.mark.parametrize("change", [tags.attach, tags.detach])
@pytest.mark.parametrize("opening_first", [False, True], ids=["change", "opening"])
def test_an_opening_and_a_change_of_tags_take_turns_at_the_monitor(
    scene: Scene,  # noqa: F811
    change,
    opening_first,
):
    """Whichever has the monitor first: the opening goes by the tags of its own turn."""
    actor, _ = owner_of(scene)
    tag = Tag.objects.create(name="payments")
    AlertRoute.objects.all().delete()
    route = create_route(create_destination("payments", routed=False))
    RouteTag.objects.create(route=route, tag=tag)
    if change is tags.detach:
        MonitorTag.objects.create(monitor=scene.monitor, tag=tag)

    def changes() -> None:
        change(actor, scene.monitor, tag.pk)

    def opens() -> None:
        incident_rules.open_incident_for(scene.monitor)

    first, second = (opens, changes) if opening_first else (changes, opens)
    while_the_first_holds(first, scene.in_org(second))

    tagged = (change is tags.detach) == opening_first
    assert Delivery.objects.count() == tagged
    assert Incident.objects.count() == 1


@pytest.mark.parametrize("deleted_first", [True, False])
def test_a_tag_deleted_while_it_is_put_on_a_monitor_is_on_none(
    scene: Scene,  # noqa: F811
    deleted_first,
):
    """Without a lock on the tag, the link's foreign key fails at the commit: a 500."""
    actor, client = owner_of(scene)
    tag = Tag.objects.create(name="payments")

    if deleted_first:
        answer = while_the_first_holds(
            lambda: tags.delete_tag(actor, tag.pk),
            lambda: client.put(f"/monitors/{scene.monitor.pk}/tags/{tag.pk}/"),
        )
    else:
        answer = while_the_first_holds(
            lambda: tags.attach(actor, scene.monitor, tag.pk),
            lambda: client.delete(f"/tags/{tag.pk}/"),
        )

    assert answer.status_code == (404 if deleted_first else 204)
    assert not Tag.objects.exists()
    assert not MonitorTag.objects.exists()


@pytest.fixture
def lead(scene: Scene) -> Iterator[User]:  # noqa: F811
    """Of ERP, the team the scene's monitor is in."""
    user = User.objects.create_user("race-lead@example.com")
    try:
        erp = create_team("ERP", {membership_of(user): TeamRole.LEAD})
        Monitor.objects.filter(pk=scene.monitor.pk).update(team=erp)
        yield user
    finally:
        Membership.objects.filter(user=user).delete()
        user.delete()


def test_a_monitor_moved_while_its_lead_tags_it_is_judged_by_its_new_team(
    scene: Scene,  # noqa: F811
    lead: User,
):
    tag = Tag.objects.create(name="payments")
    client = client_for(lead)

    answer = while_the_first_holds(
        lambda: Monitor.objects.filter(pk=scene.monitor.pk).update(team=None),
        lambda: client.put(f"/monitors/{scene.monitor.pk}/tags/{tag.pk}/"),
    )

    assert refusal(answer) == (403, "role_not_allowed")
    assert not MonitorTag.objects.exists()


# --- the organization deleted meanwhile (docs/adr/0061) --------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("put", "/monitors/{monitor}/tags/{tag}/", 204),
        ("delete", "/monitors/{monitor}/tags/{tag}/", 204),
        ("post", "/tags/", 201),
        ("patch", "/tags/{tag}/", 200),
        ("delete", "/tags/{tag}/", 204),
        ("post", "/routes/", 201),
        ("patch", "/routes/{route}/", 200),
    ],
)
def test_a_change_that_waits_while_the_organization_is_deleted_finishes(
    scene: Scene,  # noqa: F811
    method,
    path,
    status,
):
    _, client = owner_of(scene)
    tag = Tag.objects.create(name="payments")
    route = AlertRoute.objects.get()
    body = {
        "name": "billing",
        "destination_id": route.destination_id,
        "tag_ids": [Tag.objects.create(name="staging").pk],
    }
    path = path.format(monitor=scene.monitor.pk, tag=tag.pk, route=route.pk)

    def organization_deleted() -> None:
        Monitor.objects.select_for_update().get(pk=scene.monitor.pk)
        now = timezone.now()
        Organization.objects.filter(pk=scene.org.pk).update(
            deleted_at=now, purge_after=now, delete_reason="deleted"
        )

    try:
        answer = while_the_first_holds(
            organization_deleted,
            lambda: getattr(client, method)(path, body, format="json"),
        )
    finally:
        Organization.objects.filter(pk=scene.org.pk).update(
            deleted_at=None, purge_after=None, delete_reason=None
        )

    assert answer.status_code == status


# --- a tag deleted while a monitor that has it is purged -------------------------------------


@pytest.mark.parametrize("purge_first", [True, False], ids=["purge", "deletion"])
def test_a_tag_and_a_monitor_whose_own_route_has_it_do_not_deadlock(
    scene: Scene,  # noqa: F811
    monkeypatch,
    purge_first,
):
    """The other one starts once the first has deleted the first of its links."""
    _, client = owner_of(scene)
    days_stored()
    monitor = deleted(scene.monitor)
    tag = Tag.objects.create(name="payments")
    MonitorTag.objects.create(monitor=monitor, tag=tag)
    own = create_destination("own", routed=False)
    Destination.objects.filter(pk=own.pk).update(scope=Scope.RESOURCE)
    route = create_route(own, "monitor", monitor=monitor)
    RouteTag.objects.create(route=route, tag=tag)

    def purged() -> object:
        return purge.purge(monitor.pk)

    def tag_deleted() -> object:
        return client.delete(f"/tags/{tag.pk}/").status_code

    if purge_first:
        first, second = purged, tag_deleted
    else:
        first, second = tag_deleted, scene.in_org(purged)
    outcomes = interleaved(monkeypatch, first, second)

    purge_ended, tag_ended = outcomes if purge_first else reversed(outcomes)
    assert isinstance(purge_ended, Purged)
    # Refused while the route is still there: asked again, it is deleted.
    assert tag_ended == (204 if purge_first else 409)
    assert not MonitorTag.objects.exists()
    assert not RouteTag.objects.exists()


def interleaved(
    monkeypatch, first: Callable[[], object], second: Callable[[], object]
) -> list[object]:
    """What both answered, `second` started inside `first`, right after the first
    links it deletes, and waiting for them before `first` goes on."""
    answers: list[object] = []
    threads: list[threading.Thread] = []

    def run() -> None:
        try:
            answers.append(second())
        except Exception as exc:
            answers.append(exc)
        finally:
            connection.close()

    def deletes(rows: Any) -> int:
        count = delete_at_once(rows)
        if not threads and rows.model in (MonitorTag, RouteTag):
            threads.append(threading.Thread(target=run))
            threads[0].start()
            wait_until_someone_waits_for_us()
        return count

    monkeypatch.setattr(routes, "delete_at_once", deletes)
    monkeypatch.setattr(tags, "delete_at_once", deletes)
    answer = first()
    threads[0].join(timeout=10)
    assert not threads[0].is_alive(), "the second never ended"
    return [answer, *answers]
