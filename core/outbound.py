"""The one way Pulse sends a request to a URL a customer gave.

Resolving, judging and connecting happen in one function, so no caller can connect
to an address that was not judged. Why the client is shared: docs/adr/0001-shared-http-clients.md;
the address rule: docs/adr/0015-ssrf-guard.md; the total deadline and the size limit:
docs/adr/0010-check-deadline.md.
"""

import time
import zlib
from collections.abc import Callable, Iterator, Mapping, Set
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from . import ssrf


class UserAgent(StrEnum):
    """Who Pulse says it is. Customers' firewall rules and log filters hold these
    values, so they never change: docs/adr/0001-shared-http-clients.md, amended
    2026-12-28."""

    CHECK = "Pulse-UptimeCheck"
    WEBHOOK = "Pulse-Webhook"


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
    user_agent: UserAgent,
    allowed_private_hosts: Set[str],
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

    `user_agent` replaces any User-Agent in `headers`.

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
    sent["User-Agent"] = user_agent
    sent["Accept-Encoding"] = ACCEPTED_CODINGS
    with client.stream(
        method,
        target.copy_with(host=address),
        timeout=timeout,
        headers=sent,
        content=content,
        extensions={"sni_hostname": ssrf.host_of(target)},
    ) as response:
        yield response


# The most of an answer Pulse holds in memory, decompressed.
BODY_LIMIT = 1024 * 1024

# What read_within decompresses, by Content-Encoding, as zlib's window bits.
# A deflate body whose first chunk is not zlib's is read as raw DEFLATE, as httpx
# reads it.
CODINGS = {
    "gzip": zlib.MAX_WBITS | 16,
    "x-gzip": zlib.MAX_WBITS | 16,
    "deflate": zlib.MAX_WBITS,
}
ACCEPTED_CODINGS = "gzip, deflate"

Decoder = Callable[[bytes, int], bytes]


@dataclass(frozen=True)
class Body:
    content: bytes
    cut: bool  # the answer went on past the limit; `content` is its first part


def read_within(
    response: httpx.Response, deadline: float, limit: int = BODY_LIMIT
) -> Body:
    """The body, read before `deadline` (a time.perf_counter() value), up to `limit`
    bytes once decompressed: reading stops there, with `cut` set. It also stops,
    with `cut` set, once twice `limit` bytes have come that decompress to less.

    httpx's timeout limits each wait for the next bytes, not the request as a whole,
    so a server that keeps sending a little never trips it. The deadline does:
    past it, reading stops with httpx.ReadTimeout.

    The raw bytes are decompressed here, never more than the limit at a time: httpx
    would decompress each chunk whole, and a small chunk of gzip can hold a thousand
    times its size. A body in two codings at once raises httpx.DecodingError, as a
    corrupt one does.
    """
    decode = _decoder(response)
    body = bytearray()
    received = 0
    for raw in response.iter_raw():
        received += len(raw)
        body += decode(raw, limit + 1 - len(body))
        if time.perf_counter() > deadline:
            raise httpx.ReadTimeout(
                "the response took longer than its deadline in total",
                request=response.request,
            )
        if len(body) > limit or received > 2 * limit:
            del body[limit:]
            return Body(bytes(body), cut=True)
    return Body(bytes(body), cut=False)


def _decoder(response: httpx.Response) -> Decoder:
    codings = [
        coding.strip().lower()
        for coding in response.headers.get_list("Content-Encoding", split_commas=True)
    ]
    known = [CODINGS[coding] for coding in codings if coding in CODINGS]
    if not known:
        return _as_it_came
    if len(known) > 1:
        raise httpx.DecodingError(
            "a body in more than one coding is not read", request=response.request
        )
    return _Inflater(known[0], response.request)


def _as_it_came(data: bytes, max_length: int) -> bytes:
    return data[:max_length]


class _Inflater:
    """zlib's decompressor, each call giving at most `max_length` bytes."""

    def __init__(self, wbits: int, request: httpx.Request) -> None:
        self.decompressor = zlib.decompressobj(wbits)
        self.raw_fallback = wbits == zlib.MAX_WBITS
        self.request = request

    def __call__(self, data: bytes, max_length: int) -> bytes:
        may_fall_back, self.raw_fallback = self.raw_fallback, False
        try:
            return self.decompressor.decompress(data, max_length)
        except zlib.error as exc:
            if may_fall_back:
                self.decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                return self(data, max_length)
            raise httpx.DecodingError(str(exc), request=self.request) from exc
