# 67. What Pulse does while Redis is down

- Status: accepted, built
- Date: 2026-12-26
- Amends: [ADR 0009](0009-status-page-cache.md) (the status page without its cache),
  [ADR 0016](0016-rate-limiting.md) (what each limit does without Redis),
  [ADR 0018](0018-health-and-readiness.md) (how long `/ready` waits)
- Builds on: [ADR 0062](0062-unsent-deliveries.md) (work after a commit, the sweep),
  [ADR 0063](0063-ping-delivery-log-and-manual-retry.md) (ping and manual retry)

## Context

Redis holds the task queue, the status page's cache, the check locks and the rate limit
counters. Until now every request that touched it failed with it: the status page and
`GET /t/<slug>/monitors/` answered 500 while Postgres had every answer. A Redis that hangs was
worse than one that is gone: redis-py waits 5 s for an answer and tries three more times, and
two such requests occupy both of an api container's workers.

## Decision

### What each use does

| Use | While Redis does not answer | Why |
| --- | --- | --- |
| Status page | built from Postgres; each process keeps its copy for 5 s | the page is asked for most during an outage, and building it is the expensive part (ADR 0009) |
| General limit, API keys' limits, wrong API keys | counted in each process, with the same limits | approximate counts are enough here, and a limit that stops lets one client take the API down |
| `/login`, `/signup`, `/reauth`, second-factor codes, password resets, an invite sent again | 503 with `Retry-After: 5`, nothing checked | a count per process allows the limit once per process, and again after every restart: more guesses at a password |
| Ping of a destination, manual retry | 503, as ADR 0063 | both are sent by the queue, on the same Redis: a 202 for something never sent would be untrue |
| Check locks | the check fails and is logged; no substitute | a lock inside one process stops no other |
| Queue | nothing is checked or sent | "Not built", below |
| A task published by a request | logged, and the request answers (ADR 0062) | the row is in Postgres, and the sweep sends it |
| Password reset, when only the queue is down | 503, whatever the address | "a mail was sent" would be untrue |
| Creating an invite | unchanged | it counts nothing; its mail waits as any lost message does |

A check that ran and cannot release its lock keeps its result: the lock ends by its TTL.

### How long Redis is waited for

**Half a second to find it, to connect, and for each answer; then not asked for 5 s**
(`core/redis_guard.py`). One failure opens a breaker, one caller tries again after the 5 s, and
one success closes it. There is one breaker per Redis server and process, shared by the caches,
the locks and the api's publishes, so a request that waited for the counter does not wait again
for the page. Both numbers are constants: they bound an outage, and nobody tunes them.

Where each number comes from:

- **Half a second.** Redis answers far sooner: a count (three commands) took 0.8 ms at the median,
  16 ms at p99.99 and 19 ms at worst, over 54,000 counts from four processes while Redis rewrote
  its append-only file and saved a snapshot. That is 26 times the worst. It also survives a lost
  packet: on an open connection Linux sends it again after 200 ms (seen in the tests, where some
  closes on the loopback arrived after 204 to 213 ms). A new connection's first packet is sent
  again only after 1 s, so one lost there counts as an outage: 5 s of fallback.
- **Five seconds.** While Redis hangs, a process loses at most 0.5 s in every 5.5 s, 9 % of its time.
  With no pause it loses 0.5 s per use, and at 1 s a third of its time. A longer pause buys little
  (10 s: 5 %) and delays every sign-in after Redis is back by as much.
- **`Retry-After: 5`.** The breaker's pause: a process that has just failed would refuse an earlier
  retry without asking Redis. A refused login costs 2 to 4 ms, so clients that return together
  are cheap to refuse.

Assumed, not measured: Redis is on the same host or network as Pulse, with a round trip of a few
milliseconds and almost no loss. To check it on another network, look for `redis_unavailable`
lines while Redis is up, and run `redis-cli -h <host> --latency` from the api's host.

| Option | Gives | Costs |
| --- | --- | --- |
| Timeouts only | the least code | every request of a hang waits, several times: once per use |
| **Timeouts and a breaker of our own, about 60 lines** (chosen) | one request in 5 s waits, per process | code to keep |
| A library (`pybreaker`) | the breaker written | a dependency for one state machine; its shared state would live in Redis |
| redis-py's own retries | nothing to write | they lengthen the wait, never skip it |

Three things that a socket's timeouts do not cover, each found by trying it:

- **The name.** The name of a stopped container goes with it, and Docker then asks the host's DNS
  servers: 3.9 s in the drill below, before any timeout starts. The lookup runs in a thread that
  is waited for half a second.
- **kombu connects again by itself.** With `retry=False` and both timeouts a publish still took 6
  to 7.7 s; `max_retries: 0` in the transport's options makes it 0.5 s.
- **Only the api's publishes are bounded.** A worker's consumer reads the same options, and waits
  on its connection for longer than half a second by design.

### Counting in the process

`core.ratelimit.or_in_process` counts in Redis, and in the process's own cache when Redis does not
answer. A limit is a class's `limiter`, and those on guessing keep `fixed_window` inside
`fail_closed`; `tests/core/test_rate_limit.py` lists every one.

**The real limit.** Each process allows the limit, on top of what Redis had counted before it
failed. In the minute Redis goes, that is `limit × (processes + 1)`; in the minutes after,
`limit × processes`. A restarted process starts again. `processes` is `WEB_CONCURRENCY` (2) times
the number of api containers (1). Measured with a limit of 60: 60 with Redis, then 120 more, so
180 in the minute; back with Redis in the same minute, 0 more.

| Limit, a minute | Set | The minute Redis goes | The minutes after |
| --- | --- | --- | --- |
| API, per address | 60 | 180 | 120 |
| One API key | 120 | 360 | 240 |
| An organization's keys | 600 | 1,800 | 1,200 |
| Wrong API keys, per address | 10 | 30 | 20 |

As with Redis, twice that can pass across a minute's end (ADR 0016). Two processes serve two
requests at a time whatever the limits, so the api is not overrun, and thirty guesses a minute
find no random key. Dividing each limit by the number of processes was refused: a process does
not know how many there are, and requests are not spread evenly, so clients within their limit
would be refused.

**The memory is bounded.** The store keeps 50,000 counters a process, then drops the third used
longest ago. 300,000 addresses, one count each, left 33,345 counters and 17 MiB more memory
(an api container may use 512 MiB); a count took 17 µs, and 13 ms at worst, when it dropped a
third. A counter is lost early only after about 33,000 newer ones in its minute, 550 requests a
second from as many addresses on one process; whoever has those has a count for each already.

**The page's copy lives 5 s** so that an incident shows within 5 s. Building it took 0.4 s with
500,000 checks (ADR 0009), so one organization's readers cost a process at most 8 % of its time. A
process keeps at most 100 copies; one of 104 monitors is 9 KiB.

| Option | Gives | Costs |
| --- | --- | --- |
| Refuse everything (503) | exact limits | an outage of Redis is an outage of the API |
| Answer everything, uncounted | nothing to build | about 1,300 password guesses a minute (measured, ADR 0016), each an argon2 hash |
| **Refuse what a guess gains from, count the rest in the process** (chosen) | reads answer, guessing stays limited | nobody signs in during the outage; who is signed in stays so, as sessions are in Postgres |

### Seeing it

- `redis_unavailable` (ERROR) when a process's breaker opens, `redis_available` (INFO) when it
  closes, with the seconds between.
- `without_redis` (ERROR) at the first use of each fallback, `with_redis_again` (INFO) at the first
  success after, with how many times and until when.
- `/ready` names `redis`; `/ready/pipeline` fails `redis`, then the rest. Neither uses the breaker:
  they ask each time.

## Measured

On a Compose stack of its own (two gunicorn workers, five monitors), 2026-12-26. The status page:

| Redis | Before this change, every request | Now, a process's first request | Now, the next 5 s |
| --- | --- | --- | --- |
| stopped | 500 after 3.9 to 4.0 s | 200 after 0.54 s | 200 after 2 to 25 ms |
| hangs | 500 after 5.0 s | 200 after 0.52 s | 200 after 1 to 22 ms |

Redis stopped for 4 minutes, with an incident opened by a check 16 s after the stop:

| After | What |
| --- | --- |
| 0.5 s from the incident | the status page showed it (another process) |
| 3 minutes from the stop | the other monitor turned `unknown`; the one with an incident stayed `down` |
| 22 s from Redis's return | `/ready/pipeline` answered 200 (a process's verdict is kept 10 s) |
| 31 s | the monitors had been checked and showed `up` |
| about 54 s | the alerts of the incident's opening and end were sent, in that order |

The wait after the return is Celery's: it tries to connect after 2 s, 4 s, and so on up to 30 s.

## Consequences and known limits

- **Pages up to 5 s old.** An incident a worker opens cannot reach another process's copy.
- **A page can come back old.** While the breaker is open an invalidation is skipped. A page cached
  before the outage is then served, once Redis is back, until it expires
  (`PULSE_STATUS_CACHE_SECONDS`, 15 s from when it was stored).
- **Limits multiply by processes** ("The real limit").
- **The first request of each process waits**, and one in every 5 s after it.
- **A name slow to resolve while Redis is healthy** counts as Redis not answering.
- **Counters are lost with Redis.** A client over its limit starts again.
- **A worker's own publishes are not bounded.** A check that opens an incident during an outage
  took 8 s to end with two destinations. The incident is committed before that.
- **A hiccup costs checks.** A worker process that Redis does not answer once fails the checks it
  takes in the next 5 s, as they cannot be locked. Each of those monitors is checked again at its
  next interval.
- **Missed checks are not made up.** Hours without any show as `no_data`.

## Not built

- Checks and alerts that run without Redis (a second broker, a queue in Postgres): the outage is
  safe and visible without it.
- Several Redis instances. Everything in Redis can be lost: replication would buy availability,
  not safety.

## When to revisit

- Redis is away for more than a few minutes more than once a quarter, or a client requires checks
  through a Redis failure: a queue that does not depend on it.
- `redis_unavailable` lines while Redis is healthy: half a second is too short for that network.
- `limit × processes` is more than one client may have (ten processes: 600 requests a minute from
  an address): the counters need a second shared store.
