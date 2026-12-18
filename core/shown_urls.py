"""A URL that may hold a secret, as Pulse shows and records it: its origin, and a
fingerprint of the whole (docs/adr/0046, docs/adr/0044)."""

import hashlib

import httpx


def fingerprint(url: str) -> str:
    """Tells two URLs apart without showing either."""
    return hashlib.sha256(url.encode()).hexdigest()[:8]


def shown_url(url: str) -> dict[str, str]:
    """Nothing after the host and port: a token in the path, the query or the
    fragment, or a user name and password before the host, is never shown. A URL
    httpx cannot read shows nothing but its fingerprint."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return {"url": "…", "url_fingerprint": fingerprint(url)}
    return {"url": f"{_origin(parsed)}/…", "url_fingerprint": fingerprint(url)}


def _origin(url: httpx.URL) -> str:
    host = url.raw_host.decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    port = "" if url.port is None else f":{url.port}"
    return f"{url.scheme}://{host}{port}"
