"""probe() against a fake HTTP transport: no network, no database. It observes;
test_verdict.py covers what an observation means.

FakeTransport (tests/conftest.py) calls our handler instead of opening a socket. The
handler either returns a Response or raises the same exception httpx would raise.
"""

import json
import ssl
import time

import httpx
import pytest

from core import outbound
from monitors.checks import probe
from monitors.models import CheckOutcome, Monitor
from monitors.verdict import Observation, Verdict, judge
from tests import loopback
from tests.conftest import FakeTransport


def make_monitor(**overrides) -> Monitor:
    # Monitor(...) without .save(): a plain in-memory object, no database needed.
    fields = {
        "name": "t",
        "url": "http://target:8000/",
        "method": "GET",
        "timeout_s": 5,
        "interval_s": 10,
    }
    return Monitor(**{**fields, **overrides})


def fake_client(handler) -> httpx.Client:
    return httpx.Client(transport=FakeTransport(handler), trust_env=False)


def raising(exc_factory):
    """A handler that raises whatever exc_factory(request) returns."""

    def handler(request):
        raise exc_factory(request)

    return handler


def test_an_answer_is_observed():
    client = fake_client(lambda request: httpx.Response(200))
    result = probe(make_monitor(), client)
    assert result == Observation(status_code=200, latency_ms=result.latency_ms)
    assert result.latency_ms >= 0


@pytest.mark.parametrize("status_code", [500, 204, 999])
def test_any_status_is_recorded_as_it_came(status_code):
    client = fake_client(lambda request: httpx.Response(status_code))
    result = probe(make_monitor(), client)
    assert (result.status_code, result.transport_error) == (status_code, None)


def test_timeout():
    client = fake_client(
        raising(lambda req: httpx.ReadTimeout("timed out", request=req))
    )
    result = probe(make_monitor(), client)
    assert (result.status_code, result.transport_error) == (None, "timeout")


def test_an_empty_answer_after_timeout_s_is_judged_a_timeout():
    """The deadline is looked at between body chunks: with no body, an answer can
    come back late and whole. The verdict reads its latency."""

    def late(request):
        time.sleep(1.05)
        return httpx.Response(200)

    monitor = make_monitor(timeout_s=1)
    observed = probe(monitor, fake_client(late))

    assert (observed.status_code, observed.transport_error) == (200, None)
    assert judge(observed, monitor, None) == Verdict(CheckOutcome.DOWN, "timeout")


def test_connection_refused():
    def handler(request):
        # httpx wraps the OS error; "from" sets __cause__ exactly like the real thing.
        raise httpx.ConnectError(
            "refused", request=request
        ) from ConnectionRefusedError()

    assert (
        probe(make_monitor(), fake_client(handler)).transport_error
        == "connection_refused"
    )


def test_dns_failure(dns):
    dns["target"] = []  # the name does not resolve
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200)

    result = probe(make_monitor(), fake_client(handler))

    assert (result.status_code, result.transport_error) == (None, "dns")
    assert sent == [], "there is no address to send a request to"


def test_other_network_error_is_classified_as_error():
    # a ConnectError with no refused, TLS or DNS cause underneath
    client = fake_client(raising(lambda req: httpx.ConnectError("reset", request=req)))
    assert probe(make_monitor(), client).transport_error == "error"


@pytest.mark.parametrize(
    "cause",
    [
        ssl.SSLCertVerificationError(1, "certificate has expired"),
        ssl.SSLError(1, "tlsv1 alert protocol version"),
    ],
)
def test_a_tls_failure_is_classified_as_tls(cause):
    def handler(request):
        raise httpx.ConnectError("handshake failed", request=request) from cause

    assert probe(make_monitor(), fake_client(handler)).transport_error == "tls"


def test_a_tls_failure_deep_in_the_chain_is_tls():
    def handler(request):
        wrapped = OSError("read failed")
        wrapped.__cause__ = ssl.SSLError(1, "bad record mac")
        raise httpx.ReadError("read failed", request=request) from wrapped

    assert probe(make_monitor(), fake_client(handler)).transport_error == "tls"


def test_a_handshake_that_times_out_is_a_timeout():
    def handler(request):
        raise httpx.ConnectTimeout(
            "handshake timed out", request=request
        ) from ssl.SSLError(1, "handshake timed out")

    assert probe(make_monitor(), fake_client(handler)).transport_error == "timeout"


def test_an_expired_certificate_is_down_with_tls(
    dns, settings, loopback_can_be_allowed
):
    dns["expired.test"] = ["127.0.0.1"]
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["expired.test"]

    with loopback.expired_tls_server() as port:
        monitor = make_monitor(url=f"https://expired.test:{port}/")
        observed = probe(monitor)

    assert (observed.status_code, observed.transport_error) == (None, "tls")
    assert judge(observed, monitor, None) == Verdict(CheckOutcome.DOWN, "tls")


def test_without_a_client_it_uses_the_shared_probe_client(monkeypatch):
    shared = fake_client(lambda request: httpx.Response(200))
    monkeypatch.setattr(outbound, "client", lambda: shared)

    assert probe(make_monitor()).status_code == 200
    assert not shared.is_closed, "the shared client outlives the check"


def test_building_the_client_is_not_counted_as_latency(monkeypatch):
    def slow_to_build() -> httpx.Client:
        time.sleep(0.05)
        return fake_client(lambda request: httpx.Response(200))

    monkeypatch.setattr(outbound, "client", slow_to_build)

    assert probe(make_monitor()).latency_ms < 50


def test_sends_the_monitors_timeout():
    seen = {}

    def handler(request):
        seen["timeout"] = request.extensions["timeout"]
        return httpx.Response(200)

    probe(make_monitor(timeout_s=7), fake_client(handler))
    assert seen["timeout"] == {"connect": 7, "read": 7, "write": 7, "pool": 7}


def dripping(pause_s: float, chunks: int | None = None):
    """A response body that arrives one byte at a time, forever unless told otherwise."""
    sent = 0
    while chunks is None or sent < chunks:
        time.sleep(pause_s)
        sent += 1
        yield b"."


def test_a_response_that_keeps_trickling_past_the_timeout_is_a_timeout():
    """Never silent for long enough to trip httpx's own timeout, and never finished."""
    client = fake_client(lambda request: httpx.Response(200, content=dripping(0.2)))

    result = probe(make_monitor(timeout_s=1), client)

    assert (result.status_code, result.transport_error) == (None, "timeout")
    assert 1000 <= result.latency_ms < 1500


def test_a_slow_response_that_finishes_within_the_timeout_is_fine():
    client = fake_client(
        lambda request: httpx.Response(200, content=dripping(0.02, chunks=3))
    )

    result = probe(make_monitor(timeout_s=1), client)
    assert (result.status_code, result.transport_error) == (200, None)


def test_latency_is_measured_in_milliseconds():
    def slow(request):
        time.sleep(0.02)
        return httpx.Response(200)

    latency = probe(make_monitor(), fake_client(slow)).latency_ms
    assert 20 <= latency < 1000


# --- JSON assertions (deep health checks) ------------------------------------------

DEEP = {
    "Database(alias='default')": "OK",
    "Redis(db=0, host='shop-redis', port=6379)": "OK",
}
HEALTHY = {**DEEP, "Storage(alias='default')": "unavailable: no bucket"}


def json_response(status: int, body) -> httpx.Response:
    return httpx.Response(status, json=body)


def test_assertions_are_read_from_the_body_whatever_the_status():
    # The deep check answers 500 because storage is down, but the keys we care about are OK.
    client = fake_client(lambda request: json_response(500, HEALTHY))
    result = probe(make_monitor(assertions=DEEP), client)
    assert result.assertions_held is True
    assert result.status_code == 500  # still recorded, for the operator
    assert result.transport_error is None


def test_without_assertions_none_are_read():
    client = fake_client(lambda request: json_response(200, HEALTHY))
    assert probe(make_monitor(), client).assertions_held is None


@pytest.mark.parametrize(
    "body",
    [
        {
            **HEALTHY,
            "Redis(db=0, host='shop-redis', port=6379)": "unavailable: refused",
        },
        {"Database(alias='default')": "OK"},  # redis key missing
        ["not", "an", "object"],
    ],
)
def test_assertions_fail_when_a_key_is_wrong_or_missing(body):
    client = fake_client(lambda request: json_response(200, body))
    result = probe(make_monitor(assertions=DEEP), client)
    assert result.assertions_held is False


def test_assertions_fail_on_a_non_json_body():
    client = fake_client(lambda request: httpx.Response(200, text="<html>fine</html>"))
    result = probe(make_monitor(assertions=DEEP), client)
    assert result.assertions_held is False


def test_assertions_fail_on_a_body_cut_at_the_limit():
    """Whole, this body is a JSON object with the key; only its first part is read,
    and an object not seen to its end is not judged to hold."""
    body = json.dumps(DEEP).encode() + b" " * outbound.BODY_LIMIT
    client = fake_client(lambda request: httpx.Response(200, content=body))

    result = probe(make_monitor(assertions=DEEP), client)

    assert (result.status_code, result.assertions_held) == (200, False)
    assert result.transport_error is None


def test_assertions_fail_on_json_nested_deeper_than_python_reads():
    body = b"[" * 100_000 + b"]" * 100_000
    client = fake_client(lambda request: httpx.Response(200, content=body))

    result = probe(make_monitor(assertions=DEEP), client)

    assert (result.status_code, result.assertions_held) == (200, False)


def test_assertions_still_hold_on_a_body_of_exactly_the_limit():
    body = json.dumps(DEEP).encode()
    body += b" " * (outbound.BODY_LIMIT - len(body))
    client = fake_client(lambda request: httpx.Response(200, content=body))

    assert probe(make_monitor(assertions=DEEP), client).assertions_held is True


@pytest.mark.parametrize(
    "body, headers",
    [
        (lambda: loopback.zeros(64 * 1024 * 1024), {}),
        (
            lambda: loopback.gzipped_zeros(64 * 1024 * 1024),
            {"Content-Encoding": "gzip"},
        ),
    ],
    ids=["plain", "gzip"],
)
@pytest.mark.parametrize("assertions", [None, DEEP], ids=["status", "assertions"])
def test_a_large_fast_answer_is_judged_on_its_first_part_in_bounded_memory(
    settings, loopback_can_be_allowed, body, headers, assertions
):
    """A target any team member chose sends 64 MiB as fast as loopback goes: the
    check holds no more than the limit, and the answer counts as it came."""
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["127.0.0.1"]
    outbound.client()  # built before memory is measured: its TLS context is large

    with loopback.streaming_server(200, body, headers) as url:
        with loopback.memory_peak() as peak:
            result = probe(make_monitor(url=url, assertions=assertions))

    assert peak[0] < 4 * outbound.BODY_LIMIT
    assert (result.status_code, result.transport_error) == (200, None)
    assert result.assertions_held is (False if assertions else None)


def test_assertions_ask_for_json_and_plain_checks_do_not():
    seen = {}

    def handler(request):
        seen["accept"] = request.headers["accept"]
        return json_response(200, HEALTHY)

    probe(make_monitor(assertions=DEEP), fake_client(handler))
    assert seen["accept"] == "application/json"
    probe(make_monitor(), fake_client(handler))
    assert seen["accept"] == "*/*"  # httpx's default: the target decides the format


def test_network_errors_still_classify_with_assertions():
    client = fake_client(raising(lambda req: httpx.ReadTimeout("t", request=req)))
    result = probe(make_monitor(assertions=DEEP), client)
    assert (result.transport_error, result.assertions_held) == ("timeout", None)


def test_uses_the_monitors_method_host_and_path():
    seen = {}

    def handler(request):
        seen["method"], seen["host"] = request.method, request.headers["host"]
        seen["path"] = request.url.raw_path.decode()
        return httpx.Response(200)

    probe(make_monitor(method="HEAD", url="http://x:1/ht/?a=1"), fake_client(handler))
    assert seen == {"method": "HEAD", "host": "x:1", "path": "/ht/?a=1"}


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda req: httpx.ReadTimeout("t", request=req),
        lambda req: httpx.ConnectError("c", request=req),
        lambda req: httpx.RemoteProtocolError("p", request=req),
    ],
)
def test_never_raises(exc_factory):
    client = fake_client(raising(exc_factory))
    result = probe(make_monitor(), client)  # must not raise
    assert result.transport_error is not None


def test_a_url_httpx_cannot_parse_is_a_failed_check_not_a_crash():
    client = fake_client(lambda request: httpx.Response(200))

    result = probe(make_monitor(url="http://[not-an-address]/"), client)

    assert (result.status_code, result.transport_error) == (None, "error")
