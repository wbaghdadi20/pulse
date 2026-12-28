# 47. Truthful status: unknown, stale and late results

- Status: accepted and built, 2026-12-14. The choices settled before it (`unknown` is a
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

### The choices settled before this record

Their reasons were written down here on 2026-12-28. In the table below, what the chosen
option costs and what the refused ones give had not been recorded: added that day.

- **`unknown` is a state, never an incident:** nobody knows whether the service is down,
  and an incident would alert people about Pulse, not about their service.
- **An open incident and a maintenance window win over `unknown`, and an incident no longer
  checked is `stale`:** the incident is known and must not vanish; saying it is still
  watched would mislead.
- **3 × `interval_s`, at least 180 s:** a monitor is not expected more often than its
  interval, and the floor keeps one checked every 10 s from turning `unknown` after one slow
  check (its hard limit is 75 s). Why three intervals rather than two or four isn't recorded.
- **From the last valid result, not the last attempt:** a check that never finished, or
  that judged nothing, must not keep a monitor looking healthy.

| How a late result is kept from overriding a newer one | Gives | Costs |
|---|---|---|
| **A check dated at its probe's start, `last_checked_at` never moving back** (chosen) | "newest" means the newest observation; no new column or index | each check's time is earlier by its duration, 75 s at most |
| "Check now" takes the monitor's Redis lock | one check at a time | it fails whenever Redis is down |
| The monitor's row locked during the probe | one check at a time | a database lock held for up to 75 s |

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

### Freshness as constants or a setting

The ticket decided constants; the rule for every phase 2 ticket says a value
people may want to change ships as a documented setting. The owner's plan of
2026-12-10 left this open (question 2); the recommendation was built.

| Option | Gives | Costs |
|---|---|---|
| **Constants in `monitors/state.py`, explained in the README** | as the ticket decided; one value for the state, coverage, readiness (38) and network failures (43); past coverage figures never change meaning | changing them is a release |
| An installation setting with bounds (`core/system_checks.py`) | acksession could make Pulse more or less patient, for example a 60 s monitor `unknown` after 2 minutes | changing it rewrites past coverage figures; 38 and 43 read it too; nobody has asked for it |
| A per-monitor limit | rare checks reported sooner per monitor | a new field, migration and API; nobody has asked for it |

### Coverage: which hours count as observed

> Replaced on 2026-12-26 by [ADR 0065](0065-reports-by-time.md), part 2: each check
> stands for the time until the next one, stored per hour, so coverage is a share of
> time and `unobserved_minutes` replaces `hours_without_checks` (no release had it).
> The options, decisions and limits about coverage in this ADR are history. The
> freshness rule stays, for `unknown` and `stale` only.

Uptime counts the checks that exist, so 4 good hours and 20 silent ones read 100%.
The ticket adds coverage beside it, "an hour with a check" over the hours that
count. Intervals go up to a day: an hour without a check is the normal case for a
monitor checked every 2 hours.

| Option | Gives | Costs |
|---|---|---|
| The ticket's words: an hour is covered when it holds a check | simplest | a monitor checked every 2 hours, exactly as configured, reads 50%; a daily one about 4% |
| By time, from the gaps between raw checks | exact to the second | raw checks are kept 7 days and `check_hours` hold no times: 30- and 90-day windows cannot use it |
| **An hour is covered when it, or one of the hours before it within the freshness limit, holds a check** | the state rule at hour granularity: covered means the monitor would not have been `unknown` then; for intervals up to 20 minutes (a limit up to one hour) it is the ticket's rule word for word; works from `check_hours` for 90 days | a gap shorter than an hour inside an hour with a check is not seen |

The hours that count run from the hour the window starts (or the monitor was
created) to the current one. The creation hour and the current, unfinished hour
count only once covered: neither is yet evidence of a gap. An hour whose checks all
ran in maintenance leaves both sides of the ratio, as the ticket says; an hour with
a check outside maintenance is covered.

### Where hours without checks show

The ticket asks for them "wherever hourly history is returned", but Pulse returns
none: the uptime endpoint and the status page give one figure per window, and the
only history is the breakdown's days. The owner's plan of 2026-12-10 left this
open (question 1); the recommendation was built.

| Option | Gives | Costs |
|---|---|---|
| **`coverage_percent` and `hours_without_checks` beside uptime (uptime endpoint, status API, breakdown) and on each of the breakdown's days** | the gap is visible everywhere a figure is; no new series | a gap is located to the day, not the hour |
| A new hourly series (uptime endpoint) or bars on the status page | the gap located to the hour | new API and UI the plan did not size: up to 2,160 entries per monitor over 90 days |

### Coverage: how it is read

| Option | Gives | Costs |
|---|---|---|
| **One read-only statement per caller (`uptime.coverage`), monitors picked by the ORM, `check_hours` before the roll-up's end and raw checks after it, a running maximum of the newest hour with a check** | one query whatever the number of monitors; the hours never leave Postgres (one row per monitor and day comes back); the limit is `state.freshness_limit_s()`, the same constants in SQL; the roll-up's end is `retention.newest_hour()`, the queryset `rolled_up_until()` reads, compiled into the statement, so `uptime.Window` and coverage split at the same hour without another query | raw SQL (SECURITY.md 6): values only as parameters, no identifier from data |
| Hours read into Python and judged there | plain Python | up to 2,184 rows per monitor sent over the wire for the status page |

Each monitor's raw checks are read in a `LATERAL` over its range of
`(monitor_id, checked_at)`. Measured on a 90-day history (2,184 summed hours and a
week of 10 s checks per monitor): 4 to 6 ms for one monitor, 57 to 89 ms for 20
public monitors, about as long as the uptime totals beside it. At 20 monitors the
window function's sort spills to disk under the default `work_mem` (2.6 MB).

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
- Coverage (`uptime.coverage`, `uptime.Coverage`): over the window's whole UTC
  hours, the share covered of those that count, maintenance-only hours left out;
  `coverage_percent` (two decimals, null when no hour counts yet) and
  `hours_without_checks` beside `uptime_percent` in the uptime endpoint, the status
  API (over `window_days`) and the breakdown, whose days carry their own. Uptime is
  unchanged: missing hours never count as up.
- The freshness limit stays two constants (`FRESHNESS_INTERVALS`,
  `FRESHNESS_FLOOR`), read in Python by `freshness_limit` and in SQL by
  `freshness_limit_s`; a test holds both equal.
- The live page draws `unknown` grey, ranks it after `degraded` and before
  `maintenance` (not knowing is worse than a planned window), says "not checked
  recently, last check <time>" or "not checked yet" for `unknown`, and "not
  checked since <time>" for `stale`. When coverage is below 100% it adds
  "observed <n>% of the period, <h> hours without checks".

## Consequences

- A stopped worker or beat now shows: each monitor turns `unknown` (or `stale`) at
  its freshness limit, within the page's cache time.
- One more query per check (the clock), and one correlated subquery per monitor in
  the monitor API. The uptime endpoint, the breakdown and the status page each read
  one more statement, coverage.
- A public monitor's coverage tells the public how much of 90 days Pulse observed,
  including when Pulse itself stopped checking. That is the intended truth;
  SECURITY.md lists it with what the page shows.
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
  `unknown` monitor `up` without a new check. Interval history is not kept, so
  coverage, too, judges the whole window with the current interval.
- Coverage is by whole hours: a gap shorter than an hour inside an hour with a
  check is not counted. The creation and current hours count only once covered.
- An hour wholly in a maintenance window during which no check ran counts as
  without checks: windows' history is not kept.
- For a freshness limit above 25 hours (an interval above 8 h 20 min), the first
  hours of a 90-day window may count as without checks: `check_hours` are kept
  91 days, so the result that covered them may be gone.

## When to revisit

- acksession asks for Pulse to be more or less patient before `unknown`: the
  constants become installation settings with bounds in `core/system_checks.py`
  (they change past figures, and 38 and 43 read them).
- A customer needs a per-monitor freshness limit (rare checks reported sooner).
- Someone needs to see when in a day the gap was: an hourly series on the uptime
  endpoint, or bars on the status page.
- The coverage statement takes more than 100 ms for one monitor's 90 days, or the
  status page's build time grows past its budget with the number of public
  monitors (57 to 89 ms for 20 when this was written). A first step then: feed
  the window function rows already ordered from the lateral reads, or judge each
  monitor's hours inside its own lateral, so nothing sorts on disk.
- The monitor list's query time grows with the open-incident subquery (it reads
  a partial index; measure at 1,000 monitors a page).
- `api` and `worker` move to hosts that cannot reach the same database clock (a
  read replica for checks): dating needs another shared clock.
- A host's clock is found more than 30 s off the database's: judge freshness on
  `database_clock()`, one query per answer.
