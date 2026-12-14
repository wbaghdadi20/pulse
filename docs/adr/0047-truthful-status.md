# 47. Truthful status: unknown, stale and late results

- Status: accepted and built, 2026-12-14. The ticket's choices (`unknown` is a
  state, never an incident; an open incident and a maintenance window win over
  `unknown`; `stale` on an open incident no longer checked; one freshness rule,
  the larger of 3 × `interval_s` and 180 s, as constants; freshness from the last
  valid result; a check dated at its probe's start and `last_checked_at` never
  moving back; interval changes that behave predictably) were accepted by the
  owner with the phase 2 plan on 2026-12-10. The engineering choices below are
  this ADR's.
- Builds on: [ADR 0002](0002-layering.md) (layers), [ADR 0004](0004-incident-detection.md)
  (incident detection), [ADR 0008](0008-one-check-per-interval.md) (one check per
  interval), [ADR 0009](0009-status-page-cache.md) (the page's cache),
  [ADR 0012](0012-latest-check-without-n-plus-one.md) (the latest check in one
  query), [ADR 0025](0025-live-status-page.md) (the live page and its ETag),
  [ADR 0035](0035-roles-in-two-scopes.md) (the database clock),
  [ADR 0036](0036-visibility-inside-an-organization.md) (one read function),
  [ADR 0038](0038-slow-responses-and-status-codes.md) (states `degraded` and
  `maintenance`), [ADR 0041](0041-releases-that-stay-compatible.md) (additive API).

## Context

A monitor Pulse stopped checking kept its last state, usually `up`: the status page
said `up` unless an incident was open or a window applied, and the monitor API had
no state at all. A monitor created a second ago was `up`. And a result that
finished late overrode a newer one: a check was dated after its probe, so a
scheduled check that timed out at 30 s was newer than a check now that started
5 s after it and passed, and `last_checked_at` was whichever result was saved
last. Pulse's first promise is a truthful status (the product brief): saying
`up` when nobody is watching breaks it.

## Options

### Where the rule lives

| Option | Gives | Costs |
|---|---|---|
| **A pure module, `monitors/state.py`** | one rule the status page, the monitor API and later readiness (38), network failures (43) and reliability reports (44) import; tested without a database, like `incidents.py` and `verdict.py` | one more module |
| A method on `Monitor` | found where the fields are | the rule needs the open incidents, which the model does not load; the model holds fields and small derived values |

### How the monitor API gets the state

| Option | Gives | Costs |
|---|---|---|
| **One more annotation on `services._monitors`, `open_incident_kinds` (an `ArraySubquery` over the partial index of open incidents), and the rule in Python, called from the serializer** | one rule; the list keeps its fixed number of queries | one correlated subquery per row; the serializer calls a pure rule, as `latency_threshold` already does |
| The whole state as a SQL `Case` | no Python per row | a second copy of the order of states that can drift from the status page's |
| A second query per page for open incidents | simple | the fixed query count of the list is lost |

Every monitor of one answer is judged on one clock, read once and kept in the
serializer's context.

### Which clock dates a check

| Option | Gives | Costs |
|---|---|---|
| **The database clock (`core.db.database_clock()`), read before the probe** | check now (the API process) and the scheduled check (a worker) are ordered against each other whatever their hosts' clocks (ADR 0035's rule for times two processes write) | one `SELECT clock_timestamp()` per check |
| The process's `timezone.now()` before the probe | no query | right on one host only; `api` and `worker` on two hosts with drifting clocks order results wrongly |
| The insert's `now()` | no query | that is the end of the probe: the bug itself |

`last_checked_at` is written as `GREATEST(last_checked_at, checked_at)`: two
results saving at once leave the newer, whatever their commit order. Postgres's
`GREATEST` ignores NULL, so a first check sets it.

### Which clock judges freshness

`last_checked_at` is written on the database clock; the state compares it with
the `now` of the process that answers (`api`), read once per answer.

| Option | Gives | Costs |
|---|---|---|
| **The answering process's clock** | no query; the status page and the monitor list keep their fixed counts | a skew between the `api` host and Postgres moves every monitor's turn to `unknown` by that much: early when `api`'s clock is ahead, late when behind |
| `database_clock()` once per answer | one clock for writing and judging, as ADR 0035 asks for times two processes write | one more query per answer, on the public page and every monitor list |

Chosen: the process clock. It assumes the hosts keep time with NTP, as Pulse
already does for its tokens, whose expiry each process judges on its own clock.
The freshness limit is never below 180 s, so a skew of a few seconds changes
nothing anyone sees; a skew of minutes would break tokens and logs as well.

### A changed interval

The ticket said "the earlier of the current `next_check_at` and now plus the new
interval", and expected a monitor whose interval drops from 3,600 s to 60 s, its
last result 30 minutes old, to be checked within one tick (10 s). Now plus 60 s
waits up to 60 s.

| Option | Gives | Costs |
|---|---|---|
| **The earlier of `next_check_at` and the last result plus the new interval (now when never checked)** | an overdue monitor is due at once and checked by the next tick; a lengthened interval keeps its slot | none found |
| The ticket's words, now plus the new interval | as written | misses its own test by up to one new interval |

Computed in SQL from the row as stored, under the row lock the change already
holds, in its transaction. `next_check_at` stays out of the audit entry: it is
Pulse's bookkeeping, as before (ADR 0044).

### Which time the public page shows

`not_checked_since` is the last result's time only while the monitor is `unknown`
or `stale`, when it no longer moves; null otherwise. The last check's time on every
monitor would change the ETag at every check and turn the live page's 304s into
200s (ADR 0025).

## Decision

- `monitors/state.py`: `FRESHNESS_INTERVALS = 3`, `FRESHNESS_FLOOR = 180 s`,
  `freshness_limit(monitor)`, `is_fresh(monitor, now)` (exactly at the limit is
  fresh), `State` (moved from `status_page`, plus `unknown`) and `state_of(monitor,
  open kinds, now)`: `down` with an open `availability` incident; else `degraded`
  with a `latency` one; else `maintenance` in a window; else `unknown` when not
  fresh or never checked; else `up`. `stale` is true for `down` or `degraded` when
  not fresh.
- The status API gains `stale` and `not_checked_since`; the monitor API gains
  `state` and `stale`. Both are additive (ADR 0041); `StateEnum` gains `unknown`,
  which its description already announced.
- `unknown` opens, resolves and alerts nothing. Only a saved check runs the
  incident rules, so an incident left unchecked stays open, `stale`.
- A check is dated on the database clock before its probe; `last_checked_at` never
  moves back.
- Freshness counts from the last valid result. Every saved check is judged today,
  so every one counts; when an `invalid` outcome exists (ticket 43), its save must
  not move `last_checked_at`.
- The live page draws `unknown` grey, ranks it after `degraded` and before
  `maintenance` (not knowing is worse than a planned window), says "not checked
  recently, last check <time>" or "not checked yet" for `unknown`, and "not
  checked since <time>" for `stale`.

## Consequences

- A stopped worker or beat now shows: each monitor turns `unknown` (or `stale`) at
  its freshness limit, within the page's cache time.
- One more query per check (the clock), and one correlated subquery per monitor in
  the monitor API.
- The freshness constants are code, not settings, as the ticket decided: changing
  them is a release.
- The cached status page holds plain values only (the state as its string), so a
  page cached by one release is read by the next and by a rollback (ADR 0041).
  `status_page.State` stays as an alias of `state.State` for one release: pages
  the previous release cached hold its members, pickled under that path. It goes
  in the release after.

Known limits:
- The public page's state lags up to `PULSE_STATUS_CACHE_SECONDS` (15 s).
- A monitor checked rarely is `unknown` only after three of its intervals: one
  checked hourly after 3 hours.
- The limit always uses the current interval: a lengthened interval can turn an
  `unknown` monitor `up` without a new check. Interval history is not kept.

## When to revisit

- acksession asks for Pulse to be more or less patient before `unknown`: the
  constants become installation settings with bounds in `core/system_checks.py`
  (they change past figures, and 38 and 43 read them).
- A customer needs a per-monitor freshness limit (rare checks reported sooner).
- The monitor list's query time grows with the open-incident subquery (it reads
  a partial index; measure at 1,000 monitors a page).
- `api` and `worker` move to hosts that cannot reach the same database clock (a
  read replica for checks): dating needs another shared clock.
- A host's clock is found more than 30 s off the database's: judge freshness on
  `database_clock()`, one query per answer.
