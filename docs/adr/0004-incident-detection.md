# 4. Incident detection is a pure function over the last checks

- Status: accepted, amended 2026-11-25 (thresholds that fit the kept checks, and
  each monitor's time to detect); the refusal's trade-off edited 2026-11-25
  (ADR 0032); amended 2026-12-02 (incidents around maintenance, ADR 0037); a change accepted 2026-12-02 and built 2026-12-03 (a second kind, `latency`, ADR 0038);
  amended 2026-12-14 (the newest observation, ADR 0047); amended 2026-12-25
  (intermittent failures, and a recovery decided at the opening)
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

> Since 2026-12-25 N failures and M passes in a row are one pattern of three: intermittent
> failures open an incident too, and an incident decides at its opening how many passes end
> it (amendment of 2026-12-25).

## Consequences

- The logic is tested exhaustively and cheaply: unit cases, Hypothesis
  properties, and mutation testing with no surviving mutants in the module.
- Self-healing: a crash between saving a check and evaluating it is repaired by
  the next check, because nothing is carried over between runs.
- Two queries per check instead of one row read. Both use an index and a LIMIT.
  (So does the end of the last incident, since the amendment of 2026-12-26.)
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

## Amended 2026-12-25: intermittent failures, and a recovery decided at the opening

### Context

Counting failures in a row misses every fault that is never N in a row. A target that fails every other check, or two
checks in three, never opened an incident. And M = 2 passes closed an incident in the middle of a fault: a target that
fails three checks and passes two, over and over, opened 2,000 incidents in 10,000 checks.

### Decision

For both kinds, each on its own, on the checks that judged something (`invalid` ones left
out; for `latency`, `down` ones too, [ADR 0038](0038-slow-responses-and-status-codes.md)):

| Pattern | Opens when | Ends after |
|---|---|---|
| `outage` | the last N checks failed | M passes in a row |
| `repeat` | the same, and the previous incident of this kind ended within the window | P passes in a row |
| `intermittent` | the newest check failed, and K of the window's did | P passes in a row |

```mermaid
flowchart TD
    C[A check is saved] --> O{Incident of this kind open?}
    O -->|yes| E{Its newest recovery_passes<br/>checks all passed?}
    E -->|yes| R[Ends: recovered]
    E -->|no| N[Nothing]
    O -->|no| I{Last N failed?}
    I -->|yes| P{Previous one ended among<br/>the newest W checks?}
    P -->|yes| RE[Opens: repeat, ends after P]
    P -->|no| OU[Opens: outage, ends after M]
    I -->|no| K{Newest failed, and<br/>K of the last W?}
    K -->|yes| IN[Opens: intermittent, ends after P]
    K -->|no| N
```

Window, K and P come from the monitor's interval T, `PULSE_RAW_CHECK_DAYS` (D), N and M (`incidents.rule_for`):

- window W = max(N, min(30, ⌊min(D, 7) × 86,400 / T⌋))
- K = max(N, ⌈W × 9 / 30⌉)
- P = max(M, ⌈W × 10 / 30⌉)

| Interval | W | K | P |
|---|---|---|---|
| 10 s to 5.6 h | 30 | 9 | 10 |
| 6 h | 28 | 9 | 10 |
| 8 h | 21 | 7 | 7 |
| 12 h | 14 | 5 | 5 |
| 16 h | 10 | 3 | 4 |
| 24 h | 7 | 3 | 3 |

(N = 3, M = 2, D = 7 or more.)

- **The pattern and the passes are stored when the incident opens** (`incidents.pattern`, `incidents.recovery_passes`)
  and never change, whatever the settings, the interval or the retention do. The prune keeps the newest
  `recovery_passes` checks of an open incident's monitor, however old (ADR 0024).
- **An outage that turns intermittent stays an outage.** If it closes in the middle of the fault, the next one is a
  `repeat`.
- **Everything is counted in checks, not time.** A lost check counts neither way: the passes seen before it still
  count, and it is never one of them. A gap in checking longer than the freshness limit (ADR 0047) cuts the
  intermittent rule's window only.
- **The evidence is stored too**: the first failed check, the opening check's error and status code, the failures needed,
  the interval. Raw checks are gone after a week.

Two settled in the build:

- **The rules never count a check the prune may have deleted.** One older than D days counts only towards the end of an
  incident, and only if it was made since that incident opened: those the prune keeps. So when the hourly prune last ran
  changes no answer.
- **An incident opened by hand** stores M and no pattern: a person's statement, ended as before. Once ended, it counts
  as a previous incident.

### Counts, exactly

| Case | "Within the window" and the share | The passes that end it |
|---|---|---|
| Lost check | Not counted: the window reaches further back in time | Not counted, does not break the run |
| Gap longer than the freshness limit | Cuts the share. Not the repeat, nor N in a row | Does not break the run |
| `invalid` check | Not counted; if several make a gap, the gap cuts the share | Not counted, does not break the run |
| `down` check, for `latency` | Not counted, and no gap in checking; it still takes a place in the window and among the last N | Not counted, does not break the run, however many |
| Maintenance | Marked checks count for "recent" only; failures count from after the newest marked one | As ADR 0037: an incident from before the window is judged in it, one opened by hand in it waits for its end |
| Restore | Only checks since the restore: the first incident after it is never a `repeat` | None is open: the deletion closed them |
| 60 s → daily | The window becomes 7 checks, whatever their age up to D days | Stays 10: ten daily passes. Shortening the interval again confirms it in minutes |
| Daily → 60 s | A daily incident that ended 1 check ago makes a `repeat`. The old checks are a gap away: the share starts again | Stays 3 (or 2): minutes |
| Older than D days | Not counted, even if still stored | Counted, if made since it opened: the prune keeps them |

"Within the window" means that the closing and the opening check are both among the newest W, so at most W − 1 apart.

### Options

| Choice | Options | Why this one |
|---|---|---|
| Share | 50% of 20; 6 of 20; **9 of 30**; 12 of 40 | 50% misses one server of three. 6 of 20 doubles the noise at 90% good. 12 of 40 finds it 6 checks later |
| Recovery | 2 passes always; at most 2 changes in 10; at most 3 failures in 10; 10 passes always; **2, or 10 after an intermittent fault or a recent incident** | The change and share rules still miss FFFPPPP (1,429 incidents in 10,000). 10 always delays every ordinary recovery by 8 checks |
| An outage that turns intermittent | **keep**; move to P once K of W failed in separate runs | Moving saves at most 0.2 incidents per fault, holds a real outage with one lucky pass open 8 checks longer, and needs a second write that races |
| "Recent" | time since the last incident; **checks since** | Time is wrong after an interval change (a daily monitor set to 60 s), and after a stop of the workers |
| A gap in checking | cuts every rule; **cuts the share only** | Cutting every rule, with 80% of the slots lost, only 7% of intermittent incidents close within 400 slots after the fault ends |
| Window on slow monitors | what D keeps; **the same, at most 7 days** | Without the cap, raising D to 30 days makes a daily monitor find an every-other-check fault after 17 days instead of 5, and close after 10 instead of 3 |
| Slow answers | N and M in a row, as before; **the same rule** | A page slow 45% of the time in office hours opened 617 incidents in 30 days, and opens 67 (ADR 0038) |
| Requirement longer than the raw checks kept | lower it to what is kept; count hourly sums; **keep those few checks** | Lowering breaks the promise above. Hourly sums need a second reader. Keeping costs at most 10 rows per open incident |

### Trade-offs

- A clean outage opens and closes at the same check as before (1 to 59 failures, six intervals).
- Incidents opened in 10,000 checks, by a pattern repeated without end:

  | Pattern | Before | Now |
  |---|---|---|
  | 1 failed, 1 passed; 2 and 1; 1 and 2; 2 and 4 | 0 | 1 |
  | 3 failed, 2 passed | 2,000 | 2 |
  | 3 failed, 4 passed | 1,429 | 2 |
  | 3 failed, 5 passed | 1,250 | 2 |
  | 8 failed, 2 passed | 1,000 | 2 |
  | 10 failed, 40 passed: separate outages | 200 | 200 |

- **The first checks after the upgrade alert.** Every monitor already failing 3 checks in 10 opens an incident within
  minutes.
- An intermittent fault shows `down`, although some requests succeed. Its incident's length is not downtime: down minutes
  come from checks (ADR 0060).
- At 10% random failures, 112 incidents per 100,000 checks instead of 91 at 60 s. At 1% and 5%, the same. A daily
  monitor's window of 7 is noisier: 776 instead of 97, which is about three a year instead of one in three years.
- **An incident that waits for its 10 passes is still open.** A maintenance window that starts then does not mark its
  checks (ADR 0037: an outage from before the window counts), so a deploy's failures lower uptime though the fault was
  over. Before, the wait was 2 passes.
- **A changed URL or expected status does not clear the window.** Failures from before the change count, as before, but
  among 30 checks instead of 3. A slow answer counts only if it is also over the threshold in force (ADR 0038).
- **The evidence of an incident Pulse opened is in the database only.** No route lists incidents: the API shows these
  fields in the answer for one opened by hand, where all but `recovery_passes` are null.
- While v0.2.0 and new workers run together, a v0.2.0 worker ends any incident after M passes, so a flapping target can
  still open many until the roll is over.
- A fault that fails fewer than 30% of the checks can still go unseen.
- A cycle with 10 or more passes still opens an incident each time. On a daily monitor, 3 or more passes are enough.
- No new start check: every pair of thresholds `pulse.E014` accepts gives K ≤ W, and W and P always fit in the checks kept.

### Deferred

| Deferred | Why not now | When to revisit |
|---|---|---|
| N and M per monitor | no customer has asked; one pair is easier to explain. `rule_for` takes N and M, so two nullable columns are enough, and an open incident keeps its own | a customer asks for their own thresholds, or `intermittent` incidents are dismissed on some monitors and acted on on others |
| "Time-based confirmation with quick re-checks" | a second scheduling path. When built, re-checks may confirm N in a row faster; they never enter the window or the passes | the signals of the amendment of 2026-11-25: fast alerts asked for on long intervals |
| Burn-rate alerts on an availability target | targets are reported, not alerted on. An incident now outlasts its fault, so a budget must read checks, never incident time (ADR 0060) | a team misses its target in a month with no incident open |
| Closing an incident by hand | it ends by itself once steady (ADR 0002). It will work with this rule: its end counts as a previous end | people ask how to close one, or shorten an interval only to do so |
| An intermittent fault shown as `degraded` | "down" is what the failed requests saw. The pattern is stored, so no migration is needed | a client objects to an intermittent fault shown as down |

### When to revisit

- **Real traffic disagrees**: `intermittent` incidents that people dismiss, or monitors under 95% uptime with no incident.
  Count by `pattern` over 30 days.
- **Repeats close too early**: more than a fifth of a monitor's incidents have `pattern = 'repeat'`. This replaces the
  flapping query of the amendment of 2026-11-25.
- **A deploy's failures in a window are contested**, or an incident opens just after someone changed its monitor: then
  mark a window's checks once M passed, and start the window again at the change.
- **People ask what an incident opened on**: a route that lists incidents, with these fields.
- **A deferred item's signal**, above.

## Amended 2026-12-26: when the last incident ended, from an index

Every check asks when the monitor's last incident of each kind ended. The only index
that helped was the foreign key's, on `monitor_id`, so Postgres read every incident
the monitor ever had and sorted them. Incidents are kept for good, so each check of an
unstable monitor cost more every month.

| Option | Gives | Costs |
| --- | --- | --- |
| **An index on `(monitor_id, kind, resolved_at)`, in place of the foreign key's** (chosen) | one entry per kind, whatever the history; still two indexes that hold every incident | 1.3 MB instead of 0.3 MB for 27,000 incidents; 6 more pages touched when an incident opens and ends |
| The same, only `WHERE resolved_at IS NOT NULL` | 3 pages less per incident | the foreign key's index must stay for the purge: three indexes, same size |
| The last end stored on the monitor | no lookup | a second place for the truth, written by each way an incident ends |

Measured on 2026-12-26 at 10805b63, without and with the index, on Postgres 16: one
organization of 500 monitors and 26,770 incidents, two rounds of 31 runs in turn, on a
shared development machine:

| The lookup, for a monitor with | Pages before | Pages after | Time before | Time after |
| --- | --- | --- | --- | --- |
| 24 incidents | 63 | 19 | 0.10 ms | 0.05 ms |
| 1,500 incidents | 1,021 | 19 | 1.2 to 1.6 ms | 0.06 ms |

Again on 2026-12-27 at c842aed7, with 46,736 incidents: 22 pages for every monitor,
instead of 66 for one with 24 incidents, 1,016 with 1,500 and 852 with 20,000 (4.8 ms,
now 0.04). The reliability report's page of monitors reads by this index too, 7,916
pages instead of 8,562.

When to revisit: incidents get a retention, or a list of a monitor's incidents needs
another order.
