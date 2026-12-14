"""POST /signup: an account is created once, and its password is never kept or shown.
What it creates besides the account, the organization:
tests/accounts/test_signup_organization.py"""

import pytest
from django.db import IntegrityError, transaction

from accounts.models import User
from orgs.models import Organization

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("open_signup")]

CREDENTIALS = {
    "email": "alice@example.com",
    "password": "correct horse battery",
    "organization_name": "Initech",
    "slug": "initech",
}


def test_signup_creates_the_account_and_returns_it_without_the_password(anon):
    response = anon.post("/signup", CREDENTIALS, format="json")

    assert response.status_code == 201
    user = User.objects.get()
    org = Organization.objects.get(slug="initech")
    assert response.json() == {
        "id": user.pk,
        "email": "alice@example.com",
        "created_at": user.created_at.isoformat().replace("+00:00", "Z"),
        "organization": {
            "organization_id": str(org.public_id),
            "slug": "initech",
            "name": "Initech",
            "role": "owner",
        },
    }


def test_the_password_is_stored_as_an_argon2_hash(anon):
    anon.post("/signup", CREDENTIALS, format="json")

    stored = User.objects.get().password
    assert stored.startswith("argon2$argon2id$")
    assert CREDENTIALS["password"] not in stored


def test_the_email_is_stored_in_lowercase(anon):
    anon.post("/signup", {**CREDENTIALS, "email": "Alice@Example.COM"}, format="json")

    assert User.objects.get().email == "alice@example.com"


@pytest.mark.parametrize("email", ["alice@example.com", "ALICE@example.com"])
def test_an_email_can_sign_up_once_whatever_its_case(anon, email):
    anon.post("/signup", CREDENTIALS, format="json")

    response = anon.post(
        "/signup", {**CREDENTIALS, "email": email, "slug": "other"}, format="json"
    )

    assert response.status_code == 409
    assert User.objects.count() == 1


@pytest.mark.parametrize(
    "password",
    ["short1!", "password", "1234567890", "alice@example.com", "x" * 129],
    ids=["too short", "too common", "only digits", "same as the email", "too long"],
)
def test_a_weak_password_is_rejected(anon, password):
    response = anon.post(
        "/signup", {**CREDENTIALS, "password": password}, format="json"
    )

    assert response.status_code == 400
    assert set(response.json()) == {"password"}
    assert not User.objects.exists()


@pytest.mark.parametrize(
    "body, field",
    [
        ({**CREDENTIALS, "email": None}, "email"),
        ({**CREDENTIALS, "password": None}, "password"),
        ({**CREDENTIALS, "email": "not-an-email"}, "email"),
        ({**CREDENTIALS, "organization_name": None}, "organization_name"),
        ({**CREDENTIALS, "organization_name": "x" * 101}, "organization_name"),
        ({**CREDENTIALS, "slug": None}, "slug"),
        ({**CREDENTIALS, "slug": "Not A Slug"}, "slug"),
        ({**CREDENTIALS, "slug": "public"}, "slug"),
    ],
)
def test_a_missing_or_malformed_field_is_a_400_on_that_field(anon, body, field):
    body = {name: value for name, value in body.items() if value is not None}

    response = anon.post("/signup", body, format="json")

    assert response.status_code == 400
    assert set(response.json()) == {field}


def test_the_database_refuses_an_email_that_is_not_lowercase():
    with pytest.raises(IntegrityError), transaction.atomic():
        User.objects.bulk_create([User(email="Alice@example.com", password="!")])
