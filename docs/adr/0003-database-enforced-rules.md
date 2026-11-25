# 3. Rules that can race are enforced by Postgres constraints

- Status: accepted, amended 2026-11-20 (ticket 1, subtask 1.2), 2026-11-22 (a rule
  over two fields of a row), 2026-11-24 (a single-field range that is also a
  constraint) and 2026-11-25 (roles)
- Date: 2026-11-04 (D3), recorded 2026-11-10

## Context

Three rules must hold however many requests or workers run at once: monitor
names are unique, a monitor has at most one open incident per kind, and an
incident event produces at most one alert.

## Options

1. **Check, then insert, in Python.** `if not exists(): create()`. Two requests
   can both see "no" and both insert. DRF's `UniqueValidator` is this pattern.
2. **Lock first** (`select_for_update` on the monitor row, or an advisory lock).
   Correct, but every writer must remember to take the lock, and it serialises
   writers that would not have conflicted.
3. **Insert and let a constraint decide** (chosen).

## Decision

Each rule is a named constraint: `uq_monitor_owner_name` (`uq_monitor_name`
until D8, when names became unique per owner), `uq_one_open_incident_per_kind`
(a partial unique index, `WHERE resolved_at IS NULL`), `uq_alert_incident_kind`
and, since D8, `uq_user_email`. The code inserts inside
`transaction.atomic()` (a savepoint), catches `IntegrityError`, reads which
constraint fired (`core.db.violated_constraint`) and raises the matching domain
error. Any other integrity error is re-raised. The serializers' automatic
uniqueness validators are switched off so there is one source of truth.

Rules about a single row (ranges, enum values) cannot race. They are validated
at the API boundary by model validators and are not duplicated as `CHECK`
constraints.

## Consequences

- Correct under concurrency with no locks. Shown with two `psql` sessions and
  with 20 parallel requests: one 201, nineteen 409, no 500 (README).
- A duplicate name is a 409 from the database, not a 400 from a validator.
- The savepoint costs one extra round trip per insert.
- Reading the constraint name ties the code to psycopg's `diag`. Postgres only.
- Single-row rules are not protected against writers that skip the serializer
  (the shell, a data migration). `Check.objects.create(**result)` relies on
  `probe` producing valid values.

## Amended 2026-11-20 (ticket 1, subtask 1.2)

Monitor names are unique per organization: `uq_monitor_name` on `name` in each
organization's schema replaces `uq_monitor_owner_name` (ROLE-3,
[ADR 0026](0026-schema-per-tenant.md)). Two more named constraints decide races
the same way: `uq_organization_slug` (a slug taken at signup is a 409) and
`uq_membership_user_organization`. A new organization's schema is cloned, and the
clone renames UNIQUE constraints, so `orgs.schemas.restore_constraint_names`
gives them back the names this ADR relies on.

## Amendment, 2026-11-22: a rule over two fields of a row

The decision says that rules about a single row cannot race. A rule over two fields
can: two PATCHes at once, each sending one field, are both fine next to the other
field as it was, and break the rule together. "`timeout_s` is less than
`interval_s`" ([0008](0008-one-check-per-interval.md)) is therefore a constraint,
`ck_monitor_timeout_below_interval`, and nowhere else. The second PATCH waits for
the first. A PATCH writes only the fields it was sent, so Postgres checks the
second's field next to what the first stored; writing every field would put the old
value back. The violation is answered as a 400 on `timeout_s`, not as a 409: the
input is wrong, nothing clashes. The ranges of single fields stay in validators;
since 2026-11-24 one is also a constraint (below).

Some stored monitors broke the rule. They could not stay: Postgres checks every
UPDATE of a row, also under `NOT VALID`, and the claim is one UPDATE over all due
monitors of an organization, so one bad row stops every check of its organization.
The migration sets their `interval_s` to `timeout_s + 1`.

- Raising always works. Lowering `timeout_s` instead would make a slow target that
  passes today fail, and alert.
- The migration prints one line per changed monitor to stdout, whatever
  `PULSE_LOG_LEVEL` is, and nothing else keeps the old values: save its output.
  `migrate monitors 0012` drops the constraint and does not restore them. The owner
  is not told; a PATCH of both fields sets a lower `interval_s` again.
- It takes `LOCK TABLE` first. Without it the migration and a check that is storing
  its result can deadlock, and a bad row can arrive between the two steps. With it
  the check waits and succeeds.
- Code from before the rule, on the migrated database, answers 500 to a pair it used
  to accept, and logs Postgres's "Failing row contains" detail with it: the monitor's
  name, URL and assertions. Its claims and checks go on. To go back to such code,
  run `migrate monitors 0012` first, while this code still runs (README, Releases).
  Once organizations are released ([0026](0026-schema-per-tenant.md)), no such code
  can run on the database at all, and on it the same command would also undo
  `monitors.0014` and drop every assignee.
- Each refused request also makes Postgres write the whole failing row, URL and
  assertions included, to its own log, and a refused create uses up an id.
- Rejected: refusing to migrate (a user's rows would block a deploy), and a condition
  that exempts old rows.

## Amendment, 2026-11-24: a single-field range that is also a constraint

`interval_s` gets a maximum of 86,400 s, a day: at three failed checks per incident,
a longer interval notices an outage after more than three days, and is more often a
mistake in units than a wish. The decision keeps single-field ranges out of the
database; this one is in both places.

- `MaxValueValidator(MAX_INTERVAL_S)` on the field answers the 400, in the
  serializer's shape and together with the other field errors.
- `ck_monitor_interval_at_most_day` holds it for every writer that skips the
  serializer: the shell, data migrations, `seed_demo`, the load-test seed, operator
  commands. The reason it is in the database at all: the migration changes stored
  rows, and only a constraint proves that none is left above the bound and none
  comes back. A new range that no stored row breaks needs no repair, and stays a
  validator only.
- A violation is not mapped to a domain error. One field cannot race, so through
  the API the validator always answers first; a violation is code that skipped it,
  a 500 and a bug.
- Code from before the maximum, on the migrated database, answers 500 to an
  `interval_s` above 86,400 and logs Postgres's "Failing row contains" detail: the
  monitor's name, URL and assertions. Postgres also writes that row to its own log
  for every violation. To go back to such code, unapply `monitors.0015` first, the
  template before the organizations (README, Releases).

`monitors.0015` locks `monitors`, lowers every `interval_s` above the maximum to
86,400, brings each such monitor's `next_check_at` to at most a day after the
migration, then adds the constraint. Lowering always works: a monitor checked more
often never makes a passing check fail, and `timeout_s` (at most 30) stays below.
It prints one line per lowered monitor, schema first, and nothing else keeps the
old values. It runs once per schema through `migrate_all`. Going back takes
`migrate_schemas monitors 0014 --schema=tenant_template` first, then `migrate_schemas
monitors 0014`, which drops the constraint in every organization and does not reach
the template (README, Releases).

Pulse has no customer data yet, so one release lowers the rows and adds the
constraint. Once there is, a change like this ships in two releases:

1. The validator alone: new values above the maximum are refused, and the existing
   ones are announced (a log line per monitor and the release notes), so their
   owners can change them first.
2. Lower what is left, then add the constraint `NOT VALID` (a short lock, no scan)
   and run `VALIDATE CONSTRAINT` (a scan that does not block writes). The rows come
   first because Postgres checks a `NOT VALID` constraint on every UPDATE, and the
   claim updates all due monitors of an organization in one statement: one row
   above the bound would stop every check of its organization.

## Amended 2026-11-25 (Roles and who may do what)

Two more rules on `memberships` ([ADR 0031](0031-roles.md)):
`uq_membership_one_owner`, a partial unique index on `(organization_id)` where
`role = 'owner'`, so two requests can never both make an owner; and
`ck_membership_role`, `role IN ('owner', 'admin', 'member')`. No API call sets a
role from a body yet, so neither is mapped to an answer: a violation is a 500, a
bug. The tickets that change roles map `uq_membership_one_owner` by name, as here.
