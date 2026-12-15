"""The daily deletion of keys revoked or expired more than 90 days ago, run from
public by beat in every organization."""

from datetime import timedelta

import pytest
from django.db.models.functions import Now

from apikeys import services, tasks
from apikeys.models import ApiKey
from orgs.models import Organization
from orgs.tenancy import current_schema
from tests.conftest import create_api_key, mark_deleted

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]


def keys_in(org: Organization) -> None:
    """In `org`: one usable key, and keys revoked or expired 89 and 91 days ago."""
    with org:
        for days in (89, 91):
            create_api_key(
                name=f"revoked {days}",
                created_by=None,
                revoked_at=Now() - timedelta(days=days),
            )
            create_api_key(
                name=f"expired {days}",
                created_by=None,
                created_at=Now() - timedelta(days=days + 1),
                expires_at=Now() - timedelta(days=days),
            )
        create_api_key(name="usable", created_by=None)


def names_in(org: Organization) -> set[str]:
    with org:
        return set(ApiKey.objects.values_list("name", flat=True))


def test_keys_ended_more_than_90_days_ago_go_in_every_organization(acme, globex):
    for org in (acme, globex):
        keys_in(org)

    assert tasks.delete_ended_keys() == 4

    for org in (acme, globex):
        assert names_in(org) == {"revoked 89", "expired 89", "usable"}


def test_a_deleted_organizations_keys_are_left_as_they_are(acme, globex):
    """Restored, it has every key it had (docs/adr/0061)."""
    for org in (acme, globex):
        keys_in(org)
    mark_deleted(acme)

    assert tasks.delete_ended_keys() == 2

    assert len(names_in(acme)) == 5
    assert names_in(globex) == {"revoked 89", "expired 89", "usable"}


def test_one_organization_failing_does_not_stop_the_other(acme, globex, monkeypatch):
    for org in (acme, globex):
        keys_in(org)
    delete = services.delete_ended_keys

    def fails_in_acme() -> int:
        if current_schema() == acme.schema_name:
            raise RuntimeError("acme's delete failed")
        return delete()

    monkeypatch.setattr(services, "delete_ended_keys", fails_in_acme)

    with pytest.raises(RuntimeError, match="delete_ended_keys failed in"):
        tasks.delete_ended_keys()

    assert len(names_in(acme)) == 5
    assert names_in(globex) == {"revoked 89", "expired 89", "usable"}
