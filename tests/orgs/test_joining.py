"""Joining an organization with an invite: someone new at POST /signup with
`invite_token`, someone with an account at POST /invites/accept. In Acme, Alice the
owner invites Dan, who has no account, and Erin, who has one in Globex."""

import logging
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import User
from orgs import invites
from orgs.errors import InvalidInvite
from orgs.models import Invite, Membership, Organization
from orgs.policy import SecondFactor
from teams.models import TeamMember
from tests.conftest import (
    TenantClient,
    client_for,
    handed,
    mark_deleted,
    membership_of,
    owner_problems,
)
from tests.orgs.conftest import PASSWORD

pytestmark = pytest.mark.django_db

MEMBER, ADMIN = Membership.Role.MEMBER, Membership.Role.ADMIN
NOT_VALID = ["This invite is not valid."]


def made(by: Membership, email: str, role=MEMBER) -> invites.NewInvite:
    return invites.create_invite(
        by, email, role, recent_password=True, factor=SecondFactor.PROVEN
    )


def sign_up(token: str, email: str = "dan@example.com", **extra):
    body = {"email": email, "password": PASSWORD, "invite_token": token, **extra}
    return TenantClient().post("/signup", body, format="json")


def accept(user: User, token: str):
    return client_for(user).post("/invites/accept", {"token": token}, format="json")


@pytest.fixture
def erin(globex) -> User:
    """Erin's account, a member of Globex."""
    user = User.objects.create_user("erin@example.com", password=PASSWORD)
    membership_of(user, globex)
    return user


# Someone new signs up.


@pytest.mark.parametrize("role", [MEMBER, ADMIN])
def test_dan_signs_up_with_the_token_and_joins_with_its_role(alice, acme, role):
    token = handed(made(alice, "dan@example.com", role))
    organizations = Organization.objects.count()

    response = sign_up(token)

    assert response.status_code == 201
    dan = User.objects.get(email="dan@example.com")
    assert response.json() == {
        "id": dan.pk,
        "email": "dan@example.com",
        "created_at": dan.created_at.isoformat().replace("+00:00", "Z"),
        "organization": {
            "organization_id": str(acme.public_id),
            "slug": "acme",
            "name": "Acme",
            "role": role,
        },
    }
    joined = Membership.objects.get(user=dan)
    assert (joined.organization_id, joined.role, joined.invited_by_id) == (
        acme.pk,
        role,
        alice.user_id,
    )
    assert Organization.objects.count() == organizations, "no organization made"
    assert Invite.objects.get().used_at is not None
    assert not TeamMember.objects.filter(membership=joined).exists()
    assert owner_problems() == []


def test_dan_then_logs_in_with_his_own_password_and_reads_acme(alice, acme):
    sign_up(handed(made(alice, "dan@example.com")), email="Dan@Example.com")

    login = TenantClient().post(
        "/login", {"email": "dan@example.com", "password": PASSWORD}, format="json"
    )
    assert login.status_code == 200
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.json()['access_token']}")
    assert client.get("/t/acme/").json()["role"] == "member"
    assert client.get("/t/acme/monitors/").status_code == 200
    assert client.get("/me/organizations").json() == [
        {
            "organization_id": str(acme.public_id),
            "slug": "acme",
            "name": "Acme",
            "role": "member",
        }
    ]


@pytest.mark.parametrize("field", ["organization_name", "slug"])
def test_organization_fields_with_a_token_are_a_400_on_those_fields(alice, field):
    token = handed(made(alice, "dan@example.com"))

    response = sign_up(token, **{field: "dans"})

    assert response.status_code == 400
    assert response.json() == {field: ["Not allowed with invite_token."]}
    assert not User.objects.filter(email="dan@example.com").exists()
    assert Invite.objects.get().used_at is None


def test_both_organization_fields_with_a_token_are_named_together(alice):
    response = sign_up(
        handed(made(alice, "dan@example.com")), organization_name="Dans", slug="dans"
    )

    assert set(response.json()) == {"organization_name", "slug"}


def test_the_password_rules_of_sign_up_apply(alice):
    token = handed(made(alice, "dan@example.com"))
    body = {"email": "dan@example.com", "password": "12345678", "invite_token": token}

    response = TenantClient().post("/signup", body, format="json")

    assert response.status_code == 400
    assert set(response.json()) == {"password"}
    assert Invite.objects.get().used_at is None


def test_an_email_with_an_account_is_a_409_and_the_invite_stays_unused(alice, erin):
    token = handed(made(alice, "erin@example.com"))

    response = sign_up(token, email="erin@example.com")

    assert response.status_code == 409
    assert response.json() == {"detail": "An account with this email already exists."}
    assert Invite.objects.get().used_at is None
    assert not Membership.objects.filter(user=erin, organization__slug="acme").exists()


@pytest.mark.usefixtures("open_signup")
def test_without_a_token_sign_up_still_needs_its_organization(anon):
    response = anon.post(
        "/signup", {"email": "dan@example.com", "password": PASSWORD}, format="json"
    )

    assert response.status_code == 400
    assert set(response.json()) == {"organization_name", "slug"}


# Someone with an account accepts.


def test_erin_accepts_and_globex_is_untouched(alice, acme, erin, globex):
    token = handed(made(alice, "erin@example.com"))
    globex_before = list(Membership.objects.filter(user=erin).values())

    response = accept(erin, token)

    assert response.status_code == 201
    assert response.json() == {
        "organization_id": str(acme.public_id),
        "slug": "acme",
        "name": "Acme",
        "role": "member",
    }
    assert (
        list(Membership.objects.filter(user=erin, organization=globex).values())
        == globex_before
    )
    joined = Membership.objects.get(user=erin, organization=acme)
    assert (joined.role, joined.invited_by_id) == (MEMBER, alice.user_id)
    assert Invite.objects.get().used_at is not None
    assert {m["slug"] for m in client_for(erin).get("/me/organizations").json()} == {
        "acme",
        "globex",
    }
    assert owner_problems() == []


def test_accepting_needs_a_token(alice):
    response = TenantClient().post("/invites/accept", {"token": "x"}, format="json")

    assert response.status_code == 401


def test_the_email_matches_whatever_its_case(alice, erin):
    token = handed(made(alice, "ERIN@example.com"))

    assert accept(erin, token).status_code == 201


def test_an_active_member_gets_409_and_the_invite_stays_pending(alice, carol):
    token = handed(made(alice, "erin@example.com"))
    Invite.objects.update(email="carol@example.com")  # made before Carol joined

    response = accept(carol.user, token)

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Already an active member of this organization."
    }
    assert Invite.objects.get().used_at is None
    assert Membership.objects.get(user=carol.user).role == MEMBER


def test_of_two_invites_for_one_email_the_first_used_joins_and_the_other_is_a_409(
    alice, bob, erin
):
    first = handed(made(alice, "erin@example.com"))
    second = handed(made(bob, "erin@example.com"))

    assert accept(erin, second).status_code == 201
    assert accept(erin, first).status_code == 409
    joined = Membership.objects.get(user=erin, organization__slug="acme")
    assert joined.invited_by_id == bob.user_id


# One answer for every token that does not work.


def every_kind_of_bad_token(alice: Membership) -> dict[str, str]:
    now = timezone.now()
    kinds = {"unknown": invites.new_token()}
    for kind, change in [
        ("used", {"used_at": now}),
        ("revoked", {"revoked_at": now}),
        ("expired", {"expires_at": now}),
    ]:
        new = made(alice, "erin@example.com")
        Invite.objects.filter(pk=new.invite.pk).update(**change)
        kinds[kind] = handed(new)
    kinds["for another email"] = handed(made(alice, "someone@example.com"))
    kinds["blank"] = " "
    return kinds


def test_on_accept_every_bad_token_is_one_identical_400(alice, erin):
    answers = {
        kind: accept(erin, token)
        for kind, token in every_kind_of_bad_token(alice).items()
    }

    for kind, response in answers.items():
        assert response.status_code == 400, kind
        assert response.json() == {"token": NOT_VALID}, kind
    assert len({r.content for r in answers.values()}) == 1
    assert not Membership.objects.filter(user=erin, organization__slug="acme").exists()


def test_on_sign_up_every_bad_token_is_one_identical_400(alice, settings):
    settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE = 100
    answers = {
        kind: sign_up(token, email="erin@example.com")
        for kind, token in every_kind_of_bad_token(alice).items()
    }

    for kind, response in answers.items():
        assert response.status_code == 400, kind
        assert response.json() == {"invite_token": NOT_VALID}, kind
    assert len({r.content for r in answers.values()}) == 1
    assert not User.objects.filter(email="erin@example.com").exists()


def test_an_invite_of_a_deleted_organization_is_a_bad_token(alice, acme, erin):
    """As the other kinds above, on accept and on sign-up: the same 400."""
    for_erin = handed(made(alice, "erin@example.com"))
    for_dan = handed(made(alice, "dan@example.com"))
    bad = accept(erin, invites.new_token())
    mark_deleted(acme)

    accepted = accept(erin, for_erin)
    signed_up = sign_up(for_dan)

    assert (accepted.status_code, accepted.content) == (400, bad.content)
    assert (signed_up.status_code, signed_up.json()) == (
        400,
        {"invite_token": NOT_VALID},
    )
    assert not Membership.objects.filter(organization=acme).exclude(pk=alice.pk)
    assert not User.objects.filter(email="dan@example.com").exists()


def test_an_invite_works_until_its_seventh_day_ends(alice, erin):
    new = made(alice, "erin@example.com")
    created = new.invite.created_at

    with pytest.raises(InvalidInvite):
        invites.accept_invite(erin, handed(new), now=created + timedelta(days=7))
    assert invites.accept_invite(
        erin, handed(new), now=created + timedelta(days=7, seconds=-1)
    )


def test_a_token_works_once(alice, erin):
    token = handed(made(alice, "erin@example.com"))
    assert accept(erin, token).status_code == 201
    Membership.objects.filter(user=erin, organization__slug="acme").delete()

    assert accept(erin, token).json() == {"token": NOT_VALID}


def test_a_token_from_another_organization_joins_that_one_only(globex):
    """The token names its organization: the slug the request is sent under plays
    no part."""
    gina = membership_of(
        User.objects.create_user("gina@example.com"), globex, Membership.Role.OWNER
    )
    token = handed(
        invites.create_invite(
            gina,
            "dan@example.com",
            MEMBER,
            recent_password=True,
            factor=SecondFactor.PROVEN,
        )
    )

    response = TenantClient("acme").post(
        "/signup",
        {"email": "dan@example.com", "password": PASSWORD, "invite_token": token},
        format="json",
    )

    assert response.json()["organization"]["slug"] == "globex"


@pytest.mark.parametrize("by", ["accept", "sign-up"])
def test_joining_logs_who_joined_where_and_never_the_token(
    alice, acme, erin, caplog, by
):
    caplog.set_level(logging.INFO)
    if by == "accept":
        token = handed(made(alice, "erin@example.com"))
        accept(erin, token)
        joiner = erin
    else:
        token = handed(made(alice, "dan@example.com"))
        sign_up(token)
        joiner = User.objects.get(email="dan@example.com")

    (line,) = [
        r for r in caplog.records if getattr(r, "action", "") == "invite_accepted"
    ]
    assert (line.actor_id, line.organization, line.organization_id) == (
        joiner.pk,
        "acme",
        str(acme.public_id),
    )
    everything = "\n".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)
    assert token not in everything
    assert invites.token_hash(token) not in everything
    assert owner_problems() == []
