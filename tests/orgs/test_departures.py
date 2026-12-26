"""Being removed from Acme, leaving it and joining it again: Alice the owner, Bob an
admin, Carol a member (docs/adr/0014, 0034, 0040)."""

import logging

import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import User
from audit.models import AuditEvent
from monitors.claims import claim_due
from monitors.models import Monitor
from orgs import invites
from orgs.errors import InvalidInvite
from orgs.models import Invite, Membership, Organization
from orgs.policy import SecondFactor
from teams.models import TeamMember, TeamRole
from tests.conftest import (
    TenantClient,
    contact_problems,
    create_api_key,
    create_monitor,
    create_team,
    handed,
    membership_of,
    owner_problems,
    team_member_problems,
    token_for,
)
from tests.orgs.conftest import left_pending, logged_in, person

pytestmark = pytest.mark.django_db

OWNER, ADMIN, MEMBER = (
    Membership.Role.OWNER,
    Membership.Role.ADMIN,
    Membership.Role.MEMBER,
)
NOT_FOUND = {"detail": "Not found."}
ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}
REAUTH_REQUIRED = {"detail": "Confirm your password.", "code": "reauth_required"}
TRANSFER_FIRST = {"detail": "Transfer ownership first."}


@pytest.fixture(autouse=True)
def every_rule_holds_after(request):
    yield
    assert contact_problems() == []
    assert team_member_problems() == []
    assert owner_problems() == []


@pytest.fixture
def work_of_carol(carol) -> tuple[list[Monitor], list[int]]:
    """She is the contact of three monitors and in two teams."""
    erp = create_team("ERP", {carol: TeamRole.LEAD})
    payroll = create_team("Payroll", {carol: TeamRole.MEMBER})
    hers = [
        create_monitor(carol, name="erp-login", team=erp),
        create_monitor(carol, name="erp-api", team=erp),
        create_monitor(carol, name="website"),
    ]
    return hers, [erp.pk, payroll.pk]


def remove(client, membership: Membership):
    return client.delete(f"/members/{membership.pk}/")


def leave(client):
    return client.post("/leave")


def ended(membership: Membership) -> bool:
    membership.refresh_from_db()
    return membership.removed_at is not None


def pending_from(
    membership: Membership, email: str, role: Membership.Role = MEMBER
) -> str:
    """The token of a pending invite this person made."""
    return handed(
        invites.create_invite(
            membership,
            email,
            role,
            recent_password=True,
            factor=SecondFactor.PROVEN,
        )
    )


# Removal.


@pytest.mark.parametrize("by", ["alice", "bob"])
def test_a_removed_member_leaves_their_monitors_and_teams(
    request, carol, work_of_carol, by, settings
):
    hers, teams = work_of_carol
    remover = request.getfixturevalue(by)

    response = remove(logged_in(remover), carol)

    assert (response.status_code, response.content) == (204, b"")
    assert ended(carol)
    assert carol.removed_by_id == remover.user_id
    assert carol.former_user == User.objects.get(email="carol@example.com")
    assert not Monitor.objects.filter(contact__isnull=False).exists()
    stay_in = list(Monitor.objects.order_by("pk").values_list("team_id", flat=True))
    assert stay_in == [teams[0], teams[0], None]
    assert not TeamMember.objects.exists()
    settings.PULSE_WORKER_CONCURRENCY = 2 * len(hers)
    settings.PULSE_CHECKS_PER_ORGANIZATION = len(hers)
    claimed = {slot.monitor_id for slot in claim_due().slots}
    assert claimed == {monitor.pk for monitor in hers}


def test_a_removal_makes_as_many_statements_whatever_they_hold(alice, bob, carol):
    """One request holds the organization's row until it ends (docs/adr/0014)."""

    def statements(membership: Membership, count: int) -> int:
        for n in range(count):
            name = f"{membership.pk}-{n}"
            team = create_team(name, {membership: TeamRole.MEMBER})
            create_monitor(membership, name=name, team=team)
            pending_from(membership, f"{name}@example.com")
        client = logged_in(alice)
        with CaptureQueriesContext(connection) as queries:
            assert remove(client, membership).status_code == 204
        return len(queries)

    Membership.objects.filter(pk=carol.pk).update(role=ADMIN)

    assert statements(bob, 2) == statements(carol, 20)


def test_the_contact_of_a_deleted_monitor_is_cleared_too(alice, carol):
    monitor = create_monitor(carol)
    assert logged_in(alice).delete(f"/monitors/{monitor.pk}/").status_code == 204

    remove(logged_in(alice), carol)

    assert Monitor.all_objects.get(pk=monitor.pk).contact_id is None


def test_the_next_request_of_a_removed_person_is_an_unknown_slugs_404(
    alice, carol, globex
):
    theirs = logged_in(carol)
    assert carol.user is not None
    membership_of(carol.user, globex)
    elsewhere = TenantClient(slug="globex")
    elsewhere.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(carol.user)}")

    remove(logged_in(alice), carol)

    response = theirs.get("/monitors/")
    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert elsewhere.get("/monitors/").status_code == 200
    mine = elsewhere.get("/me/organizations").json()
    assert [org["slug"] for org in mine] == ["globex"]
    listed = logged_in(alice).get("/members/").json()["results"]
    assert [m["email"] for m in listed] == ["alice@example.com"]


def test_someone_else_keeps_their_monitors_and_teams(alice, bob, carol):
    create_team("ERP", {bob: TeamRole.LEAD, carol: TeamRole.MEMBER})
    monitor = create_monitor(bob)

    remove(logged_in(alice), carol)

    assert Monitor.objects.get(pk=monitor.pk).contact_id == bob.pk
    assert TeamMember.objects.get().membership_id == bob.pk


def test_the_owner_removes_an_admin_and_an_admin_may_not(alice, bob):
    dan = person("dan@example.com", ADMIN)

    refused = remove(logged_in(bob), dan)
    done = remove(logged_in(alice), dan)

    assert (refused.status_code, refused.json()) == (403, ROLE_NOT_ALLOWED)
    assert done.status_code == 204


def test_a_member_removes_nobody_whatever_their_teams(carol):
    dan = person("dan@example.com", MEMBER)
    create_team("ERP", {carol: TeamRole.LEAD, dan: TeamRole.MEMBER})

    for pk in (dan.pk, 999_999):
        response = logged_in(carol).delete(f"/members/{pk}/")
        assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
    assert not ended(dan)


@pytest.mark.parametrize("by", ["alice", "bob"])
def test_the_owner_and_oneself_are_not_removed(request, alice, by):
    remover = request.getfixturevalue(by)
    client = logged_in(remover)

    oneself = remove(client, remover)

    assert oneself.status_code == 400
    assert oneself.json() == {"non_field_errors": ["Leave with POST /t/<slug>/leave."]}
    if by == "bob":
        owner = remove(client, alice)
        assert (owner.status_code, owner.json()) == (409, TRANSFER_FIRST)
    assert not ended(alice)


def test_removing_needs_a_recent_password_after_the_role(alice, bob, carol):
    dan = person("dan@example.com", ADMIN)
    old_admin = logged_in(bob, minutes_since_login=10)

    asked = remove(old_admin, carol)
    refused = remove(old_admin, dan)

    assert (asked.status_code, asked.json()) == (403, REAUTH_REQUIRED)
    assert (refused.status_code, refused.json()) == (403, ROLE_NOT_ALLOWED)
    assert not ended(carol)


def test_unknown_removed_and_foreign_memberships_answer_one_404(alice, carol, globex):
    client = logged_in(alice)
    gina = membership_of(User.objects.create_user("gina@example.com"), globex)
    remove(client, carol)

    for pk in (carol.pk, gina.pk, 999_999):
        response = client.delete(f"/members/{pk}/")
        assert response.status_code == 404
        assert response.json() == {"detail": f"Member {pk} not found."}


def test_an_api_key_removes_nobody_and_leaves_nothing(alice, carol):
    _, token = create_api_key("admin")
    key = TenantClient()
    key.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    for response in (remove(key, carol), leave(key)):
        assert response.status_code == 403
        assert response.json()["code"] == "key_not_allowed"


# The invites they made, and those made to them.


@pytest.mark.parametrize("how", ["removed", "leaves"])
def test_their_pending_invites_stop_working_in_this_organization_only(
    alice, bob, globex, how
):
    assert bob.user is not None
    with globex:
        there = membership_of(bob.user, globex, role=OWNER)
        kept = pending_from(there, "erin@example.com")
    token = pending_from(bob, "dan@example.com")
    dan = User.objects.create_user("dan@example.com")
    erin = User.objects.create_user("erin@example.com")

    response = remove(logged_in(alice), bob) if how == "removed" else None
    if response is None:
        response = leave(logged_in(bob))

    assert response.status_code == 204
    with pytest.raises(InvalidInvite):
        invites.accept_invite(dan, token)
    assert invites.accept_invite(erin, kept).organization == globex


@pytest.mark.parametrize("role", [MEMBER, ADMIN])
@pytest.mark.parametrize("how", ["removed", "leaves"])
def test_an_older_invite_does_not_bring_back_who_left(alice, how, role):
    """Invited twice, they joined with one; the other was still pending."""
    dan = User.objects.create_user("dan@example.com")
    older = pending_from(alice, "Dan@Example.com", role)
    joined = invites.accept_invite(dan, pending_from(alice, "dan@example.com", role))

    response = (
        remove(logged_in(alice), joined)
        if how == "removed"
        else leave(logged_in(joined))
    )

    assert response.status_code == 204
    with pytest.raises(InvalidInvite):
        invites.accept_invite(dan, older)
    assert not Membership.objects.active().filter(user=dan).exists()


def test_a_demoted_admin_is_not_an_admin_again_by_leaving(alice):
    dan = User.objects.create_user("dan@example.com")
    older = pending_from(alice, "dan@example.com", ADMIN)
    joined = invites.accept_invite(dan, pending_from(alice, "dan@example.com", ADMIN))
    demotion = logged_in(alice).patch(
        f"/members/{joined.pk}/", {"role": "member"}, format="json"
    )
    assert demotion.status_code == 200

    assert leave(logged_in(joined)).status_code == 204

    with pytest.raises(InvalidInvite):
        invites.accept_invite(dan, older)


def test_invites_to_others_and_from_elsewhere_still_work(alice, carol, globex):
    gina = membership_of(User.objects.create_user("gina@example.com"), globex, OWNER)
    with globex:
        elsewhere = pending_from(gina, "carol@example.com")
    to_dan = pending_from(alice, "dan@example.com")
    dan = User.objects.create_user("dan@example.com")

    assert remove(logged_in(alice), carol).status_code == 204

    assert invites.accept_invite(dan, to_dan).user == dan
    assert invites.accept_invite(carol.user, elsewhere).organization == globex


@pytest.mark.parametrize("how", ["removed", "leaves"])
def test_the_owner_finds_a_leavers_keys_by_their_email(alice, bob, how):
    """They keep working: whoever removed someone looks for them there."""
    key, _ = create_api_key("member", created_by=bob)
    if how == "removed":
        remove(logged_in(alice), bob)
    else:
        leave(logged_in(bob))

    (listed,) = logged_in(alice).get("/api-keys/").json()["results"]

    assert listed["id"] == key.pk
    assert listed["created_by"] == {"id": bob.pk, "email": "bob@example.com"}


# Leaving.


@pytest.mark.parametrize("who", ["bob", "carol"])
def test_an_admin_or_member_leaves_without_a_recent_password(request, alice, who):
    them = request.getfixturevalue(who)
    left = them.user
    create_team("ERP", {them: TeamRole.LEAD})
    monitor = create_monitor(them)
    client = logged_in(them, minutes_since_login=10)

    response = leave(client)

    assert (response.status_code, response.content) == (204, b"")
    assert ended(them)
    assert them.removed_by_id == them.former_user_id == left.pk
    assert Monitor.objects.get(pk=monitor.pk).contact_id is None
    assert not TeamMember.objects.exists()
    again = leave(client)
    assert (again.status_code, again.json()) == (404, NOT_FOUND)


def test_the_owner_transfers_ownership_before_leaving(alice, bob):
    refused = leave(logged_in(alice))
    assert (refused.status_code, refused.json()) == (409, TRANSFER_FIRST)

    logged_in(alice).post("/ownership/", {"membership_id": bob.pk}, format="json")

    assert leave(logged_in(alice)).status_code == 204


def test_the_only_person_leaving_deletes_the_organization_restorable(alice, acme):
    create_team("ERP", {alice: TeamRole.LEAD})
    monitor = create_monitor(alice)
    asked = leave(logged_in(alice, minutes_since_login=10))
    assert (asked.status_code, asked.json()) == (403, REAUTH_REQUIRED)

    client = logged_in(alice)
    assert leave(client).status_code == 204

    acme.refresh_from_db()
    assert acme.delete_reason == "last_member_left"
    assert client.get("/monitors/").json() == NOT_FOUND
    assert not ended(alice)

    restored = client.post("/me/organizations/acme/restore")
    assert (restored.status_code, restored.json()["role"]) == (200, "owner")
    assert TeamMember.objects.get().membership_id == alice.pk
    assert Monitor.objects.get(pk=monitor.pk).contact_id == alice.pk


def test_people_who_left_do_not_keep_the_owner_in(alice, carol, acme):
    leave(logged_in(carol))
    gone = person("dan@example.com", MEMBER)
    assert gone.user is not None
    User.objects.filter(pk=gone.user.pk).update(is_active=False)

    assert leave(logged_in(alice)).status_code == 204

    assert Organization.objects.any_state().get(pk=acme.pk).deleted_at is not None


# Joining again.


def test_a_person_invited_again_gets_a_new_membership_in_no_team(
    alice, carol, work_of_carol
):
    account = carol.user
    remove(logged_in(alice), carol)
    token = pending_from(alice, "carol@example.com")

    back = invites.accept_invite(account, token)

    assert back.pk != carol.pk
    assert ended(carol)
    client = logged_in(back)
    assert client.get("/").json()["teams"] == []
    assert set(Monitor.objects.values_list("contact_id", flat=True)) == {None}


def test_a_person_can_leave_and_join_more_than_once(alice, carol):
    assert leave(logged_in(carol)).status_code == 204
    back = invites.accept_invite(carol.user, pending_from(alice, "carol@example.com"))
    assert leave(logged_in(back)).status_code == 204
    invites.accept_invite(carol.user, pending_from(alice, "carol@example.com"))

    assert Membership.objects.filter(former_user=carol.user).count() == 2
    assert Membership.objects.active().filter(user=carol.user).count() == 1


@pytest.mark.parametrize("how", ["removed", "leaves"])
def test_the_previous_release_gives_no_access_either(alice, bob, how):
    """It does not know removed_at: to it, a membership with an account is active."""
    if how == "removed":
        remove(logged_in(alice), bob)
    else:
        leave(logged_in(bob))

    to_it = Membership.objects.filter(user__isnull=False)
    assert [membership.pk for membership in to_it] == [alice.pk]


# What is recorded.


def recorded() -> list[tuple[str, str, int | None]]:
    rows = AuditEvent.objects.order_by("pk")
    return [(row.action, row.actor_email, row.target_id) for row in rows]


@pytest.mark.parametrize("how", ["removed", "leaves"])
def test_one_entry_lists_what_ended_and_each_has_its_own(
    alice, bob, carol, work_of_carol, caplog, how
):
    caplog.set_level(logging.INFO, logger="orgs.members")
    hers, teams = work_of_carol
    by = (alice if how == "removed" else carol).user

    if how == "removed":
        remove(logged_in(alice), carol)
    else:
        leave(logged_in(carol))

    action = "member.removed" if how == "removed" else "member.left"
    assert by is not None
    assert recorded() == [
        (action, by.email, carol.pk),
        *(("monitor.contact_cleared", "system", monitor.pk) for monitor in hers),
        *(("team.member_removed", "system", team) for team in teams),
    ]
    whole = AuditEvent.objects.get(action=action)
    ended(carol)
    assert carol.removed_at is not None
    assert whole.changes == {
        "removed_at": {
            "before": None,
            "after": DjangoJSONEncoder().default(carol.removed_at),
        },
        "monitors_cleared": {"after": [monitor.pk for monitor in hers]},
        "teams_ended": {"after": teams},
        "invites_revoked": {"after": []},
    }
    assert set(AuditEvent.objects.values_list("subject_email", flat=True)) == {
        "carol@example.com"
    }
    assert len(set(AuditEvent.objects.values_list("request_id", flat=True))) == 1

    (line,) = (r for r in caplog.records if r.name == "orgs.members")
    assert line.action == ("member_removed" if how == "removed" else "member_left")
    assert line.membership_id == carol.pk
    assert line.monitor_ids == [monitor.pk for monitor in hers]
    assert line.team_ids == teams
    assert "@" not in line.getMessage()


def test_each_revoked_invite_has_its_entry(alice, bob):
    """One Bob made, and one made to him before he joined with another."""
    to_bob, _ = left_pending(bob, ADMIN)
    pending_from(bob, "dan@example.com")
    his = Invite.objects.get(email="dan@example.com")
    AuditEvent.objects.all().delete()

    remove(logged_in(alice), bob)

    removed, *revoked = AuditEvent.objects.order_by("pk")
    assert removed.action == "member.removed"
    assert removed.changes["invites_revoked"] == {"after": [to_bob.pk, his.pk]}
    assert [(e.action, e.target_id, e.subject_email) for e in revoked] == [
        ("invite.revoked", to_bob.pk, "bob@example.com"),
        ("invite.revoked", his.pk, "dan@example.com"),
    ]


def test_a_refusal_records_nothing(alice, bob, carol):
    remove(logged_in(bob), alice)
    remove(logged_in(carol), bob)
    leave(logged_in(alice))

    assert recorded() == []
