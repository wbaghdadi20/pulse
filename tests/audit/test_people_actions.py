"""Invites, roles, ownership, signing up and joining each write their entries in
the organization they change; what Pulse does as a consequence is `system`'s."""

import pytest

from accounts.models import User
from orgs import invites
from orgs.models import Invite, Membership, Organization
from orgs.policy import SecondFactor
from tests.accounts.test_signup_organization import SIGNUP
from tests.conftest import client_for, handed, membership_of

from .conftest import REQUEST_ID, actor_of, as_, entries, only_entry, person

pytestmark = pytest.mark.django_db

ADMIN = Membership.Role.ADMIN
MEMBER = Membership.Role.MEMBER


def made(by: Membership, email: str, role=MEMBER) -> invites.NewInvite:
    return invites.create_invite(
        by, email, role, recent_password=True, factor=SecondFactor.PROVEN
    )


def test_making_an_invite(api, user):
    response = api.post(
        "/invites/",
        {"email": "Dan@Example.com", "role": "member"},
        format="json",
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )

    assert response.status_code == 201
    token = response.json()["token"]
    invite = Invite.objects.get()
    entry = only_entry()
    assert entry["action"] == "invite.created"
    assert (entry["target_type"], entry["target_id"]) == ("invite", invite.pk)
    assert actor_of(entry) == (user.pk, user.email, "owner", "")
    assert entry["subject_email"] == "dan@example.com"
    assert set(entry["changes"]) == {"email", "role", "expires_at"}
    assert entry["request_id"] == REQUEST_ID
    assert invite.token_hash is not None
    assert token not in str(entry) and invite.token_hash not in str(entry)


def test_revoking_an_invite(api, membership):
    invite = made(membership, "dan@example.com").invite
    before = len(entries())

    response = api.delete(f"/invites/{invite.pk}/")

    assert response.status_code == 204
    entry = entries()[before]
    assert entry["action"] == "invite.revoked"
    assert entry["subject_email"] == "dan@example.com"
    assert entry["changes"]["revoked_at"]["before"] is None


def test_promoting_a_member(api, user):
    carol = person("carol@example.com")

    response = api.patch(
        f"/members/{carol.pk}/",
        {"role": "admin"},
        format="json",
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )

    assert response.status_code == 200
    entry = only_entry()
    assert entry["action"] == "member.promoted"
    assert (entry["target_type"], entry["target_id"]) == ("member", carol.pk)
    assert actor_of(entry) == (user.pk, user.email, "owner", "")
    assert entry["subject_email"] == "carol@example.com"
    assert entry["changes"] == {"role": {"before": "member", "after": "admin"}}
    assert entry["request_id"] == REQUEST_ID


def test_the_same_role_again_writes_nothing(api):
    carol = person("carol@example.com")

    api.patch(f"/members/{carol.pk}/", {"role": "member"}, format="json")

    assert entries() == []


def test_a_demotion_records_the_invites_it_revoked_as_system(api, user):
    bob = person("bob@example.com", ADMIN)
    first = made(bob, "dan@example.com").invite
    second = made(bob, "erin@example.com").invite
    already = len(entries())

    response = api.patch(
        f"/members/{bob.pk}/",
        {"role": "member"},
        format="json",
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )

    assert response.status_code == 200
    demoted, *revoked = entries()[already:]
    assert demoted["action"] == "member.demoted"
    assert actor_of(demoted) == (user.pk, user.email, "owner", "")
    assert demoted["changes"] == {
        "role": {"before": "admin", "after": "member"},
        "invites_revoked": {"after": [first.pk, second.pk]},
    }
    assert [(e["action"], e["target_id"], e["subject_email"]) for e in revoked] == [
        ("invite.revoked", first.pk, "dan@example.com"),
        ("invite.revoked", second.pk, "erin@example.com"),
    ]
    assert all(actor_of(e) == (None, "system", "system", "") for e in revoked)
    assert {e["request_id"] for e in [demoted, *revoked]} == {REQUEST_ID}


def test_a_transfer_of_ownership(api, user, membership):
    bob = person("bob@example.com", ADMIN)
    admin_invite = made(membership, "dan@example.com", ADMIN).invite
    member_invite = made(membership, "erin@example.com").invite
    already = len(entries())

    response = api.post(
        "/ownership/",
        {"membership_id": bob.pk},
        format="json",
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )

    assert response.status_code == 200
    transferred, revoked = entries()[already:]
    assert transferred["action"] == "organization.ownership_transferred"
    assert transferred["target_type"] == "organization"
    assert actor_of(transferred) == (user.pk, user.email, "owner", "")
    assert transferred["subject_email"] == "bob@example.com"
    assert transferred["changes"] == {
        "owner": {"before": user.email, "after": "bob@example.com"},
        "invites_revoked": {"after": [admin_invite.pk]},
    }
    assert (revoked["action"], revoked["target_id"]) == (
        "invite.revoked",
        admin_invite.pk,
    )
    assert actor_of(revoked) == (None, "system", "system", "")
    assert {transferred["request_id"], revoked["request_id"]} == {REQUEST_ID}
    assert not Invite.objects.get(pk=member_invite.pk).revoked_at


def test_refused_people_changes_write_nothing(api, membership):
    carol = person("carol@example.com")
    client = as_(carol)
    invite = made(membership, "dan@example.com").invite
    already = len(entries())

    assert (
        client.post(
            "/invites/", {"email": "x@example.com", "role": "member"}
        ).status_code
        == 403
    )
    assert client.delete(f"/invites/{invite.pk}/").status_code == 403
    assert client.patch(f"/members/{carol.pk}/", {"role": "admin"}).status_code == 403
    assert api.patch(f"/members/{membership.pk}/", {"role": "member"}).status_code in {
        400,
        409,
    }
    assert len(entries()) == already


@pytest.mark.usefixtures("open_signup")
def test_signing_up_records_the_organization_in_its_own_schema(anon, acme):
    response = anon.post("/signup", SIGNUP, format="json", HTTP_X_REQUEST_ID=REQUEST_ID)

    assert response.status_code == 201
    owner = User.objects.get(email=SIGNUP["email"])
    org = Organization.objects.get(slug=SIGNUP["slug"])
    with org:
        entry = only_entry()
    assert entry["action"] == "organization.created"
    assert (entry["target_type"], entry["target_id"]) == ("organization", None)
    assert actor_of(entry) == (owner.pk, owner.email, "owner", "")
    assert entry["subject_email"] == owner.email
    assert entry["changes"] == {
        "name": {"after": SIGNUP["organization_name"]},
        "slug": {"after": SIGNUP["slug"]},
    }
    assert entry["request_id"] == REQUEST_ID
    assert entries() == []  # acme's


def test_signing_up_with_an_invite_records_the_join_in_its_organization(
    anon, acme, globex
):
    with globex:
        owner = membership_of(User.objects.create_user("gina@example.com"), globex)
        invite = made(owner, "dan@example.com").invite
        token = handed(made(owner, "dan@example.com"))
        already = len(entries())

    response = anon.post(
        "/signup",
        {
            "email": "dan@example.com",
            "password": "a long passphrase",
            "invite_token": token,
        },
        format="json",
    )

    assert response.status_code == 201
    dan = Membership.objects.get(user__email="dan@example.com", organization=globex)
    with globex:
        entry = entries()[already]
    assert entry["action"] == "member.joined"
    assert (entry["target_type"], entry["target_id"]) == ("member", dan.pk)
    assert actor_of(entry) == (dan.user_id, "dan@example.com", "member", "")
    assert entry["subject_email"] == "dan@example.com"
    used = Invite.objects.get(token_hash=invites.token_hash(token))
    assert entry["changes"] == {
        "role": {"after": "member"},
        "invite_id": {"after": used.pk},
    }
    assert invite.pk != used.pk
    assert entries() == []  # acme's


def test_accepting_an_invite_records_the_join(acme, globex):
    with globex:
        owner = membership_of(User.objects.create_user("gina@example.com"), globex)
        token = handed(made(owner, "erin@example.com", ADMIN))
        already = len(entries())
    erin = User.objects.create_user("erin@example.com")
    membership_of(erin, acme)

    response = client_for(erin).post("/invites/accept", {"token": token}, format="json")

    assert response.status_code == 201
    with globex:
        joined = entries()[already:]
    assert [(e["action"], e["actor_email"], e["actor_role"]) for e in joined] == [
        ("member.joined", "erin@example.com", "admin")
    ]
