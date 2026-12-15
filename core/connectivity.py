"""Whether Pulse's own path to a network works, asked only after a check failed to
connect there: the reference targets the operator names for each scope, probed by
name with a TCP connection that sends nothing, the answer kept 30 s per process.

A failing reference is evidence, not proof: docs/adr/0057-pulse-side-network-failures.md.
References are the installation's, not an organization's: nothing here holds
tenant data.
"""

import ipaddress
import logging
import socket
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from enum import StrEnum

from django.conf import settings

from . import ssrf

logger = logging.getLogger(__name__)

RESOLVE_TIMEOUT_S = 3.0
CONNECT_TIMEOUT_S = 3.0
# A check waits this much longer, at most, when its scope is probed.
PROBE_MAX_S = 6
CACHE_S = 30.0
MAX_REFERENCES = 3

# Where cloud metadata services answer, outside the link-local range a private
# reference is refused for anyway (169.254.169.254 there): Alibaba Cloud's, in the
# shared address space, and AWS's IPv6 one.
METADATA_ADDRESSES = frozenset(
    ipaddress.ip_address(address) for address in ("100.100.100.200", "fd00:ec2::254")
)
# IPv6 forms that stand for an IPv4 address somewhere else: NAT64 (both prefixes),
# 6to4, Teredo, IPv4-compatible and SIIT. IPv4-mapped is judged as its IPv4 address.
TRANSLATED = tuple(
    ipaddress.ip_network(prefix)
    for prefix in (
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2002::/16",
        "2001::/32",
        "::/96",
        "::ffff:0:0:0/96",
    )
)

SETTINGS = {
    "public": "PULSE_CONNECTIVITY_TARGETS",
    "private": "PULSE_PRIVATE_CONNECTIVITY_TARGETS",
}


class Scope(StrEnum):
    PUBLIC = "public"
    PRIVATE = "private"


class Answer(StrEnum):
    REACHABLE = "reachable"
    FAILED = "failed"
    IGNORED = "ignored"  # its addresses are not of its scope's class


@dataclass(frozen=True)
class Reference:
    host: str
    port: int

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"


def parse(value: str) -> Reference:
    """`host:port`, an IPv6 address as `[addr]:port`. Raises ValueError."""
    host, colon, port_text = value.strip().rpartition(":")
    if not colon or not host:
        raise ValueError("not host:port")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
        ipaddress.IPv6Address(host)
    elif ":" in host or "[" in host or "]" in host:
        raise ValueError("an IPv6 address goes in brackets: [addr]:port")
    if not host or any(char.isspace() for char in host):
        raise ValueError("no host")
    if not port_text.isdigit() or not 1 <= int(port_text) <= 65_535:
        raise ValueError("the port is not 1 to 65535")
    return Reference(host, int(port_text))


def references(scope: Scope) -> list[Reference]:
    """The scope's references; a value the settings check refuses is left out."""
    found = []
    for value in getattr(settings, SETTINGS[scope]):
        try:
            found.append(parse(value))
        except ValueError:
            continue
    return found


def scope_of(address: str | None) -> Scope:
    """The scope of the address a check connected to; with none known, public."""
    if address is None:
        return Scope.PUBLIC
    if ssrf.is_forbidden(ipaddress.ip_address(address)):
        return Scope.PRIVATE
    return Scope.PUBLIC


@dataclass
class _State:
    """This process's answers and what it already logged. Worker processes and
    gunicorn's sync workers run one check at a time, so there is no lock: with
    threads, the cost would be a probe twice, never a wrong answer."""

    answers: dict[Scope, tuple[float, bool]] = field(default_factory=dict)
    logged: dict[Scope, bool] = field(default_factory=dict)
    ignored: set[Reference] = field(default_factory=set)


_state = _State()


def reachable(scope: Scope, *, now: float | None = None) -> bool:
    """False only when the scope has usable references and none answered. A scope
    with none, or whose references are all ignored, is judged as before: True."""
    found = references(scope)
    if not found:
        return True
    now = time.monotonic() if now is None else now
    cached = _state.answers.get(scope)
    if cached is not None and now - cached[0] < CACHE_S:
        return cached[1]
    answer = _probe(scope, found)
    _state.answers[scope] = (now, answer)
    _log_change(scope, answer)
    return answer


def missing_references_warning() -> str | None:
    """What start logs when production has no public reference."""
    if settings.DEBUG or settings.PULSE_CONNECTIVITY_TARGETS:
        return None
    return (
        "PULSE_CONNECTIVITY_TARGETS is empty: a connection failure is judged as the "
        "service's, even when Pulse's own network fails (README, Pulse-side network "
        "failures)."
    )


def _probe(scope: Scope, found: list[Reference]) -> bool:
    pool = ThreadPoolExecutor(max_workers=MAX_REFERENCES)
    try:
        pending: set[Future[Answer]] = {
            pool.submit(_probe_one, scope, reference) for reference in found
        }
        answers: list[Answer] = []
        deadline = time.monotonic() + PROBE_MAX_S
        while pending:
            done, pending = wait(
                pending,
                timeout=max(0.0, deadline - time.monotonic()),
                return_when=FIRST_COMPLETED,
            )
            if not done:
                break  # past the deadline: the rest failed
            answers += [future.result() for future in done]
            if Answer.REACHABLE in answers:
                return True
        # None answered: unreachable, unless every one was ignored.
        return not pending and Answer.FAILED not in answers
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _probe_one(scope: Scope, reference: Reference) -> Answer:
    try:
        addresses = _resolve_within(reference, RESOLVE_TIMEOUT_S)
    except OSError:
        return Answer.FAILED
    if not _of_its_scope(scope, addresses):
        _warn_ignored(scope, reference)
        return Answer.IGNORED
    try:
        connect(addresses[0], reference.port, CONNECT_TIMEOUT_S)
    except OSError:
        return Answer.FAILED
    return Answer.REACHABLE


def connect(address: str, port: int, timeout: float) -> None:
    """Open a TCP connection and close it at once: nothing is sent or read."""
    with socket.create_connection((address, port), timeout=timeout):
        pass


def _resolve_within(reference: Reference, timeout: float) -> list[str]:
    """ssrf.resolve with a deadline: getaddrinfo has none. A lookup that hangs is
    left to finish on its own, in a daemon thread."""
    found: list[list[str]] = []
    failed: list[OSError] = []

    def lookup() -> None:
        try:
            found.append(ssrf.resolve(reference.host, reference.port))
        except OSError as exc:
            failed.append(exc)

    thread = threading.Thread(target=lookup, daemon=True)
    thread.start()
    thread.join(timeout)
    if failed:
        raise failed[0]
    if not found or not found[0]:
        raise TimeoutError(f"{reference} did not resolve within {timeout} s")
    return found[0]


def _of_its_scope(scope: Scope, addresses: list[str]) -> bool:
    """A public reference only on global addresses; a private one only on private
    addresses that are no cloud metadata service's."""
    ips = [ipaddress.ip_address(address) for address in addresses]
    if scope is Scope.PUBLIC:
        return not any(ssrf.is_forbidden(ip) for ip in ips)
    return all(_private_reference_address(ip) for ip in ips)


def _private_reference_address(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ssrf.is_forbidden(ip)
        and not ip.is_link_local
        and ip not in METADATA_ADDRESSES
        and not any(ip in network for network in TRANSLATED)
    )


def _warn_ignored(scope: Scope, reference: Reference) -> None:
    if reference in _state.ignored:
        return
    _state.ignored.add(reference)
    logger.warning(
        "connectivity: %s reference %s ignored: its addresses are not %s",
        scope,
        reference,
        "all global"
        if scope is Scope.PUBLIC
        else "all private, none link-local, translated or a metadata service's",
    )


def _log_change(scope: Scope, answer: bool) -> None:
    before = _state.logged.get(scope, True)
    _state.logged[scope] = answer
    if before and not answer:
        logger.warning("connectivity: %s references unreachable", scope)
    elif answer and not before:
        logger.warning("connectivity: %s references reachable again", scope)
