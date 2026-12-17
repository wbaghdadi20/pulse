"""Creating an organization: its row and its schema cloned from the template, all in
the caller's transaction (docs/adr/0026). What signup adds,
the account and its owner membership: tests/accounts/test_signup_organization.py"""

import time
import uuid

import pytest
from django.db import IntegrityError, ProgrammingError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django_tenants.clone import CloneSchema

from core.db import violated_constraint
from orgs import lookup, schemas, services, template
from orgs.errors import (
    InvalidSlug,
    OrganizationsBusy,
    PublicIdChanged,
    SchemaNameTaken,
    SlugChanged,
    SlugTaken,
    TemplateNotReady,
)
from orgs.models import Organization
from tests.conftest import (
    NEWER,
    mark_purged,
    organization_row,
    schemas_without_a_row,
)
from tests.orgs.test_slugs import HOSTILE

pytestmark = pytest.mark.django_db


def nothing_was_created(slug: str = "initech") -> bool:
    return (
        not Organization.objects.filter(slug=slug).exists()
        and not schemas_without_a_row()
    )


def next_id() -> int:
    """The id the next organization gets. Taking it uses it up, as signup does."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT nextval(pg_get_serial_sequence('organizations', 'id'))")
        (taken,) = cursor.fetchone()
    return int(taken) + 1


def test_an_organization_comes_with_its_schema_named_after_its_id(db):
    org = services.create_organization("Initech", "initech", by="test")

    assert (org.name, org.slug, org.schema_name) == (
        "Initech",
        "initech",
        f"org_{org.pk}",
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [f"{org.schema_name}.monitors"])
        assert cursor.fetchone()[0] is not None


def test_its_public_id_is_a_random_uuid(db):
    first = services.create_organization("Initech", "initech", by="test")
    second = services.create_organization("Umbrella", "umbrella", by="test")

    assert isinstance(first.public_id, uuid.UUID)
    assert first.public_id.version == second.public_id.version == 4
    assert first.public_id != second.public_id
    first.refresh_from_db()
    assert first.public_id.version == 4


def test_a_row_whose_schema_is_not_named_after_its_id_is_refused(db):
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        Organization.objects.bulk_create(
            [Organization(name="Initech", slug="initech", schema_name="org_initech")]
        )

    assert violated_constraint(refused.value) == "ck_organization_schema_name_is_id"


@pytest.mark.parametrize("slug", ["acme", "globex"])
def test_a_taken_slug_is_refused(slug):
    with pytest.raises(SlugTaken):
        services.create_organization("Again", slug, by="test")


@pytest.mark.parametrize("slug", ["acme", "globex"])
def test_a_taken_slug_is_refused_without_waiting_for_the_clone_lock(
    slug, template_being_migrated
):
    """Waiting, it would give up with OrganizationsBusy instead."""
    with pytest.raises(SlugTaken):
        services.create_organization("Again", slug, by="test")


def test_a_slug_taken_a_moment_ago_by_another_signup_is_refused_by_the_constraint(
    monkeypatch,
):
    """The other signup inserted it after this one asked: uq_organization_slug."""
    organization_row("Initech", "initech")
    monkeypatch.setattr(lookup, "slug_is_held", lambda slug: False)

    with pytest.raises(SlugTaken):
        services.create_organization("Initech", "initech", by="test")


def test_a_signup_asks_two_statements_more_than_before(db):
    """Whether the slug is held, before any lock; then the id, before the row."""
    with CaptureQueriesContext(connection) as queries:
        services.create_organization("Initech", "initech", by="test")

    statements = [query["sql"] for query in queries.captured_queries]
    held = [n for n, sql in enumerate(statements) if '"slug" = ' in sql]
    ids = [
        n
        for n, sql in enumerate(statements)
        if sql.startswith("SELECT nextval(pg_get_serial_sequence")
    ]
    lock = next(n for n, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql)
    insert = next(
        n for n, sql in enumerate(statements) if sql.startswith('INSERT INTO "organ')
    )
    assert len(held) == len(ids) == 1
    assert held[0] < lock < ids[0] < insert


def test_a_schema_left_under_the_next_ids_name_is_not_a_taken_slug(db, caplog):
    """It means ids and schemas disagree: a 500 and an ERROR line, never a 409."""
    stray = schemas.schema_name(next_id())
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE SCHEMA {stray}")

    with pytest.raises(SchemaNameTaken):
        services.create_organization("Initech", "initech", by="test")

    (line,) = [r for r in caplog.records if r.levelname == "ERROR"]
    assert stray in line.getMessage()
    assert not Organization.objects.filter(slug="initech").exists()


def test_an_id_handed_out_again_is_not_a_taken_slug_either(db, caplog):
    """The sequence moved back: the next id's schema name is an organization's."""
    newest = services.create_organization("Initech", "initech", by="test")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT setval(pg_get_serial_sequence('organizations', 'id'), %s, false)",
            [newest.pk],
        )

    with pytest.raises(SchemaNameTaken):
        services.create_organization("Umbrella", "umbrella", by="test")

    assert any(
        newest.schema_name in r.getMessage()
        for r in caplog.records
        if r.levelname == "ERROR"
    )


def test_a_failed_signups_id_is_never_given_again(monkeypatch):
    taken: list[int] = []
    real = schemas.schema_name

    def noted(organization_id: int) -> str:
        taken.append(organization_id)
        return real(organization_id)

    def broken(*args, **kwargs):
        raise RuntimeError("clone failed")

    monkeypatch.setattr(schemas, "schema_name", noted)
    monkeypatch.setattr(CloneSchema, "clone_schema", broken)
    with pytest.raises(RuntimeError, match="clone failed"):
        services.create_organization("Initech", "initech", by="test")
    monkeypatch.undo()

    org = services.create_organization("Initech", "initech", by="test")

    assert org.pk > taken[0]


def test_the_schema_failing_to_be_created_leaves_no_organization(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("clone failed")

    monkeypatch.setattr(CloneSchema, "clone_schema", broken)

    with pytest.raises(RuntimeError, match="clone failed"):
        services.create_organization("Initech", "initech", by="test")

    assert nothing_was_created()


def test_a_failure_after_the_clone_takes_the_schema_back_too(monkeypatch):
    def fails(schema):
        raise RuntimeError("renames failed")

    monkeypatch.setattr(template, "restore_constraint_names", fails)

    with pytest.raises(RuntimeError, match="renames failed"):
        services.create_organization("Initech", "initech", by="test")

    assert nothing_was_created()


def test_a_later_failure_in_the_callers_transaction_takes_it_all_back(db):
    with pytest.raises(RuntimeError), transaction.atomic():
        services.create_organization("Initech", "initech", by="test")
        raise RuntimeError("the caller's next step failed")

    assert nothing_was_created()


def test_the_clones_own_error_is_the_one_raised(monkeypatch):
    def broken(self, base, new, mode="DATA", set_connection=True):
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM no_such_table_in_the_clone")

    monkeypatch.setattr(CloneSchema, "clone_schema", broken)

    with pytest.raises(ProgrammingError, match="no_such_table_in_the_clone"):
        services.create_organization("Broken", "broken", by="test")


def test_a_template_that_is_behind_the_code_is_never_cloned(monkeypatch):
    on_disk = template._tenant_migrations()
    monkeypatch.setattr(
        template,
        "_tenant_migrations",
        lambda: on_disk | {("monitors", "9999_not_applied")},
    )

    with pytest.raises(TemplateNotReady) as refused:
        services.create_organization("Initech", "initech", by="test")

    assert "lacks [('monitors', '9999_not_applied')]" in refused.value.detail

    assert nothing_was_created()


def migrations_in(schema: str) -> set[tuple[str, str]]:
    with connection.cursor() as cursor:
        cursor.execute(
            template._compose("SELECT app, name FROM {}.django_migrations", schema)
        )
        return set(cursor.fetchall())


def test_a_template_ahead_of_the_code_is_cloned(template_ahead):
    org = services.create_organization("Initech", "initech", by="test")

    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [f"{org.schema_name}.monitors"])
        assert cursor.fetchone()[0] is not None


def test_a_clone_of_a_template_ahead_records_its_migrations(template_ahead):
    org = services.create_organization("Initech", "initech", by="test")

    cloned = migrations_in(org.schema_name)
    assert NEWER in cloned
    assert cloned == migrations_in(template.TEMPLATE_SCHEMA)


def test_a_clone_of_a_current_template_records_each_migration_once():
    org = services.create_organization("Initech", "initech", by="test")

    with connection.cursor() as cursor:
        cursor.execute(
            template._compose(
                "SELECT app, name FROM {}.django_migrations"
                " GROUP BY app, name HAVING count(*) > 1",
                org.schema_name,
            )
        )
        assert cursor.fetchall() == []
    assert migrations_in(org.schema_name) == migrations_in(template.TEMPLATE_SCHEMA)


def test_the_refusal_names_only_what_the_template_lacks(
    template_ahead, monkeypatch, caplog
):
    on_disk = template._tenant_migrations()
    monkeypatch.setattr(
        template,
        "_tenant_migrations",
        lambda: on_disk | {("monitors", "9999_not_applied")},
    )

    with pytest.raises(TemplateNotReady):
        services.create_organization("Initech", "initech", by="test")

    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
        "organization not created: tenant_template lacks [('monitors', "
        "'9999_not_applied')]: make migrate, with the code that is deployed"
    ]
    assert nothing_was_created()


def test_a_clone_waits_for_a_template_migration_and_then_gives_up(
    template_being_migrated,
):
    started = time.monotonic()

    with pytest.raises(OrganizationsBusy):
        services.create_organization("Initech", "initech", by="test")

    assert 0.15 < time.monotonic() - started < 2, "the lock timeout, not forever"
    assert nothing_was_created()


@pytest.mark.parametrize("slug", HOSTILE)
def test_a_hostile_slug_is_refused_before_any_sql(slug, django_assert_num_queries):
    with django_assert_num_queries(0), pytest.raises(InvalidSlug):
        services.create_organization("Evil", slug, by="test")


def test_a_slug_never_changes(acme):
    acme.slug = "acme-two"

    with pytest.raises(SlugChanged):
        acme.save()


def test_a_slug_never_changes_on_the_instance_that_created_it_either(db):
    org = services.create_organization("Fresh", "fresh", by="test")
    org.slug = "fresh-two"

    with pytest.raises(SlugChanged):
        org.save()


def test_a_slug_change_outlives_a_refresh_of_other_fields(acme):
    acme.slug = "acme-two"
    acme.refresh_from_db(fields=["name"])

    with pytest.raises(SlugChanged):
        acme.save()


def test_a_slug_change_outlives_reading_a_deferred_field(acme):
    org = Organization.objects.only("pk", "slug", "public_id", "schema_name").get(
        pk=acme.pk
    )
    org.slug = "acme-two"
    assert org.name == "Acme"

    with pytest.raises(SlugChanged):
        org.save()


def test_a_deferred_slug_once_read_is_guarded(acme):
    org = Organization.objects.only("pk", "name").get(pk=acme.pk)
    assert org.slug == "acme"
    org.slug = "acme-two"

    with pytest.raises(SlugChanged):
        org.save()


def test_a_refresh_of_the_slug_takes_the_saved_one(acme):
    acme.slug = "acme-two"
    acme.refresh_from_db(fields=["slug"])
    acme.save()

    assert Organization.objects.get(pk=acme.pk).slug == "acme"


def test_a_released_slug_never_comes_back_on_its_row(acme):
    """A released slug goes to a new organization, with a new id, or to none."""
    row = mark_purged(acme, released=True)
    row.slug = "acme"

    with pytest.raises(SlugChanged):
        row.save()


def test_a_released_row_is_named_by_its_public_id(acme):
    assert str(mark_purged(acme, released=True)) == f"{acme.public_id} (slug released)"


def test_a_public_id_never_changes(acme):
    acme.public_id = uuid.uuid4()

    with pytest.raises(PublicIdChanged):
        acme.save()


def test_a_public_id_change_outlives_a_refresh_of_other_fields(acme):
    acme.public_id = uuid.uuid4()
    acme.refresh_from_db(fields=["name"])

    with pytest.raises(PublicIdChanged):
        acme.save()


def test_a_public_id_never_changes_on_the_instance_that_created_it_either(db):
    org = services.create_organization("Fresh", "fresh", by="test")
    org.public_id = uuid.uuid4()

    with pytest.raises(PublicIdChanged):
        org.save()


def test_an_organization_prints_as_its_slug_and_public_id(acme):
    assert str(acme) == f"acme ({acme.public_id})"
