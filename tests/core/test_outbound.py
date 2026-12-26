"""The one way Pulse requests a URL a customer gave: core.outbound.

`judged_request` is tested on a fake transport (what is sent, and where); the
client's connections and cookies against a real socket on loopback (`server`,
tests/loopback.py), because a mocked transport has none.
"""

import time
import zlib

import httpx
import pytest

from core import outbound, ssrf
from tests import loopback
from tests.conftest import FakeDNS, FakeTransport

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
        return httpx.Client(transport=FakeTransport(self.handle), trust_env=False)


def send(client: httpx.Client, url: str, **kwargs) -> int:
    with outbound.judged_request(
        client,
        "GET",
        url,
        user_agent=outbound.UserAgent.CHECK,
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


@pytest.mark.parametrize(
    ("host", "encoded"),
    [
        ("xn--strae-oqa.example", "xn--strae-oqa.example"),
        ("straße.example", "xn--strae-oqa.example"),
        ("xn--0xagbn4a.example", "xn--0xagbn4a.example"),
        ("xn--mgba3gch31f060k.example", "xn--mgba3gch31f060k.example"),
        ("münchen.example", "xn--mnchen-3ya.example"),
    ],
    ids=["ß, encoded", "ß", "a final sigma", "a joiner", "ü"],
)
def test_an_international_name_is_one_name_everywhere(dns, host, encoded):
    """Python's own codec, which the lookup and TLS use on a decoded name, writes the
    first four as other domains (straße.example as strasse.example)."""
    target = Target()

    send(target.client, f"https://{host}/hook")

    (request,) = target.requests
    assert dns.lookups == [encoded]
    assert request.headers["host"] == encoded
    assert request.extensions["sni_hostname"] == encoded


def test_the_callers_headers_and_body_are_sent(dns):
    target = Target()

    with outbound.judged_request(
        target.client,
        "POST",
        "https://example.com/hook",
        user_agent=outbound.UserAgent.WEBHOOK,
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


def test_the_names_customers_filter_on_never_change():
    assert [name.value for name in outbound.UserAgent] == [
        "Pulse-UptimeCheck",
        "Pulse-Webhook",
    ]


@pytest.mark.parametrize("user_agent", outbound.UserAgent)
def test_the_request_carries_pulses_name_whatever_the_callers_headers_say(
    dns, user_agent
):
    target = Target()

    with outbound.judged_request(
        target.client,
        "GET",
        "https://example.com/",
        user_agent=user_agent,
        allowed_private_hosts=NO_PRIVATE_HOSTS,
        timeout=5,
        headers={"user-agent": "one/1.0", "USER-AGENT": "two/1.0"},
    ):
        pass

    (request,) = target.requests
    assert request.headers.get_list("user-agent") == [user_agent.value]


@pytest.mark.parametrize(
    "options",
    [{"follow_redirects": True, "trust_env": False}, {"trust_env": True}],
    ids=["follows redirects", "reads proxy variables"],
)
def test_a_client_built_another_way_is_refused_before_any_lookup(dns, options):
    target = Target()
    client = httpx.Client(transport=FakeTransport(target.handle), **options)

    with pytest.raises(ValueError):
        send(client, "https://example.com/")

    assert dns.lookups == []
    assert target.requests == []


# --- read_within --------------------------------------------------------------------

LIMIT = outbound.BODY_LIMIT
# What reading may hold at once: the body read so far, one decoded chunk, the copy
# returned. Reading the whole answer would hold at least the 64 MiB sent.
MEMORY_BOUND = 4 * LIMIT
SENT = 64 * 1024 * 1024


def read(response: httpx.Response, **kwargs) -> outbound.Body:
    return outbound.read_within(response, time.perf_counter() + 5, **kwargs)


def answered(*chunks: bytes, coding: str | None = None) -> outbound.Body:
    """read_within over an answer of these raw chunks. From an iterator: an answer
    built with `content=` bytes is decompressed by httpx as it is built."""
    headers = {"Content-Encoding": coding} if coding else {}
    target = Target(httpx.Response(200, content=iter(chunks), headers=headers))
    with target.client.stream("GET", "http://93.184.216.34/") as response:
        return read(response)


def test_read_within_returns_the_whole_body():
    assert answered(b"all of it") == outbound.Body(b"all of it", cut=False)


def test_read_within_raises_a_read_timeout_past_its_deadline():
    target = Target(httpx.Response(200, content=b"late"))

    with target.client.stream("GET", "http://93.184.216.34/") as response:
        with pytest.raises(httpx.ReadTimeout):
            outbound.read_within(response, time.perf_counter() - 1)


def test_a_body_of_exactly_the_limit_is_read_whole():
    assert answered(b"x" * LIMIT) == outbound.Body(b"x" * LIMIT, cut=False)


def test_a_body_over_the_limit_is_cut_at_the_limit():
    assert answered(b"x" * LIMIT + b"more") == outbound.Body(b"x" * LIMIT, cut=True)


def test_the_limit_can_be_lower():
    target = Target(httpx.Response(200, content=b"no_service and more"))

    with target.client.stream("GET", "http://93.184.216.34/") as response:
        assert read(response, limit=10) == outbound.Body(b"no_service", cut=True)


def deflated(data: bytes, wbits: int) -> bytes:
    compressor = zlib.compressobj(9, zlib.DEFLATED, wbits)
    return compressor.compress(data) + compressor.flush()


@pytest.mark.parametrize(
    "coding, wbits",
    [
        ("gzip", zlib.MAX_WBITS | 16),
        ("x-gzip", zlib.MAX_WBITS | 16),
        ("deflate", zlib.MAX_WBITS),
        ("deflate", -zlib.MAX_WBITS),  # raw DEFLATE, which httpx also reads
        ("Gzip", zlib.MAX_WBITS | 16),
    ],
    ids=["gzip", "x-gzip", "deflate", "raw deflate", "any case"],
)
def test_a_compressed_body_is_read_decompressed(coding, wbits):
    sent = deflated(b'{"status": "OK"}', wbits)

    assert answered(sent, coding=coding).content == b'{"status": "OK"}'


@pytest.mark.parametrize(
    "coding, wbits",
    [
        ("gzip", zlib.MAX_WBITS | 16),
        ("deflate", zlib.MAX_WBITS),
        ("deflate", -zlib.MAX_WBITS),
    ],
    ids=["gzip", "deflate", "raw deflate"],
)
def test_the_limit_counts_decompressed_bytes(coding, wbits):
    sent = deflated(bytes(10 * LIMIT), wbits)

    assert answered(sent, coding=coding) == outbound.Body(bytes(LIMIT), cut=True)


def test_bytes_that_decompress_to_nothing_are_read_up_to_twice_the_limit():
    """A gzip header whose file name never ends: nothing comes out of it."""
    header = bytes.fromhex("1f8b0808000000000003")
    sent = header + b"a" * (3 * LIMIT)

    assert answered(sent, coding="gzip") == outbound.Body(b"", cut=True)


@pytest.mark.parametrize("coding", ["identity", "br", "compress, identity"])
def test_a_coding_it_does_not_decompress_is_read_as_it_came(coding):
    """As httpx does: a coding it has no decoder for is skipped."""
    assert answered(b"as sent", coding=coding).content == b"as sent"


def test_two_codings_on_one_body_are_a_decoding_error():
    sent = deflated(deflated(b"twice", zlib.MAX_WBITS | 16), zlib.MAX_WBITS | 16)

    with pytest.raises(httpx.DecodingError):
        answered(sent, coding="gzip, gzip")


@pytest.mark.parametrize("coding", ["gzip", "deflate"])
def test_a_corrupt_compressed_body_is_a_decoding_error(coding):
    with pytest.raises(httpx.DecodingError):
        answered(b"not compressed at all", coding=coding)


def test_deflate_falls_back_to_raw_deflate_on_its_first_chunk_only():
    """As httpx does. The first chunk opens a zlib stream and a stored block; the
    second is no stored block's length, but it is a whole raw DEFLATE stream."""
    with pytest.raises(httpx.DecodingError):
        answered(
            b"\x78\x01\x00",
            deflated(b"smuggled", -zlib.MAX_WBITS),
            coding="deflate",
        )


def test_it_asks_only_for_the_codings_it_reads(dns):
    target = Target()

    send(target.client, "https://example.com/")

    (request,) = target.requests
    assert request.headers["accept-encoding"] == "gzip, deflate"


@pytest.mark.parametrize(
    "body, headers",
    [
        (lambda: loopback.zeros(SENT), {}),
        (lambda: loopback.gzipped_zeros(SENT), {"Content-Encoding": "gzip"}),
    ],
    ids=["plain", "gzip"],
)
def test_a_large_fast_answer_holds_no_more_than_the_limit_in_memory(
    loopback_can_be_allowed, body, headers
):
    client = outbound.client()  # built before memory is measured: its TLS context

    with loopback.streaming_server(200, body, headers) as url:
        with loopback.memory_peak() as peak:
            with outbound.judged_request(
                client,
                "GET",
                url,
                user_agent=outbound.UserAgent.CHECK,
                allowed_private_hosts=frozenset({"127.0.0.1"}),
                timeout=5,
            ) as response:
                read_body = read(response)

    assert peak[0] < MEMORY_BOUND
    assert read_body == outbound.Body(bytes(LIMIT), cut=True)
