# 60. Availability targets and error budgets

- Status: accepted, built 2026-12-15 in two parts: setting a target, then the
  verdicts and budgets in the reliability report. Since 2026-12-26 each target is
  recorded with the day it applies from
  ([ADR 0065](0065-reports-by-time.md), part 3); the report still judges every
  period by the target set now.
  The ticket's product rules (a target per monitor and per team, from 90 to
  99.999, no default, a verdict of met, missed or not enough data, the budget used
  and left, information and not a contractual SLA) were accepted with the phase 2
  plan on 2026-12-10; the engineering choices are this ADR's.
- Builds on: [ADR 0002](0002-layering.md) (layers),
  [ADR 0003](0003-database-enforced-rules.md) (rules the database holds),
  [ADR 0035](0035-roles-in-two-scopes.md) and
  [ADR 0036](0036-visibility-inside-an-organization.md) (`orgs.policy`),
  [ADR 0041](0041-releases-that-stay-compatible.md) (expand, then contract),
  [ADR 0044](0044-audit-log.md) (the audit log),
  [ADR 0048](0048-soft-deleted-monitors.md) (soft deletion),
  [ADR 0059](0059-purge.md) (what a purged monitor leaves),
  [ADR 0055](0055-reliability-reporting.md) (the report's figures).

## Part 1: setting a target

### Context

acksession's teams, and each client for theirs, want to say what availability a
monitor or a team should reach, and see in the reliability report whether it did.
Pulse ships no target: the values are the organization's. The report (ADR 0055)
already gives each monitor's and team's availability as an exact share of judged
checks; a target is the line that share is compared with. This part stores the
target; part 2 judges it.

### Options

#### Who may set a target

- (a) Whoever may already change the thing: `CHANGE_MONITOR` for a monitor (a
  member of its team, its lead, an admin, the owner, and keys allowed to change
  it), `CHANGE_TEAM` for a team (its lead, an admin, the owner, admin keys, and
  the team's own `lead` keys). This is how `degraded_latency_ms` works, and the
  ticket's "whoever may change it".
  A team member can loosen their own monitor's target; the audit entry shows who
  did, and the same member can already change its URL or interval, which moves
  its figures far more than a target does.
- (b) A new action, `SET_TARGET`, for leads and above. One more row in the role
  table and in every role test, for a value that changes no check, alert or
  figure. Chosen: (a).

#### How it is stored

- (a) `numeric(6,3)`, nullable, no default, held between 90 and 99.999 by a
  check constraint on each table (`ck_monitor_availability_target_range`,
  `ck_team_availability_target_range`), with the same bounds on the serializers.
  Exact: 99.9 is stored and compared as 99.9, never as a float near it.
- (b) A float column. 99.9 becomes 99.900000000000006 and a ratio exactly at the
  target could be judged missed.
- (c) Basis points in an integer (99.9 as 9990). Exact, but every reader and
  writer converts, and 99.999 needs a thousandth of a basis point. Chosen: (a).

The bounds are constraints, not settings: a setting cannot move a check
constraint, and 100 would leave a budget of zero, which part 2 divides by. Below
90 is outside the ticket's range; a "when to revisit" signal below covers it.

#### A monitor without a target in a team with one

- (a) It has none. A team's target is a statement about the team's mean
  availability; giving it to each monitor would create verdicts nobody set.
- (b) It takes its team's, as `degraded_latency_ms` falls back to the team's.
  That fallback changes how each check is judged; a target judges nothing per
  check. Chosen: (a). The help text says so.

#### How the API shows it

- (a) DRF's `DecimalField`: a string with three decimals in answers
  (`"99.900"`), a number or a string accepted in requests, the same text the
  audit log stores (`DjangoJSONEncoder` writes a `Decimal` as a string).
  `availability_percent` in the report is already a string.
- (b) A JSON number. Exact on the wire for 99.9, but most clients parse it as a
  float. Chosen: (a).

### Decision

`monitors.availability_target` and `teams.availability_target`, `numeric(6,3)`,
null by default, set with `PATCH /t/<slug>/monitors/<id>/` (and on creation with
`POST /t/<slug>/monitors/`) under `CHANGE_MONITOR`, and with
`PATCH /t/<slug>/teams/<id>/` under `CHANGE_TEAM`. `POST /t/<slug>/teams/` does
not take one, as it takes no `degraded_latency_ms`. A value outside 90 to 99.999,
with more than three decimals, or not a number is a 400 on the field, before the
role is judged (ADR 0036's order). `null` clears it. Both fields are in the
services' `AUDITED_FIELDS`, so `monitor.updated` and `team.updated` carry them;
sending the stored value again writes no entry. The writes use each service's
existing row lock; no new action, lock or setting.

The migrations (`monitors` 0034, `teams` 0003) add a nullable column with no
default, then the check: every existing row is null and passes, and the previous
release's INSERTs leave it null (ADR 0041, expand only). `ADD CONSTRAINT ...
CHECK` scans the table under an ACCESS EXCLUSIVE lock, short for hundreds of
monitors and within `migrate_all`'s lock timeout. The way back is the generated
reverse migration; the previous release never reads the columns.

### Known limits

- The column holds the target last set. Its history is ADR 0065's part 3, and
  part 2 says what judging by the column means for past periods.
- A purged monitor or a deleted team loses the column with its row; its target
  versions stay (ADR 0065, part 3).

### When to revisit

- Someone asks for a target below 90: widen the constraint in an expand
  migration, then the serializers.
- Targets are wanted per client contract: ADR 0065, part 3, has one per day.

## Part 2: verdicts and error budgets in the report

### Context

The report (ADR 0055) gives each monitor's availability as an exact ratio of
judged checks, and a team's as the mean of its monitors' ratios. The ticket asks,
for each team and monitor with a target, whether it was met, missed, or there is
not enough data, and how much of the error budget was used, with "21.6 of 43.2
minutes" as its example. Nothing is met below the coverage line
(`PULSE_LOW_COVERAGE_PERCENT`, ADR 0055; since 2026-12-26 the one each day was stored
with, ADR 0065, part 4).

### Options

#### What the budget measures

> Since 2026-12-26 the ratio is one of time ([ADR 0065](0065-reports-by-time.md),
> part 2), so a monitor's minutes are measured: down and observed minutes are sums of
> what its checks stand for, and unobserved ones the rest of its monitored time.

- (a) Every figure comes from the check ratio the report already shows. The
  allowed share is (100 − T)/100; `used` = (1 − ratio)/allowed; met is
  ratio ≥ T/100, so exactly at the target is met. A monitor's minutes are that
  ratio applied to its observed minutes (`hours_covered` × 60): budget =
  allowed × observed, down = (1 − ratio) × observed, and the hours without checks
  are given apart as unobserved minutes. The verdict always agrees with the
  availability beside it. 30 days fully covered at 0.9995 against 99.9: 43,200
  observed minutes, 43.2 allowed, 21.6 down, 50% used.
- (b) Incident time against the budget. The verdict could disagree with the
  availability shown beside it, and would depend on the incident thresholds
  (`PULSE_FAIL_THRESHOLD`, `PULSE_OK_THRESHOLD`): an outage shorter than N checks
  opens no incident. Chosen: (a). The notes say the minutes are not incident
  time.

#### No verdict without evidence

- (a) `met` null with `reason: "insufficient_coverage"` when `low_coverage` is
  true (below the setting, or no hour to judge) or there was no judged check.
  The budget figures stay shown below the line, since they describe the time
  that was observed and the unobserved minutes sit beside them; they are null
  only with no judged check.
- (b) Null the budget figures too below the line. Hides what was observed, and
  the owner asked for the unobserved minutes beside the budget. Chosen: (a).

#### Rounding

Every figure is computed on exact fractions and rounded only when shown, always
against the target: `budget_used_percent` up to two decimals and
`budget_percent_left` = 100 − it (so the two add up to 100, and left goes
negative when overspent); `budget_minutes` down and `down_minutes` up to two
decimals; `unobserved_minutes` is whole. `met` reads the exact ratio, never a
rounded figure: a 99.9 target met at exactly 999 of 1,000 is met.

#### Shape of the answer

- (a) One nullable object, `target`, on each team and each monitor: null without
  a target. Additive, and a client tests one key.
- (b) The ticket's keys flat on each entry: seven more nullable fields beside
  the figures, most of them null for most entries. Chosen: (a). The organization
  has no target column, so its entry has no `target` key.

#### A team's budget: percent or minutes

- (a) Percent only for a team, from its mean availability; each monitor's row
  shows its own minutes.
- (b) Minutes for a team too, pooled over its monitors. A team's availability is
  the mean of its monitors' ratios, so pooled minutes could disagree with its
  verdict: two monitors at 99.95% and 99.85% average 99.90%, which meets 99.9
  with the whole budget used, while their pooled minutes depend on how many
  checks each made. Chosen: (a).

#### Which target judges a past period

- (a) The target set now, for every period shown, with a note in every report;
  the audit log records each change. Lowering a target today turns last month's
  "missed" into "met"; the figures do not change.
- (b) A history of targets, as `monitor_team_periods` keeps teams (ADR 0055),
  and each period judged by the target of its time. About one more day of work
  and a trigger. Chosen: (a), until contractual reports are wanted (below).

#### Where the arithmetic lives

`monitors/targets.py`: pure functions on fractions (`judge_team`,
`judge_monitor`) that return the objects above, tested without a database.
`reliability.py` reads the target with the queries it already makes (the
monitors' names through `Monitor.all_objects`, the teams' names) and calls them:
the report's query count is unchanged (10 with a team filter, counting ADR 0059's
query for purged monitors).

### Decision

(a) in each case. Each entry of `teams` and `monitors` has `target`: null, or
`availability_target`, `met`, `reason`, `budget_used_percent` and
`budget_percent_left`, plus `budget_minutes`, `down_minutes` and
`unobserved_minutes` for a monitor. With `?team=`, a monitor is judged on its
figures in that team. A deleted team has no row, so no target; a soft-deleted
monitor keeps its target, read through `Monitor.all_objects`. `notes` gains four
sentences: when a target is met, that targets are the ones set now, that budget
minutes are not incident time, and that a missed target is not a contractual
SLA. Every existing field and its rounding is unchanged.

### Known limits

- The target set now judges past periods: the report does not read the target
  history yet.
- A purged monitor keeps its figures and incidents in the report (ADR 0059) but
  not its verdict, since the report reads the target on the monitor's row: its
  `target` turns null while its figures stay. A deleted team likewise has no target.
- A monitor alive for part of the period is judged on that part, and its budget
  minutes are proportionally fewer (ADR 0055 measures each monitor over its own
  lifetime).
- Budget minutes are as fine as the checks: an outage between two of them is not
  seen, and one failed check a day stands for a day.
- A team's budget has no minutes.

### When to revisit

- A client asks for contractual SLA reports: time-based availability and a
  history of targets (option (b) of each).
- A team asks for its budget in minutes: a rule for combining its monitors'.
- Someone asks for a target below 90 (part 1).
