"""notifications 0009 on two organizations and the template: a destination's
configuration loses its URL's fingerprint and nothing else changes; undoing then
applying it again changes nothing more."""

from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from orgs.models import Organization
from orgs.template import TEMPLATE_SCHEMA

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

BEFORE = ("notifications", "0008_destination_health")
WEBHOOK = {"url": "https://hooks.example.com/…"}
WRITTEN = {
    "webhook": {**WEBHOOK, "url_fingerprint": "befde498"},
    "email": {"to": "ops@acme.test"},
    "purged": {},
}


def migrate_back(schema: str) -> None:
    call_command("migrate_schemas", *BEFORE, schema_name=schema, verbosity=0)


def destinations() -> Any:
    """Through the model as it was then: today's has columns of later migrations."""
    then = MigrationExecutor(connection).loader.project_state(BEFORE).apps
    return then.get_model("notifications", "Destination").objects


def rows(org: Organization) -> dict[str, dict[str, Any]]:
    with org:
        return {row["name"]: {**row} for row in destinations().values()}


@pytest.fixture
def written_before(acme, globex) -> list[Organization]:
    for org in (acme, globex):
        migrate_back(org.schema_name)
        with org:
            for name, config in WRITTEN.items():
                destinations().create(
                    scope="organization", name=name, type="email", config=config
                )
    migrate_back(TEMPLATE_SCHEMA)
    return [acme, globex]


def test_a_destination_loses_its_fingerprint_only(written_before):
    before = {org.slug: rows(org) for org in written_before}

    call_command("migrate_all", "--no-input", verbosity=0)

    for org in written_before:
        expected = before[org.slug]
        expected["webhook"]["config"] = WEBHOOK
        assert rows(org) == expected


def test_undoing_and_applying_it_again_changes_nothing_more(written_before):
    call_command("migrate_all", "--no-input", verbosity=0)
    once = {org.slug: rows(org) for org in written_before}

    for org in written_before:
        migrate_back(org.schema_name)
    call_command("migrate_all", "--no-input", verbosity=0)

    assert {org.slug: rows(org) for org in written_before} == once
