"""The one way Pulse sends a request to a URL a customer gave.

Resolving, judging and connecting happen in one function, so no caller can connect
to an address that was not judged. Why the client is shared: docs/adr/0001-shared-http-clients.md;
the address rule: docs/adr/0015-ssrf-guard.md; the total deadline: docs/adr/0010-check-deadline.md.
"""

import time
from collections.abc import Collection, Iterator, Mapping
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


@contextmanager
def judged_request(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    allowed_private_hosts: Collection[str],
    timeout: float,
    headers: Mapping[str, str] | None = None,
    content: bytes | None = None,
) -> Iterator[httpx.Response]:
    """Send the request to the address `url`'s host was judged to have; yield the
    streamed response.

    The connection goes to that address, not to the name: httpx would look the
    name up again, and that answer has not been judged. The name still travels in
    the Host header and, for https, in the TLS handshake, so virtual hosts and
    certificates work as if the name had been used.

    Raises what ssrf.safe_address raises (BlockedAddress, socket.gaierror,
    httpx.InvalidURL) before anything is sent, and httpx.HTTPError after.
    """
    address = ssrf.safe_address(url, allowed_private_hosts=allowed_private_hosts)
    target = httpx.URL(url)
    with client.stream(
        method,
        target.copy_with(host=address),
        timeout=timeout,
        headers={**(headers or {}), "Host": target.netloc.decode("ascii")},
        content=content,
        extensions={"sni_hostname": target.host},
    ) as response:
        yield response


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
