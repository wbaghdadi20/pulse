"""Pulse's own Postgres and Redis: no request for a customer may reach them, whatever
an allow list names. Why: docs/adr/0071-addresses-no-allow-list-opens.md"""

from urllib.parse import urlsplit

from django.conf import settings


def hosts() -> frozenset[str]:
    """The names or addresses Pulse connects to them by, as configured: without its
    final dot a name can be another host's. A Unix socket has none."""
    postgres = str(settings.DATABASES["default"]["HOST"]).split(",")
    redis = [settings.PULSE_REDIS_URL, *settings.CELERY_BROKER_URL.split(";")]
    found = [host for host in postgres if not host.startswith(("/", "@"))]
    found += [urlsplit(url).hostname or "" for url in redis]
    return frozenset(host.strip() for host in found) - {""}
