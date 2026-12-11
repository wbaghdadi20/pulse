"""Making and revoking an API key each write one entry; the key itself and its hash
never appear."""

import hashlib

import pytest

from apikeys.models import ApiKey
from tests.conftest import create_api_key, create_team

from .conftest import REQUEST_ID, actor_of, as_, entries, only_entry, person

pytestmark = pytest.mark.django_db


def test_making_a_key(api, user):
    team = create_team()

    response = api.post(
        "/api-keys/",
        {"name": "deploy", "team_id": team.pk, "role": "lead", "expires_in_days": 30},
        format="json",
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )

    assert response.status_code == 201
    secret = response.json()["key"]
    key = ApiKey.objects.get()
    entry = only_entry()
    assert entry["action"] == "api_key.created"
    assert (entry["target_type"], entry["target_id"]) == ("api_key", key.pk)
    assert actor_of(entry) == (user.pk, user.email, "owner", "")
    assert entry["request_id"] == REQUEST_ID
    assert set(entry["changes"]) == {"name", "prefix", "team_id", "role", "expires_at"}
    assert entry["changes"]["prefix"] == {"after": key.prefix}
    assert entry["changes"]["team_id"] == {"after": team.pk}
    text = str(entry)
    assert secret not in text
    assert key.key_hash not in text
    assert hashlib.sha256(secret.encode()).hexdigest() not in text


def test_revoking_a_key(api, user):
    key, _ = create_api_key("member")

    response = api.delete(f"/api-keys/{key.pk}/")

    assert response.status_code == 204
    entry = only_entry()
    assert entry["action"] == "api_key.revoked"
    assert (entry["target_type"], entry["target_id"]) == ("api_key", key.pk)
    revoked = entry["changes"]["revoked_at"]
    assert revoked["before"] is None and revoked["after"] is not None


def test_revoking_a_revoked_key_writes_nothing(api):
    key, _ = create_api_key("member")
    api.delete(f"/api-keys/{key.pk}/")

    assert api.delete(f"/api-keys/{key.pk}/").status_code == 204

    assert len(entries()) == 1


def test_refused_key_changes_write_nothing(api):
    carol = person("carol@example.com")
    key, _ = create_api_key("member")
    client = as_(carol)

    made = client.post(
        "/api-keys/",
        {"name": "x", "team_id": None, "role": "member", "expires_in_days": None},
        format="json",
    )
    assert made.status_code == 403
    assert client.delete(f"/api-keys/{key.pk}/").status_code == 403
    assert api.delete(f"/api-keys/{key.pk + 99}/").status_code == 404
    assert entries() == []
