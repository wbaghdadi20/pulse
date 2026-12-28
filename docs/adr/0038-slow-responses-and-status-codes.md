# 38. Slow responses open their own incident, and status codes are kept per hour

- Status: accepted, 2026-12-02. Decided by the owner; open to the reviewer's
  comments in this pull request. Built: "Status codes and causes kept
  per hour" (amendment of 2026-12-03, below, with the sizes measured) and "Status
  codes and outcomes through the API" (the second amendment of 2026-12-03, below,
  with its cost measured) and "Slow responses: a degraded state and its own
  incident" (the third amendment of 2026-12-03, below). The project owner decided on
  2026-12-02 that the public status page shows `degraded` and publishes a
  latency incident's cause (question Q7 of the design), and that codes from 600
  to 999 count under a class of their own, `other` (question Q4). A review of
  the open choices the same day added that the public page shows a monitor in
  maintenance as `maintenance` (question Q10). The reviewer's review the same
  day changed no decision; it corrected the storage estimate and settled how
  maintenance acts on latency incidents and which incidents the page lists.
  Amended 2026-12-25 (the breakdown's p95s are the nearest rank); amended
  2026-12-25 (slow answers follow the new rule of failed ones, ADR 0004).
- Design: [docs/design/teams-roles-and-signals.md](../design/teams-roles-and-signals.md),
  sections 5.4 and 5.6 to 5.11, 6.3. The outcome of a check and what uptime
  means: [ADR 0037](0037-check-outcomes-and-expected-status.md).

## Context

Decided on 2026-12-01: response time and status codes are signals now, and the
goal is to measure degrading endpoints, not only outages. Teams differ in what
they consider slow ([ADR 0034](0034-teams.md)).

Today:

- Incidents have a `kind`, and `availability` is the only one:
  `uq_one_open_incident_per_kind` already allows one open incident per monitor
  and kind, the alert payload already carries `incident_kind`, and a tripwire
  test (`tests/monitors/test_incident_kinds.py`) asks for a new kind to be added
  on purpose. `incidents.decide()` is a pure function over a list of booleans
  ([ADR 0004](0004-incident-detection.md)).
- Raw checks are kept 7 days; after that only the hourly rows remain, for 91
  days: checks, failures and latency buckets
  ([ADR 0024](0024-check-retention.md)). Status codes and causes are lost after 7
  days, and they cannot be rebuilt later.

The limit of every number here: they are Pulse's own probes, one every
`interval_s`, from one place. At one check a minute an hour holds 60 samples, so
an hour's p95 is its 4th-slowest check. They show an endpoint getting slower or
failing more often; they are not the error rate or the latency of the service's
real traffic.

## Options

Where the slow-response threshold is set:

| Option | Gives | Costs |
| --- | --- | --- |
| On each monitor only | one place to look | forty ERP monitors are forty edits, and teams differ in exactly this |
| **On the monitor, else the team's default** (chosen) | the team sets its norm once and a monitor overrides it; two levels, no deeper | no organization-wide default; "Slow responses" waits for team management to set the default (it can ship the monitor's threshold first) |
| Monitor, else team, else organization | a default for teams that set none | a third place to look, for organizations with few teams |

What a run of slow answers does:

| Option | Gives | Costs |
| --- | --- | --- |
| Nothing: slowness is only counted | no new alerts | a degrading endpoint is found by someone reading a report, which is what the decision wants to avoid |
| Slow checks count as failing for the availability incident | no new kind | a slow service is reported "down", and the status page says so; one alert for two different problems |
| **Its own kind, `latency`, by the same rule as availability** (chosen) | a slow service is reported as slow; its alert says `incident_kind: latency`, so routes can treat it apart; the machinery for kinds is there | two incidents can be open at once on one monitor |

How strict the latency rule is:

| Option | Gives | Costs |
| --- | --- | --- |
| **N slow in a row opens, M fast in a row resolves** (chosen) | the rule, the function and the settings of availability; nothing new to explain | intermittent slowness (slow, fast, slow, fast) never opens an incident; it shows in the counts only |
| K of the last N (CloudWatch's "3 of 5") | catches intermittent problems | one more number per rule; `decide()` and its property and mutation tests change |
| A share or a p95 over a time window | what is used on real traffic | few samples per window at probe rates; a rule engine |

What a `down` check means to the latency rule:

| Option | Gives | Costs |
| --- | --- | --- |
| **Left out: the rule judges the answers among the same last checks** (chosen) | one window for both rules, so still two queries per check; the availability rule owns failures; with N at least M (the defaults), slow answers on both sides of an outage never open a latency incident | with M above N, slow answers on both sides of a short outage can open one (an availability incident is then open too, and the page shows the worse); "up, down, up" resolves an open latency incident as two fast answers in a row |
| It breaks the run: a `down` check is neither slow nor fast | a latency incident needs N slow answers with nothing between | two filters instead of one, so `decide()` is no longer reused as it is; a monitor failing every other check never resolves a latency incident |
| It counts as slow | one list, no filter | an outage opens a latency incident next to the availability one, two alerts for one failure |

What an hourly row keeps:

| Option | Gives | Costs |
| --- | --- | --- |
| As today | nothing to build | codes and causes gone after 7 days |
| Counts per class (five integers) | small | "500 or 503?" cannot be answered after a week; classes are sums of codes, so codes cannot come back from them |
| **Counts per code, per cause and per outcome, and latency buckets of correct answers only** (chosen) | the finest level kept 91 days; classes summed when read; the p95 of correct answers, which an outage's timeouts do not swamp | about 150 to 250 bytes more per hourly row, half as much again to nearly double today's 300 (an estimate; the measurement decides) |
| A row per monitor, hour and code | plain columns | several rows where there is one, giving back much of what the roll-up saves |

What the public status page shows of slowness (question Q7, decided 2026-12-02):

| Option | Gives | Costs |
| --- | --- | --- |
| **`degraded` shown while a latency incident is open and no availability incident is; the latency incident's cause published, as availability causes are** (chosen) | visitors see what they feel, slow and not down; the cause of an automatic incident is written by Pulse from the threshold, not typed by a person | the threshold and where it comes from ("(team default)") become public text; pages that embed the status JSON must handle a third value |
| `degraded` shown as `up` on the public page | two states, as today | the page says "up" while visitors wait seconds; the team knows more than its page tells |
| `degraded` shown, a latency incident's cause kept private | no threshold made public | amber with no explanation |

What the public status page shows during maintenance (question Q10, decided
2026-12-02 after the review of open choices). Today `state` is `down` only while
an incident is open, so a monitor failing during a deploy shows `up` while its
uptime drops:

| Option | Gives | Costs |
| --- | --- | --- |
| As today: nothing marks maintenance | no new value | a silence nobody notices; `up` shown during a deploy that answers 502 |
| **`maintenance` while `maintenance_until` is ahead, unless an incident is open, which wins** (chosen) | visitors see planned work as planned; a long silence is visible to anyone, which is a guard of its own (ADR 0035); an outage that began before the window still shows | one more value of `state`; pages that embed the status JSON must handle it |
| `maintenance` whenever a window is open, even with an incident open | simple | hides an outage that started before the window |

How the breakdown counts codes the standard calls invalid (question Q4, decided):

| Option | Gives | Costs |
| --- | --- | --- |
| **A sixth class key, `other`, for 600 to 999; each code listed with its name from `http.HTTPStatus`** (chosen) | class totals add up to the codes; a misbehaving proxy is visible; no copy of the registry to keep | a key that is almost always 0; `null` names for codes Python does not know |
| Five keys only | the classes of the standard | 600 to 999 appear in the codes and vanish from the class totals |

## Decision

- **The threshold.** `monitors.degraded_latency_ms` (null: the team's) and
  `teams.degraded_latency_ms` (null: no default). Neither set: the monitor is
  never `degraded`. On a monitor, at least 1 and below `timeout_s` × 1,000
  (`ck_monitor_degraded_below_timeout`, a 400 on the field); on a team, 1 to
  29,999. `monitors/thresholds.degraded_latency(monitor)` resolves it, and the
  monitor's answer shows the result read-only, `"latency_threshold": {"ms": 800,
  "source": "team"}`, or `null` when neither is set. The scheduled check loads
  the monitor with its team, so resolving costs no query. The help text of both
  fields says that a threshold turns on latency incidents, alerted where the
  monitor's availability incidents are.
- **The `latency` incident.** `Incident.Kind` gains `latency` (with
  `ck_incident_kind`). `incident_rules.evaluate_incidents` runs two rules over the same
  last max(N, M) checks, each with `decide()` unchanged (the table below).

| Kind | "Failing" | Opens | Resolves |
| --- | --- | --- | --- |
| `availability` | `down` | N failing in a row | M passing in a row |
| `latency` | `degraded`, with `down` checks left out | N in a row, only while a threshold is set | M `up` in a row |

> Since 2026-12-25 intermittent failures and slow answers open an incident too, and an
> incident decides at its opening how many passes end it (amendment of that day).

- **The latency rule leaves `down` checks out.** A `down` check in the window
  leaves it fewer answers to judge: with N at least M (the defaults, 3 and 2),
  fewer than N, so no latency incident opens until that check has left the
  window. No scan back through an outage, and slow answers from before an outage
  do not join those after it to open one. With M above N (each threshold is
  bounded on its own) they can; see the options above. Still two queries per check: the window
  and the open incidents of both kinds. Maintenance acts on both kinds as
  ADR 0037 says: nothing opens during a window, an incident opened before it
  may resolve in it, and a rule with no incident open judges only the checks
  after the newest one marked as in maintenance. A latency incident's cause names the threshold and where
  it came from ("3 checks in a row slower than 800 ms (team default)"). Alerts
  are queued as for availability, with `incident_kind: latency`;
  `downtime_seconds` is the incident's duration for either kind, and its
  description says so until the payload's version allows a rename.
- **The status page `state`** (decided, Q7 and Q10): `down` while an
  availability incident is open, else `degraded` while a latency incident is
  open, else `maintenance` while the monitor's `maintenance_until` is ahead,
  else `up` (the planned `unknown` sits between `maintenance` and `up`). The
  public page shows it; the live page draws `degraded` amber and `maintenance`
  blue. `GET /t/<slug>/monitors/?in_maintenance=true` lists the monitors in
  maintenance for members. A latency incident's cause is
  published like an availability one's; an incident opened by hand on a public
  monitor, whose cause a person types, still needs a lead or above, and the page
  lists only the incidents opened since the monitor was last made public, so a
  cause typed while it was private never appears (ADR 0035). An incident from
  before still sets `state`, which Pulse computes.
  The status description and the `state` help text say, from then on, that
  values may be added; they say nothing of it today.

  > Since 2026-12-14 `unknown` is built ([ADR 0047](0047-truthful-status.md)).
- **Each hourly row also keeps** `degraded` (a count), `status_counts`
  (`{"200": 57, "503": 3}`), `error_counts` (`{"timeout": 2}`) and
  `passing_latency_buckets` (`up` and `degraded` checks only), filled by the same
  single, repeatable `INSERT ... SELECT ... ON CONFLICT DO UPDATE`. Hours rolled
  up before have `{}`; only development and load-test databases have such hours.
- **`GET /t/<slug>/monitors/<id>/breakdown/?days=7|30|90`**, with `&per=day`,
  for whoever may read the monitor (ADR 0036): `outcomes`, `uptime_percent` and
  `maintenance_percent` (ADR 0037), `slow_percent` (= 100 × degraded / (up + degraded): of the correct answers, the
  share that was slow, maintenance included; null with no correct answer; the
  hourly `maintenance_degraded` of ADR 0037 lets a later target leave
  maintenance out), `status_classes` (six
  keys: `1xx` to `5xx`, and `other` for 600 to 999, summed from the codes when
  read) and `status_codes` (codes received, whatever the outcome, each as
  `{"code", "name", "checks"}`, the name from `http.HTTPStatus` or `null`),
  `errors`,
  `no_response` (checks with no status code), and `p95_latency_ms` of all checks
  (`all`) and of correct answers (`passing`). Read like uptime: a window within the raw checks' 7 days from them,
  exactly; a longer one from the hourly rows plus the newest raw checks. A fixed
  number of queries, whatever the number of checks.
- `Incident.Kind`, the status page's `state` and the threshold's `source` are
  `TextChoices`. In OpenAPI, `KindEnum` and `StateEnum` keep the names they have
  today; `StateEnum` gains `degraded` and `maintenance`, so its values stay
  apart from a check's outcome (two names for one set of values fail the schema
  build), and the planned `unknown` state adds its value when it is built.
  `ThresholdSourceEnum` is new.

Why, in plain words:

- **A threshold on the monitor, else its team's**: the team that runs a service
  knows what slow means for it, and sets it once. Example: ERP sets 800 ms for
  its forty monitors; `erp-report`, slow by nature, sets 2,000 ms of its own.
- **A `latency` incident by the same rule**: a slow service is reported as slow,
  not down, with nothing new to learn. Example: three answers in a row in
  1,200 ms against 800 ms open a latency incident; the availability incident
  stays closed, and uptime does not move.
- **Counts per code kept 91 days**: "how many 503s last month" stays answerable
  after the raw checks are gone, and the classes, `other` included, are sums of
  the codes, so nothing is stored twice.
- **The public page shows `degraded` and the latency cause (Q7)**: a status
  page is for the service's users, and slowness is what they feel; "degraded
  performance" is the usual word on public pages (Statuspage). Example:
  `erp-login`, public, answers in 1.2 s three times: the page shows amber with
  "3 checks in a row slower than 800 ms (team default)", and visitors know the
  service is slow, not down.

## Consequences

- A slow but correct service is reported, alerted on and shown as slow, not as
  down; uptime does not move (ADR 0037).
- Both kinds can be open at once; the status page shows the worse.
- The status API's `state` gains two values: a page that handles only `up` and
  `down` must handle `degraded` and `maintenance`. The release notes name them.
- A window set by anyone who may change a monitor is public text: visitors see
  that the monitor is in maintenance (not why; a reason is deferred).
- Storage, estimated: four integers and three `jsonb` columns, one of them
  (`passing_latency_buckets`) about as large as today's `latency_buckets`;
  at 500 monitors, 500 × 24 × 91 ≈ 1.1 million hourly rows, so about 165 to
  275 MB more in all. The roll-up still reads one hour of raw checks and now
  groups them four ways. Both are measured on the load-test copy in the pull
  request, as ADR 0024 was, and the measurement, not this estimate, decides.
- One vantage point: a slow network at Pulse's host makes every monitor
  `degraded` at once and pages every team; visible in the breakdown as many
  monitors slowing together.
- A threshold changed today applies from now on; stored outcomes are not judged
  again (amended 2026-12-25: to open an incident, a slow answer must also be over
  the threshold in force). An open latency incident whose threshold is removed resolves after M
  new checks, all `up`.
- A monitor cannot switch its team's default off, only set a higher value of its
  own.
- `time_to_detect_s` and `time_to_resolve_s` mean the same for both kinds.

## When to revisit

- **Intermittent problems go unreported**: monitors with more than 5% slow or
  failed checks over 7 days and no incident in that time (from the breakdown).
  Build "K of N" for both kinds, together with the planned time-based
  confirmation with quick re-checks, which changes the same function.
- **Latency incidents flap**: on more than a fifth of them, one reopens within 2
  × M × `interval_s` of resolving (the query of ADR 0004's amendment, filtered
  by kind). A windowed rule, or a higher M for latency.
- **Every team of an organization sets the same default**: an organization
  layer in `thresholds.degraded_latency()`.
- **A monitor of a slow team is wrongly degraded**: an explicit "off" on the
  monitor, one more column.
- **Many monitors of different teams degrade in the same minute**: more than a
  quarter of an organization's monitors with a threshold, in one minute, more
  than once a week (from `checks`, grouped by minute). A self-check against a
  known target before a latency incident opens.
- **The measured size of an hourly row is well above the estimate** (more than
  about 600 bytes, twice today's, from `pg_column_size` on the load-test copy):
  keep the top codes only, or move the counts to their own table.
- **A team asks to keep a monitor's slowness off its public page**: a
  per-monitor choice of which incident kinds the page shows.
- **Visitors ask why a monitor is in maintenance**: a reason, free text on the
  public page, which then needs `PUBLISH_MONITOR` like any text the page shows.
- **Subscribers ask to be told of maintenance ahead**: scheduled windows (a
  start as well as an end) and a notification on start, once delivery events
  exist.
- **Real users' error rates or latencies are needed**: read them from the
  service's logs or metrics; probes cannot give them.
- **Production data exists before "Status codes and causes kept per hour"
  ships**: a field saying from which hour the counts are complete, and a one-off
  roll-up again of the hours still covered by raw checks.

## Amended 2026-12-03: what "Status codes and causes kept per hour" built and measured

**Built.**

- Three columns on `check_hours`, `jsonb`, not null, default `{}`:
  `status_counts` (`{"200": 57, "503": 3}`, every code received whatever the
  outcome, an answer that came after `timeout_s` included, 600 to 999 as they
  came), `error_counts` (`{"timeout": 2, "wrong_status": 3}`, per `error_type`)
  and `passing_latency_buckets` (the buckets of `monitors/latency.py`, `up` and
  `degraded` checks only). Migration `monitors.0022` writes no row: hours rolled
  up before keep `{}`.
- The roll-up (`monitors/retention.py`, `ROLL_UP`) writes them in its one
  `INSERT ... SELECT ... ON CONFLICT DO UPDATE`; a second run over the same hours
  replaces every count with the same numbers. The hours' checks are read once,
  into a `MATERIALIZED` common table expression, then grouped by latency bucket,
  by status code and by cause.
- Classes and `other` are not stored: "Status codes and outcomes through the API"
  sums them from the codes when it reads them. Nothing reads the new columns yet.
- Deleting is unchanged: no check goes before its hour is summed up. A property
  test holds that no code, cause or correct answer is lost or counted twice,
  whatever the checks and however long the roll-up has not run.

**Measured** in one organization of 500 monitors: a week of raw checks rolled up,
then the week's rows copied back to 91 days, 1,092,000 hourly rows. A row is its
`pg_column_size`, as [ADR 0024](0024-check-retention.md)'s amendment of
2026-12-02 measured it; the table is compared, indexes included and built fresh
on both, with a copy of the same rows without the three columns. The checks were
generated in an isolated stack, in two shapes: the load-test copy's, made as
`loadtest/seed.py` makes it (a check every 5 minutes, 99% answered 200 in 20 to
200 ms, 1% timeouts with no answer), and a richer one (a
check a minute, each monitor its own latency with jitter and spikes; 200, 301,
404, 500, 502, 503 and 999; timeouts, DNS failures and refused connections; 2%
`degraded`).

| | Load-test shape | Richer shape |
| --- | --- | --- |
| A row (`pg_column_size`), before and after | 244 B, 449 B (+205 B) | 254 B, 528 B (+273 B) |
| A row with its indexes (`pg_total_relation_size` over the rows), before and after | 317 B, 530 B | 327 B, 611 B |
| Of which `passing_latency_buckets`, `status_counts`, `error_counts` | 170, 25 and 8 B | 173, 60 and 38 B |
| 91 days of 500 monitors, indexes included | 330 MB, 552 MB (+222 MB, +67%) | 341 MB, 637 MB (+296 MB, +87%) |
| The roll-up of a week, its first run | 1,008,000 checks: 1.7 to 2.1 s, now 2.6 to 3.2 s | 5,040,000 checks: 3.5 to 4.1 s, now 7.7 to 7.9 s |
| The roll-up of one hour, every later run | 500 rows: 35 to 55 ms, before and after | 500 rows: 170 to 188 ms, now 181 to 192 ms |

Migration `0022` on the 1,092,000 rows took 0.4 s forward and 0.4 s back, Django's
start included. Against the estimate (150 to 250 B more a row, 165 to 275 MB more
at 500 monitors, of which 16 B are the four integers C1 already added, so about
134 to 234 B for these three columns): the load-test shape is inside it; the
richer shape is about a sixth above it, because its rows hold about three codes
and one cause where the estimate assumed one or two codes and usually no cause.

The gate under "When to revisit" reads "more than about 600 bytes, twice today's,
from `pg_column_size` on the load-test copy", where "today's" (300 B, ADR 0024) was
a row with its indexes. Read either way, the load-test shape is under it: 449 B
without indexes, 530 B with. The richer shape is under it without indexes (528 B)
but at it with them (611 B, 1.9 times its 327 B before), and `passing_latency_buckets`
is most of the growth. Decided on 2026-12-03 to keep the columns as designed,
option A below: the gate holds on the data it names, no production data exists,
and option B can be made later with nothing lost.

| Where the latencies of correct answers live | Gives | Costs |
| --- | --- | --- |
| **A. `passing_latency_buckets`, the buckets of `up` and `degraded` checks** (chosen) | what the design names (3.6, 5.9, 6.3); the breakdown reads the p95 of correct answers directly | about 170 B a row, the size of `latency_buckets`, though in most hours every check is correct and the two are equal |
| B. `failing_latency_buckets`, the buckets of `down` checks, and correct answers read as all minus failing | about 160 B less a row: usually `{}`, since most hours have no failure | a subtraction in every reader; a column the design and the breakdown's description do not name. Convertible from A in one `UPDATE`, since both come from stored buckets, so nothing is lost by waiting |

A run of one hour is mostly the scan of the raw table, which has no index on
`checked_at` alone (ADR 0024); the new grouping adds about 10 ms to it.

**Choices made while building, with what each gives and costs.**

| Choice | Options | Chosen, and why |
| --- | --- | --- |
| How the statement reads the hours' checks | (a) one common table expression of the hours' checks, `MATERIALIZED`, grouped three ways; (b) three subqueries, each reading `checks`; (c) one `GROUP BY GROUPING SETS` over bucket, code and cause, split again with `GROUPING()` | (a): `checks` is scanned once, as before, and the statement reads like the design's sketch (5.9). Cost: the hours' checks are copied once into memory or a temporary file, the extra second or four above for a week. (b) scans the raw table three times, since nothing indexes `checked_at` alone. (c) needs no copy but is slower: on the richer shape's week, 9.6 to 11.3 s against 6.5 to 7.2 s for (a) in the same run, the same rows; and a check with no code is told from the grouping's own null only by `GROUPING()` |
| Which checks are correct answers | `outcome IN ('up', 'degraded')`, or `outcome <> 'down'` | The list: the same today, and the deferred `invalid` outcome (design 5.2) stays out without a change here. Cost: a new outcome that is a correct answer must be added to it |
| Empty counts | `{}`, or null | `{}`: not null, so every reader adds dictionaries without a null branch, and the model's `db_default` keeps it for any writer. An hour rolled up before is still recognisable: every check Pulse saves has a code or a cause (no answer read means a transport error, `monitors/verdict.py`), so an hour with checks whose `status_counts` and `error_counts` are both `{}` was rolled up before this change. Cost: nothing in the row itself says so; a reader has to know this rule |
| How existing hours get the columns | (a) `db_default` `{}`, which Postgres keeps aside instead of writing into each row; (b) nullable, filled, then not null | (a): 0.4 s on 1,092,000 rows, no row written. (b) writes every row and holds the table while it does. Cost of (a): none found; a later default change would apply to new rows only |

**When to revisit.**

- A row with its indexes above about 600 B in an organization with at least
  10,000 hourly rows, in production: keep the top codes only, move the counts to a
  table of their own, or take option B above first. Measured in the
  organization's schema (`SET search_path TO org_<id>`, as `make psql` then
  shows):
  `SELECT count(*), avg(pg_column_size(h.*))::int, pg_total_relation_size('check_hours') / count(*) FROM check_hours h;`
  the last column is the figure with indexes, 530 B on the load-test shape.
- The first run after a long stop takes more than about 30 s in one
  organization (the worker's `succeeded in` for `roll_up_checks`): roll up one
  day per statement.
- A reader must tell an hour rolled up before this change from one whose checks
  had no code and no cause: that cannot happen while every saved check has one
  or the other; if a check without either is ever saved, store a "complete from"
  hour as the main text says for production data.

## Amended 2026-12-03: what "Status codes and outcomes through the API" built and measured

**Built.**

- `GET /t/<slug>/monitors/<id>/breakdown/?days=7|30|90` (7 unless given), with
  `&per=day`; any other `days` or `per` answers 400 naming it. The monitor is
  found through `services.get_monitor`, the one read of monitors
  ([ADR 0036](0036-visibility-inside-an-organization.md)), so every member reads
  it and another organization's member gets 404. The answer is the design's
  (6.3): `days`, `from`, `to`, `checks`, `outcomes`, `uptime_percent`,
  `maintenance_percent`, `slow_percent`, `status_classes` (`1xx` to `5xx` and
  `other`, summed from the codes), `status_codes` (`{"code", "name",
  "checks"}`, by code, the name `http.HTTPStatus(code).phrase` or `null`),
  `no_response`, `errors` and `p95_latency_ms` (`all`, `passing`), and
  `per_day`. Its description says the numbers are Pulse's own requests, not the
  service's users'.
- `monitors/breakdown.py` reads the window uptime reads: where the last N days
  come from (the raw checks, or the hourly rows and the checks not summed up
  yet) moved out of `uptime.totals` into `uptime.Window`, which both use. Its
  `uptime_percent`, `maintenance_percent` and `p95_latency_ms.all` are made by
  `uptime.summarise` from the same counts, so they equal the uptime endpoint's
  for the same window; a test holds that for 7, 30 and 90 days.
- A fixed number of queries, whatever the number of checks (tested with 10 and
  100,000): after the three of every request (the schema, the token's user with
  their membership, the monitor), 2 over 7 days (the counts, the two p95s), 3
  with `per=day` (each day's p95); over 30 or 90 days, 4 once the hourly rows
  reach into the window (how far the roll-up got, the hours' sums per day, the
  hours' four `jsonb` counts per day, the checks not summed up yet), else how far
  the roll-up got and then what 7 days take.
- `core.db.PercentileCont` keeps a `filter`: its template had no place for
  Django's `FILTER (WHERE ...)`, so a filter was dropped and its values still
  sent. Nothing filtered a percentile before.

**Choices made while building, with what each gives and costs.**

| Choice | Options | Chosen, and why |
| --- | --- | --- |
| The keys of `errors` | (a) every `error_type`, 0 included, as fixed properties of the schema; (b) only the causes seen, as the design's example (6.3) shows | (a): one shape in every answer, as `outcomes` and `status_classes`, so a client reads `errors.timeout` without a default, and the schema lists the keys, which OpenAPI 3.0 cannot do for a free map. Cost: seven keys, mostly 0; a cause added later adds a key |
| The days of `per_day` | (a) every UTC day of the window, those with no check included; (b) only the days with checks | (a): a day Pulse did not check (the worker stopped, the monitor not created yet) shows as 0 checks instead of vanishing, and a chart gets one point a day. Cost: up to 91 entries, mostly 0 for a new monitor |
| `per_day` without `per=day` | (a) `null`; (b) left out of the answer; (c) two shapes of answer in the schema, as the monitor list's two kinds of page | (a): every field of an answer is always sent, `null` when it has no value, which the schema states for every answer (`core.openapi.answer_fields_required`), so a client generated from it has one type. Cost: a key that is `null` in most answers. (b) breaks that rule; (c) gives a client a union of two types for one endpoint |
| Hours summed up before codes and causes were kept, in `no_response` | (a) left out: an hour whose `status_counts` and `error_counts` are both `{}` adds to `checks` and `outcomes` only; (b) counted as checks with no answer | (a): those checks were answered or failed for a reason nobody recorded; counting them as `no_response` would say something false. It uses the rule of the first amendment of 2026-12-03 (every check saved since has a code or a cause) and costs one `FILTER`. Cost: on such data the classes and `no_response` do not add up to `checks`. Only development and load-test databases have such hours |
| The p95s within the raw checks' 7 days | (a) exact, `percentile_cont`, as uptime's; (b) from latency buckets, the same code as beyond 7 days | (a): `all` equals the uptime endpoint's 7-day figure, which is exact. Cost: one more query, two with `per=day`, and two ways of reading (one definition since the amendment of 2026-12-25) |
| How the raw checks are counted | (a) one `GROUP BY` over day, outcome, maintenance mark, code and cause (and the latency bucket when added to hours), summed in Python; (b) one aggregate per figure | (a): as many rows as combinations, 76 for a week of one monitor checked every minute in the measurement below, whatever the number of checks; codes are not known before reading, so (b) cannot name them. Cost: the sums are made in Python, and with latency buckets (the checks not summed up yet, usually an hour's) the combinations are a few hundred |
| How the hours' four `jsonb` columns are read | (a) one statement unpacking all four with `jsonb_each_text` over a `VALUES` list, added up per day and key; (b) one statement per column, as uptime's buckets; (c) every hour's row added up in Python | (a): one query. (b) is four; (c) sends 2,160 rows for 90 days instead of their sums. Cost: SQL written by hand around the ORM's query of the hours, as uptime's buckets already are |
| Where the window is decided | (a) `uptime.Window`, used by uptime and the breakdown; (b) a copy of uptime's rule | (a): the two read the same rows, so they cannot disagree on where hours end and checks begin. Cost: uptime's code changed, with its tests unchanged. Like uptime's, the queries are not one snapshot: a check saved between two of them is in one and not the other, and a roll-up more than 7 days behind that catches up between them can delete checks the next one would have read. Both are rare and change a figure by a few checks; one transaction at `REPEATABLE READ` would close them for one more statement |
| The six class keys in the schema | (a) a component of their own, `StatusClassCounts`, as `outcomes` and `errors`; (b) properties written into `Breakdown`, as the design's 6.1 says | (a): `per_day` uses the same keys, and one component describes them once. Cost: a component name to keep stable |
| A code's name | (a) `http.HTTPStatus(code).phrase` of the Python Pulse runs on; (b) a table of names kept in Pulse | (a), as decided (Q4): nothing to maintain. Cost: a Python upgrade can rename a code: 3.13 renamed 413 ("Content Too Large") and 422 ("Unprocessable Content") after RFC 9110, so the same code's name in the API changed. A test names those two, so a rename fails CI before it ships |

**Measured**, in an isolated stack (Postgres 16 in Docker, on a laptop), from
memory after a first run, the medians of 20 calls of `services.get_breakdown`
and `services.get_uptime` for one monitor. The data: one organization with 100
monitors checked every minute for 7 days, written in the order checks arrive
(1,008,000 raw checks, about 97% `up` with 200 or 301, 1% `degraded`, the rest
502, 503, 404, 999, timeouts, DNS failures and refused connections, 1% in
maintenance), summed up, and the week's hours copied back to 91 days (218,300
hourly rows).

| Window | Breakdown | With `per=day` | Uptime | The slowest query of the breakdown |
| --- | --- | --- | --- | --- |
| 7 days (10,079 checks) | 11.7 ms | 17.2 ms | 4.8 ms | the counts, 5 to 6 ms |
| 30 days (720 hours and the checks since) | 22.3 ms | 22.6 ms | 5.4 ms | the hours' `jsonb` counts, 18 to 19 ms |
| 90 days (2,160 hours and the checks since) | 29.1 ms | 29.0 ms | 14.9 ms | the hours' `jsonb` counts, 22 ms |

Over 7 days the counts read each check's row: the covering index of ADR 0022
carries the outcome, the latency and the maintenance mark, not the status code
or the cause. For the 10,079 checks above, written among the other 99 monitors'
as they arrive, Postgres visited 8,467 table pages (`EXPLAIN (ANALYZE,
BUFFERS)`: a bitmap heap scan, 6.7 ms with every page in memory), where the
uptime query reads 111 index pages. From disk each page is one more read.

**When to revisit.**

- The breakdown over 7 days slower than about 200 ms at its 95th percentile
  (the api's `request finished` lines for `/breakdown/`, `duration_ms`), or its
  plan reading thousands of pages from disk (`read=` in `EXPLAIN (ANALYZE,
  BUFFERS)`, in the organization's schema): add `status_code` and `error_type`
  to the covering index's `INCLUDE`, built concurrently as ADR 0037's swap was,
  so the counts come from the index alone. Cost: a larger index on the busiest
  table, written on every check.
- The breakdown over 90 days above about 200 ms: the hours' `jsonb` counts grow
  with the hours read (22 ms for 2,160 here); keep a row per day next to the
  hourly ones.
- Someone asks for other periods than a day (per hour over 7 days, per week over
  90): another value of `per`, read from the same counts.
- A Python upgrade renames a code and a client depends on the old name (the
  test of names fails on the upgrade): freeze the names in a table of Pulse's,
  starting from the current Python's.
- A new cause: `errors` follows `Check.ErrorType`, so the schema and the answer
  gain a key, which the release notes name. A new outcome (the deferred
  `invalid`, design 5.2) needs a count of its own in the hourly rows and in
  `breakdown.Counts` first.

## Amended 2026-12-03: what "Slow responses: a degraded state and its own incident" built

**Built**, as decided above, with the choices below.

- `monitors.degraded_latency_ms` and `teams.degraded_latency_ms`, both null
  (migrations `monitors.0024` and `teams.0002`: nullable columns and check
  constraints, no row rewritten). No monitor is `degraded` until someone sets a
  threshold. `ck_monitor_degraded_below_timeout` answers 400 on
  `degraded_latency_ms`, "Must be below timeout_s × 1000 (5000).", also when a
  `PATCH` lowers `timeout_s` under it; `ck_team_degraded_latency_range` and
  `ck_incident_kind` back the serializers' own bounds and choices.
- A team's default is set through `PATCH /t/<slug>/teams/<id>/` by its lead, an
  admin or the owner (`CHANGE_TEAM`, unchanged), and team answers show it.
  Creating a team takes a name only.
- `monitors/thresholds.degraded_latency(monitor)` returns a `Threshold` (`ms`,
  `source`) or `None`; monitor answers show it as `latency_threshold`. The
  scheduled check loads the monitor with its team in one join, so a check still
  takes 5 queries from the task (`tests/monitors/test_latency_incidents.py`).
- `verdict.judge(observation, monitor, threshold_ms)`: an expected answer slower
  than the threshold is `degraded`, `error_type` null.
- `incident_rules.evaluate_incidents` returns what each rule did, by kind. The open
  incidents of both kinds come with the query that already read the monitor's
  window again; the last max(N, M) checks are read once for both rules. A check
  is 4 queries in `check_monitor`, as before; in a window where no incident of
  either kind is judged, 3, with no read of the last checks.
- The status page's `State` (`up`, `degraded`, `maintenance`, `down`), picked
  in the order decided above. The query of open incidents returns their kind, and the
  query of public monitors their `maintenance_until`: still at most seven
  queries. The live page draws `degraded` amber (`#9a6700`) and `maintenance`
  blue (`#0969da`).
- A latency incident's cause names the threshold in force at the check that
  opens it; slow checks judged under an earlier threshold keep their outcome and
  count in the run (since 2026-12-25 only if they are over the new one too).
- `GET /t/<slug>/monitors/?in_maintenance=true|false`; `POST
  .../incidents/` takes `kind: latency`; the help texts of `state`, the
  incident, `time_to_detect_s` and `time_to_resolve_s` say what the ticket asks.

**Choices made while building, with what each gives and costs.**

| Choice | Options | Chosen, and why |
| --- | --- | --- |
| Which open incident keeps a check in maintenance unmarked | (a) the availability incident only, as before; (b) an incident of either kind opened before the window | (a): the mark decides whether a check counts in uptime, and a `degraded` check counts as up whatever its mark, so a latency incident has nothing to protect there; (b) would count a slow deploy's failures against uptime. Cost: the one exception below |
| What `evaluate_incidents` returns | (a) a dict of each kind's action, every kind present; (b) the availability action, as before; (c) nothing | (a): a caller and a test see what each rule did. Cost: its callers changed (tests only) |
| When the latency rule runs | (a) while a threshold is set or a latency incident is open; (b) always | (a): with neither, the rule could only say nothing, and outside a window the checks are read for availability anyway, so it costs no query. Cost: none |
| A check for `ck_incident_kind` in `migrate_all`'s preflight (ADR 0036) | (a) none; (b) a check, and the same refusal in the migration | (a): only a write from the shell could have stored another kind: the API's choices and the services wrote `availability` alone since ADR 0004. Cost: if such a row exists, `migrate_all` stops in its organization, Postgres naming `ck_incident_kind`, the organizations before it migrated; once the row is fixed, running it again goes on from there |
| Undoing `monitors.0024` | (a) it also resolves the open latency incidents; (b) it leaves them | (a): the code before it judges no latency incident, so one left open would show its monitor `down` for good. Cost: they end without a `resolved` alert, and the worker must be stopped first, or a check under way can open one again (seen in a trial run): the README's rollback steps say so |
| Where a threshold not below `timeout_s` × 1000 is refused | (a) the check constraint, mapped to a 400 by its name, as `ck_monitor_timeout_below_interval`; (b) the serializer, comparing with the stored `timeout_s` | (a): a `PATCH` of `timeout_s` alone and two `PATCH`es at once are caught too, by the same rule. Cost: the 400 comes after the other fields' checks, which the documentation says |
| Where a team's default is accepted | (a) `PATCH` only, through its own serializer; (b) `POST /teams/` as well | (a): the design's table names `PATCH`; a team is created empty and its lead sets the default. Cost: an admin who wants both sends two requests |
| The live page's first line with several states | (a) the count of each state that is not `up`, the worst first, coloured as the worst ("Of 4: 1 down, 1 degraded"); (b) the count of `down` only, as before | (a): a page with only slow monitors would otherwise say "All systems up". A state the page does not know is counted under its own name, uncoloured, so a value added later shows before the page learns it |

**The one exception to "N slow checks made after the window".** While an
availability incident opened before a window is open, the window's checks are
not marked as in maintenance: they are real evidence of the service, and count
in uptime (ADR 0037). For the same reason they count for latency too: with no
latency incident open, the rule judges the checks after the newest marked one,
and those are not marked. So after an outage that spanned a window, slow answers
at the end of the window join those after it, and a latency incident can open
fewer than N checks after the window: with N = 3 and M = 2, down three times,
then in the window slow, down, slow, then after it slow (the outage resolves)
and slow, which opens it two checks after the window. This is the one case
where gap 1 of the design's 0.4 ("N failing checks in a row made after it")
does not hold for latency; `tests/monitors/test_latency_incidents.py` pins it.

| Option | Gives | Costs |
| --- | --- | --- |
| **As built: the mark alone decides** (chosen) | one meaning of the mark for uptime and both rules; no new column | a latency incident up to N − 1 checks early, only after an outage that spanned a window, on slow answers that were real |
| A second flag per check, "made in a window", apart from the uptime mark | exact | a column and a write on `checks`, the busiest table, and the roll-up deciding which one to count |
| A cut by time, at the window's `maintenance_started_at` and `maintenance_until` | no column | a window ended early by a `PATCH` to `null` leaves no end, so it fixes only windows that end by themselves |

When to revisit: someone reports a latency incident opened early after an
outage that spanned a window (its `opened_at` within N × `interval_s` of the
window's end, with an availability incident resolved just before it): the
second flag.

**Measured**, by the tests: 4 queries per `check_monitor`, with a threshold
from the team or with none, as before; 5 per scheduled check, the team joined to
the monitor's read; the status page at most seven, its test unchanged.

**When to revisit.**

- A team default at or above many of its monitors' timeouts (from
  `SELECT count(*) FROM monitors m JOIN teams t ON t.id = m.team_id WHERE
  m.degraded_latency_ms IS NULL AND t.degraded_latency_ms >= m.timeout_s * 1000`
  in a schema): such monitors are never `degraded`, silently. Answer the team's
  `PATCH` with the monitors it cannot reach, or refuse it.
- A third incident kind: the tripwire test fails; `_results` and `_cause` in
  `monitors/incident_rules.py` become a table per kind instead of two branches.
- People read the live page's colours only: the state's word is printed next to
  each monitor; a legend when someone asks for one.

## Amended 2026-12-25: the breakdown's p95s are the nearest rank

Within the raw checks' 7 days, `p95_latency_ms` (`all`, `passing`, and each day's) is
read with `percentile_disc` where it was `percentile_cont`, so it is a latency one of
the checks had, and the same day's figure over 30 days is within 5% of it. Before, the
two could differ by any amount. `all` still equals the uptime endpoint's figure. The
options and why: [ADR 0024](0024-check-retention.md)'s amendment of the same day.

**Deferred: any percentile through the API**, such as
`breakdown/?percentile=70&percentile=99`, with the number of checks behind each. The
hourly buckets already answer any percentile, so waiting loses no data. It only
adds to the answer, which any later release can do; this change settles what the p95
means. The number of checks matters: the p99 of an hourly monitor's 168 checks
a week is its second slowest one.

When to revisit: a customer asks for another percentile than the p95.

## Amended 2026-12-25: slow answers follow the same rule as failures

"K of N", the first signal under "When to revisit", is built for both kinds
([ADR 0004](0004-incident-detection.md), amended the same day): 9 slow answers of the
last 30 checks open a `latency` incident, and one that opened that way, or soon after the
previous latency incident, ends after 10 fast answers in a row.

| Option | Incidents in 30 days, 45% slow in office hours | Costs |
| --- | --- | --- |
| Keep N and M in a row | 617 | an alert storm every working day |
| The longer recovery only | 85 | slow, fast, slow, fast still opens nothing |
| **The whole rule** (chosen) | 67 | at 20% slow answers, 901 per 100,000 checks instead of 625, and the monitor `degraded` 26% of the time instead of 2% |

- **The kinds stay apart.** Each has its own window, previous incident, evidence, cause
  and alerts. A slow answer is a pass for availability, so a slow monitor is `degraded`,
  never `down`, and its uptime does not move.
- **`down` checks say nothing about speed.** The slow rule leaves them out: they are
  neither slow nor fast, do not break a run of fast answers, and are no gap in checking. A
  `down` check run during maintenance still separates what came before the window from
  what came after.
- **To open an incident, an answer must have been judged slow, and be over the threshold in
  force now**, in the run of N and in the 9 of 30. Before, answers judged under an earlier
  threshold counted. That reached 2 checks back; with 30, raising a threshold from 800 to
  2,000 ms to stop the noise could open an incident at the next answer over 2,000 ms, with
  a cause that said nine were.

  | Option | Gives | Costs |
  | --- | --- | --- |
  | Count every stored slow answer | nothing to build | a false cause, sent in alerts and shown on the public page |
  | Judge stored latencies again | one rule | a lowered threshold opens incidents on answers that were good when made |
  | **Both conditions** (chosen) | the cause is true of every answer it counts | after a threshold is lowered, the count starts from then |

- **An open incident still ends on the outcomes as stored**, so changing a threshold never
  ends one by itself: it takes new fast answers.

When to revisit: a team dismisses `intermittent` latency incidents (count `incidents` by
`kind` and `pattern` over 30 days). First raise its threshold; then a share of its own for
this kind.
