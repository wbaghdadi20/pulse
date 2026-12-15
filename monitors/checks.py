import json
import socket
import ssl
import time

import httpx
from django.conf import settings

from core import outbound, ssrf

from .models import Check, Monitor
from .verdict import Observation

# Failures to make the TCP connection, which Pulse's own network could cause as
# well. Once TCP connected, the path works and the rest is the service's, the TLS
# handshake included; never tls either (docs/adr/0057).
NOT_CONNECTED = (httpx.ConnectError, httpx.ConnectTimeout)
CONNECTION_LEVEL = frozenset(
    {Check.ErrorType.TIMEOUT, Check.ErrorType.CONNECTION_REFUSED, Check.ErrorType.ERROR}
)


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
    address: str | None = None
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
            address = outbound.address_of(response.request)
            status_code = response.status_code
            body = outbound.read_within(response, started + monitor.timeout_s)
    except ssrf.BlockedAddress:
        return _failed(started, Check.ErrorType.BLOCKED)
    except socket.gaierror:
        return _failed(started, Check.ErrorType.DNS, connection_failed=True)
    except httpx.InvalidURL:
        return _failed(started, Check.ErrorType.ERROR)
    except httpx.HTTPError as exc:
        error = _classify(exc)
        return _failed(
            started,
            error,
            address=address or _sent_to(exc),
            connection_failed=isinstance(exc, NOT_CONNECTED)
            and error in CONNECTION_LEVEL
            and not _tcp_connected(exc),
        )

    return Observation(
        status_code=status_code,
        latency_ms=_elapsed_ms(started),
        assertions_held=(
            _assertions_hold(body, monitor.assertions) if monitor.assertions else None
        ),
        address=address,
    )


def _assertions_hold(body: bytes, assertions: dict[str, str]) -> bool:
    """True if the body is a JSON object with every asserted key at its expected value."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    if not isinstance(parsed, dict):
        return False
    return all(parsed.get(key) == expected for key, expected in assertions.items())


def _failed(
    started: float,
    error: str,
    *,
    address: str | None = None,
    connection_failed: bool = False,
) -> Observation:
    return Observation(
        status_code=None,
        latency_ms=_elapsed_ms(started),
        transport_error=error,
        address=address,
        connection_failed=connection_failed,
    )


def _sent_to(exc: httpx.HTTPError) -> str | None:
    try:
        return outbound.address_of(exc.request)
    except RuntimeError:  # httpx raises it when the error carries no request
        return None


def _tcp_connected(exc: httpx.HTTPError) -> bool:
    try:
        return outbound.tcp_connected(exc.request)
    except RuntimeError:  # httpx raises it when the error carries no request
        return False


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
