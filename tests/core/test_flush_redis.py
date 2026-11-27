"""make restore-clear-redis empties the task queue's and the cache's Redis
databases, whichever .env names, and no other."""

from urllib.parse import urlsplit

import redis
from django.core.management import call_command


def on(url: str, db: int) -> str:
    return urlsplit(url)._replace(path=f"/{db}").geturl()


def test_the_queue_and_the_cache_are_emptied_and_nothing_else(
    redis_db, settings, capsys
):
    queue_url = on(settings.PULSE_REDIS_URL, 14)
    other = redis.Redis.from_url(on(settings.PULSE_REDIS_URL, 13))
    queue = redis.Redis.from_url(queue_url)
    settings.CELERY_BROKER_URL = queue_url
    settings.PULSE_REDIS_URL = on(settings.PULSE_REDIS_URL, 15)
    try:
        queue.rpush("celery", "a task queued after the dump")
        redis_db.set("org_2::1:status:page", "a page cached after the dump")
        other.set("not pulse's", "kept")

        call_command("flush_redis")

        assert queue.dbsize() == 0
        assert redis_db.dbsize() == 0
        assert other.get("not pulse's") == b"kept"
        server = f"{urlsplit(queue_url).hostname}:{urlsplit(queue_url).port}"
        assert capsys.readouterr().out.splitlines() == [
            f"CELERY_BROKER_URL: emptied database 14 on {server}, 1 key",
            f"PULSE_REDIS_URL: emptied database 15 on {server}, 1 key",
        ]
    finally:
        queue.flushdb()
        other.flushdb()
