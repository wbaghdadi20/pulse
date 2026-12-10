"""A key is shown once, in the answer that makes it, and nowhere afterwards: not in
any later answer, nor in any log line, of the request that made it or of any other."""

import logging

import pytest

from apikeys.models import ApiKey
from tests.conftest import client_with_key

pytestmark = pytest.mark.django_db


def test_a_key_is_shown_once_and_never_logged(api, caplog):
    with caplog.at_level(logging.DEBUG):
        created = api.post(
            "/api-keys/",
            {"name": "deploy", "team_id": None, "role": "member", "expires_in_days": 1},
        )
        secret = created.json()["key"]
        key = client_with_key(secret)
        later = [
            key.get("/monitors/"),
            key.get("/"),
            api.get("/api-keys/"),
            api.get("/api-keys/?revoked=true"),
        ]
        later.append(api.delete(f"/api-keys/{created.json()['id']}/"))
        later.append(key.get("/monitors/"))
        later.append(api.get("/api-keys/?revoked=true"))

    stored = ApiKey.objects.get()
    hidden = (secret, stored.key_hash, secret[18:])
    assert [r.status_code for r in later] == [200, 200, 200, 200, 204, 401, 200]
    for response in later:
        assert not any(part in response.content.decode() for part in hidden)
    logs = "\n".join(
        [record.getMessage() for record in caplog.records]
        + [str(vars(record)) for record in caplog.records]
    )
    assert stored.prefix in logs
    assert not any(part in logs for part in hidden)
