"""Making, listing and revoking invites in Acme: Alice the owner, Bob an admin, Carol a
member. Joining with one: test_joining.py. Who may do what: orgs/policy.py."""

import hashlib
import logging
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import User
from orgs import invites
from orgs.errors import OwnerRoleFixed, RoleNotAllowed
from orgs.models import Invite, Membership
from orgs.policy import SecondFactor
from teams.models import TeamRole
from tests.conftest import create_team, membership_of, owner_problems
from tests.orgs.conftest import logged_in

pytestmark = pytest.mark.django_db

ADMIN, MEMBER = Membership.Role.ADMIN, Membership.Role.MEMBER
ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}
REAUTH_REQUIRED = {"detail": "Confirm your password.", "code": "reauth_required"}


def invite(client, email="dan@example.com", role="member"):
    return client.post("/invites/", {"email": email, "role": role}, format="json")


def made(by: Membership, email: str, role=MEMBER, **kwargs) -> invites.NewInvite:
    return invites.create_invite(
        by, email, role, recent_password=True, factor=SecondFactor.PROVEN, **kwargs
    )


# Making one.


@pytest.mark.parametrize(
    ("who", "role", "status"),
    [
        ("alice", "member", 201),
        ("alice", "admin", 201),
        ("bob", "member", 201),
        ("bob", "admin", 403),
        ("carol", "member", 403),
        ("carol", "admin", 403),
    ],
)
def test_who_may_invite_whom(who, role, status, request):
    caller = request.getfixturevalue(who)

    response = invite(logged_in(caller), role=role)

    assert response.status_code == status
    if status == 403:
        assert response.json() == ROLE_NOT_ALLOWED
        assert not Invite.objects.exists()
    else:
        new = Invite.objects.get()
        assert (new.role, new.created_by_id) == (role, caller.user_id)
    assert owner_problems() == []


def test_a_lead_of_a_team_is_a_member_of_the_organization_and_may_not_invite(carol):
    create_team("ERP", {carol: TeamRole.LEAD})

    response = invite(logged_in(carol))

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


def test_the_answer_holds_the_token_once_and_the_invite(alice):
    before = timezone.now()

    response = invite(logged_in(alice), email="Dan@Example.COM")

    assert response.status_code == 201
    assert response["Cache-Control"] == "no-store"
    body = response.json()
    new = Invite.objects.get()
    assert set(body) == {
        "id",
        "email",
        "role",
        "token",
        "created_at",
        "expires_at",
        "mail_status",
    }
    assert body["mail_status"] == "not_sent"
    assert (body["id"], body["email"], body["role"]) == (
        new.pk,
        "dan@example.com",
        "member",
    )
    assert len(body["token"]) == 43
    assert new.token_hash == hashlib.sha256(body["token"].encode()).hexdigest()
    assert before < new.created_at <= timezone.now()
    assert new.expires_at - new.created_at == timedelta(days=7)
    assert (new.used_at, new.revoked_at) == (None, None)


def test_each_invite_has_its_own_token(alice):
    first = invite(logged_in(alice)).json()["token"]
    second = invite(logged_in(alice)).json()["token"]

    assert first != second
    assert Invite.objects.filter(email="dan@example.com").count() == 2


def test_the_answer_is_the_same_whether_or_not_the_email_has_an_account(alice):
    """Erin has an account (in another organization); Dan has none."""
    User.objects.create_user("erin@example.com")
    client = logged_in(alice)

    erin = invite(client, email="erin@example.com")
    dan = invite(client, email="dan@example.com")

    assert (erin.status_code, dan.status_code) == (201, 201)
    assert set(erin.json()) == set(dan.json())
    assert erin.headers.keys() == dan.headers.keys()
    assert {erin.json()["role"], dan.json()["role"]} == {"member"}


def test_an_admin_invite_needs_a_recent_password_and_a_member_invite_does_not(alice):
    stale = logged_in(alice, minutes_since_login=10)

    assert invite(stale, role="member").status_code == 201
    refused = invite(stale, role="admin")

    assert (refused.status_code, refused.json()) == (403, REAUTH_REQUIRED)
    assert not Invite.objects.filter(role=ADMIN).exists()


def test_an_admin_asking_for_an_admin_invite_hears_about_the_role_not_the_password(
    bob,
):
    refused = invite(logged_in(bob, minutes_since_login=10), role="admin")

    assert refused.json() == ROLE_NOT_ALLOWED


def test_an_active_member_cannot_be_invited_again(alice, carol):
    response = invite(logged_in(alice), email="CAROL@example.com")

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Already an active member of this organization."
    }
    assert not Invite.objects.exists()


def test_a_member_of_another_organization_can_be_invited(alice, globex):
    membership_of(User.objects.create_user("gina@example.com"), globex)

    assert invite(logged_in(alice), email="gina@example.com").status_code == 201


@pytest.mark.parametrize(
    ("body", "errors"),
    [
        ({"email": "not an email", "role": "member"}, {"email"}),
        ({"email": "dan@example.com", "role": "owner"}, {"role"}),
        ({"email": "dan@example.com", "role": "Admin"}, {"role"}),
        ({"email": "dan@example.com", "role": "lead"}, {"role"}),
        ({"email": "dan@example.com"}, {"role"}),
        ({"role": "member"}, {"email"}),
        ({"email": f"{'d' * 250}@example.com", "role": "member"}, {"email"}),
    ],
)
def test_an_invalid_email_or_role_is_a_400(alice, body, errors):
    response = logged_in(alice).post("/invites/", body, format="json")

    assert response.status_code == 400
    assert set(response.json()) == errors
    assert not Invite.objects.exists()


def test_a_member_is_refused_before_the_body_is_read(carol):
    response = logged_in(carol).post("/invites/", {"role": "owner"}, format="json")

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


def test_the_role_is_read_again_inside_the_transaction(bob):
    """Bob was an admin when his request was let in, and is demoted before the
    service runs: the service refuses."""
    Membership.objects.filter(pk=bob.pk).update(role=MEMBER)

    with pytest.raises(RoleNotAllowed):
        made(bob, "dan@example.com")

    assert not Invite.objects.exists()


def test_the_service_itself_invites_no_owner(alice):
    with pytest.raises(OwnerRoleFixed):
        made(alice, "dan@example.com", Membership.Role.OWNER)

    assert not Invite.objects.exists()


def test_a_membership_gone_meanwhile_may_do_nothing(bob):
    assert bob.user is not None
    bob.user.delete()

    with pytest.raises(RoleNotAllowed):
        made(bob, "dan@example.com")


# Listing.


def listed(client):
    response = client.get("/invites/")
    assert response.status_code == 200, response.json()
    return response.json()


def test_owner_and_admin_list_the_pending_invites_newest_first(alice, bob):
    now = timezone.now()
    older = made(alice, "dan@example.com", now=now).invite
    newer = made(bob, "erin@example.com", now=now + timedelta(seconds=1)).invite

    for client in (logged_in(alice), logged_in(bob)):
        page = listed(client)
        assert page["count"] == 2
        assert [i["id"] for i in page["results"]] == [newer.pk, older.pk]
        assert page["results"][1] == {
            "id": older.pk,
            "email": "dan@example.com",
            "role": "member",
            "created_at": older.created_at.isoformat().replace("+00:00", "Z"),
            "expires_at": older.expires_at.isoformat().replace("+00:00", "Z"),
            "created_by": "alice@example.com",
            "mail_status": "not_sent",
        }
        assert page["results"][0]["created_by"] == "bob@example.com"


def test_a_member_may_not_list_them(carol):
    create_team("ERP", {carol: TeamRole.LEAD})

    response = logged_in(carol).get("/invites/")

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


def test_used_revoked_and_expired_invites_are_not_listed(alice):
    now = timezone.now()
    kept = made(alice, "kept@example.com").invite
    for email, change in [
        ("used@example.com", {"used_at": now}),
        ("revoked@example.com", {"revoked_at": now}),
        ("expired@example.com", {"expires_at": now}),
    ]:
        new = made(alice, email).invite
        Invite.objects.filter(pk=new.pk).update(**change)

    assert [i["id"] for i in listed(logged_in(alice))["results"]] == [kept.pk]


def test_an_invite_whose_maker_is_gone_shows_nobody(alice, bob):
    made(bob, "dan@example.com")
    assert bob.user is not None
    bob.user.delete()

    assert listed(logged_in(alice))["results"][0]["created_by"] is None


def test_another_organizations_invites_are_not_listed(alice, globex):
    gina = membership_of(User.objects.create_user("gina@example.com"), globex)
    made(gina, "dan@example.com")

    assert listed(logged_in(alice))["count"] == 0


def test_the_list_is_paginated(alice):
    for n in range(3):
        made(alice, f"p{n}@example.com")

    page = logged_in(alice).get("/invites/?limit=2").json()

    assert (page["count"], len(page["results"])) == (3, 2)
    assert page["next"] is not None


def test_the_list_takes_the_same_queries_for_1_and_for_20_invites(
    alice, django_assert_num_queries
):
    client = logged_in(alice)
    made(alice, "first@example.com")
    with django_assert_num_queries(4):  # search_path, membership, COUNT, the page
        client.get("/invites/")
    for n in range(19):
        made(alice, f"p{n}@example.com")
    with django_assert_num_queries(4):
        assert listed(client)["count"] == 20


# Revoking.


def revoke(client, pk):
    return client.delete(f"/invites/{pk}/")


@pytest.mark.parametrize(
    ("who", "role", "status"),
    [
        ("alice", "member", 204),
        ("alice", "admin", 204),
        ("bob", "member", 204),
        ("bob", "admin", 403),
        ("carol", "member", 403),
        ("carol", "admin", 403),
    ],
)
def test_who_may_revoke_which_invite(who, role, status, alice, request):
    caller = request.getfixturevalue(who)
    new = made(alice, "dan@example.com", Membership.Role(role))

    response = revoke(logged_in(caller), new.invite.pk)

    assert response.status_code == status
    new.invite.refresh_from_db()
    assert (new.invite.revoked_at is not None) == (status == 204)
    assert owner_problems() == []


@pytest.mark.parametrize("state", ["used", "revoked", "expired", "unknown"])
def test_revoking_one_that_is_not_pending_is_a_404(alice, state):
    new = made(alice, "dan@example.com").invite
    now = timezone.now()
    pk = new.pk
    if state == "unknown":
        pk += 1000
    else:
        column = {"used": "used_at", "revoked": "revoked_at", "expired": "expires_at"}
        Invite.objects.filter(pk=new.pk).update(**{column[state]: now})

    response = revoke(logged_in(alice), pk)

    assert (response.status_code, response.json()) == (
        404,
        {"detail": f"Invite {pk} not found."},
    )


@pytest.mark.parametrize("pending", [True, False])
def test_an_admin_demoted_meanwhile_learns_nothing_about_an_invite_id(
    alice, bob, pending
):
    """Bob's request was let in as an admin's; by the time the service runs he is a
    member: a pending invite's id and an unknown one get the same refusal."""
    new = made(alice, "dan@example.com", ADMIN).invite
    Membership.objects.filter(pk=bob.pk).update(role=MEMBER)

    with pytest.raises(RoleNotAllowed):
        invites.revoke_invite(
            bob, new.pk if pending else new.pk + 1000, factor=SecondFactor.PROVEN
        )


def test_another_organizations_invite_is_a_404_and_stays(alice, globex):
    gina = membership_of(User.objects.create_user("gina@example.com"), globex)
    theirs = made(gina, "dan@example.com").invite

    assert revoke(logged_in(alice), theirs.pk).status_code == 404
    theirs.refresh_from_db()
    assert theirs.revoked_at is None


# What is stored, and what is logged.


def test_the_token_is_stored_as_its_hash_only(alice):
    token = invite(logged_in(alice)).json()["token"]

    row = Invite.objects.values().get()
    assert token not in {str(value) for value in row.values()}


def test_no_log_line_holds_a_token_and_each_change_names_who_what_and_where(
    alice, acme, caplog
):
    caplog.set_level(logging.INFO)
    first = invite(logged_in(alice), role="admin").json()
    revoke(logged_in(alice), first["id"])
    second = invite(logged_in(alice)).json()

    lines = [r for r in caplog.records if r.name == "orgs.members"]
    assert [r.action for r in lines] == [
        "invite_created",
        "invite_revoked",
        "invite_created",
    ]
    assert {r.actor_id for r in lines} == {alice.user_id}
    assert {(r.organization, r.organization_id) for r in lines} == {
        ("acme", str(acme.public_id))
    }
    everything = "\n".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)
    for token in (first["token"], second["token"]):
        assert token not in everything
        assert hashlib.sha256(token.encode()).hexdigest() not in everything


# An owner invitation, made by the operator only (docs/adr/0049): members never see
# or revoke one. Unreachable through the API, so the row is inserted directly.


def owner_invite_row(org) -> Invite:
    now = timezone.now()
    return Invite.objects.create(
        organization=org,
        email="erin@example.com",
        role="owner",
        token_hash="e" * 64,
        created_at=now,
        expires_at=now + timedelta(days=7),
    )


def test_an_owner_invitation_is_never_listed(alice, acme):
    owner_invite_row(acme)
    made(alice, "dan@example.com")

    response = logged_in(alice).get("/invites/")

    assert [i["email"] for i in response.json()["results"]] == ["dan@example.com"]


def test_an_owner_invitation_cannot_be_revoked_by_a_member(alice, acme):
    owner = owner_invite_row(acme)

    response = revoke(logged_in(alice), owner.pk)

    assert response.status_code == 404
    assert Invite.objects.get(pk=owner.pk).revoked_at is None
