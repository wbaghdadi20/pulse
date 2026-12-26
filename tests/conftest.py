"""Shared fixtures for the whole test suite.

pytest-django does the heavy lifting: it creates a separate `test_<db>` database
once per run, and wraps every test marked `django_db` in a transaction that is
rolled back afterwards, so each test starts from empty tables.

Every test database also holds the template schema and two organizations, acme and
globex, created once and committed; their schemas are named after their ids, so
tests read them with schema_of(). A test that uses the database runs inside acme's
schema, and its clients call /t/acme/... (docs/adr/0026). A test of the tick, the
roll-up or migrate_all is marked `starts_in_public`: a worker and manage.py start
there.
"""

import fcntl
import ipaddress
import logging
import os
import socket
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from urllib.parse import urlsplit

import celery
import httpx
import jwt
import psycopg
import pyotp  # noqa: TID251
import pytest
import redis
from cryptography.fernet import Fernet
from django.apps import apps
from django.conf import settings as django_settings
from django.core.cache import caches
from django.core.management.color import no_style
from django.db import connection, models
from django.db.models.functions import Now
from django.test.utils import setup_databases, teardown_databases
from django.urls import Resolver404, resolve
from django.utils import timezone
from django_tenants.signals import schema_pre_migration
from django_tenants.utils import schema_context  # noqa: TID251
from hypothesis import settings as hypothesis_settings
from psycopg import sql
from rest_framework.test import APIClient
from tenant_schemas_celery.task import _shared_storage as tenant_cache

from accounts import services as accounts
from accounts.models import MfaFactor, User
from apikeys import keys
from apikeys.models import ApiKey
from core import encryption, own_services, ratelimit, redis_guard, ssrf
from core.middleware import forget_request_id
from monitors import clients, progress, status_page
from monitors.models import Check, Monitor
from monitors.verdict import Observation
from notifications.models import Destination, DestinationType, Scope
from notifications.secrets import seal_credentials
from orgs import invites, lookup, middleware, purge, releases, schemas, template
from orgs import services as orgs
from orgs.models import DeleteReason, Membership, Organization
from orgs.tenancy import PUBLIC_SCHEMA, current_schema, in_organization, in_public
from teams.models import Team, TeamMember, TeamRole
from tests import loopback
from tests.after_commit_guard import after_commit_guard  # noqa: F401  (autouse)
from tests.redis_valve import RedisValve
from tests.written_log import Written

# Property tests: a fast everyday profile, a thorough one for CI.
# Select with HYPOTHESIS_PROFILE=ci pytest
# No deadline in CI: a shared runner can stall one example past 200 ms. print_blob:
# CI keeps no example database, so the failure prints what reproduces it.
hypothesis_settings.register_profile(
    "ci", max_examples=2000, deadline=None, print_blob=True
)
hypothesis_settings.register_profile("dev", max_examples=500)
hypothesis_settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))


REDIS_TURN = Path(tempfile.gettempdir()) / "pulse-tests-redis.lock"

MONITOR_PAYLOAD = {
    "name": "backend",
    "url": "http://target:8000/health",
    "timeout_s": 5,
    "interval_s": 30,
    "team_id": None,
}
# Two URLs of one host whose SHA-256s begin with the same 8 hex characters (3cf7e7c7).
SAME_SHORT_SHA256 = (
    "https://hooks.example.com/x?token=t122609",
    "https://hooks.example.com/x?token=t142142",
)
OWNER_EMAIL = "owner@example.com"
PUBLIC_SINCE = datetime(2000, 1, 1, tzinfo=UTC)
TENANT_SLUGS = ("acme", "globex")
# Each kept organization's schema in this process's test database.
_schemas: dict[str, str] = {}


def postgres_schema() -> str:
    """The schema Postgres itself resolves names in, not django-tenants' record of it."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT (current_schemas(false))[1]")
        schema: str = cursor.fetchone()[0]
    return schema


def schema_of(slug: str) -> str:
    """acme's or globex's schema: org_ and an id that depends on the database."""
    return _schemas[slug]


@pytest.fixture(scope="session")
def django_db_modify_db_settings(django_db_modify_db_settings_parallel_suffix) -> None:
    """pytest-django's, then: a kept test database that an interrupted run left
    inconsistent is put right before pytest-django migrates it."""
    repair_kept_test_database()


def repair_kept_test_database() -> None:
    """Between runs a test database holds public, the template, acme and globex, and
    no account. A committing test cut short can leave more: an organization whose
    schema is gone (migrating it fails), or one with its schema and its owner and the
    owner's sessions. All of it goes, through a connection of its own: Django's is not
    on the test database yet."""
    db = connection.settings_dict
    name = connection.creation._get_test_db_name()  # type: ignore[attr-defined]
    assert name.startswith("test_"), name
    try:
        conn = psycopg.connect(
            dbname=name,
            user=db["USER"],
            password=db["PASSWORD"],
            host=db["HOST"],
            port=db["PORT"],
            autocommit=True,
        )
    except psycopg.OperationalError:
        return  # not created yet
    with conn:
        if conn.execute("SELECT to_regclass('public.organizations')").fetchone() == (
            None,
        ):
            return
        keep = [
            "public",
            *(
                schema
                for (schema,) in conn.execute(
                    "SELECT schema_name FROM organizations WHERE slug = ANY(%s)",
                    [list(TENANT_SLUGS)],
                ).fetchall()
            ),
        ]
        for (schema,) in conn.execute(
            "SELECT nspname FROM pg_namespace WHERE nspname LIKE 'org\\_%%'"
            " AND nspname <> ALL(%s)",
            [keep],
        ).fetchall():
            conn.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )
        conn.execute("DELETE FROM memberships")
        # Before the users they reference; operator events too, which committed
        # signups and recovery proofs leave. Kept from before the migration that
        # made them, the tables may not exist.
        for table in (
            "refresh_tokens",
            "sessions",
            "account_events",
            "invites",
            "operator_events",
        ):
            if conn.execute(
                "SELECT to_regclass(%s)", [f"public.{table}"]
            ).fetchone() != (None,):
                conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
        conn.execute("DELETE FROM users")
        conn.execute(
            "DELETE FROM organizations o WHERE o.schema_name <> ALL(%(keep)s)"
            " OR o.schema_name NOT IN (SELECT nspname FROM pg_namespace)",
            {"keep": keep},
        )


def on_test_database() -> bool:
    return str(connection.settings_dict["NAME"]).startswith("test_")


@pytest.fixture(scope="session")
def django_db_setup(
    django_db_setup, django_db_blocker, django_db_keepdb, django_db_createdb
) -> Iterator[None]:
    """The template and both organizations, once per test database. Outside any
    test's transaction: they are committed, and kept by --reuse-db.

    pytest-django sets up a test database only for tests marked to use one. The
    fixtures that commit write without that mark, so the test database is set up
    here when nothing else did: never the development one.
    """
    created = None
    with django_db_blocker.unblock():
        if not on_test_database():
            created = setup_databases(
                verbosity=0,
                interactive=False,
                aliases=dict.fromkeys(["default"]),
                serialized_aliases=set(),
                keepdb=django_db_keepdb and not django_db_createdb,
            )
        assert on_test_database(), connection.settings_dict["NAME"]
        if not template.template_is_current():
            template.migrate_template()
        for slug in TENANT_SLUGS:
            if not lookup.slug_is_held(slug):
                orgs.create_organization(slug.title(), slug, by="test")
            _schemas[slug] = organization(slug).schema_name
            # Known to this process from the start, so no test's queries depend on
            # whether an earlier test already asked for the slug.
            middleware.tenant_for(slug)
        # The test database is built without migrate_all, which writes these.
        for schema in ["public", template.TEMPLATE_SCHEMA, *_schemas.values()]:
            releases.finished(schema)
    yield
    if created is not None and not django_db_keepdb:
        with django_db_blocker.unblock():
            teardown_databases(created, verbosity=0)


def organization(slug: str) -> Organization:
    org = Organization.objects.get(slug=slug)
    assert isinstance(org, Organization)
    return org


@pytest.fixture
def acme(db) -> Organization:
    """The organization every database test runs in (see in_tenant)."""
    return organization("acme")


@pytest.fixture
def globex(db) -> Organization:
    """The other organization, not entered: `with globex:` to work in its schema."""
    return organization("globex")


def uses_database(request: pytest.FixtureRequest) -> bool:
    names = request.fixturenames
    return (
        "django_db" in request.keywords or "db" in names or "transactional_db" in names
    )


@pytest.fixture(autouse=True)
def in_tenant(request: pytest.FixtureRequest) -> Iterator[None]:
    """Every test that touches the database runs inside acme's schema, unless it is
    marked `starts_in_public`."""
    if not uses_database(request):
        yield
        return
    if request.node.get_closest_marker("starts_in_public") is not None:
        # Not in_public(): from public it would not come back there after a test
        # that left the connection in another schema.
        with schema_context(PUBLIC_SCHEMA):  # noqa: TID251
            yield
        return
    with request.getfixturevalue("acme"):
        yield


@pytest.fixture(autouse=True)
def forget_organizations() -> Iterator[None]:
    """Organizations made in a test go with its transaction; so must the middleware's
    memory of their slugs. acme and globex stay, as if just read: a test late in a
    long run counts the same queries as an early one."""
    middleware.refresh_for_tests(TENANT_SLUGS)
    yield
    middleware.forget_for_tests(keep=TENANT_SLUGS)


def schemas_without_a_row() -> set[str]:
    """Organization schemas that no row names: what a failed signup must not leave."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT nspname FROM pg_namespace WHERE nspname LIKE 'org\\_%%'"
            " EXCEPT SELECT schema_name FROM public.organizations"
        )
        return {schema for (schema,) in cursor.fetchall()}


def organization_row(name: str, slug: str) -> Organization:
    """A committed-looking row with no schema, as an interrupted signup could leave:
    its id taken first, as create_organization does."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT nextval(pg_get_serial_sequence('organizations', 'id'))")
        (organization_id,) = cursor.fetchone()
    (org,) = Organization.objects.bulk_create(
        [
            Organization(
                id=organization_id,
                name=name,
                slug=slug,
                schema_name=schemas.schema_name(organization_id),
            )
        ]
    )
    assert isinstance(org, Organization)
    return org


@pytest.fixture(autouse=True)
def forget_tenants_tasks_looked_up() -> Iterator[None]:
    """tenant-schemas-celery keeps each organization a task looked up for 60 s, in
    the process; one made in a test goes with its transaction."""
    yield
    tenant_cache.clear()


def use_public() -> None:
    """Leave the organization: what runs next sees public only."""
    connection.set_schema_to_public()  # type: ignore[attr-defined]  # noqa: TID251


def empty_tenant_tables() -> None:
    """TRUNCATE every tenant table in the schema the connection is in."""
    tables = [
        model._meta.db_table
        for app in django_settings.TENANT_APPS
        for model in apps.get_app_config(app).get_models()
    ]
    with connection.cursor() as cursor:
        for statement in connection.ops.sql_flush(
            no_style(), tables, allow_cascade=True
        ):
            cursor.execute(statement)


def shared_models() -> list[type[models.Model]]:
    """Every model with a table in public: those of the apps in SHARED_APPS, the
    many-to-many tables included."""
    return [
        model
        for config in apps.get_app_configs()
        if config.name in django_settings.SHARED_APPS
        for model in config.get_models(include_auto_created=True)
        if model._meta.managed and not model._meta.proxy
    ]


def rows_in_public() -> dict[type[models.Model], set[Any]]:
    with in_public():
        return {
            model: set(model._base_manager.values_list("pk", flat=True))
            for model in shared_models()
        }


def clean_public(before: dict[type[models.Model], set[Any]]) -> list[str]:
    """Delete the rows of public a test added; one line per table it changed."""
    changed = []
    after = rows_in_public()
    with in_public():
        for model, rows in after.items():
            added, removed = rows - before[model], before[model] - rows
            if added or removed:
                changed.append(f"{model._meta.db_table}: +{added} -{removed}")
            if added:
                model._base_manager.filter(pk__in=added).delete()
    return changed


@pytest.fixture
def committed(django_db_setup, django_db_blocker) -> Iterator[Organization]:
    """No test transaction, for a test that needs a second connection to see its rows.

    Runs in acme, and may write acme's tables only: they are emptied afterwards. A
    row the test left in any table of public is deleted, and the test fails; so it
    does if it removed one.
    """
    with django_db_blocker.unblock():
        assert on_test_database(), connection.settings_dict["NAME"]
        before = rows_in_public()
        org = organization("acme")
        with org:
            empty_tenant_tables()  # whatever an interrupted run left
            try:
                yield org
            finally:
                empty_tenant_tables()
        assert clean_public(before) == []


@pytest.fixture
def schemas_migrated() -> Iterator[list[str]]:
    """Each schema migrate_schemas starts on during the test, in order."""
    started: list[str] = []

    def note(schema_name: str, **kwargs: object) -> None:
        started.append(schema_name)

    schema_pre_migration.connect(note, weak=False)
    yield started
    schema_pre_migration.disconnect(note)


NEWER = ("monitors", "9999_from_a_newer_release")


@pytest.fixture
def template_ahead() -> None:
    """The template migrated by a newer release while this code still serves, as
    during a release or after a rollback (docs/adr/0041). Gone with the test's
    transaction."""
    with connection.cursor() as cursor:
        cursor.execute(
            template._compose(
                "INSERT INTO {}.django_migrations (app, name, applied)"
                " VALUES (%s, %s, now())",
                template.TEMPLATE_SCHEMA,
            ),
            list(NEWER),
        )


@pytest.fixture
def template_being_migrated(settings) -> Iterator[None]:
    """Another connection holds the template's lock, as migrate_template does. A
    clone gives up after 0.2 s here, not the 2 s of production."""
    settings.PULSE_SIGNUP_LOCK_TIMEOUT_MS = 200
    taken, done = threading.Event(), threading.Event()

    def hold() -> None:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", [template.TEMPLATE_LOCK])
                taken.set()
                done.wait(10)
                cursor.execute(
                    "SELECT pg_advisory_unlock(%s)", [template.TEMPLATE_LOCK]
                )
        finally:
            connection.close()

    thread = threading.Thread(target=hold)
    thread.start()
    assert taken.wait(5)
    yield
    done.set()
    thread.join(10)


@dataclass(frozen=True)
class Published:
    task: str
    args: tuple[Any, ...]
    headers: dict[str, Any]
    options: dict[str, Any]

    @property
    def schema(self) -> Any:
        """The _schema_name header: the schema the worker runs the task in."""
        return self.headers.get("_schema_name")


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[Published]:
    """Every message as it would reach the broker, headers included, instead of
    sending it: below tenant-schemas-celery's CeleryApp, which adds the schema."""
    sent: list[Published] = []

    def send_task(self, name, args=None, kwargs=None, **options):
        headers = options.pop("headers", None) or {}
        sent.append(Published(name, tuple(args or ()), dict(headers), options))

    monkeypatch.setattr(celery.Celery, "send_task", send_task)
    return sent


def as_the_worker(
    task: celery.Task[Any, Any],
    schema: str,
    *args: Any,
    time_limit: int | None = None,
    expires: datetime | None = None,
) -> Any:
    """Run one message for `schema` the way the worker does, not in place: with
    Redis, the message's headers arrive merged into the task's request. `time_limit`
    is the hard limit the message carries, as `apply_async(time_limit=...)` sets, and
    `expires` when it expires."""
    from celery.app.trace import build_tracer

    run = build_tracer(task.name, task, eager=False, app=task.app)
    task_id = str(uuid.uuid4())
    request: dict[str, Any] = {
        "id": task_id,
        "_schema_name": schema,
        "delivery_info": {},
    }
    if time_limit is not None:
        request["timelimit"] = (time_limit, None)
    if expires is not None:
        request["expires"] = expires.isoformat()
    return run(task_id, list(args), {}, request)


class TenantClient(APIClient):
    """DRF's test client for one organization. What it adds: a path the public
    URLconf does not know, /monitors/ say, is sent as /t/<slug>/monitors/. Paths
    under /t/ and public ones (/signup, /health) go as they are."""

    def __init__(self, slug: str = "acme", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.prefix = f"/t/{slug}"

    def request(self, **request: Any) -> Any:
        path = request["PATH_INFO"]
        if not path.startswith("/t/") and not is_public(path):
            request["PATH_INFO"] = self.prefix + path
        return super().request(**request)


def is_public(path: str) -> bool:
    try:
        resolve(path, urlconf=django_settings.PUBLIC_SCHEMA_URLCONF)
    except Resolver404:
        return False
    return True


def default_owner() -> User:
    """The account behind the `user` and `api` fixtures. No usable password. What it
    adds: inside an organization, the account is also its owner (a membership), so
    that organization's endpoints let it in."""
    existing = User.objects.filter(email=OWNER_EMAIL).first()
    user = existing or User.objects.create_user(OWNER_EMAIL)
    if in_organization():
        assert_in_acme("the default account")
        membership_of(user)
    return user


def assert_in_acme(what: str) -> None:
    """Defaults grant access in acme only: elsewhere a test that expects a 404 could
    pass because the fixture made the caller a member."""
    assert current_schema() == schema_of("acme"), (
        f"{what} is acme's; in {current_schema()} the test names its own member"
    )


def membership_of(
    user: User, org: Organization | None = None, role: Membership.Role | None = None
) -> Membership:
    """The user's membership in `org` that has not ended, by default the one the connection is in,
    created if there is none: with `role`, or else as the owner while the
    organization has none, and as a member after (one owner each)."""
    if org is None:
        assert in_organization(), "not inside an organization"
        org = Organization.objects.get(schema_name=current_schema())
    membership = Membership.objects.filter(
        user=user, organization=org, removed_at=None
    ).first()
    if membership is None:
        if role is None:
            has_owner = org.memberships.filter(role=Membership.Role.OWNER).exists()
            role = Membership.Role.MEMBER if has_owner else Membership.Role.OWNER
        membership = Membership.objects.create(user=user, organization=org, role=role)
    assert role in (None, membership.role), f"{user.email} is {membership.role}"
    return membership


def create_monitor(
    contact: Membership | None | Literal["default"] = "default", **fields: Any
) -> Monitor:
    """A saved monitor: MONITOR_PAYLOAD with `fields` on top, in no team unless they
    give one (`team=`). What it adds: unless the test says otherwise its contact is
    the default owner's membership, created if needed (None: nobody), and a public
    one has been public since PUBLIC_SINCE, before any incident a test opens. It
    skips the services' checks."""
    if contact == "default":
        assert_in_acme("the default contact")
        contact = membership_of(default_owner())
    values = {**MONITOR_PAYLOAD, **fields}
    if "team" in fields:
        del values["team_id"]
    if values.get("is_public"):
        values.setdefault("public_since", PUBLIC_SINCE)
    return Monitor.objects.create(contact=contact, **values)


def another_checked_lately(now: datetime | None = None) -> Check:
    """Another monitor's check in the newest hour that is over, as on a Pulse that
    runs: the roll-up's end is then current, and only checks past their keep go."""
    moment = (now or timezone.now()) - timedelta(minutes=5)
    return Check.objects.create(
        monitor=create_monitor(None, name="checked lately"),
        checked_at=moment.replace(minute=30) - timedelta(hours=1),
        outcome="up",
        status_code=200,
        latency_ms=100,
    )


def create_team(
    name: str = "ERP", people: dict[Membership, TeamRole] | None = None, **fields: Any
) -> Team:
    """A saved team, with `fields` and `people` in it in their roles. It skips the
    services' checks, as create_monitor does."""
    team = Team.objects.create(name=name, **fields)
    TeamMember.objects.bulk_create(
        TeamMember(team=team, membership=membership, role=role)
        for membership, role in (people or {}).items()
    )
    return team


def every_organization() -> list[Organization]:
    """Deleted ones too: the rules hold while an organization waits to be purged, and
    hold again when it is restored."""
    return list(Organization.objects.any_state().order_by("id"))


def active_memberships_by_organization() -> dict[Organization, set[int]]:
    return {
        org: set(
            Membership.objects.active()
            .filter(organization=org)
            .values_list("pk", flat=True)
        )
        for org in every_organization()
    }


def contact_problems() -> list[str]:
    """The rule, checked in every organization: each monitor's contact is empty or
    an active membership of that organization. One line per monitor that breaks it."""
    problems = []
    for org, valid in active_memberships_by_organization().items():
        with org:
            for pk, contact in Monitor.all_objects.values_list("pk", "contact_id"):
                if contact is not None and contact not in valid:
                    problems.append(f"{org.slug}: monitor {pk} -> membership {contact}")
    return problems


def team_member_problems() -> list[str]:
    """The same rule for the people of teams: each one's membership is an active
    membership of the team's organization. One line per team member that breaks it."""
    problems = []
    for org, valid in active_memberships_by_organization().items():
        with org:
            for team, membership in TeamMember.objects.values_list(
                "team_id", "membership_id"
            ):
                if membership not in valid:
                    problems.append(
                        f"{org.slug}: team {team} -> membership {membership}"
                    )
    return problems


def api_key_creator_problems() -> list[str]:
    """Each API key's creator is empty or a membership of the key's organization,
    active or not: a key outlives its creator. One line per key that breaks it."""
    problems = []
    for org in every_organization():
        ever = set(
            Membership.objects.filter(organization=org).values_list("pk", flat=True)
        )
        with org:
            for pk, creator in ApiKey.objects.values_list("pk", "created_by_id"):
                if creator is not None and creator not in ever:
                    problems.append(f"{org.slug}: key {pk} -> membership {creator}")
    return problems


def create_api_key(
    role: str = "admin", team: Team | None = None, **fields: Any
) -> tuple[ApiKey, str]:
    """A saved key of the organization the connection is in, or of `team`, and its
    secret. It skips the services' checks, as create_monitor does; its creator is
    the default owner unless `fields` names one."""
    secret = keys.generate()
    if "created_by" not in fields:
        assert_in_acme("the default creator")
        fields["created_by"] = membership_of(default_owner())
    fields.setdefault("created_at", timezone.now())
    key = ApiKey.objects.create(
        name=fields.pop("name", "deploy"),
        prefix=keys.prefix_of(secret),
        key_hash=keys.hash_of(secret),
        team=team,
        role=role,
        **fields,
    )
    return key, secret


def create_destination(
    name: str = "On-call",
    url: str = "https://hooks.example.com/T0/abc123",
    *,
    secret: str = "whsec_test",
    deleted: bool = False,
) -> Destination:
    """A saved webhook destination of the organization the connection is in,
    skipping the services' checks, as create_monitor does. `deleted`: restorable,
    for PULSE_GRACE_DAYS."""
    destination = Destination(
        scope=Scope.ORGANIZATION,
        name=name,
        type=DestinationType.WEBHOOK,
        config={"url": "https://hooks.example.com/…"},
        secret_created_at=timezone.now(),
    )
    seal_credentials(destination, {"url": url, "secret": secret})
    if deleted:
        destination.deleted_at = timezone.now()
        destination.purge_after = destination.deleted_at + timedelta(
            days=django_settings.PULSE_GRACE_DAYS
        )
    destination.save()
    return destination


def client_with_key(secret: str, slug: str = "acme") -> APIClient:
    """A client that sends this API key."""
    client = TenantClient(slug)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {secret}")
    return client


@pytest.fixture
def open_signup(settings) -> None:
    """PULSE_SIGNUP=open, as in development: POST /signup without an invitation
    creates an organization. Closed is the default and what most tests run."""
    settings.PULSE_SIGNUP = "open"


def mark_deleted(org: Organization) -> Organization:
    """The row as a deletion leaves it, without the service's checks or records."""
    now = timezone.now()
    Organization.objects.filter(pk=org.pk).update(
        deleted_at=now,
        purge_after=now + timedelta(days=django_settings.PULSE_GRACE_DAYS),
        delete_reason=DeleteReason.DELETED,
    )
    org.refresh_from_db()
    return org


def mark_past_grace(org: Organization) -> Organization:
    """Deleted, and its grace period over: due for the purge (ticket 48)."""
    long_ago = timezone.now() - timedelta(days=django_settings.PULSE_GRACE_DAYS + 1)
    Organization.objects.filter(pk=org.pk).update(
        deleted_at=long_ago,
        purge_after=long_ago + timedelta(days=django_settings.PULSE_GRACE_DAYS),
        delete_reason=DeleteReason.DELETED,
    )
    org.refresh_from_db()
    return org


def mark_purged(org: Organization, *, released: bool = False) -> Organization:
    """The row as the purge leaves it (ticket 48), its schema left where it is; with
    `released`, as the slug's release then leaves it."""
    mark_past_grace(org)
    now = timezone.now()
    hold = now + timedelta(days=90)
    values = {
        **purge.ORGANIZATION_CLEARED,
        "purged_at": now,
        "slug_held_until": max(org.slug_held_until or hold, hold),
    }
    if released:
        values |= {"slug": None, "slug_released_at": now, "slug_held_until": now}
    Organization.objects.filter(pk=org.pk).update(**values)
    org.refresh_from_db()
    return org


def mark_restored(org: Organization) -> Organization:
    Organization.objects.filter(pk=org.pk).update(
        deleted_at=None, purge_after=None, delete_reason=None, deleted_by=None
    )
    org.refresh_from_db()
    return org


def owner_problems() -> list[str]:
    """Every organization with a membership has exactly one owner, an active member.
    One line per organization that breaks it. One with no membership at all is
    unclaimed: its owner has not accepted the operator's invitation yet
    (docs/adr/0049), as the test database's acme and globex until a test adds one.
    A deleted one may have an ended owner instead: their account was deactivated."""
    problems = []
    for org in every_organization():
        memberships = Membership.objects.filter(organization=org)
        if not memberships.exists():
            continue
        owners = memberships.filter(role=Membership.Role.OWNER, removed_at=None)
        if org.deleted_at is not None and not owners.exists():
            owners = memberships.filter(role=Membership.Role.OWNER)
            if owners.count() == 1:
                continue
        if owners.count() != 1 or not owners.active().exists():
            emails = sorted(str(o.user.email if o.user else None) for o in owners)
            problems.append(f"{org.slug}: owners {emails}")
    return problems


# A test account's authenticator app: generated, not a real person's.
MFA_SECRET = pyotp.random_base32()
Factor = Literal["none", "enrolled", "proven"]


def enrol(user: User, secret: str = MFA_SECRET) -> MfaFactor:
    """A confirmed second factor for the account, as POST /me/mfa/confirm leaves it,
    without its recovery codes."""
    sealed = encryption.seal(secret.encode())
    return MfaFactor.objects.create(
        user=user,
        secret_ciphertext=sealed.token,
        key_id=sealed.key_id,
        # The database's clock, as the session's mfa_at it is compared with: a
        # session proven after this statement is proven.
        confirmed_at=Now(),
        created_at=timezone.now(),
    )


def totp(secret: str = MFA_SECRET, steps: int = 0) -> str:
    """The code the app shows now, or `steps` steps of 30 s from now."""
    return pyotp.TOTP(secret).at(timezone.now(), counter_offset=steps)


def token_for(
    user: User, now: datetime | None = None, *, factor: Factor = "proven"
) -> str:
    """The access token of a new session of this user, opened as a login would,
    without the password: what a test sends in place of logging in. `factor`: the
    session proved the account's second factor as a login with its code does
    ("proven", the default: an owner or admin acts only so), the account has one
    the session has not proven ("enrolled"), or none ("none")."""
    if factor != "none" and not MfaFactor.objects.filter(user=user).exists():
        enrol(user)
    proven = factor == "proven"
    return accounts.start_session(user, now=now, proven=proven).access_token


def session_id_of(access_token: str) -> uuid.UUID:
    """The `sid` of an access token, expired or not: which session it is."""
    claims = jwt.decode(access_token, options={"verify_signature": False})
    return uuid.UUID(claims["sid"])


def client_for(
    user: User, slug: str = "acme", *, factor: Factor = "proven"
) -> APIClient:
    """A client that sends a token of a new session of this user (`factor`: as
    token_for's)."""
    client = TenantClient(slug)
    token = token_for(user, factor=factor)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


@pytest.fixture
def user(db) -> User:
    """The account the other fixtures assign monitors to."""
    return default_owner()


@pytest.fixture
def membership(user) -> Membership:
    """The `user`'s membership in acme."""
    return membership_of(user)


@pytest.fixture
def api(user) -> APIClient:
    """DRF's test client, logged in as `user`. It talks to the Django app in-process."""
    return client_for(user)


@pytest.fixture
def anon() -> APIClient:
    """The same client with no token."""
    return TenantClient()


@pytest.fixture
def team(db) -> Team:
    """A team, ERP, with nobody in it."""
    return create_team()


@pytest.fixture
def monitor(db) -> Monitor:
    """One saved monitor. Depending on `db` opts this fixture into the database."""
    return create_monitor()


@pytest.fixture(autouse=True)
def local_cache(settings) -> None:
    """Every test starts with an empty in-process cache instead of the dev Redis."""
    # The real aliases and their key functions; only where they are kept changes.
    settings.CACHES = {
        alias: {
            **config,
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": alias,
        }
        for alias, config in settings.CACHES.items()
    }
    for each in caches.all(initialized_only=False):
        each.clear()


@pytest.fixture(autouse=True)
def no_worker_record(request, monkeypatch) -> None:
    """The ticks and checks tests run record nothing in the dev Redis, and
    /ready/pipeline reads a worker with nothing waiting; a test that takes redis_db
    has the real keys."""
    if "redis_db" in request.fixturenames:
        return
    monkeypatch.setattr(progress, "queued", lambda: None)
    monkeypatch.setattr(progress, "finished", lambda: None)
    monkeypatch.setattr(
        progress, "read", lambda: progress.Progress(waiting_s=None, finished_s=None)
    )


TESTS_SECRETS_KEY = Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def forget_request() -> Iterator[None]:
    """What the log lines say of a request is forgotten when it finishes; a test that
    authenticates one without serving it would leave its key to the next test."""
    yield
    forget_request_id()


@pytest.fixture(autouse=True)
def own_secrets_key(settings) -> None:
    """Every test starts with a key of the run's own, whatever .env says: tests run
    with DEBUG false, where development's placeholder key fails the start checks."""
    settings.PULSE_SECRETS_KEY = TESTS_SECRETS_KEY
    settings.PULSE_SECRETS_KEY_PREVIOUS = ""


@pytest.fixture(autouse=True)
def no_retired_settings(settings) -> None:
    """An .env from before 0.3.0 still sets them; their warnings are tested alone."""
    settings.PULSE_RETIRED_SETTINGS = []


@pytest.fixture(autouse=True)
def slack_is_slack(settings) -> None:
    """Development's .env points Slack at the catcher; tests expect Slack's own base."""
    settings.PULSE_SLACK_WEBHOOK_BASE = "https://hooks.slack.com/services/"


@pytest.fixture(autouse=True)
def mail_off(settings) -> None:
    """Every test starts with mail off and the production template's other mail
    settings, whatever .env says: tests run with DEBUG false, where the development
    catcher's settings fail the start checks. A test that sends turns mail on."""
    settings.PULSE_EMAIL_HOST = ""
    settings.PULSE_EMAIL_PORT = 587
    settings.PULSE_EMAIL_USER = ""
    settings.PULSE_EMAIL_PASSWORD = ""
    settings.PULSE_EMAIL_SECURITY = "starttls"
    settings.PULSE_EMAIL_FROM = ""
    settings.PULSE_EMAIL_MAX_PER_MINUTE = 60
    settings.PULSE_PUBLIC_URL = ""


class FakeTransport(httpx.MockTransport):
    """httpx.MockTransport, its answers handed over unread, as a real transport's
    are: a Response built with `content=` reads itself, and core.outbound reads the
    raw bytes."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        given = super().handle_request(request)
        return httpx.Response(
            given.status_code,
            headers=given.headers,
            stream=given.stream,
            extensions=given.extensions,
        )


class FakeDNS:
    """Stand-in for ssrf.resolve. Every name is on a public address unless a test
    gives it others: dns["postgres"] = ["172.18.0.3"]. An empty list means the name
    does not resolve. `lookups` lists the hosts that were asked for, in order."""

    PUBLIC = "93.184.216.34"

    def __init__(self) -> None:
        self.records: dict[str, list[str]] = {}
        self.lookups: list[str] = []
        self.real = ssrf.resolve

    def __setitem__(self, host: str, addresses: list[str]) -> None:
        self.records[host] = addresses

    def resolve(self, host: str, port: int) -> list[str]:
        self.lookups.append(host)
        if host in self.records:
            if not self.records[host]:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            return self.records[host]
        try:
            return [str(ipaddress.ip_address(host))]  # a literal is its own address
        except ValueError:
            return [self.PUBLIC]


@pytest.fixture(autouse=True)
def dns(monkeypatch: pytest.MonkeyPatch) -> FakeDNS:
    """No test looks a name up for real: results would depend on where it runs."""
    fake = FakeDNS()
    monkeypatch.setattr(ssrf, "resolve", fake.resolve)
    return fake


@pytest.fixture
def loopback_can_be_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """For tests with a real server (tests/loopback.py): no allow list opens loopback,
    and the test's own Postgres may be there too."""
    grantable = (*ssrf.GRANTABLE, ipaddress.ip_network("127.0.0.0/8"))
    monkeypatch.setattr(ssrf, "GRANTABLE", grantable)
    monkeypatch.setattr(own_services, "hosts", frozenset)


@pytest.fixture
def server() -> Iterator[loopback.CountingServer]:
    """A loopback HTTP server that counts connections and keeps cookies
    (tests/loopback.py)."""
    with loopback.counting_server() as httpd:
        yield httpd


@pytest.fixture
def redis_db(monkeypatch: pytest.MonkeyPatch, settings) -> Iterator[redis.Redis]:
    """A real Redis, on database 15, emptied before and after each test.

    Locks are only as correct as Redis makes them, so they are tested against it.
    Database 15 keeps the tests away from the dev stack's queue (0) and locks (1).

    pytest-xdist workers are separate processes sharing that one database, and
    their monitors have the same ids, so the same lock keys. They take turns: the
    file lock is held from before the first flush until after the last.
    """
    url = urlsplit(settings.PULSE_REDIS_URL)._replace(path="/15").geturl()
    client = redis.Redis.from_url(url)
    with REDIS_TURN.open("w") as turn:
        fcntl.flock(turn, fcntl.LOCK_EX)
        client.flushdb()
        monkeypatch.setattr(clients, "redis_client", lambda: client)
        monkeypatch.setattr(clients, "bounded_redis_client", lambda: client)
        yield client
        client.flushdb()
    client.close()


# Pulse's own, before a fixture replaces it, and without what it keeps for a process.
REDIS_CLIENT = clients.redis_client.__wrapped__


@pytest.fixture
def guard_clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[float], None]]:
    """No breaker remembers another test's outage; guard_clock(s) lets s seconds of a
    pause pass."""
    passed = [0.0]
    monkeypatch.setattr(redis_guard, "_breakers", {})
    monkeypatch.setattr(redis_guard, "clock", lambda: time.monotonic() + passed[0])

    def wait(seconds: float) -> None:
        passed[0] += seconds

    yield wait
    for fallback in (ratelimit.counted_here, ratelimit.refused, status_page.built_here):
        fallback.over()


@pytest.fixture
def redis_valve(
    redis_db: redis.Redis, guard_clock, settings, monkeypatch: pytest.MonkeyPatch
) -> Iterator[RedisValve]:
    """The real caches and locks, on a real Redis the test can take away."""
    valve = RedisValve(redis_db)
    settings.CACHES = {
        **settings.CACHES,
        **{
            alias: {
                **settings.CACHES[alias],
                "BACKEND": "core.redis_guard.GuardedRedisCache",
                "LOCATION": valve.url,
            }
            for alias in ("default", "ratelimit")
        },
    }
    settings.PULSE_REDIS_URL = valve.url
    for_locks = REDIS_CLIENT()
    monkeypatch.setattr(clients, "redis_client", lambda: for_locks)
    yield valve
    for_locks.close()
    valve.close()


@pytest.fixture
def spend_the_half_second(
    redis_valve: RedisValve, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], None]:
    """Called inside a request: 20 answers of 19 ms, then one given up on when the half
    second ends. The guard reads this fixture's clock, so no load changes which rule
    applies."""

    def spend() -> None:
        asked = caches["default"]
        asked.get("connected")
        # Not the signal itself, which closes the test's database connection.
        redis_guard._a_request_starts()
        now, wait_s = 0.0, 0.019

        def monotonic() -> float:
            nonlocal now
            now += wait_s
            return now

        with monkeypatch.context() as patched:
            patched.setattr(redis_guard, "time", SimpleNamespace(monotonic=monotonic))
            for _ in range(20):
                asked.get("quick")
            redis_valve.slow(1)
            wait_s = redis_guard.TIMEOUT_S - 20 * wait_s
            with pytest.raises(redis.TimeoutError):
                asked.get("late")
        redis_valve.slow(0)

    return spend


@pytest.fixture(params=["refuse", "refuse_writes"])
def redis_fails(request, redis_valve) -> Callable[[], None]:
    """Called by the test, once its rows are there: from then on Redis is gone, or
    answers reads and takes no write."""
    fail: Callable[[], None] = getattr(redis_valve, request.param)
    return fail


class FakeCheck:
    """Stand-in for monitors.checks.probe that returns a canned observation, which
    the real verdict.judge() then judges.

    Call it to set what the next checks see: fake_check(ok=False) for no answer
    (a timeout), fake_check(error_type="dns") for another cause, fake_check(
    status_code=503) for an answer. `calls` lists the monitors probe was called
    with, in order.
    """

    def __init__(self) -> None:
        self.observation = _observation()
        self.calls: list[Monitor] = []

    def __call__(self, **kwargs: Any) -> None:
        self.observation = _observation(**kwargs)

    def probe(
        self, monitor: Monitor, client: httpx.Client | None = None
    ) -> Observation:
        self.calls.append(monitor)
        return self.observation


@pytest.fixture
def fake_check(monkeypatch: pytest.MonkeyPatch) -> FakeCheck:
    """Replace the real HTTP call with a canned result."""
    fake = FakeCheck()
    # services.py imported probe by name, so patch it where it's looked up.
    monkeypatch.setattr("monitors.services.probe", fake.probe)
    return fake


def _observation(
    ok: bool = True,
    status_code: int | None = None,
    latency_ms: int = 12,
    error_type: str | None = None,
) -> Observation:
    if error_type is None and status_code is None:
        if ok:
            status_code = 200
        else:
            error_type = "timeout"
    return Observation(
        status_code=status_code, latency_ms=latency_ms, transport_error=error_type
    )


@pytest.fixture
def level() -> str:
    """PULSE_LOG_LEVEL for `written`: parametrize it to change it."""
    return "INFO"


@pytest.fixture
def written(level: str) -> Iterator[Written]:
    """Every line from now on, as a process writes it."""
    log = Written(level)
    root = logging.getLogger()
    before = root.level
    root.addHandler(log.handler)
    root.setLevel(level)
    yield log
    root.setLevel(before)
    root.removeHandler(log.handler)


@pytest.fixture
def one_clock_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every request of a test lands in the same rate-limit window, the wrong keys'
    included. On the real clock, a run that crosses a minute boundary starts the
    count again mid-test."""
    monkeypatch.setattr(
        ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_030.0)
    )


def handed(new: invites.NewInvite) -> str:
    """The token of an invite made while Pulse sends no mail, as the inviter hands it
    over (docs/adr/0040)."""
    assert new.token is not None, "this invite's token went by mail"
    return new.token
