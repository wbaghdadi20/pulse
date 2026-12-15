"""The one way Pulse requests a URL a customer gave: core.outbound.

`judged_request` is tested on httpx.MockTransport (what is sent, and where); the
client's connections and cookies against a real socket on loopback (`server`,
tests/loopback.py), because a mocked transport has none.
"""

import time

import httpx
import pytest

from core import outbound, ssrf
from tests import loopback
from tests.conftest import FakeDNS

NO_PRIVATE_HOSTS: frozenset[str] = frozenset()


class Target:
    """Answers every request with `response` and keeps what it was sent."""

    def __init__(self, response: httpx.Response | None = None) -> None:
        self.response = response or httpx.Response(200, content=b"ok")
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response

    @property
    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle), trust_env=False)


def send(client: httpx.Client, url: str, **kwargs) -> int:
    with outbound.judged_request(
        client,
        "GET",
        url,
        allowed_private_hosts=kwargs.pop("allowed_private_hosts", NO_PRIVATE_HOSTS),
        timeout=5,
        **kwargs,
    ) as response:
        return response.status_code


# --- the client ---------------------------------------------------------------------


def test_the_client_is_built_once_per_process():
    assert outbound.client() is outbound.client()


def test_the_client_never_follows_redirects_or_uses_a_proxy(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    outbound.client.cache_clear()
    try:
        client = outbound.client()
    finally:
        outbound.client.cache_clear()

    assert client.follow_redirects is False
    assert client.trust_env is False


def test_the_client_opens_a_new_connection_for_every_request(server):
    for _ in range(3):
        outbound.client().get(server.url)

    assert server.connections == 3


def test_the_client_never_stores_or_sends_a_cookie(server):
    """Requests go to an IP: to a cookie jar, two sites on one address are one site."""
    outbound.client.cache_clear()
    try:
        client = outbound.client()
        for site in ("acme.example", "globex.example"):
            client.get(server.url, headers={"Host": site})
    finally:
        outbound.client.cache_clear()

    assert server.cookies == [None, None]
    assert list(client.cookies.jar) == []


# --- judged_request -----------------------------------------------------------------


def test_the_name_is_looked_up_once_and_the_judged_address_is_called(dns: FakeDNS):
    dns["example.com"] = ["93.184.216.34"]
    target = Target()

    send(target.client, "https://example.com:8080/hook?x=1")

    assert dns.lookups == ["example.com"]
    (request,) = target.requests
    assert request.url == "https://93.184.216.34:8080/hook?x=1"
    assert request.headers["host"] == "example.com:8080"
    assert request.extensions["sni_hostname"] == "example.com"


def test_the_callers_headers_and_body_are_sent(dns):
    target = Target()

    with outbound.judged_request(
        target.client,
        "POST",
        "https://example.com/hook",
        allowed_private_hosts=NO_PRIVATE_HOSTS,
        timeout=5,
        headers={"Content-Type": "application/json"},
        content=b"{}",
    ):
        pass

    (request,) = target.requests
    assert request.method == "POST"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["host"] == "example.com"
    assert request.content == b"{}"


def test_a_rebinding_name_is_asked_once():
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
        send(target.client, "http://rebind.attacker.example/")

    assert lookups == ["rebind.attacker.example"]
    assert [request.url.host for request in target.requests] == ["93.184.216.34"]


def test_a_redirect_is_returned_not_followed(dns):
    target = Target(httpx.Response(302, headers={"Location": "http://127.0.0.1:6379/"}))

    assert send(target.client, "http://example.com/") == 302
    assert len(target.requests) == 1


def test_a_blocked_host_raises_and_nothing_is_sent(dns):
    dns["internal.example"] = ["10.0.0.5"]
    target = Target()

    with pytest.raises(ssrf.BlockedAddress):
        send(target.client, "http://internal.example/")

    assert target.requests == []


def test_a_host_in_the_callers_allow_list_is_called(dns):
    dns["catcher"] = ["172.18.0.3"]
    target = Target()

    send(
        target.client,
        "http://catcher:8000/x",
        allowed_private_hosts=frozenset({"catcher"}),
    )

    assert [request.url.host for request in target.requests] == ["172.18.0.3"]


def test_only_the_callers_allow_list_counts(dns, settings):
    """Checks' PULSE_ALLOWED_PRIVATE_HOSTS never opens a private host to another
    caller: the guard reads no setting."""
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["catcher"]
    dns["catcher"] = ["172.18.0.3"]
    target = Target()

    with pytest.raises(ssrf.BlockedAddress):
        send(target.client, "http://catcher:8000/x")

    assert target.requests == []


def test_a_host_header_in_any_spelling_is_replaced_by_the_name(dns):
    target = Target()

    send(
        target.client,
        "https://example.com/hook",
        headers={"host": "internal.example", "HOST": "other.example"},
    )

    (request,) = target.requests
    assert request.headers.get_list("host") == ["example.com"]


@pytest.mark.parametrize(
    "options",
    [{"follow_redirects": True, "trust_env": False}, {"trust_env": True}],
    ids=["follows redirects", "reads proxy variables"],
)
def test_a_client_built_another_way_is_refused_before_any_lookup(dns, options):
    target = Target()
    client = httpx.Client(transport=httpx.MockTransport(target.handle), **options)

    with pytest.raises(ValueError):
        send(client, "https://example.com/")

    assert dns.lookups == []
    assert target.requests == []


# --- read_within --------------------------------------------------------------------


def test_read_within_returns_the_whole_body():
    target = Target(httpx.Response(200, content=b"all of it"))

    with target.client.stream("GET", "http://93.184.216.34/") as response:
        assert outbound.read_within(response, time.perf_counter() + 5) == b"all of it"


def test_read_within_raises_a_read_timeout_past_its_deadline():
    target = Target(httpx.Response(200, content=b"late"))

    with target.client.stream("GET", "http://93.184.216.34/") as response:
        with pytest.raises(httpx.ReadTimeout):
            outbound.read_within(response, time.perf_counter() - 1)


# --- the address a request went to ----------------------------------------------------


def test_the_address_is_read_from_the_response(dns):
    dns["site.example"] = ["93.184.216.34"]
    target = Target()

    with outbound.judged_request(
        target.client,
        "GET",
        "https://site.example/x",
        allowed_private_hosts=NO_PRIVATE_HOSTS,
        timeout=5,
    ) as response:
        assert outbound.address_of(response.request) == "93.184.216.34"


def test_the_address_is_read_from_a_failed_connection(dns):
    dns["site.example"] = ["2606:4700:4700::1111"]

    def refuses(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = httpx.Client(transport=httpx.MockTransport(refuses), trust_env=False)
    with pytest.raises(httpx.ConnectError) as failed:
        send(client, "https://site.example/x")

    assert outbound.address_of(failed.value.request) == "2606:4700:4700::1111"


# --- connecting: TCP, then the TLS handshake, under one timeout -----------------------


def connect_to(
    port: int, *, scheme: str = "https", timeout: float = 2
) -> httpx.Request:
    with pytest.raises((httpx.ConnectError, httpx.ConnectTimeout)) as failed:
        with outbound.judged_request(
            outbound.client(),
            "GET",
            f"{scheme}://site.test:{port}/",
            allowed_private_hosts=frozenset({"site.test"}),
            timeout=timeout,
        ):
            pass
    return failed.value.request


@pytest.fixture
def site(dns: FakeDNS) -> None:
    dns["site.test"] = ["127.0.0.1"]


def test_a_refused_tcp_connection_never_connected(site):
    request = connect_to(loopback.closed_port(), scheme="http")

    assert outbound.tcp_connected(request) is False


def test_a_stalled_handshake_had_its_tcp_connection(site):
    with loopback.stalled_handshake_server() as port:
        request = connect_to(port, timeout=0.3)

    assert outbound.tcp_connected(request) is True


def test_the_handshake_gets_what_tcp_left_of_the_timeout(site, monkeypatch):
    """httpcore gives TCP and TLS the whole connect timeout each. Here TCP seems
    to take 1.5 s of 2: the handshake gets the 0.5 s left, not 2 s."""
    calls = iter([0.0])
    monkeypatch.setattr(outbound, "_clock", lambda: next(calls, 1.5))
    started = time.monotonic()

    with loopback.stalled_handshake_server() as port:
        connect_to(port, timeout=2)

    assert 0.4 < time.monotonic() - started < 1.2


def test_a_request_from_elsewhere_never_connected():
    assert outbound.tcp_connected(httpx.Request("GET", "http://x.test/")) is False
