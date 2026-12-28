"""No request for a customer reaches Pulse's own Postgres or Redis, whatever an allow
list names (docs/adr/0071-addresses-no-allow-list-opens.md)."""

import socket

import httpx
import pytest

from core import outbound, own_services, ssrf
from tests.conftest import FakeDNS, FakeTransport

POSTGRES = "172.18.0.2"
REDIS = "172.18.0.3"
TARGET = "172.18.0.9"


@pytest.fixture(autouse=True)
def on_a_private_network(settings, monkeypatch, dns) -> None:
    configure(settings, monkeypatch, postgres="db", redis="redis://cache:6379/1")
    settings.CELERY_BROKER_URL = "redis://cache:6379/0"
    dns["db"] = [POSTGRES]
    dns["cache"] = [REDIS]


def configure(settings, monkeypatch, *, postgres: str, redis: str) -> None:
    monkeypatch.setitem(settings.DATABASES["default"], "HOST", postgres)
    settings.PULSE_REDIS_URL = redis


def safe_address(url: str, *allowed: str) -> str:
    return ssrf.safe_address(url, allowed_private_hosts=frozenset(allowed))


# --- where they are -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("redis://cache:6379/1", "cache"),
        ("rediss://cache/1", "cache"),
        ("redis://user:p%40ss@cache:6379/1", "cache"),
        ("redis://:secret@10.0.0.7:6379", "10.0.0.7"),
        ("redis://[fd12::7]:6379/1", "fd12::7"),
    ],
    ids=["a port", "TLS, no port", "a user", "IPv4", "IPv6"],
)
def test_the_host_of_a_redis_url(settings, monkeypatch, url, host):
    configure(settings, monkeypatch, postgres="db", redis=url)
    settings.CELERY_BROKER_URL = url

    assert own_services.hosts() == {"db", host}


def test_every_broker_of_a_list_counts(settings):
    settings.CELERY_BROKER_URL = "redis://one:6379/0;redis://two:6379/0"

    assert own_services.hosts() == {"db", "cache", "one", "two"}


def test_every_postgres_of_a_list_counts(settings, monkeypatch):
    """libpq tries the hosts of a comma-separated list in turn."""
    configure(settings, monkeypatch, postgres="db1,db2", redis="redis://cache/1")

    assert own_services.hosts() == {"db1", "db2", "cache"}


@pytest.mark.parametrize("path", ["", "/var/run/postgresql", "@pulse"])
def test_a_socket_has_no_host(settings, monkeypatch, path):
    configure(settings, monkeypatch, postgres=path, redis="unix:///run/redis.sock")
    settings.CELERY_BROKER_URL = "redis+socket:///run/redis.sock"

    assert own_services.hosts() == frozenset()


# --- refused ------------------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://db/", "http://DB.:5432/", "http://cache:80/"])
def test_refused_by_name_with_nothing_looked_up(dns: FakeDNS, url):
    with pytest.raises(ssrf.BlockedAddress):
        safe_address(url, "db", "cache")

    assert dns.lookups == []


def test_refused_by_name_on_a_public_address_too(dns):
    dns["db"] = ["93.184.216.34"]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address("http://db:5432/")


def test_the_configured_name_may_be_written_in_capitals_with_a_final_dot(
    settings, monkeypatch
):
    configure(settings, monkeypatch, postgres="DB.Internal.", redis="redis://Cache./1")

    for host in ("db.internal", "cache"):
        with pytest.raises(ssrf.BlockedAddress):
            safe_address(f"http://{host}/", host)


@pytest.mark.parametrize(
    "addresses",
    [[POSTGRES], [REDIS], [TARGET, REDIS], [f"::ffff:{POSTGRES}"]],
    ids=["Postgres", "Redis", "one of several", "mapped to IPv6"],
)
def test_a_listed_name_that_is_their_address_is_refused(dns, addresses):
    dns["alias"] = addresses

    with pytest.raises(ssrf.BlockedAddress):
        safe_address("http://alias:8000/", "alias")


def test_they_are_looked_up_by_the_name_as_configured(settings, monkeypatch, dns):
    """Without its final dot a name goes through the resolver's search domains, and can
    be another host's."""
    configure(settings, monkeypatch, postgres="db.prod.", redis="redis://cache.prod./1")
    settings.CELERY_BROKER_URL = "redis://cache.prod./0"
    dns["db.prod."], dns["cache.prod."] = [POSTGRES], [REDIS]
    dns["db.prod"] = dns["cache.prod"] = [TARGET]

    for theirs in (POSTGRES, REDIS):
        dns["alias"] = [theirs]
        with pytest.raises(ssrf.BlockedAddress):
            safe_address("http://alias/", "alias")


def test_every_address_of_theirs_counts(dns):
    dns["db"] = ["172.18.0.200", POSTGRES]
    dns["alias"] = [POSTGRES]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address("http://alias/", "alias")


def test_configured_by_address_they_are_refused_by_it(settings, monkeypatch, dns):
    configure(settings, monkeypatch, postgres=POSTGRES, redis="redis://cache:6379/1")
    dns["alias"] = [POSTGRES]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address("http://alias/", "alias")


def test_another_listed_service_on_their_network_is_allowed(dns):
    dns["target"] = [TARGET]

    assert safe_address("http://target:8000/", "target") == TARGET


# --- what it costs, and when it cannot be known -------------------------------------


def test_a_public_target_looks_up_nothing_but_itself(dns):
    safe_address("https://example.com/", "example.com")

    assert dns.lookups == ["example.com"]


def test_a_private_target_no_list_names_looks_up_nothing_but_itself(dns):
    dns["target"] = [TARGET]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address("http://target/")

    assert dns.lookups == ["target"]


def test_a_listed_private_target_looks_each_of_them_up_once(dns):
    dns["target"] = [TARGET]

    safe_address("http://target/", "target")

    assert sorted(dns.lookups) == ["cache", "db", "target"]


@pytest.mark.parametrize("unknown", ["db", "cache"])
def test_nothing_is_sent_while_their_addresses_are_unknown(dns, unknown):
    dns["target"] = [TARGET]
    dns[unknown] = []
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    client = httpx.Client(transport=FakeTransport(answer), trust_env=False)
    with pytest.raises(socket.gaierror):
        with outbound.judged_request(
            client,
            "GET",
            "http://target/",
            allowed_private_hosts=frozenset({"target"}),
            timeout=5,
            user_agent=outbound.UserAgent.CHECK,
        ):
            pass

    assert sent == []
