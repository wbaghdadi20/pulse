"""Signing up creates the account, its organization and the account's owner
membership there, all in one transaction (docs/adr/0026)."""

import threading
import time
from collections.abc import Iterator

import pytest
from django.db import connection, transaction
from django_tenants.clone import CloneSchema
from django_tenants.utils import schema_exists
from rest_framework.test import APIClient

from accounts import services as accounts
from accounts.models import User
from orgs import members, template
from orgs.errors import InvalidSlug, OrganizationsBusy, TemplateNotReady
from orgs.models import Membership, Organization
from teams.models import Team, TeamMember
from tests.conftest import owner_problems, schemas_without_a_row, totp
from tests.orgs.test_organizations import next_id
from tests.orgs.test_slugs import HOSTILE

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("open_signup")]

SIGNUP = {
    "email": "alice@example.com",
    "password": "correct horse battery",
    "organization_name": "Initech",
    "slug": "initech",
}


def nothing_was_created(slug: str = "initech") -> bool:
    return (
        not User.objects.filter(email=SIGNUP["email"]).exists()
        and not Organization.objects.filter(slug=slug).exists()
        and not schemas_without_a_row()
    )


def test_signing_up_creates_an_organization_with_me_as_its_owner(anon):
    response = anon.post("/signup", SIGNUP, format="json")

    assert response.status_code == 201
    membership = Membership.objects.select_related("organization").get(
        user__email=SIGNUP["email"]
    )
    org = membership.organization
    assert (membership.role, org.slug) == ("owner", "initech")
    assert org.schema_name == f"org_{org.pk}"
    assert schema_exists(org.schema_name)
    assert owner_problems() == []


def test_the_new_owner_reads_at_once_and_changes_after_setting_up_a_factor(anon):
    anon.post("/signup", SIGNUP, format="json")
    login = anon.post(
        "/login", {k: SIGNUP[k] for k in ("email", "password")}, format="json"
    )
    anon.credentials(HTTP_AUTHORIZATION=f"Bearer {login.json()['access_token']}")
    monitor = {
        "name": "web",
        "url": "http://target:8000/",
        "timeout_s": 5,
        "interval_s": 30,
        "team_id": None,
    }

    refused = anon.post("/t/initech/monitors/", monitor, format="json")
    assert (refused.status_code, refused.json()["code"]) == (
        403,
        "mfa_enrollment_required",
    )
    assert anon.get("/t/initech/monitors/").json()["count"] == 0

    secret = anon.post("/me/mfa").json()["secret"]
    confirmed = anon.post("/me/mfa/confirm", {"code": totp(secret)}, format="json")
    assert confirmed.status_code == 200

    assert anon.post("/t/initech/monitors/", monitor, format="json").status_code == 201
    assert anon.get("/t/initech/monitors/").json()["count"] == 1


def test_a_new_organization_has_no_team_and_its_monitors_are_its_own(anon):
    anon.post("/signup", SIGNUP, format="json")

    with Organization.objects.get(slug="initech"):
        assert not Team.objects.exists()
        assert not TeamMember.objects.exists()


def test_a_schema_left_under_the_next_ids_name_is_a_500_not_a_taken_slug(db, caplog):
    stray = f"org_{next_id()}"
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE SCHEMA {stray}")

    response = APIClient(raise_request_exception=False).post(
        "/signup", SIGNUP, format="json"
    )

    assert response.status_code == 500
    assert any(
        r.levelname == "ERROR" and stray in r.getMessage() for r in caplog.records
    )
    assert not User.objects.filter(email=SIGNUP["email"]).exists()


@pytest.mark.parametrize("slug", ["acme", "globex"])
def test_a_taken_slug_is_a_409_and_creates_no_account(anon, slug):
    response = anon.post("/signup", {**SIGNUP, "slug": slug}, format="json")

    assert response.status_code == 409
    assert response.json() == {"detail": f'The slug "{slug}" is taken.'}
    assert not User.objects.filter(email=SIGNUP["email"]).exists()


def test_the_schema_failing_to_be_created_leaves_no_account(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("clone failed")

    monkeypatch.setattr(CloneSchema, "clone_schema", broken)

    with pytest.raises(RuntimeError, match="clone failed"):
        accounts.signup(**SIGNUP)

    assert nothing_was_created()


@pytest.mark.parametrize(
    ("module", "step"),
    [(template, "restore_constraint_names"), (members, "add_member")],
    ids=["renames", "membership"],
)
def test_a_failure_after_the_clone_leaves_no_account_and_no_schema(
    monkeypatch, module, step
):
    real = getattr(module, step)

    def fails_afterwards(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError(f"{step} failed")

    monkeypatch.setattr(module, step, fails_afterwards)

    with pytest.raises(RuntimeError, match="failed"):
        accounts.signup(**SIGNUP)

    assert nothing_was_created()


def test_a_template_that_does_not_match_the_code_creates_no_account(monkeypatch):
    on_disk = template._tenant_migrations()
    monkeypatch.setattr(
        template, "_tenant_migrations", lambda: on_disk | {("monitors", "9999_x")}
    )

    with pytest.raises(TemplateNotReady):
        accounts.signup(**SIGNUP)

    assert nothing_was_created()


def test_signup_while_the_template_does_not_match_answers_503_without_details(
    anon, monkeypatch
):
    on_disk = template._tenant_migrations()
    monkeypatch.setattr(
        template, "_tenant_migrations", lambda: on_disk | {("monitors", "9999_x")}
    )

    response = anon.post("/signup", SIGNUP, format="json")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert "9999_x" not in response.content.decode()
    assert nothing_was_created()


def test_signup_succeeds_while_the_template_is_ahead(anon, template_ahead):
    response = anon.post("/signup", SIGNUP, format="json")

    assert response.status_code == 201
    org = Organization.objects.get(slug=SIGNUP["slug"])
    assert schema_exists(org.schema_name)


def test_a_signup_waiting_on_a_template_migration_answers_503(
    anon, template_being_migrated
):
    response = anon.post("/signup", SIGNUP, format="json")

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert nothing_was_created()


@pytest.fixture
def same_email_uncommitted(settings) -> Iterator[None]:
    """Another signup with SIGNUP's email has created its user and not committed yet,
    for up to 10 s. A wait gives up after 0.2 s here."""
    settings.PULSE_SIGNUP_LOCK_TIMEOUT_MS = 200
    taken, done = threading.Event(), threading.Event()

    def other_signup() -> None:
        try:
            with transaction.atomic():
                User.objects.create_user(SIGNUP["email"])
                taken.set()
                done.wait(10)
                transaction.set_rollback(True)
        finally:
            connection.close()

    thread = threading.Thread(target=other_signup)
    thread.start()
    assert taken.wait(5)
    yield
    done.set()
    thread.join(10)


def test_a_signup_waiting_on_another_with_its_email_gives_up(same_email_uncommitted):
    started = time.monotonic()

    with pytest.raises(OrganizationsBusy):
        accounts.signup(**SIGNUP)

    assert time.monotonic() - started < 5, "the lock timeout, not the other signup"
    assert nothing_was_created()


@pytest.mark.parametrize("slug", HOSTILE)
def test_a_hostile_slug_is_refused_before_any_sql(
    anon, slug, django_assert_num_queries
):
    with django_assert_num_queries(0):
        with pytest.raises(InvalidSlug):
            accounts.signup(**{**SIGNUP, "slug": slug})
        response = anon.post("/signup", {**SIGNUP, "slug": slug}, format="json")

    assert response.status_code == 400
    assert set(response.json()) == {"slug"}
