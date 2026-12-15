# 10. A check has a total deadline, not only a timeout per wait

- Status: accepted; amended 2026-12-02 (an answer after `timeout_s` is judged a timeout, ADR 0037)
  and 2026-12-14 (a body is read up to 1 MiB, decompressed)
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
