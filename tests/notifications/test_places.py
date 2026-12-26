"""The same services for a person's and a monitor's own destinations: each call acts
in the place it names, and only there. The organization's: test_destinations.py."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import pytest
from django.db.models import Q

from accounts.errors import ReauthRequired
from accounts.models import User
from audit.models import AuditEvent
from notifications import ping, services, views
from notifications.errors import DestinationNameTaken, DestinationNotFound
from notifications.models import Destination, Scope
from notifications.places import ORGANIZATION, Place
from notifications.services import RotationMode
from orgs.errors import RoleNotAllowed
from orgs.models import Membership
from orgs.policy import Action, Actor, SecondFactor
from tests.conftest import membership_of
from tests.notifications.conftest import secret_of
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

HOOK = {"name": "Mine", "type": "webhook", "url": "https://hooks.acme.test/a"}
OTHER_URL = {"url": "https://hooks.acme.test/b"}


@dataclass
class MonitorLinks:
    """Stands in for the rows that say which destinations are a monitor's."""

    ids: list[int] = field(default_factory=list)

    def place(self) -> Place:
        return Place(
            Scope.RESOURCE,
            lambda actor: None,
            among=Q(pk__in=list(self.ids)),
            arrived=self.link,
        )

    def link(self, destination: Destination) -> None:
        if destination.pk not in self.ids:
            self.ids.append(destination.pk)


def only(membership_id: int) -> Callable[[Actor], None]:
    def authorize(actor: Actor) -> None:
        if actor.membership_id != membership_id:
            raise RoleNotAllowed

    return authorize


def place_of(membership: Membership) -> Place:
    return Place(Scope.PERSONAL, only(membership.pk), membership_id=membership.pk)


@pytest.fixture
def carol(acme) -> Membership:
    return person("carol@example.com", Membership.Role.MEMBER)


@pytest.fixture
def actor(carol) -> Actor:
    return Actor.of(carol, SecondFactor.NOT_ENROLLED)


@pytest.fixture(params=["person", "monitor"])
def place(request, carol) -> Callable[[], Place]:
    """Built for each call, as a request builds it."""
    if request.param == "person":
        return lambda: place_of(carol)
    return MonitorLinks().place


def in_another_place(place: Place) -> list[Place]:
    alice = membership_of(
        User.objects.create_user("alice@example.com"), role=Membership.Role.ADMIN
    )
    anyone = replace(place_of(alice), authorize=lambda actor: None)
    organization = replace(ORGANIZATION, authorize=lambda actor: None)
    return [anyone, organization, MonitorLinks().place()]


CALLS: dict[str, Callable[[Actor, int, Place], Any]] = {
    "change": lambda actor, pk, place: services.change_destination(
        actor, pk, {"name": "New"}, recent_password=True, place=place
    ),
    "rotate": lambda actor, pk, place: services.rotate_secret(
        actor, pk, RotationMode.IMMEDIATE, place=place
    ),
    "delete": lambda actor, pk, place: services.delete_destination(
        actor, pk, place=place
    ),
}


def test_a_destination_lives_its_whole_life_in_its_place(place, actor, published):
    made = services.create_destination(actor, HOOK, place=place())
    pk = made.destination.pk

    assert made.secret == secret_of(made.destination)
    assert [d.pk for d in services.list_destinations(place=place())] == [pk]
    services.change_destination(
        actor, pk, OTHER_URL, recent_password=True, place=place()
    )
    rotated = services.rotate_secret(actor, pk, RotationMode.PLANNED, place=place())
    found = services.destination_by_id(pk, place=place())
    assert secret_of(found) == rotated.secret
    ping.request_ping(actor, found, place=place())
    services.delete_destination(actor, pk, place=place())
    assert list(services.list_destinations(place=place())) == []
    assert [d.pk for d in services.list_deleted(place=place())] == [pk]
    restored = services.restore_destination(actor, pk, place=place())

    assert restored.scope == place().scope
    assert restored.membership_id == place().membership_id
    assert list(AuditEvent.objects.order_by("id").values_list("action", flat=True)) == [
        "destination.created",
        "destination.updated",
        "destination.rotated",
        "destination.deleted",
        "destination.restored",
    ]


def test_it_is_found_in_no_other_place(place, actor):
    pk = services.create_destination(actor, HOOK, place=place()).destination.pk
    before = Destination.objects.values().get()

    for other in in_another_place(place()):
        assert list(services.list_destinations(place=other)) == []
        with pytest.raises(DestinationNotFound):
            services.destination_by_id(pk, place=other)
        for call in CALLS.values():
            with pytest.raises(DestinationNotFound):
                call(actor, pk, other)

    assert Destination.objects.values().get() == before


def test_a_deleted_one_is_restored_in_no_other_place(place, actor):
    pk = services.create_destination(actor, HOOK, place=place()).destination.pk
    services.delete_destination(actor, pk, place=place())

    for other in in_another_place(place()):
        assert list(services.list_deleted(place=other)) == []
        with pytest.raises(DestinationNotFound):
            services.restore_destination(actor, pk, place=other)


def test_whoever_the_place_refuses_changes_nothing(carol, actor, published):
    destination = services.create_destination(
        actor, HOOK, place=place_of(carol)
    ).destination
    admin = Actor.of(person("admin@example.com"), SecondFactor.PROVEN)
    before = Destination.objects.values().get()

    calls = [
        *CALLS.values(),
        lambda actor, pk, place: services.create_destination(actor, HOOK, place=place),
        lambda actor, pk, place: services.restore_destination(actor, pk, place=place),
        lambda actor, pk, place: ping.request_ping(actor, destination, place=place),
    ]
    for call in calls:
        with pytest.raises(RoleNotAllowed):
            call(admin, destination.pk, place_of(carol))

    assert Destination.objects.values().get() == before


def test_without_a_place_a_member_is_refused_and_an_admin_does_not_find_it(
    carol, actor
):
    pk = services.create_destination(actor, HOOK, place=place_of(carol)).destination.pk
    admin = Actor.of(person("admin@example.com"), SecondFactor.PROVEN)

    with pytest.raises(RoleNotAllowed):
        services.delete_destination(actor, pk)
    with pytest.raises(DestinationNotFound):
        services.delete_destination(admin, pk)


def test_a_name_is_taken_in_its_own_place_only(carol, actor):
    admin = Actor.of(person("admin@example.com"), SecondFactor.PROVEN)
    services.create_destination(admin, HOOK)
    services.create_destination(actor, HOOK, place=place_of(carol))

    with pytest.raises(DestinationNameTaken):
        services.create_destination(actor, HOOK, place=place_of(carol))


def test_what_the_place_refuses_on_arrival_is_not_made_nor_restored(
    carol, actor, published, django_capture_on_commit_callbacks
):
    class Full(Exception):
        pass

    def refuse(destination: Destination) -> None:
        raise Full

    pk = services.create_destination(actor, HOOK, place=place_of(carol)).destination.pk
    services.delete_destination(actor, pk, place=place_of(carol))
    entries = AuditEvent.objects.count()
    full = replace(place_of(carol), arrived=refuse)

    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(Full):
            services.create_destination(actor, HOOK, place=full)
        with pytest.raises(Full):
            services.restore_destination(actor, pk, place=full)

    assert Destination.objects.get().deleted_at is not None
    assert AuditEvent.objects.count() == entries
    assert published == []


def test_the_place_names_the_action_that_asks_for_a_recent_password(carol, actor):
    mine = place_of(carol)
    pk = services.create_destination(actor, HOOK, place=mine).destination.pk

    with pytest.raises(ReauthRequired):
        services.change_destination(
            actor, pk, OTHER_URL, recent_password=False, place=mine
        )

    asks_none = replace(mine, password_as=Action.CREATE_TEAM)
    services.change_destination(
        actor, pk, OTHER_URL, recent_password=False, place=asks_none
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"scope": Scope.PERSONAL},
        {"scope": Scope.ORGANIZATION, "membership_id": 7},
        {"scope": Scope.RESOURCE},
        {"scope": Scope.RESOURCE, "among": Q()},
        {"scope": Scope.ORGANIZATION, "among": Q(pk=1)},
    ],
)
def test_a_place_that_would_hold_other_peoples_destinations_cannot_be_made(fields):
    with pytest.raises(ValueError):
        Place(authorize=lambda actor: None, **fields)


def test_every_route_about_destinations_acts_in_its_views_place(
    acme, monkeypatch, published
):
    alice = person("alice@example.com")
    admin = client_of(alice)
    theirs = services.create_destination(
        Actor.of(alice, SecondFactor.PROVEN), HOOK
    ).destination
    monkeypatch.setattr(views.DestinationsView, "place", place_of(alice))

    made = admin.post("/destinations/", HOOK, format="json")
    assert made.status_code == 201
    pk = made.json()["id"]
    assert [d["id"] for d in admin.get("/destinations/").json()["results"]] == [pk]

    def answers(pk: int) -> list[int]:
        path = f"/destinations/{pk}/"
        return [
            admin.get(path).status_code,
            admin.patch(path, {"name": "New"}, format="json").status_code,
            admin.post(f"{path}ping/").status_code,
            admin.post(
                f"{path}rotate/", {"mode": "planned"}, format="json"
            ).status_code,
            admin.delete(path).status_code,
            len(admin.get("/destinations/deleted/").json()["results"]),
            admin.post(f"{path}restore/").status_code,
        ]

    assert answers(theirs.pk) == [404, 404, 404, 404, 404, 0, 404]
    assert answers(pk) == [200, 200, 202, 200, 204, 1, 200]
