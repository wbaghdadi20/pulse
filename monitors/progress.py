"""Whether the worker gets through the checks it is given, for /ready/pipeline's
`checking` (docs/adr/0058).

Three keys in the cache's Redis, the installation's and not an organization's, so
without a schema: when checks were queued with none finished since, when one last
finished, and when the last tick ended (for `scheduler`). All are Redis's own clock, read inside the script that writes
them, so no two hosts' clocks are ever compared.
"""

from dataclasses import dataclass

from . import clients

WAITING = "pipeline:checks:waiting"
FINISHED = "pipeline:checks:finished"
TICKED = "pipeline:checks:ticked"
KEPT_S = 86_400

# The first queue since the last finish keeps its time; a later one only keeps
# the key alive.
QUEUED = """
local now = redis.call('TIME')[1]
if not redis.call('SET', KEYS[1], now, 'NX', 'EX', ARGV[1]) then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
"""

DONE = """
redis.call('SET', KEYS[1], redis.call('TIME')[1], 'EX', ARGV[1])
redis.call('DEL', KEYS[2])
"""

NOW = "redis.call('SET', KEYS[1], redis.call('TIME')[1], 'EX', ARGV[1])"

READ = """
return {
  redis.call('TIME')[1],
  redis.call('GET', KEYS[1]),
  redis.call('GET', KEYS[2]),
  redis.call('GET', KEYS[3])
}
"""


@dataclass(frozen=True)
class Progress:
    waiting_s: int | None
    """For how long checks have waited with none finished; None: none waiting."""
    finished_s: int | None
    """Since a check last finished; None: none in a day."""
    ticked_s: int | None = None
    """Since a tick last ended, whatever it found; None: none in a day."""


def queued() -> None:
    """The tick queued checks."""
    clients.bounded_redis_client().eval(QUEUED, 1, WAITING, KEPT_S)


def finished() -> None:
    """A check task ended: a result, a failure, or killed at its time limit."""
    clients.bounded_redis_client().eval(DONE, 2, FINISHED, WAITING, KEPT_S)


def ticked() -> None:
    """A tick ended, whatever it found."""
    clients.bounded_redis_client().eval(NOW, 1, TICKED, KEPT_S)


def read() -> Progress:
    now, waiting, finished_at, ticked_at = clients.bounded_redis_client().eval(
        READ, 3, WAITING, FINISHED, TICKED
    )
    return Progress(
        waiting_s=None if waiting is None else int(now) - int(waiting),
        finished_s=None if finished_at is None else int(now) - int(finished_at),
        ticked_s=None if ticked_at is None else int(now) - int(ticked_at),
    )
