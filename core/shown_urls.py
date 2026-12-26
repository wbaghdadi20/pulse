"""A URL that may hold a secret, as Pulse shows and records it: its origin only
(docs/adr/0044, docs/adr/0046)."""

import httpx


def shown_url(url: str) -> str:
    """Nothing after the host and port: a token in the path, the query or the
    fragment, or a user name and password before the host, is never shown. A URL
    without a host httpx can read shows nothing."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return "…"
    host = parsed.raw_host.decode("ascii")
    if not host:
        return "…"
    if ":" in host:
        host = f"[{host}]"
    port = "" if parsed.port is None else f":{parsed.port}"
    return f"{parsed.scheme}://{host}{port}/…"
