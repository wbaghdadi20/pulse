"""The one way Pulse requests a URL a customer gave: core.outbound.

`judged_request` is tested on httpx.MockTransport (what is sent, and where); the
client's connections and cookies against a real socket on loopback, because a
mocked transport has none. `server` is a throwaway HTTP/1.1 server in a thread
that counts every connection it accepts, sets a cookie on every response and
keeps the Cookie header of every request.
"""

import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from core import outbound, ssrf
from tests.conftest import FakeDNS

NO_PRIVATE_HOSTS: tuple[str, ...] = ()


class CountingServer(ThreadingHTTPServer):
    connections = 0
    cookies: list[str | None]  # one per request; None if it carried no cookie

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/"


class Handler(BaseHTTPRequestHandler):
    server: CountingServer
    protocol_version = "HTTP/1.1"  # keeps the connection open if the client wants to

    def setup(self) -> None:
        self.server.connections += 1
        super().setup()

    def do_GET(self) -> None:
        self.server.cookies.append(self.headers["Cookie"])
        self.send_response(200)
        self.send_header("Set-Cookie", "session=secret")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[CountingServer]:
    with CountingServer(("127.0.0.1", 0), Handler) as httpd:
        httpd.cookies = []
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield httpd
        httpd.shutdown()
        thread.join()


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
        return httpx.Client(
            transport=httpx.MockTransport(self.handle), follow_redirects=False
        )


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

    send(target.client, "http://catcher:8000/x", allowed_private_hosts=["catcher"])

    assert [request.url.host for request in target.requests] == ["172.18.0.3"]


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
