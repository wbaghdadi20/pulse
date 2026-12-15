"""The one way Pulse sends a request to a URL a customer gave.

Resolving, judging and connecting happen in one function, so no caller can connect
to an address that was not judged. Why the client is shared: docs/adr/0001-shared-http-clients.md;
the address rule: docs/adr/0015-ssrf-guard.md; the total deadline: docs/adr/0010-check-deadline.md.
"""

import time
from collections.abc import Iterator, Mapping, Set
from contextlib import contextmanager
from functools import cache
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from . import ssrf


@cache
def client() -> httpx.Client:
    """Keep-alive is off: every request opens a new connection.

    No timeout here: each caller passes its own. Redirects are not followed and
    proxy variables are ignored: a request goes to the address ssrf.safe_address
    judged, and to nothing a response or the environment names. Cookies are never
    stored or sent: to a jar, sites on one address are one site.
    """
    return httpx.Client(
        limits=httpx.Limits(max_keepalive_connections=0),
        follow_redirects=False,
        trust_env=False,
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
    )


# A request's own extension key: what its connection did (Connecting).
CONNECTING = "pulse_connecting"


class Connecting:
    """httpcore's `trace` callback for one request. The TCP connection and the TLS
    handshake share one connect timeout, where httpcore gives each the whole of it;
    and it records whether the TCP connection was made, which an httpx ConnectError
    or ConnectTimeout does not say (both are raised from the handshake too).

    The handshake's timeout is changed in the dict httpcore hands to its
    `start_tls.started` event and then passes to start_tls (httpcore 1.0):
    tests/core/test_outbound.py fails if that stops working.
    """

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self.deadline: float | None = None
        self.tcp_connected = False

    def __call__(self, event: str, info: dict[str, object]) -> None:
        if event == "connection.connect_tcp.started":
            self.deadline = _clock() + self.timeout
        elif event == "connection.connect_tcp.complete":
            self.tcp_connected = True
        elif event == "connection.start_tls.started" and self.deadline is not None:
            info["timeout"] = max(self.deadline - _clock(), 0.001)


def _clock() -> float:
    return time.monotonic()


@contextmanager
def judged_request(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    allowed_private_hosts: Set[str],
    timeout: float,
    headers: Mapping[str, str] | None = None,
    content: bytes | None = None,
) -> Iterator[httpx.Response]:
    """Send the request to the address `url`'s host was judged to have; yield the
    streamed response.

    The connection goes to that address, not to the name: httpx would look the
    name up again, and that answer has not been judged. Connecting there, TCP
    and the TLS handshake together take at most `timeout` (Connecting). The name still travels in
    the Host header and, for https, in the TLS handshake, so virtual hosts and
    certificates work as if the name had been used.

    `client` is `client()`, or in tests one built the same way on a fake
    transport: a client that follows redirects or reads proxy variables is
    refused with ValueError before anything is looked up.

    Raises what ssrf.safe_address raises (BlockedAddress, socket.gaierror,
    httpx.InvalidURL) before anything is sent, and httpx.HTTPError after.
    """
    if client.follow_redirects or client.trust_env:
        raise ValueError("an outbound client follows no redirect and reads no proxy")
    address = ssrf.safe_address(url, allowed_private_hosts=allowed_private_hosts)
    target = httpx.URL(url)
    sent = httpx.Headers(headers)
    sent["Host"] = target.netloc.decode("ascii")  # replaces any spelling of it
    with client.stream(
        method,
        target.copy_with(host=address),
        timeout=timeout,
        headers=sent,
        content=content,
        extensions={
            "sni_hostname": target.host,
            "trace": (connecting := Connecting(timeout)),
            CONNECTING: connecting,
        },
    ) as response:
        yield response


def tcp_connected(request: httpx.Request) -> bool:
    """Whether a request from judged_request() got its TCP connection made, whatever
    failed after (the TLS handshake, the request, the answer)."""
    connecting = request.extensions.get(CONNECTING)
    return isinstance(connecting, Connecting) and connecting.tcp_connected


def address_of(request: httpx.Request) -> str:
    """The address a request from judged_request() went to: it sends the request
    to the judged address, the name kept in the Host header."""
    return request.url.host


def read_within(response: httpx.Response, deadline: float) -> bytes:
    """The whole body, read before `deadline` (a time.perf_counter() value).

    httpx's timeout limits each wait for the next bytes, not the request as a whole,
    so a server that keeps sending a little never trips it. The deadline does:
    past it, reading stops with httpx.ReadTimeout.
    """
    chunks = []
    for chunk in response.iter_bytes():
        chunks.append(chunk)
        if time.perf_counter() > deadline:
            raise httpx.ReadTimeout(
                "the response took longer than its deadline in total",
                request=response.request,
            )
    return b"".join(chunks)
