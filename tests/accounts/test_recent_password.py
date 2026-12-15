"""RecentPassword: a sensitive action needs a password typed in the last 5 minutes, at
a login or by POST /reauth. A token from a refresh never counts. Applied here to
POST /logout/all and to ending a session other than the caller's own."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.conf import settings as django_settings
from django.urls import URLResolver, get_resolver
from django.utils import timezone
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from accounts import services, tokens
from accounts.authentication import Access
from accounts.errors import ReauthRequired
from accounts.models import AccountEvent, Session, User
from accounts.permissions import RecentPassword, sensitive
from orgs.policy import SecondFactor
from tests.conftest import TenantClient, session_id_of

pytestmark = pytest.mark.django_db

PASSWORD = "a long passphrase only Bob knows"
REAUTH_REQUIRED = {"detail": "Confirm your password.", "code": "reauth_required"}
JUST_TOO_OLD = timedelta(minutes=5, seconds=1)


@pytest.fixture
def bob() -> User:
    return User.objects.create_user("bob@example.com", PASSWORD)


def ago(delta: timedelta) -> datetime:
    return timezone.now().replace(microsecond=0) - delta


def client_with(access_token: str) -> TenantClient:
    client = TenantClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
    return client


def confirmed(access_token: str) -> str:
    response = client_with(access_token).post(
        "/reauth", {"password": PASSWORD}, format="json"
    )
    assert response.status_code == 200, response.json()
    return str(response.json()["access_token"])


def refreshes(issued: services.Issued) -> bool:
    body = {"refresh_token": issued.refresh_token}
    return TenantClient().post("/token/refresh", body).status_code == 200


def open_count(user: User) -> int:
    return len(services.open_sessions(user.pk))


def end_everywhere(access_token: str):
    return client_with(access_token).post("/logout/all")


def end(access_token: str, session_id: uuid.UUID):
    return client_with(access_token).delete(f"/me/sessions/{session_id}")


# The rule itself


CLAIMS = tokens.Claims(7, uuid.uuid4(), 1_800_000_000, "password")


def no_factor(claims: tokens.Claims) -> Access:
    return Access(claims, None, SecondFactor.NOT_ENROLLED)


AT_LOGIN = datetime.fromtimestamp(1_800_000_000, tz=UTC)


@pytest.mark.parametrize(
    ("seconds", "recent"), [(0, True), (299, True), (300, True), (301, False)]
)
def test_a_password_login_counts_for_five_minutes(seconds, recent):
    now = AT_LOGIN + timedelta(seconds=seconds)

    assert services.password_is_recent(no_factor(CLAIMS), now) is recent


def test_a_confirmation_counts_for_five_minutes_however_old_the_login():
    claims = tokens.Claims(7, uuid.uuid4(), 1_800_000_000, "password", 1_800_003_600)
    confirmed_at = AT_LOGIN + timedelta(hours=1)

    assert services.password_is_recent(
        no_factor(claims), confirmed_at + timedelta(seconds=300)
    )
    assert not services.password_is_recent(
        no_factor(claims), confirmed_at + timedelta(seconds=301)
    )


def test_a_token_from_a_refresh_never_counts_even_at_the_login_second():
    refreshed = tokens.Claims(7, uuid.uuid4(), 1_800_000_000, "refresh")

    assert not services.password_is_recent(no_factor(refreshed), AT_LOGIN)


# POST /logout/all


def test_logout_all_within_five_minutes_of_a_login_ends_every_session(bob):
    phone = services.start_session(bob)
    laptop = services.start_session(bob, now=ago(timedelta(minutes=4)))

    response = end_everywhere(laptop.access_token)

    assert response.status_code == 204
    assert open_count(bob) == 0
    assert not refreshes(phone)


def test_logout_all_with_a_login_five_minutes_and_a_second_old_is_403(bob):
    phone = services.start_session(bob)
    laptop = services.start_session(bob, now=ago(JUST_TOO_OLD))

    response = end_everywhere(laptop.access_token)

    assert response.status_code == 403
    assert response.json() == REAUTH_REQUIRED
    assert open_count(bob) == 2
    assert refreshes(phone)
    assert not AccountEvent.objects.filter(user=bob, action="logout").exists()


def test_after_reauth_logout_all_works(bob):
    laptop = services.start_session(bob, now=ago(JUST_TOO_OLD))

    response = end_everywhere(confirmed(laptop.access_token))

    assert response.status_code == 204
    assert open_count(bob) == 0


def test_a_token_from_a_refresh_a_minute_after_the_login_cannot_log_out_everywhere(
    bob,
):
    login_at = ago(timedelta(minutes=2))
    first = services.start_session(bob, now=login_at)
    later = services.refresh(first.refresh_token, now=login_at + timedelta(minutes=1))

    response = end_everywhere(later.access_token)

    assert response.status_code == 403
    assert response.json() == REAUTH_REQUIRED
    assert tokens.verify(later.access_token).auth_time == int(login_at.timestamp())
    assert open_count(bob) == 1


def test_a_refresh_right_after_reauth_asks_for_the_password_again(bob):
    first = services.start_session(bob, now=ago(timedelta(minutes=10)))
    recent = confirmed(first.access_token)
    later = services.refresh(first.refresh_token)

    assert end_everywhere(later.access_token).status_code == 403
    assert end_everywhere(recent).status_code == 204


def test_a_confirmation_five_minutes_and_a_second_old_is_403(bob):
    first = services.start_session(bob, now=ago(timedelta(minutes=10)))
    old = services.reauth(
        bob, tokens.verify(first.access_token), PASSWORD, now=ago(JUST_TOO_OLD)
    )

    response = end_everywhere(old.access_token)

    assert response.status_code == 403
    assert response.json() == REAUTH_REQUIRED


def test_without_a_token_logout_all_is_401_before_any_password_check(bob):
    response = TenantClient().post("/logout/all")

    assert response.status_code == 401


# DELETE /me/sessions/<id> of another session


def test_ending_another_session_within_five_minutes_of_a_login_works(bob):
    thief = services.start_session(bob)
    fresh = services.start_session(bob, now=ago(timedelta(minutes=4)))

    response = end(fresh.access_token, session_id_of(thief.access_token))

    assert response.status_code == 204
    assert not refreshes(thief)


def test_ending_another_session_with_an_old_login_is_403_and_ends_nothing(bob):
    phone = services.start_session(bob)
    laptop = services.start_session(bob, now=ago(JUST_TOO_OLD))

    response = end(laptop.access_token, session_id_of(phone.access_token))

    assert response.status_code == 403
    assert response.json() == REAUTH_REQUIRED
    assert refreshes(phone)
    assert not AccountEvent.objects.filter(user=bob, action="logout").exists()


def test_after_reauth_another_session_can_be_ended(bob):
    phone = services.start_session(bob)
    laptop = services.start_session(bob, now=ago(JUST_TOO_OLD))

    response = end(confirmed(laptop.access_token), session_id_of(phone.access_token))

    assert response.status_code == 204
    assert not refreshes(phone)


def test_a_thiefs_refreshed_token_cannot_end_the_owners_new_login(bob):
    """The gap "Logout and session list" left: now closed."""
    stolen = services.start_session(bob, now=ago(timedelta(minutes=2)))
    thief = services.refresh(stolen.refresh_token)
    owner = services.start_session(bob)

    response = end(thief.access_token, session_id_of(owner.access_token))

    assert response.status_code == 403
    assert response.json() == REAUTH_REQUIRED
    assert refreshes(owner)
    # The owner's fresh login ends the thief's session.
    assert end(owner.access_token, session_id_of(thief.access_token)).status_code == 204
    assert client_with(thief.access_token).get("/me/sessions").status_code == 401


def test_without_a_recent_password_any_other_id_is_403_before_the_lookup(bob):
    alice = User.objects.create_user("alice@example.com")
    theirs = services.start_session(alice)
    old = services.start_session(bob, now=ago(JUST_TOO_OLD))

    unknown = end(old.access_token, uuid.uuid4())
    someone_elses = end(old.access_token, session_id_of(theirs.access_token))

    assert (unknown.status_code, unknown.json()) == (403, REAUTH_REQUIRED)
    assert (someone_elses.status_code, someone_elses.json()) == (403, REAUTH_REQUIRED)


def test_with_a_recent_password_the_404_of_another_id_is_unchanged(bob):
    alice = User.objects.create_user("alice@example.com")
    theirs = services.start_session(alice)
    fresh = services.start_session(bob)
    ended = services.start_session(bob)
    Session.objects.filter(pk=session_id_of(ended.access_token)).update(
        revoked_at=timezone.now()
    )

    for session_id in (
        uuid.uuid4(),
        session_id_of(theirs.access_token),
        session_id_of(ended.access_token),
    ):
        response = end(fresh.access_token, session_id)
        assert (response.status_code, response.json()) == (
            404,
            {"detail": "Not found."},
        )
    assert refreshes(theirs)


# What stays as it was


@pytest.mark.parametrize("method", ["get", "head", "put", "patch"])
def test_another_method_on_another_session_is_still_405(bob, method):
    phone = services.start_session(bob)
    old = services.start_session(bob, now=ago(JUST_TOO_OLD))

    client = client_with(old.access_token)
    response = getattr(client, method)(
        f"/me/sessions/{session_id_of(phone.access_token)}"
    )

    assert response.status_code == 405


def test_an_old_login_can_still_end_its_own_session(bob):
    old = services.start_session(bob, now=ago(JUST_TOO_OLD))

    response = end(old.access_token, session_id_of(old.access_token))

    assert response.status_code == 204
    assert open_count(bob) == 0


def test_a_refreshed_token_can_still_end_its_own_session(bob):
    first = services.start_session(bob, now=ago(timedelta(minutes=2)))
    later = services.refresh(first.refresh_token)

    response = end(later.access_token, session_id_of(later.access_token))

    assert response.status_code == 204
    assert open_count(bob) == 0


def test_an_old_login_and_a_refreshed_token_can_still_log_out(bob):
    old = services.start_session(bob, now=ago(JUST_TOO_OLD))
    first = services.start_session(bob, now=ago(timedelta(minutes=2)))
    later = services.refresh(first.refresh_token)

    assert client_with(old.access_token).post("/logout").status_code == 204
    assert client_with(later.access_token).post("/logout").status_code == 204
    assert open_count(bob) == 0


def test_an_old_login_can_still_list_its_sessions(bob):
    old = services.start_session(bob, now=ago(JUST_TOO_OLD))

    assert client_with(old.access_token).get("/me/sessions").status_code == 200


# Where it is placed


def views_of(urlconf: str) -> list[type[APIView]]:
    found: list[type[APIView]] = []

    def walk(patterns) -> None:
        for entry in patterns:
            if isinstance(entry, URLResolver):
                walk(entry.url_patterns)
            elif hasattr(entry.callback, "cls"):
                found.append(entry.callback.cls)

    walk(get_resolver(urlconf).url_patterns)
    return found


def test_every_view_that_needs_it_lists_it_last_after_the_defaults():
    """What sensitive() builds: a later view that writes its own list cannot drop
    IsAuthenticated or IsMember, or put RecentPassword before a role check."""
    users = []
    for urlconf in (
        django_settings.PUBLIC_SCHEMA_URLCONF,
        django_settings.ROOT_URLCONF,
    ):
        for view in views_of(urlconf):
            classes = list(view.permission_classes)
            if RecentPassword in classes:
                users.append(view.__name__)
                assert classes[-1] is RecentPassword, view
                defaults = api_settings.DEFAULT_PERMISSION_CLASSES
                assert classes[: len(defaults)] == list(defaults), view
    assert users == ["LogoutAllView", "MyMfaView", "MyRecoveryCodesView"]


def test_listed_alone_without_a_token_it_still_answers_401(db):
    class Bare(APIView):
        permission_classes = [RecentPassword]

        def post(self, request):
            return Response(status=204)

    response = Bare.as_view()(APIRequestFactory().post("/bare"))

    assert response.status_code == 401


def test_a_role_that_may_not_act_gets_its_own_403_before_the_password_is_asked(bob):
    class NoRole(BasePermission):
        message = "Your role may not do this."

        def has_permission(self, request, view) -> bool:
            return False

    class Guarded(APIView):
        permission_classes = sensitive(NoRole)

        def post(self, request):
            return Response(status=204)

    old = services.start_session(bob, now=ago(timedelta(minutes=6)))
    request = APIRequestFactory().post(
        "/guarded", HTTP_AUTHORIZATION=f"Bearer {old.access_token}"
    )

    response = Guarded.as_view()(request)

    assert response.status_code == 403
    assert response.data == {"detail": "Your role may not do this."}


def test_a_service_checks_a_need_known_after_a_lookup_with_the_same_rule():
    login = tokens.Claims(
        1, uuid.uuid4(), tokens.epoch_seconds(timezone.now()), "password"
    )
    refreshed = tokens.Claims(1, login.session_id, login.auth_time, "refresh")

    services.require_recent_password(no_factor(login))
    with pytest.raises(ReauthRequired):
        services.require_recent_password(no_factor(refreshed))
