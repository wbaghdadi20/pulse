"""A session ends 7 days after its last use: a login, a refresh or a /reauth. Nothing
is written when it does (docs/adr/0030-sessions.md)."""

from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from accounts import enrolment, services, tokens
from accounts.errors import InvalidRefreshToken, NoSuchSession
from accounts.models import AccountEvent, RefreshToken, Session, User
from orgs.models import Membership
from tests.conftest import (
    TenantClient,
    enrol,
    membership_of,
    session_id_of,
    token_for,
)

pytestmark = pytest.mark.django_db

PASSWORD = "a long passphrase only Bob knows"
REFUSED = {"detail": "Invalid or expired refresh token."}
WEEK = timedelta(days=7)
SECOND = timedelta(seconds=1)


@pytest.fixture
def bob() -> User:
    user = User.objects.create_user("bob@example.com", PASSWORD)
    membership_of(user, role=Membership.Role.MEMBER)
    return user


def with_token(access_token: str) -> TenantClient:
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
    return client


def session_of(issued: services.Issued) -> Session:
    return Session.objects.get(pk=session_id_of(issued.access_token))


def unused_for(user: User, unused: timedelta) -> services.Issued:
    """A session opened now and last used `unused` ago: its access token has not
    expired, so only the session can refuse it."""
    issued = services.start_session(user)
    Session.objects.filter(pk=session_of(issued).pk).update(
        last_used_at=timezone.now() - unused
    )
    return issued


def rows_of(user: User) -> list[list[object]]:
    return [
        list(model.objects.filter(**{owner: user}).order_by("pk").values_list())
        for model, owner in (
            (Session, "user"),
            (RefreshToken, "session__user"),
            (AccountEvent, "user"),
        )
    ]


# The refresh


def test_a_refresh_a_second_before_the_week_is_over_works(bob):
    login_at = timezone.now() - timedelta(days=20)
    issued = services.start_session(bob, now=login_at)

    services.refresh(issued.refresh_token, now=login_at + WEEK - SECOND)

    assert session_of(issued).last_used_at == login_at + WEEK - SECOND


@pytest.mark.parametrize("after", [timedelta(0), SECOND], ids=["at", "just after"])
def test_a_refresh_once_the_week_is_over_is_refused_and_writes_nothing(bob, after):
    login_at = timezone.now() - timedelta(days=20)
    issued = services.start_session(bob, now=login_at)
    before = rows_of(bob)

    with pytest.raises(InvalidRefreshToken):
        services.refresh(issued.refresh_token, now=login_at + WEEK + after)

    assert rows_of(bob) == before


def test_over_http_it_is_the_401_of_every_refused_refresh(bob, anon):
    issued = unused_for(bob, WEEK + SECOND)

    response = anon.post("/token/refresh", {"refresh_token": issued.refresh_token})

    assert response.status_code == 401
    assert response.json() == REFUSED


def test_each_refresh_starts_the_week_again_until_the_30_days_end(bob):
    login_at = timezone.now() - timedelta(days=31)
    issued = services.start_session(bob, now=login_at)

    for days in (6, 12, 18, 24, 29):
        issued = services.refresh(
            issued.refresh_token, now=login_at + timedelta(days=days)
        )

    assert issued.refresh_expires_in == timedelta(days=1).total_seconds()
    with pytest.raises(InvalidRefreshToken):
        services.refresh(issued.refresh_token, now=login_at + timedelta(days=30))


def test_a_used_token_sent_again_after_the_week_is_not_a_reuse(bob, anon):
    issued = unused_for(bob, timedelta(0))
    services.refresh(issued.refresh_token)
    Session.objects.filter(user=bob).update(last_used_at=timezone.now() - WEEK)
    before = rows_of(bob)

    response = anon.post("/token/refresh", {"refresh_token": issued.refresh_token})

    assert response.status_code == 401
    assert response.json() == REFUSED
    assert rows_of(bob) == before
    assert session_of(issued).revoked_at is None


# Its access token


@pytest.mark.parametrize("path", ["/monitors/", "/me/organizations"])
def test_an_access_token_of_an_unused_session_is_401(bob, path):
    in_use = unused_for(bob, WEEK - timedelta(minutes=1))
    unused = unused_for(bob, WEEK)

    assert with_token(in_use.access_token).get(path).status_code == 200
    assert with_token(unused.access_token).get(path).status_code == 401


def test_reauth_does_not_bring_an_unused_session_back(bob):
    unused = unused_for(bob, WEEK)

    response = with_token(unused.access_token).post(
        "/reauth", {"password": PASSWORD}, format="json"
    )

    assert response.status_code == 401
    assert timezone.now() - session_of(unused).last_used_at >= WEEK


def test_the_longest_access_token_works_until_its_own_end(bob, settings):
    settings.PULSE_JWT_TTL_SECONDS = 86_400
    issued = services.start_session(
        bob, now=timezone.now() - timedelta(days=1) + timedelta(minutes=1)
    )

    assert with_token(issued.access_token).get("/monitors/").status_code == 200


# The list, the limit, ending one


def test_unused_sessions_are_neither_listed_nor_counted_by_the_limit(bob):
    in_use = [unused_for(bob, timedelta(days=d)) for d in range(7)]
    for days in range(3):
        unused_for(bob, WEEK + timedelta(days=days))

    login = services.start_session(bob)

    listed = with_token(login.access_token).get("/me/sessions").json()
    assert {s["id"] for s in listed} == {
        str(session_of(issued).pk) for issued in [*in_use, login]
    }
    assert not Session.objects.filter(revoked_at__isnull=False).exists()


def test_an_unused_session_cannot_be_ended_as_an_open_one(bob):
    unused = session_of(unused_for(bob, WEEK))

    with pytest.raises(NoSuchSession):
        services.end_session(bob.pk, unused.pk)

    unused.refresh_from_db()
    assert unused.revoked_at is None


# Ending every session revokes the unused ones too: nothing marks them as ended, so
# the previous release, or a longer limit, would open them again.


def test_logging_out_everywhere_revokes_the_unused_sessions_too(bob):
    unused = unused_for(bob, WEEK)
    login = services.start_session(bob)

    response = with_token(login.access_token).post("/logout/all")

    assert response.status_code == 204
    assert session_of(unused).revoked_at is not None


def test_the_operator_ending_every_session_revokes_the_unused_ones_too(bob):
    unused_for(bob, WEEK)
    services.start_session(bob)
    out = StringIO()

    call_command("end_sessions", stdout=out)

    assert out.getvalue() == "Sessions ended: 2\n"
    assert not Session.objects.filter(revoked_at__isnull=True).exists()


def test_removing_a_second_factor_revokes_the_unused_sessions_too(bob):
    enrol(bob)
    unused = unused_for(bob, WEEK)
    client = with_token(token_for(bob))

    assert client.delete("/me/mfa").status_code == 204

    assert session_of(unused).revoked_at is not None


def test_the_operator_resetting_a_second_factor_revokes_the_unused_sessions_too(bob):
    enrol(bob)
    unused = unused_for(bob, WEEK)

    _, ended = enrolment.reset_by_operator(bob.email, "Ops Dan", "dan")

    assert ended == 1
    assert session_of(unused).revoked_at is not None


def test_the_stored_end_stays_30_days_after_the_login(bob):
    now = timezone.now()

    issued = services.start_session(bob, now=now)

    row = RefreshToken.objects.get(
        token_hash=tokens.refresh_token_hash(issued.refresh_token)
    )
    assert issued.refresh_expires_in == timedelta(days=30).total_seconds()
    assert row.expires_at == session_of(issued).expires_at == now + timedelta(days=30)
