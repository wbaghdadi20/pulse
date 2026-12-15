import json
import socket
import ssl
import time

import httpx
from django.conf import settings

from core import outbound, ssrf

from .models import Check, Monitor
from .verdict import Observation


def probe(monitor: Monitor, client: httpx.Client | None = None) -> Observation:
    """Call the monitor's URL once and say what came back; verdict.judge() decides
    what it means.

    A failing target is a normal result for a monitor, so this never raises.

    `client` defaults to this process's outbound client (core/outbound.py). Tests
    pass one built on httpx.MockTransport instead of the network.
    """
    if client is None:
        client = outbound.client()
    started = time.perf_counter()
    headers = {}
    if monitor.assertions:
        # django-health-check and friends only return JSON when asked for it.
        headers["Accept"] = "application/json"
    try:
        # The address is judged on every check, not only when the monitor was
        # created: DNS can change.
        with outbound.judged_request(
            client,
            monitor.method,
            monitor.url,
            allowed_private_hosts=frozenset(settings.PULSE_ALLOWED_PRIVATE_HOSTS),
            timeout=monitor.timeout_s,
            headers=headers,
        ) as response:
            status_code = response.status_code
            body = outbound.read_within(response, started + monitor.timeout_s)
    except ssrf.BlockedAddress:
        return _failed(started, Check.ErrorType.BLOCKED)
    except socket.gaierror:
        return _failed(started, Check.ErrorType.DNS)
    except httpx.InvalidURL:
        return _failed(started, Check.ErrorType.ERROR)
    except httpx.HTTPError as exc:
        return _failed(started, _classify(exc))

    return Observation(
        status_code=status_code,
        latency_ms=_elapsed_ms(started),
        assertions_held=(
            _assertions_hold(body, monitor.assertions) if monitor.assertions else None
        ),
    )


def _assertions_hold(body: outbound.Body, assertions: dict[str, str]) -> bool:
    """True if the body, read to its end, is a JSON object with every asserted key at
    its expected value."""
    if body.cut:
        return False
    try:
        parsed = json.loads(body.content)
    except ValueError, RecursionError:
        return False
    if not isinstance(parsed, dict):
        return False
    return all(parsed.get(key) == expected for key, expected in assertions.items())


def _failed(started: float, error: str) -> Observation:
    return Observation(
        status_code=None, latency_ms=_elapsed_ms(started), transport_error=error
    )


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _classify(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return Check.ErrorType.TIMEOUT
    # httpx wraps the real OS error; walk the chain to find what actually failed.
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return Check.ErrorType.TLS
        if isinstance(cause, ConnectionRefusedError):
            return Check.ErrorType.CONNECTION_REFUSED
        cause = cause.__cause__ or cause.__context__
    return Check.ErrorType.ERROR  # anything else: a reset, a protocol error, ...
