"""The websites allowed to read an organization's status API from a browser. Each is
written exactly as a browser sends it in `Origin`, so matching is string equality:
docs/adr/0027-cors-for-the-status-api.md."""

import ipaddress
import json
import re

DEFAULT_PORTS = {"http": 80, "https": 443}
# Browsers allow "_" in a host name and send it in Origin.
LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
# A last label browsers read as a number, so the host as an IPv4 address.
NUMERIC = re.compile(r"[0-9]+|0x[0-9a-f]*")
PORT = re.compile(r"[1-9][0-9]{0,4}")
MAX_HOST_LENGTH = 253


def problem(origin: object) -> str | None:
    """What is wrong with this entry, or None if a browser could send it as is."""
    if not isinstance(origin, str):
        return "not a string"
    if "*" in origin:
        return "a wildcard is not allowed"
    if origin != origin.lower():
        return "must be lowercase"
    scheme, separator, rest = origin.partition("://")
    if not separator or scheme not in DEFAULT_PORTS:
        return "must start with http:// or https://"
    authority, after = _split_authority(rest)
    if after:
        return {
            "/": "a path is not allowed, not even /",
            "?": "a query is not allowed",
            "#": "a fragment is not allowed",
        }[after[0]]
    if "@" in authority:
        return "user info is not allowed"
    host, port = _split_port(authority)
    if not _is_host(host):
        return "not a valid host"
    if port is not None:
        if not PORT.fullmatch(port) or int(port) > 65535:
            return "not a valid port"
        if int(port) == DEFAULT_PORTS[scheme]:
            return f"leave out {port}, the default port: browsers never send it"
    return None


def first_problem(origins: object) -> str | None:
    """'<entry>: <problem>' for the first entry that cannot be listed, else None."""
    if not isinstance(origins, list):
        return "Expected a list of origins."
    seen: set[str] = set()
    for origin in origins:
        found = problem(origin)
        if found is None and origin in seen:
            found = "listed twice"
        if found is not None:
            shown = origin if isinstance(origin, str) and origin else json.dumps(origin)
            return f"{shown}: {found}"
        seen.add(origin)
    return None


def _split_authority(rest: str) -> tuple[str, str]:
    """('host:port', what follows it: a path, query or fragment, or '')."""
    ends = [i for i in (rest.find(mark) for mark in "/?#") if i != -1]
    end = min(ends, default=len(rest))
    return rest[:end], rest[end:]


def _split_port(authority: str) -> tuple[str, str | None]:
    if authority.startswith("["):  # an IPv6 address: its own colons are not the port
        close = authority.find("]")
        if close == -1:
            return authority, None
        host, rest = authority[: close + 1], authority[close + 1 :]
        if not rest:
            return host, None
        return (host, rest[1:]) if rest.startswith(":") else (authority, None)
    host, separator, port = authority.rpartition(":")
    return (host, port) if separator else (authority, None)


def _is_host(host: str) -> bool:
    """A name, or an IP address written as a browser writes it (::1, not 0:0:...:1)."""
    if host.startswith("[") and host.endswith("]"):
        if "%" in host:  # a zone, local to one machine: never in an Origin
            return False
        try:
            address = ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return False
        # An IPv4-mapped one is refused: Python writes ::ffff:7f00:1, which browsers
        # send, as ::ffff:127.0.0.1, which they do not. List the IPv4 address instead.
        return address.ipv4_mapped is None and str(address) == host[1:-1]
    labels = host.split(".")
    if not host or len(host) > MAX_HOST_LENGTH:
        return False
    if not all(LABEL.fullmatch(label) for label in labels):
        return False
    if NUMERIC.fullmatch(labels[-1]):
        try:
            return str(ipaddress.IPv4Address(host)) == host
        except ValueError:
            return False
    return True
