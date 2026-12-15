# 60. Availability targets and error budgets

- Status: accepted. Part 1, setting a target, built 2026-12-15; part 2, the
  verdicts and budgets in the reliability report, follows in the same release.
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
  [ADR 0048](0048-soft-deleted-monitors.md) (the purge),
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

- A target has no history: the column holds the one in force now. Part 2 says
  what that means for past periods.
- A purged monitor (ADR 0048) or a deleted team loses its target with its row.

### When to revisit

- Someone asks for a target below 90: widen the constraint in an expand
  migration, then the serializers.
- Targets are wanted per period or per client contract: a history table, as
  `monitor_team_periods` (ADR 0055) is for teams.
