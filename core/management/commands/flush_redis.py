from typing import Any
from urllib.parse import urlsplit

import redis
from django.conf import settings
from django.core.management.base import BaseCommand

EMPTIED = ("CELERY_BROKER_URL", "PULSE_REDIS_URL")


class Command(BaseCommand):
    help = (
        "Empty the Redis databases of the task queue (CELERY_BROKER_URL) and of the "
        "cache and locks (PULSE_REDIS_URL): after a full restore, before Pulse starts."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        for name in EMPTIED:
            url = getattr(settings, name)
            client = redis.Redis.from_url(url)
            keys = client.dbsize()
            client.flushdb()
            client.close()
            where = urlsplit(url)
            self.stdout.write(
                f"{name}: emptied database {client.connection_pool.connection_kwargs['db']}"
                f" on {where.hostname}:{where.port or 6379},"
                f" {keys} key{'' if keys == 1 else 's'}"
            )
