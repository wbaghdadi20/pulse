"""Checks must not reach addresses that only Pulse can reach (SSRF).

Three layers, tested in this order: which addresses are forbidden, which URLs
that makes unsafe, and the two places the rule is applied: when a monitor is
created or edited, and again on every check.
"""

import ipaddress
import socket

import httpx
import pytest
from django.conf import settings
from django.urls import reverse
from hypothesis import given
from hypothesis import strategies as st

from core import outbound, own_services, ssrf
from monitors import services
from monitors.checks import probe
from monitors.models import Check, Monitor
from tests.conftest import MONITOR_PAYLOAD, FakeDNS, FakeTransport

DOCKER = "172.18.0.3"  # what a Compose service name resolves to
METADATA = "169.254.169.254"  # hands out the server's credentials on AWS and GCP
AZURE_PLATFORM = "168.63.129.16"  # Azure's own services, from inside any of its VMs

FORBIDDEN = [
    "127.0.0.1",
    "127.8.9.10",
    "10.0.0.5",
    DOCKER,
    "192.168.1.1",
    METADATA,
    "100.64.0.1",
    "100.100.100.200",
    "0.0.0.0",
    "192.0.2.1",
    "224.0.0.1",
    "240.0.0.1",
    "255.255.255.255",
    "::1",
    "::",
    "::ffff:127.0.0.1",
    f"::ffff:{METADATA}",
    "64:ff9b::7f00:1",
    "fe80::1",
    "fd00::1",
    "ff02::1",
    "fec0::1",
    "feff::1",
    AZURE_PLATFORM,
    f"::ffff:{AZURE_PLATFORM}",
    "161.26.0.10",
    "166.8.0.1",
    "166.11.255.254",
    "199.36.153.4",
    "199.36.153.11",
    "::ffff:199.36.153.8",
    "2600:2d00:2:1000::",
    "2600:2d00:2:20ff:ffff:ffff:ffff:ffff",
]
# Starts like an encoded international name and does not decode.
MALFORMED_IDN = "https://xn--99999999999.example/"
PUBLIC = ["93.184.216.34", "8.8.8.8", "1.1.1.1", "2606:4700::1111"]
PUBLIC += ["168.63.129.15", "168.63.129.17"]
PUBLIC += ["161.25.255.255", "161.27.0.0", "166.7.255.255", "166.12.0.0"]
PUBLIC += ["199.36.153.3", "199.36.153.12"]
PUBLIC += ["2600:2d00:2:fff::1", "2600:2d00:2:1100::", "2600:2d00:2:2100::"]

# --- which addresses ------------------------------------------------------------


@pytest.mark.parametrize("address", FORBIDDEN)
def test_addresses_off_the_public_internet_are_forbidden(address):
    assert ssrf.is_forbidden(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", PUBLIC)
def test_public_addresses_are_not(address):
    assert not ssrf.is_forbidden(ipaddress.ip_address(address))


def test_the_usual_five_properties_miss_shared_address_space():
    """Why is_forbidden also asks is_global: this is a real metadata address."""
    ip = ipaddress.ip_address("100.100.100.200")

    usual_five = (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
    )

    assert not usual_five
    assert ssrf.is_forbidden(ip)


@pytest.mark.parametrize("address", ["224.0.0.1", "64:ff9b::7f00:1"])
def test_is_global_alone_would_let_multicast_and_nat64_through(address):
    """And why the five stay: these count as global."""
    ip = ipaddress.ip_address(address)

    assert ip.is_global
    assert ssrf.is_forbidden(ip)


@pytest.mark.parametrize(
    "address",
    ["fec0::1", AZURE_PLATFORM, "161.26.0.10", "166.8.0.1"]
    + ["199.36.153.4", "199.36.153.8", "2600:2d00:2:1000::", "2600:2d00:2:2000::"],
)
def test_python_calls_site_local_and_providers_services_public(address):
    """Why is_forbidden names them."""
    ip = ipaddress.ip_address(address)

    assert ip.is_global
    assert not (ip.is_private or ip.is_reserved)
    assert ssrf.is_forbidden(ip)


@given(
    st.sampled_from(
        ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"]
        + ["169.254.0.0/16", "100.64.0.0/10", "fc00::/7", "fe80::/10", "fec0::/10"]
        + ["161.26.0.0/16", "166.8.0.0/14", "199.36.153.4/30", "199.36.153.8/30"]
        + ["2600:2d00:2:1000::/56", "2600:2d00:2:2000::/56"]
    ).flatmap(lambda network: st.ip_addresses(network=network))
)
def test_every_address_in_a_private_range_is_forbidden(ip):
    assert ssrf.is_forbidden(ip)


def safe_address(url: str) -> str:
    return ssrf.safe_address(
        url, allowed_private_hosts=frozenset(settings.PULSE_ALLOWED_PRIVATE_HOSTS)
    )


# --- which URLs -----------------------------------------------------------------


def test_a_host_on_a_public_address_is_safe_and_that_address_is_returned(dns):
    dns["example.com"] = ["93.184.216.34"]

    assert safe_address("https://example.com/health") == "93.184.216.34"


@pytest.mark.parametrize("address", FORBIDDEN)
def test_a_name_pointing_at_a_forbidden_address_is_blocked(dns, address):
    """The name looks harmless; only the address it resolves to gives it away."""
    dns["innocent.example.com"] = [address]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address("http://innocent.example.com/")


def test_one_forbidden_address_among_several_blocks_the_host(dns):
    dns["mixed.example.com"] = ["93.184.216.34", "127.0.0.1"]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address("http://mixed.example.com/")


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.1/",
        "http://0x7f.0.0.1/",
        "http://2130706433/",
        "http://017700000001/",
        "http://localhost/",
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        f"http://{METADATA}/latest/meta-data/",
    ],
)
def test_every_spelling_of_a_forbidden_address_is_blocked(
    dns: FakeDNS, monkeypatch, url
):
    """With the real resolver: it is what turns 127.1 and 2130706433 into 127.0.0.1.
    None of these needs the network."""
    monkeypatch.setattr(ssrf, "resolve", dns.real)

    with pytest.raises(ssrf.BlockedAddress):
        safe_address(url)


def test_a_name_that_does_not_resolve_is_not_blocked_it_just_fails(dns):
    dns["not-registered-yet.example"] = []

    with pytest.raises(socket.gaierror):
        safe_address("http://not-registered-yet.example/")


@pytest.mark.parametrize("host", ["a..b", "a" * 300 + ".com"])
def test_a_name_that_cannot_exist_counts_as_not_resolving(dns, monkeypatch, host):
    monkeypatch.setattr(ssrf, "resolve", dns.real)

    with pytest.raises(socket.gaierror):
        safe_address(f"http://{host}/")


# --- our own targets ------------------------------------------------------------


@pytest.fixture
def allow_flaky(settings, dns) -> None:
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["flaky", "shop"]
    for host in (
        "flaky",
        "flaky.",
        "shop",
        "postgres",
        "flaky.evil.example",
        "notflaky",
    ):
        dns[host] = [DOCKER]


@pytest.mark.parametrize(
    "url", ["http://flaky:8000/health", "http://shop:8000/ht/", "http://FLAKY./"]
)
def test_an_allow_listed_host_may_be_on_a_private_address(allow_flaky, url):
    assert safe_address(url) == DOCKER


@pytest.mark.parametrize(
    "url",
    ["http://postgres:5432/", "http://flaky.evil.example/", "http://notflaky/"],
    ids=["another private host", "the name as a subdomain", "the name as a suffix"],
)
def test_the_allow_list_matches_whole_hostnames_only(allow_flaky, url):
    with pytest.raises(ssrf.BlockedAddress):
        safe_address(url)


@pytest.mark.parametrize("listed", ["straße.example", "xn--strae-oqa.example"])
@pytest.mark.parametrize("asked", ["straße.example", "xn--strae-oqa.example"])
def test_an_international_name_is_allowed_however_it_is_written(
    settings, dns, listed, asked
):
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = [listed]
    dns["xn--strae-oqa.example"] = [DOCKER]

    assert safe_address(f"http://{asked}/") == DOCKER


@pytest.mark.parametrize("asked", ["erp.internal", "erp.internal."])
def test_an_entry_with_a_final_dot_opens_its_host(settings, dns, asked):
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["erp.internal."]
    dns[asked] = [DOCKER]

    assert safe_address(f"http://{asked}/") == DOCKER


def test_a_name_that_only_resembles_an_allowed_one_is_not_allowed(settings, dns):
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["strasse.example", "not a host/"]
    dns["xn--strae-oqa.example"] = [DOCKER]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address("http://straße.example/")


def test_with_an_empty_allow_list_no_private_host_is_allowed(settings, dns):
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = []
    dns["flaky"] = [DOCKER]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address("http://flaky:8000/health")


# --- what no allow list opens ---------------------------------------------------------

# In a private range, and the cloud's own: metadata, DNS, time.
PLATFORM = [
    "100.100.2.136",
    "100.100.2.138",
    "fd00:ec2::254",
    "fd00:ec2::253",
    "fd00:ec2::123",
    "fd20:ce::254",
    "fd00:c1::a9fe:a9fe",
    "fd00:42::42",
]
OPENABLE = [
    "10.0.0.5",
    DOCKER,
    "172.31.255.255",
    "192.168.1.1",
    "100.64.0.1",
    "fd00::1",
    "::ffff:10.0.0.5",
]
NEVER = [address for address in FORBIDDEN if address not in OPENABLE] + PLATFORM
NEVER += [
    "2002:a00:5::1",  # 10.0.0.5 in 6to4
    "64:ff9b::a00:5",  # and in NAT64
    "64:ff9b:1::a00:5",
    "::10.0.0.5",
    "198.18.0.1",
]


@pytest.fixture
def listed(settings) -> str:
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["listed"]
    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = ["listed"]
    return "http://listed:8000/"


@pytest.mark.parametrize("address", OPENABLE)
def test_a_listed_name_opens_a_private_address(dns, listed, address):
    dns["listed"] = [address]

    assert safe_address(listed) == address


@pytest.mark.parametrize("address", NEVER)
def test_a_listed_name_opens_nothing_else(dns, listed, address):
    dns["listed"] = [address]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address(listed)


@pytest.mark.parametrize("beside", [DOCKER, "93.184.216.34"], ids=["private", "public"])
@pytest.mark.parametrize("never", ["127.0.0.1", METADATA, "fd00:ec2::254"])
def test_every_address_of_a_listed_name_is_judged(dns, listed, beside, never):
    for addresses in ([beside, never], [never, beside]):
        dns["listed"] = addresses

        with pytest.raises(ssrf.BlockedAddress):
            safe_address(listed)


def test_a_listed_name_with_a_private_and_a_public_address_is_allowed(dns, listed):
    dns["listed"] = ["1.1.1.1", DOCKER]

    assert safe_address(listed) == "1.1.1.1"


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.1", "0x7f.0.0.1", "2130706433", "localhost", "[::1]"]
)
def test_loopback_listed_in_any_spelling_stays_refused(
    dns: FakeDNS, settings, monkeypatch, host
):
    monkeypatch.setattr(ssrf, "resolve", dns.real)
    monkeypatch.setattr(own_services, "hosts", frozenset)
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = [host, host.strip("[]")]

    with pytest.raises(ssrf.BlockedAddress):
        safe_address(f"http://{host}/")


@given(
    st.ip_addresses()
    | st.sampled_from(ssrf.GRANTABLE).flatmap(
        lambda network: st.ip_addresses(network=network)
    )
    | st.sampled_from(ssrf.PLATFORM).flatmap(
        lambda network: st.ip_addresses(network=network)
    )
)
def test_whatever_is_listed_an_address_called_is_public_or_private_and_no_platforms(ip):
    def look_up(host: str, port: int) -> list[str]:
        return [str(ip)] if host == "listed" else ["192.0.2.1"]

    judged = getattr(ip, "ipv4_mapped", None) or ip
    expected = not ssrf.is_forbidden(ip) or (
        any(judged in network for network in ssrf.GRANTABLE)
        and not any(judged in network for network in ssrf.PLATFORM)
    )
    try:
        ssrf.safe_address(
            "http://listed/",
            allowed_private_hosts=frozenset({"listed"}),
            look_up=look_up,
        )
    except ssrf.BlockedAddress:
        assert not expected
    else:
        assert expected


# --- when a monitor is created or edited -------------------------------------------

pytest_db = pytest.mark.django_db


def create(api, url: str):
    return api.post(reverse("monitor-list"), {**MONITOR_PAYLOAD, "url": url}, "json")


@pytest_db
@pytest.mark.parametrize(
    "url, resolves_to",
    [
        ("http://postgres:5432/", DOCKER),
        ("http://redis:6379/", DOCKER),
        (f"http://{METADATA}/", METADATA),
        (f"http://{AZURE_PLATFORM}/", AZURE_PLATFORM),
        ("http://[fec0::1]/", "fec0::1"),
        ("http://127.0.0.1/", "127.0.0.1"),
        ("http://localhost:8000/health", "127.0.0.1"),
        ("http://rebind.attacker.example/", "10.0.0.5"),
    ],
)
def test_a_monitor_for_an_internal_address_is_rejected(api, dns, url, resolves_to):
    dns[httpx.URL(url).host] = [resolves_to]

    response = create(api, url)

    assert response.status_code == 400
    assert set(response.json()) == {"url"}
    assert resolves_to not in response.content.decode() or resolves_to in url
    assert not Monitor.objects.exists()


@pytest_db
@pytest.mark.parametrize("url", ["http://flaky:8000/health", "http://shop:8000/ht/"])
def test_a_monitor_for_an_allow_listed_target_is_created(api, allow_flaky, url):
    assert create(api, url).status_code == 201


@pytest_db
@pytest.mark.parametrize("address", ["127.0.0.1", METADATA, "fd00:ec2::254"])
def test_a_monitor_for_a_listed_name_on_an_address_nothing_opens_is_rejected(
    api, dns, listed, address
):
    dns["listed"] = [address]

    response = create(api, listed)

    assert response.status_code == 400
    assert address not in response.content.decode()


@pytest_db
def test_a_monitor_cannot_be_edited_to_point_at_an_internal_address(api, monitor, dns):
    dns["postgres"] = [DOCKER]

    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"url": "http://postgres:5432/"},
        format="json",
    )

    assert response.status_code == 400
    monitor.refresh_from_db()
    assert monitor.url == MONITOR_PAYLOAD["url"]


@pytest_db
def test_a_monitor_for_a_name_that_does_not_resolve_yet_is_created(api, dns):
    dns["launching-soon.example"] = []

    assert create(api, "http://launching-soon.example/").status_code == 201


@pytest_db
@pytest.mark.parametrize(
    "url",
    ["http://[not-an-address]/", "http://example.com/\x7f", MALFORMED_IDN],
    ids=["brackets without an IPv6 address", "a control character", "malformed IDN"],
)
def test_a_url_that_cannot_be_parsed_is_a_400(api, monitor, url):
    edit = reverse("monitor-detail", args=[monitor.pk])

    for response in (create(api, url), api.patch(edit, {"url": url}, format="json")):
        assert response.status_code == 400
        assert set(response.json()) == {"url"}


# --- on every check -------------------------------------------------------------


@pytest_db
def test_a_saved_url_whose_host_no_longer_decodes_is_a_failed_check(monitor):
    """Accepted when it was saved: a later idna refuses more names."""
    Monitor.objects.filter(pk=monitor.pk).update(url=MALFORMED_IDN)
    monitor.refresh_from_db()

    result = services.check_monitor(monitor)

    assert (result["outcome"], result["error_type"]) == ("down", "error")
    assert Check.objects.get().error_type == Check.ErrorType.ERROR


class Target:
    """An httpx transport that records what it was sent and answers 200."""

    def __init__(self, response: httpx.Response | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.response = response or httpx.Response(200)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response

    @property
    def client(self) -> httpx.Client:
        return httpx.Client(transport=FakeTransport(self.handle), trust_env=False)


def monitor_for(url: str) -> Monitor:
    return Monitor(**{**MONITOR_PAYLOAD, "url": url})


def test_a_host_that_now_resolves_to_an_internal_address_is_not_called(dns):
    """It was public when the monitor was created. DNS changed since."""
    dns["rebind.attacker.example"] = ["127.0.0.1"]
    target = Target()

    result = probe(monitor_for("http://rebind.attacker.example/"), target.client)

    assert (result.status_code, result.transport_error) == (None, "blocked")
    assert target.requests == []


def test_a_listed_name_that_moved_to_loopback_since_it_was_saved_is_not_called(
    dns, listed
):
    monitor, target = monitor_for(listed), Target()
    dns["listed"] = [DOCKER]
    assert probe(monitor, target.client).status_code == 200

    dns["listed"] = ["127.0.0.1"]

    assert probe(monitor, target.client).transport_error == "blocked"
    assert len(target.requests) == 1


def test_the_request_goes_to_the_address_that_was_judged(dns):
    dns["example.com"] = ["93.184.216.34"]
    target = Target()

    probe(monitor_for("http://example.com:8080/health?deep=1"), target.client)

    (request,) = target.requests
    assert request.url == "http://93.184.216.34:8080/health?deep=1"
    assert request.headers["host"] == "example.com:8080"


def test_https_still_verifies_the_certificate_against_the_name(dns):
    dns["example.com"] = ["93.184.216.34"]
    target = Target()

    probe(monitor_for("https://example.com/"), target.client)

    (request,) = target.requests
    assert request.url.host == "93.184.216.34"
    assert request.extensions["sni_hostname"] == "example.com"


def test_the_name_is_looked_up_once_per_check_so_the_answer_cannot_change(dns):
    """DNS rebinding: public for the lookup that is judged, internal for the next.
    There is no next: the connection uses the judged answer."""
    answers = iter([["93.184.216.34"], ["127.0.0.1"]])
    lookups = []

    def rebinding(host: str, port: int) -> list[str]:
        lookups.append(host)
        return next(answers)

    target = Target()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ssrf, "resolve", rebinding)
        result = probe(monitor_for("http://rebind.attacker.example/"), target.client)

    assert (result.status_code, result.transport_error) == (200, None)
    assert lookups == ["rebind.attacker.example"]
    assert [request.url.host for request in target.requests] == ["93.184.216.34"]


def test_a_redirect_to_an_internal_address_is_not_followed():
    redirect = httpx.Response(302, headers={"Location": "http://127.0.0.1:6379/"})
    target = Target(redirect)

    result = probe(monitor_for("http://example.com/"), target.client)

    assert (result.status_code, result.transport_error) == (302, None)
    assert len(target.requests) == 1


def test_a_redirect_from_a_listed_name_is_not_followed_either(dns, listed):
    dns["listed"] = [DOCKER]
    target = Target(httpx.Response(302, headers={"Location": "http://127.0.0.1/"}))

    assert probe(monitor_for(listed), target.client).status_code == 302
    assert [request.url.host for request in target.requests] == [DOCKER]


def test_the_shared_probe_client_never_follows_redirects_or_uses_a_proxy():
    client = outbound.client()

    assert client.follow_redirects is False
    assert client.trust_env is False


@pytest_db
def test_a_blocked_check_is_recorded_like_any_other_failure(monitor, dns):
    dns["target"] = [DOCKER]

    result = services.check_monitor(monitor)

    assert (result["outcome"], result["error_type"]) == ("down", "blocked")
    assert Check.objects.get().error_type == Check.ErrorType.BLOCKED


@pytest_db
def test_an_allow_listed_target_is_checked(monitor, allow_flaky, monkeypatch):
    Monitor.objects.filter(pk=monitor.pk).update(url="http://flaky:8000/health")
    monitor.refresh_from_db()
    target = Target()
    monkeypatch.setattr(outbound, "client", lambda: target.client)

    result = services.check_monitor(monitor)

    assert result["ok"] is True
    assert target.requests[0].url == f"http://{DOCKER}:8000/health"
    assert target.requests[0].headers["User-Agent"] == "Pulse-UptimeCheck"


@pytest_db
def test_a_check_now_names_itself_as_a_scheduled_check_does(api, monitor, monkeypatch):
    target = Target()
    monkeypatch.setattr(outbound, "client", lambda: target.client)

    assert api.post(f"/monitors/{monitor.pk}/check/").status_code == 200

    (request,) = target.requests
    assert request.headers["User-Agent"] == "Pulse-UptimeCheck"
