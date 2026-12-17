"""Deleting and restoring an organization: one entry in its own log, kept with it,
and one operator event in public, which outlives its purge (docs/adr/0061)."""

from typing import Any

import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from orgs.models import Membership, OperatorEvent
from tests.conftest import token_for

from .conftest import REQUEST_ID, actor_of, as_, entries, only_entry, person

pytestmark = pytest.mark.django_db

EVENT_FIELDS = ("actor", "ran_by", "action", "organization_slug", "changes")


def stored(answered: str) -> str:
    """A time as a JSON column keeps it: to the millisecond."""
    kept: str = DjangoJSONEncoder().default(parse_datetime(answered))
    return kept


def operator_events() -> list[dict[str, Any]]:
    return list(
        OperatorEvent.objects.filter(action__startswith="organization.")
        .exclude(action="organization.created")
        .order_by("id")
        .values(*EVENT_FIELDS)
    )


def restored_by(membership: Membership) -> Any:
    assert membership.user is not None
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(membership.user)}")
    return client.post("/me/organizations/acme/restore", HTTP_X_REQUEST_ID=REQUEST_ID)


def test_a_deletion(api, user, acme):
    response = api.delete("/", HTTP_X_REQUEST_ID=REQUEST_ID)

    assert response.status_code == 202
    deleted_at, purge_after = (
        stored(response.json()[k]) for k in ("deleted_at", "purge_after")
    )
    entry = only_entry()
    assert (entry["action"], entry["target_type"], entry["target_id"]) == (
        "organization.deleted",
        "organization",
        None,
    )
    assert actor_of(entry) == (user.pk, user.email, "owner", "")
    assert entry["changes"] == {
        "deleted_at": {"before": None, "after": deleted_at},
        "purge_after": {"before": None, "after": purge_after},
        "delete_reason": {"before": None, "after": "deleted"},
    }
    assert entry["request_id"] == REQUEST_ID
    assert operator_events() == [
        {
            "actor": "api",
            "ran_by": "",
            "action": "organization.deleted",
            "organization_slug": "acme",
            "changes": {
                "reason": "deleted",
                "deleted_at": deleted_at,
                "purge_after": purge_after,
                "by_user_id": user.pk,
            },
        }
    ]


def test_a_restore(api, user, membership, acme):
    answered = api.delete("/").json()
    deleted = {k: stored(answered[k]) for k in ("deleted_at", "purge_after")}

    response = restored_by(membership)

    assert response.status_code == 200
    _, restored = entries()
    assert restored["action"] == "organization.restored"
    assert actor_of(restored) == (user.pk, user.email, "owner", "")
    assert restored["changes"] == {
        "deleted_at": {"before": deleted["deleted_at"], "after": None},
        "purge_after": {"before": deleted["purge_after"], "after": None},
        "delete_reason": {"before": "deleted", "after": None},
        "deliveries_skipped": {"after": 0},
    }
    assert restored["request_id"] == REQUEST_ID
    assert operator_events()[1] == {
        "actor": "api",
        "ran_by": "",
        "action": "organization.restored",
        "organization_slug": "acme",
        "changes": {
            "reason": "deleted",
            "deleted_at": deleted["deleted_at"],
            "purge_after": deleted["purge_after"],
            "by_user_id": user.pk,
            "restored_by_user_id": user.pk,
        },
    }


def test_refused_deletions_and_restores_write_nothing(api, membership, acme):
    admin = person("bob@example.com", Membership.Role.ADMIN)
    assert as_(admin).delete("/").status_code == 403
    assert restored_by(membership).status_code == 404
    api.delete("/")
    already = len(entries())

    assert restored_by(admin).status_code == 404

    assert len(entries()) == already
    assert [e["action"] for e in operator_events()] == ["organization.deleted"]
