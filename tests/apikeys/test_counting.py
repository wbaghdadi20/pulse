"""A key's requests are counted per key and per organization, never per address
(docs/adr/0039)."""

import pytest
from rest_framework.test import APIRequestFactory

from apikeys import services
from apikeys.authentication import KeyAccess
from core import ratelimit
from core.errors import TooManyAttemptsError
from orgs import throttling
from orgs.limits import Limits
from orgs.throttling import RequestThrottle
from tests.apikeys.conftest import NOW
from tests.conftest import client_with_key, create_api_key

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("one_key_minute")]
WINDOW = NOW // ratelimit.WINDOW_S


def counted(name: str) -> object:
    return ratelimit.counters.get(f"rl:{name}:{WINDOW}")


def test_a_key_past_its_limit_gets_429_naming_it_and_costs_its_organization_nothing(
    acme,
):
    stored, secret = create_api_key("member")
    client = client_with_key(secret)

    codes = {client.get("/monitors/").status_code for _ in range(120)}
    refused = client.get("/monitors/")

    assert codes == {200}
    assert refused.status_code == 429
    assert refused.json() == {
        "detail": "Request was throttled. Expected available in 30 seconds.",
        "limit": "api_key_requests_per_minute",
    }
    assert refused.headers["Retry-After"] == "30"
    assert counted(f"apikey:{acme.pk}:{stored.pk}") == 121
    assert counted(f"org:{acme.pk}") == 120
    assert counted("api:127.0.0.1") is None


def test_keys_with_the_same_id_in_two_organizations_count_apart(acme, globex):
    stored, acme_secret = create_api_key("member", pk=7)
    with globex:
        _, globex_secret = create_api_key("member", pk=7, created_by=None)
    for _ in range(120):
        client_with_key(acme_secret).get("/monitors/")

    assert client_with_key(acme_secret).get("/monitors/").status_code == 429
    assert client_with_key(globex_secret, "globex").get("/monitors/").status_code == 200


def test_the_keys_of_an_organization_stop_together_at_its_limit(acme, monkeypatch):
    monkeypatch.setattr(
        throttling,
        "limits_of",
        lambda organization: Limits(
            api_key_requests_per_minute=3, organization_requests_per_minute=4
        ),
    )
    clients = [client_with_key(create_api_key("member")[1]) for _ in range(2)]

    codes = [clients[n % 2].get("/monitors/").status_code for n in range(5)]
    refused = clients[1].get("/monitors/")

    assert codes == [200, 200, 200, 200, 429]
    assert refused.json()["limit"] == "organization_requests_per_minute"


def test_the_organization_limit_is_600_by_default(acme):
    request = APIRequestFactory().get("/t/acme/monitors/")
    throttle = RequestThrottle()
    keys = [create_api_key("member")[1] for _ in range(6)]

    accesses = [KeyAccess(*services.usable_key(secret, "127.0.0.1")) for secret in keys]

    def ask(access: KeyAccess) -> None:
        drf = type("R", (), {"auth": access, "META": request.META})()
        throttle.allow_request(drf, None)  # type: ignore[arg-type]

    for n in range(600):
        ask(accesses[n % 6])
    with pytest.raises(TooManyAttemptsError) as refused:
        ask(accesses[0])

    assert refused.value.limit == "organization_requests_per_minute"


def test_a_persons_requests_are_still_counted_per_address(api, settings):
    settings.PULSE_RATE_LIMIT_PER_MINUTE = 2

    codes = [api.get("/monitors/").status_code for _ in range(3)]

    assert codes == [200, 200, 429]
    assert counted("api:127.0.0.1") == 3
