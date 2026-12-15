"""Sign-up closed, the default (docs/adr/0049): POST /signup creates an account only
with an invitation; without one it answers 403 signup_closed before validating the body.
PULSE_SIGNUP=open keeps the old flow."""

import pytest

from accounts import services as accounts
from accounts.errors import SignupClosed
from accounts.models import User
from orgs import invites, onboarding
from orgs.models import Membership, Organization
from orgs.policy import SecondFactor
from tests.accounts.test_signup_organization import SIGNUP, nothing_was_created
from tests.conftest import TenantClient, membership_of
from tests.orgs.conftest import PASSWORD

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

CLOSED = {
    "detail": "Sign-up is closed: join with an invitation.",
    "code": "signup_closed",
}


def post(body: object):
    return TenantClient().post("/signup", body, format="json")


@pytest.mark.parametrize(
    "body",
    [SIGNUP, {}, [SIGNUP], "signup", {"email": "x", "slug": "Not A Slug"}],
    ids=["a-whole-organization", "empty", "a-list", "a-string", "invalid-fields"],
)
def test_without_an_invitation_it_is_closed_and_creates_nothing(body):
    organizations = Organization.objects.count()

    response = post(body)

    assert response.status_code == 403
    assert response.json() == CLOSED
    assert Organization.objects.count() == organizations
    assert nothing_was_created()


def test_a_body_that_is_not_json_is_still_the_parsers_400():
    response = TenantClient().post(
        "/signup", data="{not json", content_type="application/json"
    )

    assert response.status_code == 400
    assert nothing_was_created()


def test_the_auth_rate_limit_answers_first(settings, one_clock_minute):
    limit = settings.PULSE_AUTH_RATE_LIMIT_PER_MINUTE

    answers = [post(SIGNUP).status_code for _ in range(limit + 1)]

    assert answers == [403] * limit + [429]


def test_with_a_member_invitation_it_joins_that_organization(acme):
    with acme:
        owner = membership_of(User.objects.create_user("alice@example.com"), acme)
        token = invites.create_invite(
            owner,
            "dan@example.com",
            Membership.Role.MEMBER,
            recent_password=True,
            factor=SecondFactor.PROVEN,
        ).token

    response = post(
        {"email": "dan@example.com", "password": PASSWORD, "invite_token": token}
    )

    assert response.status_code == 201
    assert response.json()["organization"]["slug"] == "acme"
    assert response.json()["organization"]["role"] == "member"


def test_with_the_owner_invitation_it_makes_the_owner():
    made = onboarding.create_with_owner_invite(
        "Initech", "initech", "carol@globex.test", operator="ops", ran_by="ops"
    )

    response = post(
        {
            "email": "carol@globex.test",
            "password": PASSWORD,
            "invite_token": made.invite.token,
        }
    )

    assert response.status_code == 201
    assert response.json()["organization"]["role"] == "owner"


def test_a_bad_token_is_still_the_invitations_400():
    response = post(
        {"email": "dan@example.com", "password": PASSWORD, "invite_token": "nope"}
    )

    assert response.status_code == 400
    assert response.json() == {"invite_token": ["This invite is not valid."]}


def test_the_service_itself_refuses():
    with pytest.raises(SignupClosed):
        accounts.signup(**SIGNUP)

    assert nothing_was_created()


def test_open_signup_creates_an_organization_as_before(open_signup):
    response = post(SIGNUP)

    assert response.status_code == 201
    assert response.json()["organization"]["role"] == "owner"
