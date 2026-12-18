# 4. Incident detection is a pure function over the last checks

- Status: accepted, amended 2026-11-25 (thresholds that fit the kept checks, and
  each monitor's time to detect); the refusal's trade-off edited 2026-11-25
  (ADR 0032); amended 2026-12-02 (incidents around maintenance, ADR 0037); a change accepted 2026-12-02 and built 2026-12-03 (a second kind, `latency`, ADR 0038)
- Date: 2026-11-05 (D4), recorded 2026-11-10

## Context

An incident opens after N failed checks in a row and resolves after M passing
ones. One failure between successes must do nothing.

## Options

1. **Counters on the monitor row** (`consecutive_failures`,
   `consecutive_successes`), updated by each check. One row read per decision.
   The counters are derived data: two checks finishing at once can lose an
   update, and a check inserted out of order leaves them wrong for good.
2. **A stored state column** (`up` / `down`) plus counters. Same problem, and a
   second source of truth next to the incidents table.
3. **Recompute from the last `max(N, M)` check rows every time** (chosen).

## Decision

`incidents.decide(results, incident_open, fail_threshold, ok_threshold)` takes
booleans and returns `OPEN`, `RESOLVE` or `NOTHING`. No Django, no database.
`incident_rules.evaluate_incidents` loads the last `max(N, M)` checks ordered by
`checked_at` and whether an incident row is open, calls it, and applies the
answer. "Is this monitor down" has one definition: an incident row with
`resolved_at IS NULL`.

## Consequences

- The logic is tested exhaustively and cheaply: unit cases, Hypothesis
  properties, and mutation testing with no surviving mutants in the module.
- Self-healing: a crash between saving a check and evaluating it is repaired by
  the next check, because nothing is carried over between runs.
- Two queries per check instead of one row read. Both use an index and a LIMIT.
- N and M are global settings, bounded 1 to 10 at startup. Per-monitor
  thresholds would be two nullable columns and one line in the service.
- A hand-opened incident on a healthy monitor resolves after M passing checks,
  because the same rule applies to it.

## Amendment, 2026-11-25: thresholds that fit the kept checks, and each monitor's time to detect

### Context

N (`PULSE_FAIL_THRESHOLD`, default 3) and M (`PULSE_OK_THRESHOLD`, default 2) count
raw check rows, and raw rows are kept only `PULSE_RAW_CHECK_DAYS` days (default 7;
[ADR 0024](0024-check-retention.md)). Older checks survive as hourly sums, which
`evaluate_incidents` does not read. Since `interval_s` may be a day (86,400 s,
[ADR 0003](0003-database-enforced-rules.md), amendment of 2026-11-24), a daily
monitor never has more than seven or eight raw checks.

Example: Globex checks a monitor once a day with `PULSE_FAIL_THRESHOLD=10`. Ten
failed checks in a row take ten days, but the oldest ones are deleted after about
seven, so the incident never opens, no alert is sent, and the status page shows
`up` through the whole outage. With `PULSE_OK_THRESHOLD=10` the same monitor's
incident never resolves, and the page shows `down` for ever. Both settings are
global, so an operator who raises one to calm a noisy 30-second monitor breaks
every daily monitor of every organization, silently.

**Where the exact limit is.** `retention.prune`, run by beat at ten past every hour,
deletes the checks older than the *top of the hour* `PULSE_RAW_CHECK_DAYS` days ago.
So every check younger than D days (D = `PULSE_RAW_CHECK_DAYS`) is always there,
and one between D days and about D days and 70 minutes old is there or not
depending on when the last prune ran. N checks of a daily monitor span N − 1 days:

| N, with D = 7 | Span of the N checks | Survives the prune? |
| ------------- | -------------------- | ------------------- |
| 1 to 7        | 0 to 6 days          | always, with at least a day to spare for late checks, as long as every slot is checked. A lost check (ARCHITECTURE.md, Known limits) or a grid restart after a missed slot uses up that day: the incident then opens one check later |
| 8             | exactly 7 days       | only if the newest check is on time: once it is saved more than about 10 minutes later in its slot than the oldest was (a busy queue, a slow target), a ten-past run can fall after the hour the oldest is in and delete it; more than about 70 minutes, always |
| 9, 10         | 8 or 9 days          | never |

`tests/monitors/test_thresholds_and_retention.py` reproduces each row against the
real prune and `evaluate_incidents`, for N and for M.

### Options

1. **Refuse to start** (chosen). A system check next to the existing bounds
   (`core/system_checks.py`, `pulse.E014`), one error per threshold:
   threshold × 86,400 s must be at most D days.
   - Gives: the impossible setting cannot be deployed; the message names the
     setting, the limit and both ways out. No runtime cost.
   - Costs: an install with no daily monitor cannot use N or M above D without
     keeping more raw days. 8 is refused although it often works.
2. **Validate per monitor**: refuse an `interval_s` whose N × `interval_s` does not
   fit in D days.
   - Gives: every threshold stays usable for short-interval monitors.
   - Costs: the API's limit would depend on server settings, so the 86,400 in the
     schema would be wrong on some installs; a customer gets a 400 caused by an
     operator setting; raising a threshold later leaves existing monitors invalid.
3. **Keep enough raw checks**: retention of at least max(N, M) × the longest
   interval, or a prune that never deletes a monitor's newest max(N, M) checks.
   - Gives: every combination works.
   - Costs: raw rows grow with D for every monitor to serve a rare case (10 days
     is 43% more raw rows than 7), or the hourly delete becomes a "keep the newest
     N per monitor" query over the largest table in every schema. ADR 0024's rule
     that the hourly task deletes raw checks older than `PULSE_RAW_CHECK_DAYS`
     changes. Out of scope here.
4. **Derive N from the interval** (for example N = min(3, what fits in D days)).
   - Gives: fits by construction.
   - Costs: two monitors under the same settings behave differently, and the
     operator's N silently stops meaning what it says. A daily monitor would
     still wait days: like option 5 it ties detection to time rather than to a
     fixed count, but without the quick re-checks that make that time short.
5. **Time-based confirmation with quick re-checks**: after a failed check, re-check
   a few times seconds apart (UptimeRobot: up to 3 re-checks 10 to 20 s apart;
   Pingdom: a second probe), and open when the failure is confirmed for a duration;
   resolve after a recovery period.
   - Gives: time to detect no longer depends on the interval (a daily monitor
     notices within a minute of its failed check), and no depth of raw history is
     needed. Cron-style targets are watched this way elsewhere ("no success within
     2 × the schedule"), with a time window and not a count. Pulse checks from one
     place, so it gets the speed of those products' re-checks, not the second
     location they re-check from.
   - Costs: a second scheduling path outside the fixed grid, more requests to a
     customer's URL during an outage, a new state per monitor, and a rewrite of
     `decide()` and its property and mutation tests. This is the later ticket
     "Time-based confirmation with quick re-checks".

The cap of 10 is Route 53's and ALB's (docs/CONFIGURATION.md, _Choosing N and M_). Their
intervals stay within 5 to 300 s, so neither meets a daily one: Pulse, which
allows both a count and a day-long interval, has to bound the pair itself.

### Decision

- N and M stay global and the same for every monitor, 1 to 10 (`pulse.E001`).
- Pulse refuses to start when N or M × `MAX_INTERVAL_S` is more than
  `PULSE_RAW_CHECK_DAYS` × 86,400 s (`pulse.E014`). The impossible case comes from
  the operator's settings, not from a customer's request, so it is refused where
  the operator is. The bound is N ≤ D and not N ≤ D + 1: N checks then span at
  most D − 1 days, which leaves a whole interval for late checks and the cut at
  the top of the hour, instead of leaving 8 to luck. A threshold already outside
  1 to 10, or a D outside 1 to 365, gets only its range error.
- Every monitor answer carries read-only `time_to_detect_s` = N × `interval_s` and
  `time_to_resolve_s` = M × `interval_s`, computed from the settings the server runs
  with (`Monitor.time_to_detect_s`, `Monitor.time_to_resolve_s`), never stored.
  Long intervals are shown, not forbidden: a customer may choose a slow monitor
  knowingly, and the number makes the choice visible.

### Trade-offs

- The check uses the longest interval allowed, not the longest one in use: it
  does not depend on data, so it holds when a customer creates a daily monitor
  tomorrow, at the cost of refusing N = 8 on an install that has none.
- With the defaults (D = 7, N = 3, M = 2) nothing changes. D = 1 or 2 is now refused
  with the default thresholds.
- `time_to_detect_s` is approximate. An outage starts between two checks, so the
  incident opens (N − 1) to N intervals after it began, plus the last check's own
  time (up to `timeout_s`) and up to 10 s waiting for beat's tick. It is the figure
  to compare monitors by, not a promise to the second.
- The fields follow the settings: change N and recreate the containers, and every
  monitor's answer changes with no migration. A client that cached them is stale until it reads
  again.
- The refusal is a Django system check, like every other bound in
  `core/system_checks.py`. `manage.py check`, `migrate_all` and `runserver` run it,
  and so do the API, the worker and beat each time they start (ADR 0032): a value
  edited into `.env` and picked up by `docker compose up -d`, or a release that
  starts the image before its `migrate_all`, stops the process with this message.

### When to revisit

The numbers below are starting points, to be set by whoever owns alerting. Each
signal comes with how to measure it. SQL runs in `make psql`, after
`SELECT set_config('search_path', schema_name, false) FROM organizations WHERE slug = 'acme';`
for the organization looked at: its schema is named after its id (ADR 0033).

- **Customers ask for long intervals with fast alerts**: a request to alert within
  minutes on an hourly or daily check, or many monitors that wait long. Count the
  monitors whose `time_to_detect_s` is over 15 minutes, in every organization:

  ```bash
  docker compose exec api python manage.py shell -c "from orgs.tenancy import in_each_organization; from monitors.models import Monitor; print(sum(in_each_organization('time to detect', lambda: sum(m.time_to_detect_s > 900 for m in Monitor.objects.all()))))"
  ```

  No count can make those fast: build "Time-based confirmation with quick
  re-checks". Signal: such a request from a customer, or more than a tenth of the
  monitors over 15 minutes.
- **Detection delay measured from incidents**: how long real outages waited, from
  the first failed check of the run to `opened_at`. On the fixed grid it is about
  (N − 1) × `interval_s` per incident; measured, it shows where outages actually
  happen. Raw checks are kept `PULSE_RAW_CHECK_DAYS` (7), so the window is 7 days:

  ```sql
  SELECT count(*) AS incidents,
         percentile_cont(0.5) WITHIN GROUP (ORDER BY i.opened_at - run.first_failed) AS median_delay
  FROM incidents i
  JOIN monitors m ON m.id = i.monitor_id
  CROSS JOIN LATERAL (
      SELECT min(c.checked_at) AS first_failed FROM checks c
      WHERE c.monitor_id = i.monitor_id AND c.outcome = 'down' AND c.checked_at <= i.opened_at
        AND c.checked_at > coalesce((SELECT max(g.checked_at) FROM checks g
            WHERE g.monitor_id = i.monitor_id AND g.outcome <> 'down' AND g.checked_at <= i.opened_at), '-infinity')
  ) AS run
  WHERE i.cause LIKE '%failed checks in a row' AND i.opened_at > now() - interval '7 days'
    AND m.interval_s >= 3600;
  ```

  Signal: a median above 15 minutes on monitors checked hourly or slower, together
  with a customer saying they heard too late. Then the same ticket.
- **Flapping counts**: an incident opened again within 2 × M × `interval_s` of the
  previous one resolving, on the same monitor. Over 30 days, with M = 2 (put your
  M in place of the first 2):

  ```sql
  SELECT monitor_id, count(*) AS incidents,
         count(*) FILTER (WHERE opened_at - previous_resolved < make_interval(secs => 2 * 2 * interval_s)) AS reopened
  FROM (
      SELECT i.monitor_id, i.opened_at, m.interval_s,
             lag(i.resolved_at) OVER (PARTITION BY i.monitor_id ORDER BY i.opened_at) AS previous_resolved
      FROM incidents i JOIN monitors m ON m.id = i.monitor_id
      WHERE i.opened_at > now() - interval '30 days'
  ) AS per_incident
  GROUP BY monitor_id ORDER BY reopened DESC;
  ```

  Signal: more than a fifth of a monitor's incidents reopened, on some monitors but
  not others. One global M then cannot serve both (docs/CONFIGURATION.md, _Choosing N and M_, the
  symptom table): thresholds per monitor (two nullable columns, the Consequences
  above), or the time-based ticket, whose recovery period is a duration. With
  per-monitor values the customer chooses both N and `interval_s`, and this startup
  check becomes a per-monitor validation (option 2), the customer's own setting.
- **An operator needs N or M above `PULSE_RAW_CHECK_DAYS`** and the extra raw rows
  are too costly: the prune that keeps each monitor's newest max(N, M) checks
  (option 3).
- **`MAX_INTERVAL_S` or the retention changes**: the check reads both, so it
  follows; reread the table above if the prune stops cutting at the top of an hour.

## Amended 2026-12-02: incidents around maintenance ([ADR 0037](0037-check-outcomes-and-expected-status.md))

Built by "A check's outcome". A failed check is a `down` one (`checks.ok` became
`checks.outcome`; the queries under "When to revisit" read it). Maintenance acts
on incidents differently from before, and `decide()` does not change:

- No incident opens during a window, as before.
- One opened before the window (`opened_at` before `monitors.maintenance_started_at`)
  is still judged on every check and resolves after M passing ones; its checks
  are not marked as run during maintenance, so they count in uptime.
- One opened by hand during the window, a planned outage, waits for its end, as
  before.
- With no incident open, `evaluate_incidents` hands `decide()` only the checks
  after the newest one marked as run during maintenance among the last max(N, M),
  so after a window an incident opens on N failures in a row made after it, also
  when M is above N.

Before, the first failure after a window whose last checks failed opened an
incident at once, and an outage fixed during a window stayed open until it ended.
Options and why: ADR 0037, the table "Which checks are in maintenance". Queries
per check outside a window stay two (the window read again with the open
incident, then the last checks); in a window, one, and the last checks only
while an incident from before it is open.

When to revisit: this note makes no choice of its own; the signals are ADR 0037's,
its amendment of 2026-12-02 included.

## Accepted 2026-12-02, planned: a second kind, `latency` ([ADR 0038](0038-slow-responses-and-status-codes.md))

Not built yet. When ADR 0038 is built, `evaluate_incidents` runs two rules over the
same last max(N, M) checks, each with `decide()` unchanged: `availability`
(failing means a `down` check) and `latency` (failing means a `degraded` check,
with `down` checks left out, and only while a slow-response threshold is set).
N and M stay global and the same for both kinds; it is still two queries per
check. The tripwire in `tests/monitors/test_incident_kinds.py` is changed with
it. Maintenance acts on the latency rule as on availability above.

When to revisit: when ADR 0038 is built (its pull request amends this note with what was built) or reopened; this note makes no choice of its own.

## Amended 2026-12-03: the second kind, `latency`, built ([ADR 0038](0038-slow-responses-and-status-codes.md))

Built by "Slow responses: a degraded state and its own incident", as accepted
above. `decide()` did not change; `incident_rules.evaluate_incidents` calls it once per
kind:

| Kind | `decide()` is given | Opens | Resolves |
| --- | --- | --- | --- |
| `availability` | every check: passing (`up` or `degraded`) or not | N failing in a row | M passing in a row |
| `latency` | the checks that are not `down`: `up` or not | N `degraded` in a row, only while a threshold is set | M `up` in a row |

How the two rules share one evaluation:

| Option | Gives | Costs |
| --- | --- | --- |
| **One read of the last max(N, M) checks for both rules, and the open incidents of both kinds in the query that reads the window again** (chosen) | queries per check unchanged: 4 in `check_monitor`; the latency rule never reads further back than availability | slow answers on both sides of a short outage can join when M is above N (ADR 0038's options) |
| Each rule reads its own window (the latency rule the last N answers, skipping `down` checks) | a latency incident needs N slow answers whatever happened between | one more query per check, and a scan back through an outage of any length |
| A table of rules per kind | adding a kind is one entry | an abstraction for two kinds; two branches read more plainly |

Maintenance acts on each kind on its own, as the amendment of 2026-12-02 says
for availability: a rule with no incident of its kind open judges only the
checks after the newest one marked as in maintenance. Which checks are marked
still depends on the availability incident only (ADR 0038's amendment of
2026-12-03). The tripwire in `tests/monitors/test_incident_kinds.py` lists both
kinds, and `ck_incident_kind` refuses any other.

**When to revisit.** A third kind: the tripwire fails, and the two branches in
`monitors/incident_rules.py` (`_results`, `_cause`) become a table. A check slower than
before: its queries are tested (`tests/monitors/test_latency_incidents.py`), so a
third query to judge incidents fails a test first.

## Amended 2026-12-14: the newest observation, and nothing resolves unobserved ([ADR 0047](0047-truthful-status.md))

A check is now dated when its probe starts, on the database clock, so the last N
checks by `(checked_at, id)` are the newest observations: a result that finishes
late (a timeout at 30 s) sorts before one that started after it and finished
first. Before, it was dated after its probe and could open an incident against a
newer passing result. `decide()` and the rules do not change.

`unknown` (no result newer than the freshness limit) is a state, not an event:
only a saved check runs the rules, so an incident left unchecked stays open and
shows `stale`; nothing opens, resolves or alerts while nobody checks.

When to revisit: ADR 0047's signals.
