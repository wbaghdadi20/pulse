"""Two organizations side by side, each in its own schema (docs/adr/0026)."""

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import ProgrammingError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory

from accounts import tokens
from accounts.authentication import Access, JWTAuthentication
from accounts.models import User
from core import views
from monitors import locks, retention, services, tasks
from monitors.models import Check, CheckDay, CheckHour, Monitor, MonitorTeamPeriod
from orgs import middleware
from orgs.models import Membership, Organization
from orgs.permissions import IsMember
from orgs.policy import SecondFactor
from orgs.template import _compose
from orgs.tenancy import current_schema, in_each_organization
from tests.conftest import (
    MONITOR_PAYLOAD,
    Published,
    TenantClient,
    another_checked_lately,
    client_for,
    create_monitor,
    default_owner,
    mark_deleted,
    mark_restored,
    membership_of,
    schema_of,
    token_for,
    use_public,
)

pytestmark = pytest.mark.django_db


def member_of(org: Organization, email: str) -> Membership:
    return membership_of(User.objects.create_user(email), org)


@pytest.fixture
def alice(acme) -> Membership:
    return member_of(acme, "alice@example.com")


@pytest.fixture
def gina(globex) -> Membership:
    return member_of(globex, "gina@example.com")


def client_of(membership: Membership, slug: str) -> Any:
    """A client with this member's token, for the organization with this slug."""
    assert membership.user is not None
    return client_for(membership.user, slug)


# Requests


def test_each_organization_lists_and_creates_its_own_monitors(alice, gina):
    acme_api, globex_api = client_of(alice, "acme"), client_of(gina, "globex")

    made = acme_api.post(
        "/t/acme/monitors/", {**MONITOR_PAYLOAD, "name": "web"}, "json"
    )
    globex_api.post("/t/globex/monitors/", {**MONITOR_PAYLOAD, "name": "api"}, "json")

    assert made.status_code == 201
    assert [m["name"] for m in acme_api.get("/t/acme/monitors/").json()["results"]] == [
        "web"
    ]
    assert [
        m["name"] for m in globex_api.get("/t/globex/monitors/").json()["results"]
    ] == ["api"]


def test_the_same_id_in_two_organizations_is_two_monitors(alice, globex, gina):
    # Explicit ids: sequences are per schema and not rolled back between tests.
    create_monitor(alice, id=1000, name="web")
    with globex:
        create_monitor(gina, id=1000, name="api")

    assert (
        client_of(alice, "acme").get("/t/acme/monitors/1000/").json()["name"] == "web"
    )
    assert (
        client_of(gina, "globex").get("/t/globex/monitors/1000/").json()["name"]
        == "api"
    )


def test_a_member_of_another_organization_gets_404(gina):
    assert client_of(gina, "acme").get("/t/acme/monitors/").status_code == 404


def test_another_organization_can_use_the_same_name(monitor, globex):
    with globex:
        create_monitor(None)
        assert Monitor.objects.filter(name=MONITOR_PAYLOAD["name"]).count() == 1
    assert Monitor.objects.filter(name=MONITOR_PAYLOAD["name"]).count() == 1


def test_no_token_gets_401(db):
    assert TenantClient("acme").get("/t/acme/monitors/").status_code == 401


def test_an_unknown_slug_gets_404_whatever_the_token(alice):
    assert client_of(alice, "nope").get("/t/nope/monitors/").status_code == 404


def test_an_unknown_slug_gets_404_even_without_a_token(db):
    assert APIClient().get("/t/nope/monitors/").status_code == 404


def test_an_unknown_slug_is_not_remembered(api, django_assert_num_queries):
    """Asked for again, it is looked up again: unknown slugs cannot fill memory."""
    for _ in range(2):
        with django_assert_num_queries(2):  # SET public, the lookup
            assert api.get("/t/nope/monitors/").status_code == 404


def membership_seen(user: User, schema: str) -> tuple[Any, Any]:
    """(request.user, the membership in request.auth) as the authentication leaves
    them."""
    request = APIRequestFactory().get(
        "/", HTTP_AUTHORIZATION=f"Bearer {token_for(user)}"
    )
    request.tenant_schema = schema  # type: ignore[attr-defined]
    seen = JWTAuthentication().authenticate(Request(request))
    return (seen[0], seen[1].membership) if seen else (None, None)


def access(membership: Membership) -> Access:
    """request.auth for this member: only the membership is read here."""
    claims = tokens.Claims(0, uuid.uuid4(), 0, "password")
    return Access(claims, membership, SecondFactor.NOT_ENROLLED)


def test_a_member_of_both_organizations_is_in_each_with_that_ones_membership(
    alice, globex
):
    assert alice.user
    in_globex = membership_of(alice.user, globex)
    client = client_for(alice.user)

    assert client.get("/t/acme/monitors/").status_code == 200
    assert client.get("/t/globex/monitors/").status_code == 200
    assert membership_seen(alice.user, schema_of("acme")) == (alice.user, alice)
    assert membership_seen(alice.user, schema_of("globex")) == (alice.user, in_globex)


def test_ismember_refuses_a_membership_of_another_organization(gina):
    request = Request(APIRequestFactory().get("/"))
    request._request.tenant_schema = schema_of("acme")  # type: ignore[attr-defined]
    request.user, request.auth = gina.user, access(gina)

    with pytest.raises(NotFound):
        IsMember().has_permission(request, view=None)  # type: ignore[arg-type]


def test_ismember_lets_a_member_of_this_organization_in(alice):
    request = Request(APIRequestFactory().get("/"))
    request._request.tenant_schema = schema_of("acme")  # type: ignore[attr-defined]
    request.user, request.auth = alice.user, access(alice)

    assert IsMember().has_permission(request, view=None)  # type: ignore[arg-type]


def test_a_membership_whose_account_is_gone_lets_nobody_in(alice):
    """The token's user must be the membership's: SET_NULL leaves no way in."""
    client = client_of(alice, "acme")
    assert alice.user
    alice.user.delete()

    assert client.get("/t/acme/monitors/").status_code == 401
    alice.refresh_from_db()
    assert alice.user_id is None


def test_after_a_request_to_another_organization_the_connection_is_back(alice, gina):
    client_of(gina, "globex").get("/t/globex/monitors/")

    assert current_schema() == schema_of("acme")


def test_a_public_path_runs_in_public_and_the_connection_comes_back(db, monkeypatch):
    seen: list[str] = []
    real = views.HealthView.get

    def get(self, request):
        seen.append(current_schema())
        return real(self, request)

    monkeypatch.setattr(views.HealthView, "get", get)
    APIClient().get("/health")

    assert seen == ["public"]
    assert current_schema() == schema_of("acme")


# The statements of the load test's requests, but the one that enters the organization:
# the token's user, then COUNT, the page, its tags and the alert routes, or the monitor,
# the aggregate, whether an hour waits for its estimate and coverage (over 30 days also
# how far the roll-up got).
# Nothing is rolled up here, as in the load test.
LOAD_TEST_REQUESTS = [
    pytest.param("/t/acme/monitors/", True, 5, id="monitor list"),
    pytest.param("/t/acme/monitors/{pk}/uptime/", True, 5, id="uptime, 7 days"),
    pytest.param(
        "/t/acme/monitors/{pk}/uptime/?days=30", True, 6, id="uptime, 30 days"
    ),
    pytest.param("/t/acme/status", False, 0, id="cached status page"),
]


@pytest.mark.parametrize(("path", "logged_in", "before_tenants"), LOAD_TEST_REQUESTS)
def test_a_request_takes_the_search_path_more_than_before_tenants_or_nothing(
    alice, path, logged_in, before_tenants
):
    """With the slug known: the statements of before, after one SET search_path that
    enters acme when the request reaches the database at all (docs/adr/0026)."""
    monitor = create_monitor(alice, name="a", is_public=True)
    client = client_of(alice, "acme") if logged_in else APIClient()
    url = path.format(pk=monitor.pk)
    client.get(url)  # the slug is now known to the process, the status page cached

    with CaptureQueriesContext(connection) as queries:
        assert client.get(url).status_code == 200

    statements = [query["sql"] for query in queries.captured_queries]
    entered = 1 if before_tenants else 0  # nothing asks the database, nothing to enter
    entering = f'SET search_path = "{schema_of("acme")}","public"'
    assert statements[:entered] == [entering] * entered
    assert not [sql for sql in statements[entered:] if sql.startswith("SET")]
    assert len(statements) == before_tenants + entered


@pytest.fixture
def acme_forgotten() -> Any:
    """The middleware has not yet seen acme; it is known again afterwards, pass or fail."""
    middleware.forget_for_tests(keep=["globex"])
    yield
    middleware.tenant_for("acme")


def test_the_first_request_to_a_slug_looks_it_up_and_the_next_ones_do_not(
    alice, acme_forgotten, django_assert_num_queries
):
    create_monitor(alice)
    client = client_of(alice, "acme")

    # SET public and the slug's lookup, then the six of every request.
    with django_assert_num_queries(8):
        client.get("/t/acme/monitors/")
    with django_assert_num_queries(6):
        client.get("/t/acme/monitors/")


def test_a_slug_is_read_again_once_its_entry_is_too_old(
    alice, monkeypatch, django_assert_num_queries
):
    """However long a process runs, it routes a slug on what it read at most
    SLUG_CACHE_SECONDS ago (docs/adr/0033)."""
    # A round number: (t + 300) - t is not 300 for every float t.
    now = 1_000_000.0
    monkeypatch.setattr(middleware, "clock", lambda: now)
    middleware.refresh_for_tests(["acme"])
    create_monitor(alice)
    client = client_of(alice, "acme")

    monkeypatch.setattr(
        middleware, "clock", lambda: now + middleware.SLUG_CACHE_SECONDS - 0.001
    )
    with django_assert_num_queries(6):
        client.get("/t/acme/monitors/")
    monkeypatch.setattr(
        middleware, "clock", lambda: now + middleware.SLUG_CACHE_SECONDS
    )
    # SET public and the slug's lookup, then the six of every request.
    with django_assert_num_queries(8):
        client.get("/t/acme/monitors/")
    with django_assert_num_queries(6):
        client.get("/t/acme/monitors/")


def test_a_slug_is_kept_far_less_long_than_a_deleted_one_is_held():
    """A deleted organization's slug is given again a day after at the earliest."""
    assert 0 < middleware.SLUG_CACHE_SECONDS < 86_400


def test_the_entry_has_what_requests_and_their_lines_need(acme):
    entry = middleware.tenant_for("acme")

    assert entry is not None
    assert entry.schema_name == acme.schema_name
    assert (entry.served.public_id, entry.served.slug) == (str(acme.public_id), "acme")


def test_reading_a_slug_again_keeps_its_urlconf(acme, monkeypatch):
    """Django keeps a resolver for every URLconf object, for ever."""
    first = middleware.tenant_for("acme")
    now = middleware.clock()
    monkeypatch.setattr(
        middleware, "clock", lambda: now + 2 * middleware.SLUG_CACHE_SECONDS
    )

    again = middleware.tenant_for("acme")

    assert first is not None and again is not None and again is not first
    assert again.urlconf is first.urlconf


def test_paths_outside_t_ask_the_database_nothing(django_assert_num_queries):
    with django_assert_num_queries(0):
        assert APIClient().get("/health").status_code == 200


def test_a_slug_that_cannot_exist_is_not_even_looked_up(api, django_assert_num_queries):
    with django_assert_num_queries(0):
        assert api.get("/t/Not_A_Slug/monitors/").status_code == 404


def test_an_unknown_slug_gets_the_security_headers_too(api):
    response = api.get("/t/nope/monitors/")

    assert response.status_code == 404
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"


# Tasks


def test_a_task_queued_in_an_organization_runs_in_its_schema(
    globex, fake_check, redis_db
):
    with globex:
        monitor = create_monitor(None)
    use_public()

    tasks.run_check.apply(
        args=(monitor.pk,), headers={"_schema_name": globex.schema_name}
    )

    with globex:
        assert Check.objects.filter(monitor_id=monitor.pk).count() == 1


def test_a_task_without_an_organization_fails_instead_of_reading_another(
    fake_check, redis_db
):
    monitor = create_monitor()
    use_public()

    with pytest.raises(ProgrammingError, match='relation "monitors" does not exist'):
        tasks.run_check(monitor.pk)


def test_monitors_live_only_in_organization_schemas():
    use_public()

    with pytest.raises(ProgrammingError):
        Monitor.objects.count()


def run_checks(published: list[Published]) -> list[tuple[Any, Any]]:
    return sorted(
        (message.schema, message.args[0])
        for message in published
        if message.task == tasks.run_check.name
    )


@pytest.mark.starts_in_public
def test_the_tick_claims_due_monitors_in_every_organization(acme, globex, published):
    with acme:
        in_acme = create_monitor(name="a")
    with globex:
        in_globex = create_monitor(None, name="g")

    assert tasks.enqueue_due_checks() == 2
    assert run_checks(published) == [
        (acme.schema_name, in_acme.pk),
        (globex.schema_name, in_globex.pk),
    ]
    assert current_schema() == "public", "back where it started"


@pytest.mark.starts_in_public
def test_one_organization_failing_does_not_stop_the_tick_for_the_others(
    acme, globex, published, monkeypatch, caplog
):
    with acme:
        create_monitor(name="a")
    with globex:
        in_globex = create_monitor(None, name="g")
    real = services.claim_due_monitors

    def broken_in_acme():
        if current_schema() == schema_of("acme"):
            raise RuntimeError("acme's claim broke")
        return real()

    monkeypatch.setattr(services, "claim_due_monitors", broken_in_acme)

    with pytest.raises(RuntimeError, match="enqueue_due_checks failed in acme"):
        tasks.enqueue_due_checks()

    assert run_checks(published) == [(globex.schema_name, in_globex.pk)]
    assert "enqueue_due_checks failed in acme" in caplog.text


@pytest.fixture
def acme_monitors_locked() -> Iterator[None]:
    """Another connection holds acme's monitors table, as a migration's LOCK TABLE
    does, for up to 10 s."""
    taken, done = threading.Event(), threading.Event()

    def hold() -> None:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    f"LOCK TABLE {schema_of('acme')}.monitors IN ACCESS EXCLUSIVE MODE"
                )
                taken.set()
                done.wait(10)
        finally:
            connection.close()

    thread = threading.Thread(target=hold)
    thread.start()
    assert taken.wait(5)
    yield
    done.set()
    thread.join(10)


@pytest.mark.starts_in_public
def test_a_locked_organization_does_not_hold_up_the_tick_for_the_others(
    acme, globex, published, acme_monitors_locked
):
    with globex:
        in_globex = create_monitor(None, name="g")
    started = time.monotonic()

    with pytest.raises(
        RuntimeError, match=rf"enqueue_due_checks failed in acme \({acme.public_id}\)$"
    ):
        tasks.enqueue_due_checks()

    assert time.monotonic() - started < 5, "the lock timeout, not the 10 s lock"
    assert run_checks(published) == [(globex.schema_name, in_globex.pk)]


def test_a_tick_no_worker_started_in_time_expires_and_a_tick_has_a_limit():
    """Beat queues one every 10 s: one still queued after that only repeats the next."""
    tick: dict[str, Any] = settings.CELERY_BEAT_SCHEDULE["enqueue-due-checks"]

    assert tick["options"]["expires"] == tick["schedule"]
    assert tasks.enqueue_due_checks.time_limit == tasks.TICK_TIME_LIMIT_S == 60


@pytest.mark.starts_in_public
def test_the_roll_up_sums_and_prunes_in_every_organization(acme, globex, settings):
    now = timezone.now()
    two_hours_ago = now - timedelta(hours=2)
    kept_long_enough = now - timedelta(days=settings.PULSE_RAW_CHECK_DAYS + 1)
    for org in (acme, globex):
        with org:
            monitor = create_monitor(None)
            for checked_at in (two_hours_ago, kept_long_enough):
                Check.objects.create(
                    monitor=monitor,
                    checked_at=checked_at,
                    outcome="up",
                    status_code=200,
                    latency_ms=10,
                )

    tasks.roll_up_checks()

    for org in (acme, globex):
        with org:
            assert CheckHour.objects.filter(hour__gt=kept_long_enough).count() == 1
            assert list(Check.objects.values_list("checked_at", flat=True)) == [
                two_hours_ago
            ], f"the old check is pruned in {org.slug}"


@pytest.mark.starts_in_public
def test_a_deleted_organizations_raw_checks_wait_for_its_restore(acme, settings):
    """Nothing runs in it, so raw checks outlive PULSE_RAW_CHECK_DAYS, and the first
    roll-up after the restore sums them up before it removes them."""
    long_ago = timezone.now() - timedelta(days=settings.PULSE_RAW_CHECK_DAYS + 13)
    with acme:
        Check.objects.create(
            monitor=create_monitor(None),
            checked_at=long_ago,
            outcome="up",
            status_code=200,
            latency_ms=10,
        )

    mark_deleted(acme)
    tasks.roll_up_checks()

    with acme:
        assert (Check.objects.count(), CheckHour.objects.count()) == (1, 0)

    mark_restored(acme)
    with acme:
        another_checked_lately()
    tasks.roll_up_checks()

    with acme:
        assert not Check.objects.filter(checked_at=long_ago).exists()
        assert (Check.objects.count(), CheckHour.objects.count()) == (1, 2)


@pytest.mark.starts_in_public
def test_one_organization_failing_does_not_stop_the_roll_up_for_the_others(
    globex, monkeypatch
):
    real = retention.roll_up
    rolled_in: list[str] = []

    def roll_up():
        if current_schema() == schema_of("acme"):
            raise RuntimeError("acme broke")
        rolled_in.append(current_schema())
        return real()

    monkeypatch.setattr(retention, "roll_up", roll_up)

    with pytest.raises(RuntimeError, match="roll_up_checks failed in acme"):
        tasks.roll_up_checks()

    assert rolled_in == [globex.schema_name]


@pytest.fixture
def acme_check_hours_locked() -> Iterator[Callable[[], None]]:
    """Another connection holds acme's check_hours, as a migration's LOCK TABLE
    does, until the function it gives is called (at most 10 s)."""
    taken, done = threading.Event(), threading.Event()

    def hold() -> None:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    _compose(
                        "LOCK TABLE {}.check_hours IN ACCESS EXCLUSIVE MODE",
                        schema_of("acme"),
                    )
                )
                taken.set()
                done.wait(10)
        finally:
            connection.close()

    def release() -> None:
        done.set()
        thread.join(10)

    thread = threading.Thread(target=hold)
    thread.start()
    assert taken.wait(5)
    yield release
    release()


@pytest.mark.starts_in_public
def test_a_locked_organization_is_skipped_by_the_roll_up_and_caught_up_next_time(
    acme, globex, acme_check_hours_locked, caplog
):
    two_hours_ago = timezone.now() - timedelta(hours=2)
    for org in (acme, globex):
        with org:
            Check.objects.create(
                monitor=create_monitor(None),
                checked_at=two_hours_ago,
                outcome="up",
                status_code=200,
                latency_ms=10,
            )
    started = time.monotonic()

    tasks.roll_up_checks()

    assert time.monotonic() - started < 5, "the lock timeout, not the 10 s lock"
    with globex:
        assert CheckHour.objects.count() == 1
    (skipped,) = [r for r in caplog.records if "skipped" in r.getMessage()]
    assert skipped.levelname == "WARNING"
    assert skipped.getMessage() == (
        f"roll_up_checks skipped acme ({acme.public_id}): waited 1000 ms for a lock;"
        " the next run catches up"
    )
    assert getattr(skipped, "organization", None) == "acme"
    assert getattr(skipped, "organization_id", None) == str(acme.public_id)

    acme_check_hours_locked()
    tasks.roll_up_checks()

    with acme:
        assert CheckHour.objects.count() == 1


def test_the_roll_up_waits_a_second_for_a_lock():
    assert retention.ROLL_UP_LOCK_TIMEOUT_MS == 1000


def test_check_locks_are_per_organization(globex, fake_check, redis_db):
    monitor = create_monitor(id=1000)
    with globex:
        create_monitor(None, id=1000)
        theirs = tasks.lock_key(1000)
    locks.acquire(theirs, 60)

    tasks.run_check(monitor.pk)  # acme's monitor: globex's lock does not stop it

    assert theirs != tasks.lock_key(1000)
    assert Check.objects.filter(monitor=monitor).count() == 1


def test_cache_keys_are_per_organization(globex):
    cache.set("status:page", "acme's page")
    with globex:
        assert cache.get("status:page") is None
    assert cache.get("status:page") == "acme's page"


def test_production_keys_the_cache_by_schema_and_rate_limits_by_client_alone():
    """The tests run on a local cache built from this same configuration."""
    caches = settings.CACHES

    assert caches["default"]["KEY_FUNCTION"] == "django_tenants.cache.make_key"
    assert "KEY_FUNCTION" not in caches["ratelimit"]


# The catalog: what is in public, what is in each organization's schema.


def table_names(schema: str) -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = %s", [schema]
        )
        return {name for (name,) in cursor.fetchall()}


def test_public_holds_the_shared_tables_and_the_template_the_tenant_ones():
    assert table_names("public") == {
        "django_migrations",
        "django_content_type",
        "auth_permission",
        "auth_group",
        "auth_group_permissions",
        "users",
        "sessions",
        "refresh_tokens",
        "account_events",
        "recovery_proofs",
        "password_resets",
        "mfa_factors",
        "mfa_recovery_codes",
        "organizations",
        "memberships",
        "invites",
        "schema_releases",
        "operator_events",
        "outgoing_mail",
    }
    assert table_names("tenant_template") == {
        "django_migrations",
        "monitors",
        "alert_routes",
        "monitor_destinations",
        "monitor_tags",
        "route_tags",
        "tags",
        "checks",
        "check_hours",
        "check_days",
        "monitor_team_periods",
        "monitor_interval_periods",
        "folded_hours",
        "monitor_target_versions",
        "incidents",
        "incident_summaries",
        "purged_monitors",
        "alerts",
        "teams",
        "team_members",
        "team_target_versions",
        "api_keys",
        "audit_events",
        "destinations",
        "notifications",
        "deliveries",
        "delivery_attempts",
    }


def test_no_foreign_key_crosses_from_an_organization_into_public(acme, globex):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT ns.nspname, con.conname
            FROM pg_constraint con
            JOIN pg_namespace ns ON ns.oid = con.connamespace
            JOIN pg_class target ON target.oid = con.confrelid
            JOIN pg_namespace target_ns ON target_ns.oid = target.relnamespace
            WHERE con.contype = 'f' AND ns.nspname = ANY(%s)
              AND target_ns.nspname <> ns.nspname
            """,
            [["tenant_template", acme.schema_name, globex.schema_name]],
        )
        assert cursor.fetchall() == []


# The fixtures: their defaults are acme's, and never grant anything in globex.


def test_a_monitor_made_in_globex_needs_a_contact_named_by_the_test(globex):
    with (
        globex,
        pytest.raises(AssertionError, match=f"is acme's; in {schema_of('globex')}"),
    ):
        create_monitor()


def test_the_default_account_is_made_a_member_of_acme_only(globex):
    with (
        globex,
        pytest.raises(AssertionError, match=f"is acme's; in {schema_of('globex')}"),
    ):
        default_owner()
    assert not Membership.objects.filter(organization=globex).exists()


@pytest.mark.starts_in_public
def test_the_daily_roll_up_stores_each_organizations_days_in_its_own_schema(
    acme, globex
):
    """Ids repeat across schemas: acme has one monitor, globex three."""
    started = timezone.now() - timedelta(days=2)
    monitors: dict[str, set[int]] = {}
    for org, how_many in ((acme, 1), (globex, 3)):
        with org:
            created = [create_monitor(None, name=f"m{n}") for n in range(how_many)]
            ids = {monitor.pk for monitor in created}
            Monitor.objects.filter(pk__in=ids).update(created_at=started)
            MonitorTeamPeriod.objects.filter(monitor_id__in=ids).update(since=started)
            monitors[org.slug] = ids

    tasks.roll_up_checks()

    for org in (acme, globex):
        with org:
            stored = set(CheckDay.objects.values_list("monitor_id", flat=True))
            assert stored == monitors[org.slug], f"only its own in {org.slug}"


@pytest.mark.starts_in_public
@pytest.mark.parametrize(
    ("after", "order"),
    [
        ("none", ["acme", "globex"]),
        ("acme", ["globex", "acme"]),
        ("globex", ["acme", "globex"]),
        ("gone since", ["acme", "globex"]),
    ],
)
def test_the_organizations_can_start_after_one_and_go_round(acme, globex, after, order):
    schemas = {"acme": acme.schema_name, "globex": globex.schema_name}
    start = None if after == "none" else schemas.get(after, "org_0")

    ran = in_each_organization("a job", current_schema, after=start)

    assert ran == [schemas[name] for name in order]
