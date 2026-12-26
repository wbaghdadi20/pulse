# 10. A check has a total deadline, not only a timeout per wait

- Status: accepted; amended 2026-12-02 (an answer after `timeout_s` is judged a timeout, ADR 0037),
  2026-12-14 (a body is read up to 1 MiB, decompressed), 2026-12-26 (how many "check now" run at once) and
  2026-12-27 (a worker that stood still checks again)
- Date: 2026-11-11 (D7)

## Context

A monitor's `timeout_s` was passed to httpx as `timeout=`. In httpx that is four
separate limits: connecting, each wait for more bytes to read, each write, and
getting a connection from the pool. None of them limits the request as a whole.

So two kinds of slow target were treated differently:

- **Stuck and silent.** No bytes for `timeout_s`: httpx raises, the check is
  recorded with `error_type: timeout`.
- **Alive but slow.** A byte every few seconds, each gap shorter than
  `timeout_s`: httpx never raises. The check ran until Celery's 75 s limit
  killed the worker process, and no check row was written. Before that limit
  existed it ran for as long as the target kept dripping.

For a monitor the second case is the worse one to miss: the service is, for any
user, down.

## Options

1. **httpx's timeout alone** (what we had).
2. **A total deadline inside `probe`** (chosen): stream the response and look at
   the clock after every chunk.
3. **Celery's `soft_time_limit`**, catching the exception to record a timeout.
   Only exists inside a worker, so "check now" would behave differently, and it
   would put Celery exceptions in the service layer.
4. **An async client under `asyncio.timeout`.** An exact deadline over connect,
   headers and body. Needs an async path through Django views and Celery tasks,
   which are synchronous here.

## Decision

`checks._fetch` opens the request with `client.stream(...)`, still passing
`timeout=timeout_s` for the individual waits, and reads the body chunk by chunk.
After each chunk it compares the clock with `started + timeout_s`; past it, it
raises `httpx.ReadTimeout`, which `probe` records as `timeout` like any other.

The 75 s task limit from [0008](0008-one-check-per-interval.md) stays as the
backstop.

## Consequences

- A response that trickles is recorded as a timeout at about `timeout_s`.
- The deadline is checked between reads, not during one. A connect and a wait
  for the first bytes that each take almost `timeout_s` still add up to twice
  that. Headers that trickle are not seen at all, because httpx hands over
  nothing until they are complete. Those cases end at the 75 s kill, with no row.
- "Check now" gets the same deadline, since it calls the same `probe`. Its own
  backstop is gunicorn's 60 s worker timeout.
- `latency_ms` is still the time to the complete response, or to giving up.
- The body is collected in memory with no size cap. A very large response is
  read in full, up to the deadline.

  > Since 2026-12-14 at most 1 MiB is read, decompressed (amendment of that day).
- Alert delivery is unchanged: `PULSE_WEBHOOK_TIMEOUT_S` per wait, then retries.

## Amended 2026-12-02: an answer after `timeout_s` is a timeout ([ADR 0037](0037-check-outcomes-and-expected-status.md))

Built by "A check's outcome". The deadline is still looked at between body chunks,
so an answer with an empty body, or to a `HEAD`, can come back after `timeout_s`.
`probe()` now only observes, and `verdict.judge()` decides after the call: an
answer whose `latency_ms` is above `timeout_s` × 1,000 is `down` with
`error_type` `timeout`, and keeps the status code that came
(`tests/monitors/test_checks.py` sends a 200 after 1.05 s to a monitor with a 1 s
timeout). That fixes the verdict, not the duration: a check can still take up to
twice `timeout_s`, or run to the 75 s kill, as the Consequences above say. A
monitor that passed that way now fails, correctly.

When to revisit: as for this ADR; this note makes no choice of its own.

## Amended 2026-12-14: `_fetch` became `core.outbound.read_within`

The chunk loop and its `httpx.ReadTimeout` past the deadline moved, unchanged, to
`core.outbound.read_within(response, deadline)`; `probe` calls it on the response
`core.outbound.judged_request` streams (ADR 0015, amended the same day).

When to revisit: as for this ADR; this note makes no choice of its own.

## Amended 2026-12-14: a body is read up to 1 MiB, decompressed

The Consequences above say it: the body was collected with no size cap. The target
is chosen by any team member, and it can send faster than the deadline stops it. On
loopback, 64 MiB arrived in under a second and the reading process held 135 MB:
the worker, or an api process through "check now", which every organization
shares. gzip makes it cheaper: httpx decompresses each chunk it receives whole, so
64 KiB sent can be 64 MiB held.

| Option | Gives | Costs |
| --- | --- | --- |
| **Stop at the limit, judge what was read; assertions on a cut body fail** (chosen) | a page larger than the limit, monitored by its status, still passes; no migration, no new value in the API | a larger page's `latency_ms` is the time to its first MiB, so one whose whole body came after `timeout_s`, a `timeout` before, can now pass; `assertion_failed` does not say the body was too long |
| A new `error_type`, `body_too_large`, always `down` | the check says why | a large home page monitored by its status goes down; a new choice in the API, the OpenAPI enum and the hourly `errors` counts (a public API change, ADR 0041) |
| Stop at the limit, assertions read the cut body as it is | nothing to add | a JSON object followed by padding passes on bytes nobody read: it fails open, against ADR 0023 |
| Read no body when there are no assertions | the least reading | `latency_ms` changes for every monitor, not only large pages |

`core.outbound.read_within(response, deadline, limit)` returns `Body(content,
cut)`. It stops once `limit` bytes have come out decompressed, or once twice that
many have come in that decompress to less (a gzip header that never ends). The
limit is `BODY_LIMIT`, 1 MiB, a constant: the health bodies assertions are written
for are kilobytes and HTML pages are rarely over 1 MiB, and a setting would add a
start check and three environment files for a value nobody has asked to change. A
read holds about four times the limit at most (the body so far, one decompressed
piece, the copy it returns, and bytes after the end of a compressed stream); the
tests send 64 MiB, plain and gzip, and bound the peak at 4 MiB. `probe` fails the assertions of a cut body: an object not seen to
its end is not judged to hold.

It decompresses the raw bytes itself with zlib, never more than the limit at a
time: `gzip`, `x-gzip` and `deflate` (raw DEFLATE too, as httpx reads it).
`judged_request` sends `Accept-Encoding: gzip, deflate`, so a coding httpx would
offer once a package for it is installed (`br`, `zstd`) is never asked for. A
coding Pulse does not decompress is read as it came, as httpx does; two codings on
one body, which httpx decoded, are now a decoding error, so a check `error`: no
server known sends them.

The same reader bounds what deliveries read. A webhook destination's answer is
still never read. Slack's refusal word goes through it with a limit of 64 bytes, so
gzip cannot expand it. The operator's single alert webhook (`PULSE_WEBHOOK_URL`),
which read its whole reply, is gone: alerts go to destinations
([ADR 0054](0054-delivery-per-destination.md)), so `read_within` is the one reader
of an outbound answer's body.

When to revisit: a customer whose assertion endpoint answers more than 1 MiB (its
checks fail with `assertion_failed` while the body holds): then a bounded
`PULSE_*` setting with a start check (ADR 0032). Also when a worker runs so many
checks at once that four times the limit each matters, and when checks are to
say why an assertion failed (ADR 0023): the cut is then stored with the check.

## Amended 2026-12-26: how many "check now" run at once

A "check now" keeps an API process waiting for the target: up to `timeout_s` (30 s at most), twice that at worst, and
60 s when gunicorn kills it. Two processes are the default. Two calls on a target that accepts and never answers kept
`GET /health` and another organization's status page waiting for 29.6 s (measured). Two colleagues trying the same
site do it without meaning to. A limit per minute does not help: 2 calls are enough, and 10 a minute would be 300 s of
waiting for two processes that have 120.

| Option | Gives | Costs |
| --- | --- | --- |
| **A limit on how many run at once** (chosen) | one process always free of them; a few lines; the endpoint keeps its contract | a second person waits, or tries again |
| Run it in the worker, the request waiting for the result | nothing: the process of the API waits all the same | the scheduled checks' processes too |
| Run it in the worker, the client asking for the result | the API never waits | a new contract for a public endpoint, a stored result with an end, and diagnostics competing with scheduled checks |
| gunicorn threads | more requests at once | still a finite number; Pulse was never run with threads |

| Number | From |
| --- | --- |
| 1 in an organization | two people of one organization look at the same incident; the first answer serves both. It also keeps one organization from taking every place where there are several |
| `WEB_CONCURRENCY` - 1 in the installation, at least 1 | what leaves one process for everything else. With 1 process there is none to leave: a "check now" then stops the API until it ends, and refusing it always would remove the endpoint |
| `Retry-After` 5 s | nobody knows when the running one ends. Assumed: most targets answer in under a second, so 5 s is long enough; someone waiting for a target that hangs asks 12 times a minute at most, each refused in milliseconds. The check: `check_now_refused` lines of one organization that follow each other every few seconds |
| `WEB_CONCURRENCY` from 1 to 50 (`pulse.E046`) | with 0 gunicorn starts and answers nobody. Each process holds a Postgres connection while it answers, and Postgres' default is 100: half is left for the workers and a second api container |

One at a time is room for hundreds an hour when targets answer, and one a minute when they hang.

| Where the places are kept | Gives | Costs |
| --- | --- | --- |
| **Locks of the request's database session** (`pg_try_advisory_lock`, `core/places.py`; chosen) | a killed process frees its place with its connection (measured: 0.4 s after a container's kill), or once its running statement has ended, up to 20 s for a long report ([ADR 0065](0065-reports-by-time.md), part 6); no expiry to choose; works with Redis down | needs a connection per request, which Pulse has: a pooler that shares one between transactions would break it, as it would `migrate_all`; a host that vanishes keeps its place until Postgres' TCP keepalive gives up, which matters only with api containers on several hosts |
| The Redis lock of [ADR 0008](0008-one-check-per-interval.md) | already written | a killed request keeps its place until an expiry above 60 s; a rule for when Redis is down |
| A count in each process | nothing to share | processes do not see each other's |

Refused before anything is called, after the role's 403. Each refusal logs `check_now_refused` with `limit` and
`place`: `organization` when its own "check now" is running, `process` when others hold every place.

Tried on the image, two api containers of two processes on one database, and once more behind the shipped proxy: while
one "check now" waited, every other got its 429 within 0.1 s, on both containers, and `/health` answered in 0.05 s at most.

**Why not three processes by default**, which would leave one free even while another slow request holds the second:
they do not fit in the api's 512 MB. One container each, no swap, 500 monitors with 90 days of figures, all processes
busy at once (measured 2026-12-26):

| Peak of the container | 2 processes | 3 processes |
| --- | --- | --- |
| At rest | 178 MiB | 248 MiB |
| A login in each | 379 MiB | 549 MiB |
| After the 90-day report, the status page and `/schema`, a login in each | 447 MiB | 638 MiB |
| With `PULSE_API_MEMORY=512m` | nothing killed | 9 processes killed in about a minute, 5 of the first 30 logins lost |

So gunicorn takes about 50 MiB and each process about 200, half of it for the length of a login: argon2 fills 100 MiB for
each password. gunicorn's `--preload`, which shares the code between processes, peaked at 644 MiB. An operator with the memory
sets `WEB_CONCURRENCY=3` and `PULSE_API_MEMORY=768m`.

Known limits:

- One member can keep the only place busy with a target that hangs, for up to a minute a call, and call again; everybody's
  "check now" then answers 429. Scheduled checks go on.
- The process left free is not kept for anything: with two, another slow request at the same moment makes the rest of the
  API wait until one of them ends (measured: `/health` waited as long as the check). With three it answered in 0.02 s.
- The places are shared with slow lookups of a new monitor's or destination's host
  ([ADR 0015](0015-ssrf-guard.md), amended the same day), which keep one for 1.5 s at most: a "check now" at that moment
  gets the 429. With reliability reports that take over half a second, for 20 s at most each
  ([ADR 0065](0065-reports-by-time.md), part 6). And with answers over 2 MB, until their client has read them
  ([ADR 0053](0053-deployment-artefact.md#amended-2026-12-26-slow-clients)). Destination tests, alerts and mail are sent by `deliveries`, never by the API.

When to revisit:

- `check_now_refused` with `place` `process` on most days: other organizations, slow lookups or long reports are in the way. Raise `WEB_CONCURRENCY`,
  with 200 MiB of `PULSE_API_MEMORY` for each process. Lines with `organization` are one organization's own, and more
  processes do not change them.
- `/health` takes seconds while a "check now" runs: three processes, with the memory above.
- The API moves to threads or an asynchronous server: a waiting request then costs little, and the limit can rise.

## Amended 2026-12-27: a worker that stood still checks again

The deadline is counted by the worker. When the worker itself stands still (a cloud host moved to another machine, a
paused container, heavy swapping), the time runs on while nothing reads the answer. A target that answered 200 in
4 ms, checked by a process stopped for 1.5 s with `timeout_s` 1, was saved as `down` with `timeout`; three such checks
opened an incident. How long such pauses are: Google Cloud says a live migration is "typically much less than 1 second"
([source](https://docs.cloud.google.com/compute/docs/instances/live-migration-process)); Azure says "no more than
5 seconds", and rarely about 30 for other maintenance
([source](https://learn.microsoft.com/en-us/azure/virtual-machines/maintenance-and-updates)).

**What tells a pause from a slow target.** Measured on Linux 6.18 with a process stopped by `SIGSTOP` at each stage of
its request, and a container stopped by `docker pause`:

| Signal | A stopped process | Verdict |
| --- | --- | --- |
| The wall clock against the monotonic one | both ran on: they differed by less than 1 ms after 1.5 s, and not at all in the container | sees nothing |
| What the probe saw | a healthy target under a pause and a silent target both gave `timeout` and no status code | cannot tell them apart |
| **A thread that wakes every 20 ms and notes how late it woke** (`monitors/standstill.py`) | 1.82 s seen for a container paused about 1.8 s | chosen |

**What to do with such a check.**

| Option | Gives | Costs |
| --- | --- | --- |
| Take the pause off the measured time | no second request | the target worked during the pause too, so a slow one becomes fast; and with no answer read there is nothing to take it off |
| Save `invalid` ([ADR 0057](0057-pulse-side-network-failures.md)) | no second request | on a host that keeps pausing, a real outage is `unknown` for as long as that lasts, and nobody is alerted |
| Check again at once; `invalid` if the worker stood still again | nothing false in the history | the same, for a host that pauses in both |
| **Check again at once, once; the second result counts, whatever it says** (chosen) | a real failure fails twice and is `down`, however often the worker pauses; nothing new for the incident rules, the reports or the API | a false `down` is still possible when the worker stands still in both probes of one check. It counts like any failed check: `PULSE_FAIL_THRESHOLD` of them in a row (3 by default), or 9 among the last 30, open an incident. So on a host that pauses often, scattered ones can add up |

**When.** `verdict.may_be_our_pause`: the verdict is about time (`timeout`, or `degraded`), and the worker stood still,
in one piece, for at least 200 ms and for more than half of the probe. Every other failure stands: a wrong status read in time, a refused or
broken connection. Only the wait for the target is watched, as `latency_ms` measures it: parsing a large body also stops
every thread, but that is Pulse's own work. If the monitor was deleted during the first probe, or a setting of its own that the check reads was edited (address,
method, timeout, assertions, expected statuses, slow threshold), there is no second one: nothing is saved for a deleted
monitor, and the first result stands for an edited one, as before. The check is dated by the probe that counted. The worker logs a WARNING, `monitor <id>: the worker
stood still for <n> ms during its check (<cause>), checking again`, or why it does not.

| Number | From |
| --- | --- |
| Half of the probe | it follows from what is to be protected. If a target needs less than half of its limit, only a pause longer than its own time can push it over, so every such pause is caught. A lower share also protects slower targets, and probes more real failures twice. Assumed: healthy targets answer within half of their limit. To check: the share of monitors whose median `latency_ms` over a week is above half of `timeout_s`, or of their threshold |
| In one piece, and at least 200 ms | a worker short of CPU also stands still, briefly and again and again: about 80 ms at a time, and 200 ms or more in 10 of 447 probes, the longest 778 ms (table below). It cannot hide a false `timeout`: that needs more than half of at least 1 s. A real pause under 200 ms can still leave one false slow check |
| 20 ms | the most a standstill is underestimated by: 2% of the shortest `timeout_s`. Cost, measured: 0.25 ms of CPU for each check, and 2.7 ms for each second it waits. 50 ms would cost 1.1 ms a second |
| Both probes within 60 s | what one probe may already take, twice the longest `timeout_s`. So the 75 s limit, the lock's 90 s and the worker's grace period stay as they are |

**On a host short of CPU** many waits look like a pause. With 12 busy processes on 1, 0.5 and 0.2 CPU, the worker stood
still for more than half of the wait in 355 of 929 waits of 50 ms, and in 2 of 401 of 1 s. What that costs: 8 processes made real probes of a target that answers in 20 to 500 ms and called an answer
slow above twice that, in containers held to 1, 0.5 and 0.25 CPU; 4 other busy processes ran beside the first two. "In
time": the second answer was no longer slow. Small samples: 211, 124 and 112 probes, 2026-12-27.

| Smallest pause | Second requests in the 447 probes | Time they added to the waiting | In time |
| --- | --- | --- | --- |
| none | 51 (95 to 134 in 1,000 checks) | 3.2 to 6.2% | 27 |
| 100 ms | 18 (24 to 62) | 0.9 to 2.9% | 11 |
| **200 ms** (chosen; 250 gave the same) | 3 (0 to 18) | 0 to 0.9% | 0 |
| 500 ms | 1 (0 to 8) | 0 to 0.3% | 0 |

Without a smallest pause, the host that has least to spare does the most extra work, and half of it for nothing. 500 ms
saves two more requests and misses every real pause between 200 and 500 ms beside a slow threshold. With 4 CPUs, no
probe of 547 was late and the longest standstill was 4 ms. The false slow results a shortage of CPU itself causes stay,
as before this change. However short of CPU the worker is, a check makes one more request at most, and both together
stay within the 60 s.

Known limits:

- With `timeout_s` t, a second probe is made only if the first took at most 60 - 2t seconds: 40 s for 10, 22 s for 19. So a
  timeout is not checked again from `timeout_s` 20 up, and nothing is at 30. Those results are saved as before.
- The 60 s leave out a pause in the second probe. Two pauses of about 30 s in one check can reach the 75 s limit: the
  check is then killed and nothing is saved, as for one long pause before.
- Two probes can outlast the interval (`timeout_s` 10, `interval_s` 15), and the next slot is then skipped (ADR 0008). An
  outage during which the worker pauses in every check is reported later, not missed.
- A target that hangs up on a stopped worker (it needs a pause longer than the target's patience with a client) is saved
  as `error`.
- Measured with a stopped process and a paused container, whose kernel runs on. A whole virtual machine frozen by its
  host was not tried. If its clock stops too, the deadline does not count the pause either.
- A target that by itself needs more than half of its limit can still be saved as failed by a shorter pause.
- "Check now" is not checked again: it saves nothing, and it holds an API process.
- A target that is broken only sometimes gets a second chance in those checks, also when the late answer was a 500.

When to revisit:

- The WARNING on most days: the host pauses or is short of CPU. The host is the thing to change, not this rule.
- An incident whose failed checks each follow that WARNING, on a target that was fine: the worker stood still in both
  probes. Then `invalid` for the second one is worth its cost, together with a signal in `/ready/pipeline`.
- Checks move to an asynchronous client: one standstill then hits many checks at once.
