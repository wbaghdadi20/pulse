"""No user name or password in a monitor's URL: every member of the organization can
read it. Refused by the API; and a release that adds the rule migrates nothing while
a monitor of any organization still has one (docs/adr/0036, amended 2026-12-02)."""

from importlib import import_module

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.urls import reverse

from core.openapi import PulseSchemaGenerator
from monitors import preflight
from monitors.models import Monitor
from monitors.validators import validate_http_url
from orgs.models import Organization
from tests.conftest import MONITOR_PAYLOAD, create_monitor
from tests.orgs.test_migrate_all import last_monitors_migration

pytestmark = pytest.mark.django_db

REFUSED = (
    "A URL must not hold a user name or password: every member of the "
    "organization can read it."
)
BEFORE = ("monitors", "0016_monitor_team_and_contact")
PROBLEM = "a user name or password in its URL"

WITH_CREDENTIALS = [
    "https://deploy:s3cret@erp.example.com/health",
    "https://deploy@erp.example.com/health",
    "https://:s3cret@erp.example.com/health",
    "https://de%70loy:s3%40cret@erp.example.com/health",
    "http://deploy:s3cret@[2001:db8::1]:8080/health",
    "http://@erp.example.com/health",
]
WITHOUT_CREDENTIALS = [
    "https://erp.example.com/health?ref=pulse",
    "https://erp.example.com/health?notify=ops@erp.example.com",
    "https://erp.example.com/@health",
    "https://erp.example.com/health#@top",
    "https://erp.example.com/health%40",
    "http://[2001:db8::1]:8080/health",
]
# Only a write that skips the API can store it: urlsplit cannot read it, while httpx
# would send deploy:s3cret.
UNREADABLE = "https://deploy:s3cret@erp.example.com]/health"


# --- the validator ---------------------------------------------------------------


@pytest.mark.parametrize("url", WITH_CREDENTIALS)
def test_a_user_name_or_password_before_the_host_is_refused(url):
    with pytest.raises(ValidationError) as refused:
        validate_http_url(url)

    assert refused.value.messages == [REFUSED]


@pytest.mark.parametrize("url", WITHOUT_CREDENTIALS)
def test_an_at_sign_after_the_host_is_no_credential(url):
    validate_http_url(url)


def test_the_preflight_and_its_migration_judge_stored_urls_alike():
    migration = import_module("monitors.migrations.0017_no_credentials_in_urls")

    for url in [*WITH_CREDENTIALS, UNREADABLE]:
        assert preflight.holds_credentials(url), url
        assert migration.holds_credentials(url), url
    for url in WITHOUT_CREDENTIALS:
        assert not preflight.holds_credentials(url), url
        assert not migration.holds_credentials(url), url


# --- the API ---------------------------------------------------------------------


@pytest.mark.parametrize("url", WITH_CREDENTIALS[:3])
def test_creating_a_monitor_with_credentials_in_its_url_is_a_400_on_url(api, url):
    response = api.post(
        reverse("monitor-list"), {**MONITOR_PAYLOAD, "url": url}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == {"url": [REFUSED]}
    assert not Monitor.objects.exists()


def test_changing_a_url_to_one_with_credentials_is_a_400_and_keeps_the_old(api):
    monitor = create_monitor(url="https://erp.example.com/health")

    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"url": "https://deploy:s3cret@erp.example.com/health"},
        format="json",
    )

    assert response.status_code == 400
    assert response.json() == {"url": [REFUSED]}
    monitor.refresh_from_db()
    assert monitor.url == "https://erp.example.com/health"


def test_the_url_documents_who_reads_it_and_what_it_must_not_hold():
    schema = PulseSchemaGenerator().get_schema(public=True)
    components = schema["components"]["schemas"]

    for component in ("Monitor", "MonitorRequest", "PatchedMonitorRequest"):
        described = components[component]["properties"]["url"]["description"]
        assert "Every member of the organization can read it" in described, component
        assert "token" in described, component
        assert "user name or password" in described, component


# --- the release that adds the rule ----------------------------------------------


@pytest.fixture
def behind(acme, globex) -> tuple[Organization, Organization]:
    """acme and globex both before the rule's migration, as a database is before the
    release that adds it."""
    for org in (acme, globex):
        call_command(
            "migrate_schemas", *BEFORE, schema_name=org.schema_name, verbosity=0
        )
    return acme, globex


def monitor_in(org: Organization, url: str, name: str = "erp") -> int:
    """Written as the older code could: no validator runs, and the table has the
    columns it had then."""
    old = MigrationLoader(None, ignore_no_migrations=True).project_state(BEFORE).apps
    with org:
        monitor = old.get_model("monitors", "Monitor").objects.create(
            name=name, url=url, timeout_s=5, interval_s=30
        )
    # The foreign keys are checked at the commit, which never comes in a test: until
    # checked, Postgres refuses to ALTER the table that holds them.
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    return int(monitor.pk)


def assert_still_behind(*orgs: Organization) -> None:
    for org in orgs:
        assert last_monitors_migration(org.schema_name) == BEFORE[1], org.slug


@pytest.mark.starts_in_public
def test_one_organizations_monitor_stops_every_schema_and_is_named(
    behind, schemas_migrated
):
    acme, globex = behind
    monitor_in(acme, "https://erp.example.com/health?notify=ops@erp.example.com")
    refused = monitor_in(globex, "https://deploy:s3cret@erp.example.com/health")

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--no-input", verbosity=0)

    message = str(error.value)
    assert message.startswith("migrate_all changed nothing:")
    assert message.splitlines()[1:] == [f"  globex, monitor {refused}: {PROBLEM}"]
    assert "s3cret" not in message
    assert schemas_migrated == []
    assert_still_behind(acme, globex)


@pytest.mark.starts_in_public
def test_every_such_monitor_of_every_organization_is_named_at_once(
    behind, schemas_migrated
):
    acme, globex = behind
    in_acme = [
        monitor_in(acme, url, name=f"erp-{n}")
        for n, url in enumerate([WITH_CREDENTIALS[0], UNREADABLE])
    ]
    in_globex = monitor_in(globex, WITH_CREDENTIALS[2])

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--no-input", verbosity=0)

    assert str(error.value).splitlines()[1:] == [
        f"  acme, monitor {in_acme[0]}: {PROBLEM}",
        f"  acme, monitor {in_acme[1]}: {PROBLEM}",
        f"  globex, monitor {in_globex}: {PROBLEM}",
    ]
    assert schemas_migrated == []


@pytest.mark.starts_in_public
def test_the_preflight_alone_names_them_and_changes_nothing(behind, schemas_migrated):
    acme, globex = behind
    in_acme = monitor_in(acme, WITH_CREDENTIALS[0])
    in_globex = monitor_in(globex, WITH_CREDENTIALS[1])

    with pytest.raises(CommandError) as error:
        call_command("migrate_all", "--preflight", verbosity=0)

    assert str(error.value).startswith("migrate_all would migrate nothing:")
    assert str(error.value).splitlines()[1:] == [
        f"  acme, monitor {in_acme}: {PROBLEM}",
        f"  globex, monitor {in_globex}: {PROBLEM}",
    ]
    assert schemas_migrated == []
    assert_still_behind(acme, globex)


@pytest.mark.starts_in_public
def test_once_they_are_changed_every_schema_is_migrated(behind):
    acme, globex = behind
    monitor_in(acme, "https://erp.example.com/health?notify=ops@erp.example.com")
    refused = monitor_in(globex, WITH_CREDENTIALS[0])
    with pytest.raises(CommandError):
        call_command("migrate_all", "--no-input", verbosity=0)

    with globex:
        Monitor.all_objects.filter(pk=refused).update(url="https://erp.example.com/")
    call_command("migrate_all", "--no-input", verbosity=0)

    (newest,) = MigrationLoader(None, ignore_no_migrations=True).graph.leaf_nodes(
        "monitors"
    )
    for org in (acme, globex):
        assert last_monitors_migration(org.schema_name) == newest[1], org.slug


@pytest.mark.starts_in_public
def test_the_migration_alone_still_refuses_in_its_schema(behind):
    acme, globex = behind
    refused = monitor_in(globex, WITH_CREDENTIALS[0])

    with pytest.raises(RuntimeError) as error:
        call_command("migrate_schemas", "monitors", schema_name=globex.schema_name)

    assert f"monitor {refused}" in str(error.value)
    assert PROBLEM in str(error.value)
    assert "s3cret" not in str(error.value)
    assert_still_behind(globex)
