"""Keeps requests to URLs a customer gave away from addresses only Pulse can reach.

The URL comes from a user and Pulse calls it from inside its own network, so the
host is resolved here and judged by its addresses, never by how the URL is
spelled. Each caller passes its own allow list; what no list opens is the same for
all of them. Why, and what is left open: docs/adr/0015-ssrf-guard.md and
docs/adr/0071-addresses-no-allow-list-opens.md
"""

import ipaddress
import socket
from collections.abc import Callable, Set

import httpx

from . import own_services

Address = ipaddress.IPv4Address | ipaddress.IPv6Address

DEFAULT_PORTS = {"http": 80, "https": 443}
# Clouds' own services on addresses Python counts as public, reached from inside
# their networks only. No customer's site is on them.
PROVIDER_SERVICES = (
    ipaddress.ip_network("168.63.129.16/32"),  # Azure: DNS, health probes, the VM agent
    ipaddress.ip_network("161.26.0.0/16"),  # IBM Cloud: DNS, time, package mirrors
    ipaddress.ip_network("166.8.0.0/14"),  # IBM Cloud: service endpoints
    # Google Cloud: its APIs, restricted.googleapis.com then private.googleapis.com
    ipaddress.ip_network("199.36.153.4/30"),
    ipaddress.ip_network("199.36.153.8/30"),
    ipaddress.ip_network("2600:2d00:2:1000::/56"),
    ipaddress.ip_network("2600:2d00:2:2000::/56"),
)
# The private ranges an allow list can open: RFC 1918, RFC 6598 and RFC 4193.
GRANTABLE = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fc00::/7"),
)
# What clouds document as their own inside those ranges (metadata, DNS, time):
# opened by nothing.
PLATFORM = (
    ipaddress.ip_network("100.100.100.200/32"),  # Alibaba Cloud
    ipaddress.ip_network("100.100.2.136/32"),
    ipaddress.ip_network("100.100.2.138/32"),
    ipaddress.ip_network("fd00:ec2::/64"),  # AWS
    ipaddress.ip_network("fd20:ce::/64"),  # Google Cloud
    ipaddress.ip_network("fd00:c1::/64"),  # Oracle Cloud
    ipaddress.ip_network("fd00:42::/64"),  # Scaleway
)


class BlockedAddress(Exception):
    """The host resolves to an address that Pulse may not call."""


def parsed(url: str) -> httpx.URL:
    """The URL as the request will read it: two parsers can disagree on the host.
    Raises httpx.InvalidURL if it cannot be read."""
    target = httpx.URL(url)
    try:
        # httpx decodes an "xn--" name only here, and lets idna's error through.
        _ = target.host
    except UnicodeError:
        raise httpx.InvalidURL("the host is not a valid name") from None
    return target


def host_of(target: httpx.URL) -> str:
    """The host's one name, for the lookup, the allow list, the Host header and TLS:
    encoded, as httpx sends it. `target.host` is decoded, and Python's lookup and TLS
    would encode it by older rules, which write some names as another domain."""
    return target.raw_host.decode("ascii")


def safe_address(
    url: str,
    *,
    allowed_private_hosts: Set[str],
    look_up: Callable[[str, int], list[str]] | None = None,
) -> str:
    """The one address a request to this URL may connect to.

    Raises BlockedAddress if any address the host resolves to is forbidden, unless
    the host is in `allowed_private_hosts` and each such address is one a list can
    open; and always for Pulse's own Postgres and Redis. Raises socket.gaierror if
    the host does not resolve, or one of those two when a list would open an address:
    it might be theirs. Raises httpx.InvalidURL if the URL cannot be parsed.

    The caller connects to the returned address instead of the name: a second
    lookup could get a different answer than the one judged here. `look_up` stands
    for `resolve` during a request (core/lookups.py).
    """
    target = parsed(url)
    host = host_of(target)
    look_up = look_up or resolve
    own_hosts = own_services.hosts()
    if _is_among(host, own_hosts):
        raise BlockedAddress(host)
    addresses = look_up(host, target.port or DEFAULT_PORTS[target.scheme])
    judged = [_as_connected(address) for address in addresses]
    forbidden = [ip for ip in judged if is_forbidden(ip)]
    if forbidden:
        listed = _is_among(host, allowed_private_hosts)
        if not listed or not all(is_grantable(ip) for ip in forbidden):
            raise BlockedAddress(host)
        own = {
            _as_connected(address)
            for own_host in own_hosts
            for address in look_up(own_host, 0)
        }
        if not own.isdisjoint(judged):
            raise BlockedAddress(host)
    return addresses[0]


def is_forbidden(ip: Address) -> bool:
    """True for every address that is not a host on the public internet.

    The first five are the usual list. They miss 100.64.0.0/10 (shared address
    space, where one cloud keeps its metadata service), which `not is_global`
    catches. `is_global` alone would let multicast and NAT64 through. Python counts
    fec0::/10 and PROVIDER_SERVICES as public.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_forbidden(ip.ipv4_mapped)
        if ip.is_site_local:
            return True
    return (
        any(ip in network for network in PROVIDER_SERVICES)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or not ip.is_global
    )


def is_grantable(ip: Address) -> bool:
    """True for a private address an allow list can open."""
    return any(ip in network for network in GRANTABLE) and not any(
        ip in network for network in PLATFORM
    )


def _as_connected(address: str) -> Address:
    """An IPv4 address written as IPv6 is reached as the IPv4 one."""
    ip = ipaddress.ip_address(address)
    return getattr(ip, "ipv4_mapped", None) or ip


def _is_among(host: str, names: Set[str]) -> bool:
    """Whole names, from configuration only."""
    return host.lower().rstrip(".") in {_as_httpx_writes(name) for name in names}


def _as_httpx_writes(name: str) -> str:
    try:
        return host_of(httpx.URL(scheme="http", host=name)).rstrip(".")
    except httpx.InvalidURL:
        return name.lower()  # not a host: it equals none


def resolve(host: str, port: int) -> list[str]:
    """Every address the host has, in the resolver's order. Also parses IP literals
    in any spelling (127.1, 0x7f.0.0.1, 2130706433), which is why nothing else does."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except UnicodeError as exc:
        # A label that is empty or too long: no such name can exist.
        raise socket.gaierror(socket.EAI_NONAME, str(exc)) from exc
    return list(dict.fromkeys(str(info[4][0]) for info in found))
