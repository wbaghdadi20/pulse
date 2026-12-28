"""A person removed while someone gives them work, or makes them the owner, on two
connections at once: whichever commits first, no monitor, team or organization is
left on an ended membership (docs/adr/0014, 0034, 0035). The rows are committed for
the other connection to see them, so there is no test transaction: the fixtures
clean up."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from django.db import connection
from django.db.models import Q

from accounts import deactivation
from accounts.errors import OwnsOrganizations
from accounts.models import User
from audit.models import AuditEvent
from monitors.models import Monitor
from orgs import members
from orgs.models import Invite, Membership, OperatorEvent
from teams.models import Team, TeamMember, TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    client_for,
    contact_problems,
    create_monitor,
    create_team,
    membership_of,
    owner_problems,
    team_member_problems,
)
from tests.orgs.conftest import left_pending
from tests.teams.test_team_delete_race import while_the_first_holds

EMAILS = {name: f"race-{name}@example.com" for name in ("alice", "bob", "carol", "dan")}
NO_LONGER = "is not an active member of this organization."


@dataclass(frozen=True)
class People:
    """Alice the owner on two sessions, Bob an admin, Carol a member and lead of
    ERP, Dan the contact of the one monitor."""

    owner: Any
    owner_again: Any
    bob: Membership
    carol: Membership
    dan: Membership
    erp: Team
    monitor: Monitor

    def remove(self, membership: Membership, client: Any = None) -> Any:
        return (client or self.owner).delete(f"/members/{membership.pk}/")

    def set_contact(self, membership: Membership, **by: Any) -> Any:
        return self.owner_again.put(
            f"/monitors/{self.monitor.pk}/contact/",
            by or {"contact_id": membership.pk},
            format="json",
        )


@pytest.fixture
def at_once(committed) -> Iterator[People]:
    users = {name: User.objects.create_user(email) for name, email in EMAILS.items()}
    roles = {"alice": Membership.Role.OWNER, "bob": Membership.Role.ADMIN}
    try:
        people = {
            name: membership_of(user, role=roles.get(name, Membership.Role.MEMBER))
            for name, user in users.items()
        }
        yield People(
            client_for(users["alice"]),
            client_for(users["alice"]),
            people["bob"],
            people["carol"],
            people["dan"],
            create_team("ERP", {people["carol"]: TeamRole.LEAD}),
            create_monitor(people["dan"], name="erp-login"),
        )
        assert contact_problems() == []
        assert team_member_problems() == []
        assert owner_problems() == []
    finally:
        Monitor.all_objects.all().delete()
        TeamMember.objects.all().delete()
        AuditEvent.objects.all().delete()
        OperatorEvent.objects.filter(action="user.deactivated").delete()
        Invite.objects.filter(email__in=EMAILS.values()).delete()
        Membership.objects.filter(
            Q(user__in=users.values()) | Q(former_user__in=users.values())
        ).delete()
        for user in User.objects.filter(email__in=EMAILS.values()):
            user.delete()


def ok(call: Callable[[], Any], status: int = 204) -> Callable[[], None]:
    def run() -> None:
        assert call().status_code == status

    return run


def test_of_two_removals_of_one_person_the_second_is_a_404(at_once):
    answer = while_the_first_holds(
        ok(lambda: at_once.remove(at_once.carol)),
        lambda: at_once.remove(at_once.carol, at_once.owner_again),
    )

    assert answer.status_code == 404
    assert answer.json() == {"detail": f"Member {at_once.carol.pk} not found."}
    assert AuditEvent.objects.filter(action="member.removed").count() == 1


@pytest.mark.parametrize("by", [{}, {"email": EMAILS["carol"]}])
def test_a_contact_set_while_they_are_removed_is_a_400(at_once, by):
    answer = while_the_first_holds(
        ok(lambda: at_once.remove(at_once.carol)),
        lambda: at_once.set_contact(at_once.carol, **by),
    )

    assert answer.status_code == 400
    monitor = Monitor.objects.get(pk=at_once.monitor.pk)
    assert monitor.contact_id == at_once.dan.pk


def test_a_removal_clears_the_contact_set_just_before_it(at_once):
    answer = while_the_first_holds(
        ok(lambda: at_once.set_contact(at_once.carol), 200),
        lambda: at_once.remove(at_once.carol),
    )

    assert answer.status_code == 204
    assert Monitor.objects.get(pk=at_once.monitor.pk).contact_id is None


def test_a_contact_set_again_on_their_own_monitor_does_not_deadlock(at_once):
    """Both want the membership and the monitor: a contact change that locked the
    monitor first would hold what the removal waits for."""
    answer = while_the_first_holds(
        ok(lambda: at_once.remove(at_once.dan)),
        lambda: at_once.set_contact(at_once.dan),
    )

    assert answer.status_code == 400


def create_for(client: Any, **fields: Any) -> Any:
    body = {**MONITOR_PAYLOAD, "name": "new", **fields}
    return client.post("/monitors/", body, format="json")


def test_a_monitor_created_for_someone_being_removed_is_refused(at_once):
    answer = while_the_first_holds(
        ok(lambda: at_once.remove(at_once.carol)),
        lambda: create_for(at_once.owner_again, contact_id=at_once.carol.pk),
    )

    assert answer.status_code == 400
    assert NO_LONGER in answer.json()["contact_id"][0]


def test_a_member_creating_a_monitor_while_removed_creates_none(at_once):
    assert at_once.carol.user is not None
    carol = client_for(at_once.carol.user)

    answer = while_the_first_holds(
        ok(lambda: at_once.remove(at_once.carol)),
        lambda: create_for(carol, team_id=at_once.erp.pk),
    )

    assert answer.status_code == 400
    assert Monitor.objects.count() == 1


def test_a_removal_clears_the_monitor_created_just_before_it(at_once):
    answer = while_the_first_holds(
        ok(lambda: create_for(at_once.owner_again, contact_id=at_once.carol.pk), 201),
        lambda: at_once.remove(at_once.carol),
    )

    assert answer.status_code == 204
    assert Monitor.objects.get(name="new").contact_id is None


def add_to_erp(at_once: People) -> Any:
    return at_once.owner_again.post(
        f"/teams/{at_once.erp.pk}/members/",
        {"email": EMAILS["dan"], "role": "member"},
        format="json",
    )


def test_someone_added_to_a_team_while_removed_is_refused(at_once):
    answer = while_the_first_holds(
        ok(lambda: at_once.remove(at_once.dan)), lambda: add_to_erp(at_once)
    )

    assert answer.status_code == 400


def test_a_removal_ends_the_team_place_given_just_before_it(at_once):
    answer = while_the_first_holds(
        ok(lambda: add_to_erp(at_once), 201), lambda: at_once.remove(at_once.dan)
    )

    assert answer.status_code == 204
    assert not TeamMember.objects.filter(membership_id=at_once.dan.pk).exists()


def test_an_older_invite_accepted_while_they_are_removed_is_a_400(at_once):
    _, token = left_pending(at_once.carol, Membership.Role.ADMIN)
    assert at_once.carol.user is not None
    carol = client_for(at_once.carol.user)

    answer = while_the_first_holds(
        ok(lambda: at_once.remove(at_once.carol)),
        lambda: carol.post("/invites/accept", {"token": token}, format="json"),
    )

    assert answer.status_code == 400
    assert not Membership.objects.active().filter(user=at_once.carol.user).exists()


def deactivate(email: str) -> Any:
    try:
        return deactivation.deactivate(email, "Ops Erin", "erin")
    except OwnsOrganizations as exc:
        return exc.slugs


def transfer_to_bob(at_once: People) -> Any:
    return at_once.owner_again.post(
        "/ownership/", {"membership_id": at_once.bob.pk}, format="json"
    )


def test_an_admin_made_the_owner_is_no_longer_deactivated(at_once):
    answer = while_the_first_holds(
        ok(lambda: transfer_to_bob(at_once), 200), lambda: deactivate(EMAILS["bob"])
    )

    assert answer == ["acme"]
    assert User.objects.get(email=EMAILS["bob"]).is_active


def test_an_admin_being_deactivated_is_not_made_the_owner(at_once):
    def close_the_account() -> None:
        # deactivate() commits this before it ends any membership.
        User.objects.filter(email=EMAILS["bob"]).update(is_active=False)

    answer = while_the_first_holds(close_the_account, lambda: transfer_to_bob(at_once))

    assert answer.status_code == 400
    assert "membership_id" in answer.json()


def test_contact_changes_naming_one_person_do_not_wait_for_each_other(at_once):
    other = create_monitor(at_once.dan, name="erp-api")

    answer = while_the_first_holds(
        ok(lambda: at_once.set_contact(at_once.carol), 200),
        lambda: at_once.owner_again.put(
            f"/monitors/{other.pk}/contact/",
            {"contact_id": at_once.carol.pk},
            format="json",
        ),
        second_waits=False,
    )

    assert answer.status_code == 200


def test_a_lock_for_share_needs_a_transaction(at_once):
    assert not connection.in_atomic_block
    with pytest.raises(AssertionError, match="one transaction"):
        members.require_active_member(at_once.carol.pk, lock=True)
