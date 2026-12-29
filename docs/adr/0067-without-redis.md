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
worse than one that is gone: redis-py waits 5 s for an answer, and two such requests occupy both
of an api container's workers.

Redis can also answer every read and refuse every write: it is full, its last snapshot failed (a
full disk is enough, with Redis's defaults), or it has become a replica. It then looks well to a
`PING`, while nothing is counted, cached or queued.

## Decision

### What each use does

| Use | While Redis does not answer, or takes no write | Why |
| --- | --- | --- |
| Status page | built from Postgres; each process keeps its copy for 5 s | the page is asked for most during an outage, and building it is the expensive part (ADR 0009) |
| General limit, API keys' limits, wrong API keys | counted in each process, with the same limits | approximate counts are enough here, and a limit that stops lets one client take the API down |
| `/login`, `/signup`, `/reauth`, second-factor codes, password resets, an invite sent again | 503 with `Retry-After: 5`, nothing checked | a count per process allows the limit once per process, and again after every restart: more guesses at a password |
| Saving the `url` of a monitor or a destination | 503, before its host is looked up ([ADR 0015](0015-ssrf-guard.md)); other changes to them are saved | the time of lookups is all that keeps slow name servers from holding the api, and a process knows only its own |
| Reports | answer, each in a place at once ([ADR 0065](0065-reports-by-time.md), part 6): one long request at a time with two processes, 429 for the next | the free second in every five cannot be counted, so nothing is free |
| "Check now", a slow lookup, a long report: their places | unchanged: locks in Postgres | |
| An organization's 600 attempts an hour, the mail limits | unchanged: counted in Postgres. Only the message that wakes a delivery at its time is lost | the sweep queues it once Redis is back |
| Ping of a destination, manual retry | 503, as ADR 0063 | both are sent by the queue, on the same Redis: a 202 for something never sent would be untrue |
| Check locks | the check fails and is logged; no substitute | a lock inside one process stops no other |
| Queue | nothing is checked or sent | "Not built", below |
| A task published by a request | logged, and the request answers (ADR 0062) | the row is in Postgres, and the sweep sends it |
| Password reset, when only the queue is down | 503, whatever the address | "a mail was sent" would be untrue |
| Creating an invite | unchanged | it counts nothing; its mail waits as any lost message does |

A check that ran and cannot release its lock keeps its result: the lock ends by its TTL.

### How long Redis is waited for

**A request waits half a second in all; then Redis is not asked for 5 s**
(`core/redis_guard.py`). The half second covers finding Redis, connecting and every answer the
request needs. One failure opens a breaker, one caller tries again after the 5 s, and one success
closes it. There is one breaker per Redis server and process, shared by the caches and the api's
publishes. Both numbers are constants: they bound an outage, and nobody tunes them.

**Only a Redis that fails opens the breaker, never a request that asked it for much**: next section.

**A refused write is a failure like any other** (`OOM`, `MISCONF`, `READONLY`, `NOREPLICAS`,
`NOPERM`). It opens the breaker, so each limit is read where it is counted, and the page's copy is
used. Without that, the count of wrong API keys was written in the process and read in Redis, where
it stayed 0. Who tries again after the 5 s first writes a key of its own (`redis_guard:trial`, 1 s):
a read would succeed and close the breaker for nothing.

### What opens the breaker

Every organization shares the breaker, and while it is open nobody signs in. So it opens on what
says something about Redis: a refused or broken connection, a refused write, an answer that did not
come. A request can also use up its half second on a Redis that is well, with many quick answers.
Then it is not asked again for that request, and the others notice nothing.

The two are told apart by the answers. One that took over 20 ms is slow: the worst of 54,000 on a
busy, healthy Redis took 19 ms (below). When the half second is used up, the breaker opens if slow
answers, the one given up on included, took at least half of it. So a Redis that hangs opens it at
the first request, as before, and so does one that answers each command 0.2 s late. One that dies
under a request that had already waited for more than 0.25 s of quick answers opens it at the next
request.

A request that opens an incident publishes a message for each destination of the organization, whose
number has no limit. It was the one request found that could use up its half second so: with 1,500
destinations, other people's logins answered 503. The api now sends its messages **100 at a time,
for one answer of Redis** (`PulseApp.batch`, on kombu's `Producer.batch`). 3,000 messages waited for
Redis 619 ms one at a time, 83 ms by 10, 14 ms by 100 and 7 ms by 500, of 1.8, 0.6, 0.47 and 0.41 s
in all: past 100 the time goes into making the messages. A hundred are 100 KB.

| Option for many messages | Gives | Costs |
| --- | --- | --- |
| One at a time until the half second ends, the rest to the sweep | no code | of 3,000, a third to two thirds waited 2 to 3 minutes for the sweep, and more would the farther away Redis is |
| All left to the sweep, or to a task that queues them | one publish, or none, in a request | every alert 2 to 3 minutes late, or later by one more message that can be lost, and a new task the previous release's workers do not know |
| **Batches of 100** (chosen) | every message is queued at once; 30 answers for 3,000 | a batch that fails is wholly given up, and Redis may have taken some of it |

Measured on 2026-12-29 with two gunicorn workers and a healthy Redis on the same host: 12 incidents
opened 2 s apart, while somebody in no organization logs in once a second:

| Destinations | Logins refused | Messages queued by the requests | An incident's request, median |
| --- | --- | --- | --- |
| 3,000, before | 12 of 25 | 12,218 of 36,000 | 1.58 s |
| 700 | 0 of 24 | 8,400 of 8,400 | 0.22 s |
| 1,500 | 0 of 25 | 18,000 of 18,000 | 0.44 s |
| 3,000 | 0 of 24 | 36,000 of 36,000 | 0.95 s |

**Deliveries that are not queued** stay `pending` in Postgres: the failed batch and those after it,
with one line, `delivery_publish_failed`, that says how many. The sweep queues them once they are 2
minutes overdue, 1,000 for each organization and minute. A message that Redis took all the same is
a second one: whichever comes later finds the delivery claimed or ended, and sends nothing. An
organization sends 600 an hour at most, so past those a message waits for its place anyway.

A worker still publishes one at a time: kombu tries a single publish again when it finds its
connection closed, and a batch never.

**The check locks have neither the breaker nor the half second.** They keep redis-py's own client
and its 5 s, for taking and for releasing, as before this decision. Only workers take locks, and no
person waits for them. Skipping or giving up early does harm there: a lock that is not released, or
that Redis still takes for a caller who has left, stops its monitor's checks for up to 90 s (8
checks at an interval of 10 s). Redis frozen while a worker asks for a lock:

| Frozen for | Waiting 0.5 s | Waiting 5 s (kept) |
| --- | --- | --- |
| 1 s | no check, and a lock nobody holds for 90 s | the lock after 1.0 s, and the check |
| 4 s | the same | the lock after 4.0 s, and the check |
| 7 s | the same | no check, and a lock nobody holds for 90 s |

The cost: a Redis that hangs holds a worker process for as long as it did before, 5 s for each
lock asked for or released, and longer when the name has to be looked up.

**What Redis still does after a caller gave up** matters for every other write too: a command
already sent on an open connection is carried out once Redis goes on. Tried on a frozen Redis,
one use at a time:

| Given up on after half a second | Carried out late | Harm |
| --- | --- | --- |
| Counting towards a limit | usually nothing: the count's last command is not sent once an earlier one fails. At worst one count for a request that was refused or counted in the process | stricter by one, until the window ends |
| Giving a count back | it is given back | none |
| Keeping a status page | the page is kept, for its 15 s from then | "A page can come back old", below |
| Dropping a page, or marking it deleted | it is dropped, or marked | none |
| A login's challenge, kept | an entry nobody has the token of, for 5 minutes | none |
| A login's challenge, spent | the login answered 503, and its challenge is gone | the password is asked for again |
| `redis_guard:trial` | a key that lives 1 s and that nobody reads | none |
| A message published by the api | the task runs. A password reset may have answered 503, and its mail comes | asking again sends a second mail; a delivery's second message is refused by its claim |

Where each number comes from:

- **Half a second.** Redis answers far sooner: a count (three commands) took 0.8 ms at the median,
  16 ms at p99.99 and 19 ms at worst, over 54,000 counts from four processes while Redis rewrote
  its append-only file and saved a snapshot. That is 26 times the worst. It also survives a lost
  packet: on an open connection Linux sends it again after 200 ms (seen in the tests, where some
  closes on the loopback arrived after 204 to 213 ms). A new connection's first packet is sent
  again only after 1 s, so one lost there counts as an outage: 5 s of fallback.
- **In all, not for each answer.** A login needs about ten answers. With each one 0.4 s late it
  took 4.1 s, and the breaker never opened: two processes then serve less than one request a
  second. Ten healthy answers, each count among them the worst of the 54,000, are 63 ms: an
  eighth of the half second. Only waiting for Redis counts, not what the request does in between.
- **Five seconds.** While Redis hangs, a process loses at most 0.5 s in every 5.5 s, 9 % of its time.
  With no pause it loses 0.5 s per use, and at 1 s a third of its time. A longer pause buys little
  (10 s: 5 %) and delays every sign-in after Redis is back by as much.
- **`Retry-After: 5`.** The breaker's pause: a process that has just failed would refuse an earlier
  retry without asking Redis. A refused login costs 2 to 4 ms, so clients that return together
  are cheap to refuse.

Assumed, not measured: Redis is on the same host or network as Pulse, with a round trip of a few
milliseconds and almost no loss. To check it on another network, look for `redis_unavailable`
lines while Redis is up, and run `redis-cli -h <host> --latency` from the api's host.

What a longer way does, measured on 2026-12-29 through a proxy that only delays Redis's answers: one
request sends messages 100 at a time until it is refused, and somebody logs in.

| An answer takes | Messages queued | Breaker after it | A login on a new connection |
| --- | --- | --- | --- |
| 5 ms | 8,200 | closed | 200 |
| 15 ms | 3,100 | closed | not tried |
| 18 ms | 2,600 | closed | not tried |
| 21 ms | 2,200 | open | not tried |
| 25 ms | 1,900 | open | 200 |
| 40 ms | not tried | | 200, after 0.54 s |
| 50 ms | not tried | | 503, and the breaker opens |

Over 20 ms the breaker does not open every time: at 30 ms one request stopped after 1,600 messages
between two answers, with none to give up on, and it stayed closed.

| Option | Gives | Costs |
| --- | --- | --- |
| Timeouts only | the least code | every request of a hang waits, several times: once per use |
| **Timeouts, a breaker and a request's half second of our own** (chosen) | one request in 5 s waits, per process | code to keep |
| A library (`pybreaker`) | the breaker written | a dependency for one state machine; its shared state would live in Redis |
| redis-py's own retries | nothing to write | they lengthen the wait, never skip it |

Three things that a socket's timeouts do not cover, each found by trying it:

- **The name.** The name of a stopped container goes with it, and Docker then asks the host's DNS
  servers: 3.9 s in the drill below, before any timeout starts. The lookup runs in a thread that
  is waited for half a second, and the connection is made to the address it found: redis-py and
  kombu would look the name up again, without a bound.
- **kombu connects again by itself.** With `retry=False` and both timeouts a publish still took 6
  to 7.7 s; `max_retries: 0` in the transport's options makes it 0.5 s.
- **Only the api's publishes are bounded** ("A worker's own publishes" below).

### Counting in the process

`core.ratelimit.or_in_process` counts in Redis, and in the process's own cache when Redis does not
answer; `peek_or_in_process` reads where it counts. `fixed_window` and `peek` raise instead, for a
caller that refuses or has a bound of its own. A limit is a class's `limiter`, and those on guessing keep `fixed_window` inside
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

**The page's copy lives 5 s** so that an incident shows within 5 s. Building it takes 0.2 s with 200
public monitors and 0.8 s with 1,000 (ADR 0009, amended 2026-12-27), so one organization's readers
cost a process at most 4 % and 14 % of its time. Until the hourly job has stored the past days, after
an upgrade from v0.2.0, it is 5 s and 43 s: Redis down in those hours, a large page keeps a process
busy. A process keeps at most 100 copies; one of 104 monitors is 9 KiB.

| Option | Gives | Costs |
| --- | --- | --- |
| Refuse everything (503) | exact limits | an outage of Redis is an outage of the API |
| Answer everything, uncounted | nothing to build | about 1,300 password guesses a minute (measured, ADR 0016), each an argon2 hash |
| **Refuse what a guess gains from, count the rest in the process** (chosen) | reads answer, guessing stays limited | nobody signs in during the outage; who is signed in stays so, as sessions are in Postgres |

### Seeing it

- `redis_unavailable` (ERROR) when a process's breaker opens, `redis_available` (INFO) when it
  closes, with the seconds between.
- `without_redis` or `delivery_publish_failed` with no `redis_unavailable` before it: one request
  used up its half second on a Redis that is well.
- `without_redis` (ERROR) at the first use of each fallback, `with_redis_again` (INFO) at the first
  success after, with how many times and until when.
- `/ready` names `redis`; `/ready/pipeline` fails `redis`, then the rest. Neither uses the breaker:
  they ask each time. Both only send a `PING`: when Redis refuses writes, `/ready` stays 200 and the
  log lines above tell, with Redis's own words.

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

Alerts recorded during an outage, two gunicorn workers and every Celery process on the host, the
development catcher as the receiver. Each was attempted once and answered 200; nothing more came in
the two sweeps after:

| Redis | Alert of | Sent, from Redis's return |
| --- | --- | --- |
| stopped for 40 s, its data lost | an incident opened by hand | after 108 s, by the sweep |
| hanging for 101 s | an incident opened by hand | after 60 s, by the sweep |
| hanging for 101 s | an incident opened by a check that was running | at once: its message was still on its way |

Alerts that were waiting for a place when Redis was killed, its data lost, for 108 s
(2026-12-29, on the same kind of setup, with a supervisor that starts an ended worker again as
Compose does; the `deliveries` worker ended once). Each was attempted once and sent once:

| Alert | Its place | Sent, from Redis's return |
| --- | --- | --- |
| a webhook over the 600 attempts an hour | 18 s before the return | after 120 s, by the sweep |
| a webhook raised during the outage | at once | after 60 s, by the sweep |
| three mails at 1 a minute | 74 s and 14 s before the return, 46 s after it | after 60, 121 and 181 s: still one a minute |

Redis answering reads and refusing writes, on the same processes:

| | Before the refusal was treated as a failure | Now |
| --- | --- | --- |
| Wrong API keys in a minute, limit 10 | 40 of 40 looked up | 20 of 60 looked up (10 per process), the rest 429 |
| Status page | a build for every request | 2 builds for 20 requests (one per process) |
| `/login` | 503 | 503 |

## Consequences and known limits

- **Pages up to 5 s old.** An incident a worker opens cannot reach another process's copy.
- **A page can come back old.** While the breaker is open an invalidation is skipped. A page cached
  before the outage is then served, once Redis is back, until it expires
  (`PULSE_STATUS_CACHE_SECONDS`, 15 s from when Redis stored it). An organization deleted before
  the outage and restored during it can answer 404 on its page until the marker of its deletion,
  which was not dropped, expires (5 minutes).
- **Limits multiply by processes** ("The real limit").
- **The first request of each process waits**, and one in every 5 s after it.
- **A Redis that is slow, but within the half second, is not given up on.** Every request then
  waits for it, up to half a second. To see it: `redis-cli --latency` from the api's host.
- **A name slow to resolve while Redis is healthy** counts as Redis not answering.
- **"Check now" can blame the target's name.** Judging a host of `PULSE_ALLOWED_PRIVATE_HOSTS` looks up
  Pulse's own Redis too ([ADR 0071](0071-addresses-no-allow-list-opens.md)), and a stopped container
  has no name: the answer says `dns`. It is not recorded, so nothing turns `down` by it. A scheduled
  check that had its lock when Redis stopped can record one such failure.
- **Counters are lost with Redis.** A client over its limit starts again.
- **Nothing bounds a worker's own publishes.** Redis stopped: about 4 s a message, so a check that
  opened an incident took 8 s to end with two destinations. Redis hanging: as long as the hang
  lasts. The task's hard limit does not end it: Celery enforced none while the broker's Redis hung,
  not even on a task that never used Redis (two tasks with a limit of 12 s, Redis paused for 40 s:
  both were killed at 42 s, as it came back). What the task recorded is committed before it
  publishes, and the sweep sends the alert. It is left so on purpose: a process that waits has no
  other work, which would come from the same Redis; and given up on after half a second, the tick
  would lose the checks it has just claimed.
- **After a failed snapshot Redis refuses the workers' reads of the queue too**, as they take the
  message away. Celery then ends the worker (`Unrecoverable error`), and Compose starts it again
  (`restart: unless-stopped`) until Redis takes writes. A full Redis does not do this.
- **A worker that holds messages for later ends when its connection drops** (an alert waiting for its
  retry, or for a place under the hourly or the mail limit): kombu 5.7.0 fails while it puts them
  back (`Unrecoverable error: AttributeError("'NoneType' object has no attribute 'hostname'")`).
  Compose starts it again. The messages are lost, and the sweep queues their alerts.
- **A lock can outlive its check, or be held by nobody.** Redis fails at the very moment of the
  release: the lock stays until 90 s from the check's start. Redis hangs for more than 5 s while a
  lock is asked for: that check fails, and Redis takes the lock when it goes on, for 90 s from then.
  That monitor is not checked meanwhile. It is one monitor for each worker process that was
  starting or ending a check at that moment, as before this decision.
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
- `without_redis` or `delivery_publish_failed` with no `redis_unavailable`: a request has come to need
  more answers than fit in half a second. Give it fewer, as the batches did.
- `limit × processes` is more than one client may have (ten processes: 600 requests a minute from
  an address): the counters need a second shared store.
