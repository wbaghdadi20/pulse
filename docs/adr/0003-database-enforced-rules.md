# 3. Rules that can race are enforced by Postgres constraints

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas"), 2026-11-22 (a rule
  over two fields of a row), 2026-11-24 (a single-field range that is also a
  constraint) and 2026-12-07 (single-row rules in the database)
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

> Replaced on 2026-11-20 by [ADR 0026](0026-schema-per-tenant.md): a monitor's name is unique in
> its organization (`uq_monitor_name`), not per owner.

Rules about a single row (ranges, enum values) cannot race. They are validated
at the API boundary by model validators and are not duplicated as `CHECK`
constraints. (Replaced for new rules by the amendment of 2026-12-07, which lists
every single-row rule and where it is held.)

## Consequences

- Correct under concurrency with no locks. Shown with two `psql` sessions and
  with 20 parallel requests: one 201, nineteen 409, no 500 (README).
- A duplicate name is a 409 from the database, not a 400 from a validator.
- The savepoint costs one extra round trip per insert.
- Reading the constraint name ties the code to psycopg's `diag`. Postgres only.
- Single-row rules are not protected against writers that skip the serializer
  (the shell, a data migration). `Check.objects.create(**result)` relies on
  `probe` producing valid values.

## Amended 2026-11-20 (Tenancy, "Organizations and their schemas")

Monitor names are unique per organization: `uq_monitor_name` on `name` in each
organization's schema replaces `uq_monitor_owner_name`
([ADR 0026](0026-schema-per-tenant.md)). Two more named constraints decide races
the same way: `uq_organization_slug` (a slug taken at signup is a 409) and
`uq_membership_user_organization`. A new organization's schema is cloned. Up to
django-tenants 4.0.x the clone renamed UNIQUE constraints; from 4.1 it keeps the
names this ADR relies on, and `orgs.template.restore_constraint_names` stays as a
guard that gives back any it did not keep (ADR 0026, amended 2026-12-10).

When to revisit: only if [ADR 0026](0026-schema-per-tenant.md) is reopened; this amendment makes no choice of its own.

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
- A refused create uses up an id. (Postgres's own log no longer keeps the failing
  row: [0017](0017-json-logs-and-request-ids.md), amended 2026-12-25.)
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
  monitor's name, URL and assertions. To go back to such code, unapply `monitors.0015` first, the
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

When to revisit: a customer needs monitors checked less often than daily (a weekly job), which means a higher maximum and the thresholds of [ADR 0004](0004-incident-detection.md) again; or the first range change on customer data, which follows the two releases above.

## Amendment, 2026-12-07: single-row rules in the database

The Decision says that single-row rules are validated at the API and not
duplicated as `CHECK` constraints. The code no longer follows that throughout: the
models define 18 named `CHECK` constraints, and other single-row rules are still
validators only. This amendment lists every single-row rule as it is today, then
decides the rule for new code.

**Over two fields that two requests can change separately**: a constraint and
nowhere else, its violation mapped to a 400 on the field (amendment of
2026-11-22, `monitors/services.py:602-607`).

| Constraint | Where | Rule |
| --- | --- | --- |
| `ck_monitor_timeout_below_interval` | `monitors/models.py:122` | `timeout_s` < `interval_s` |
| `ck_monitor_degraded_below_timeout` | `monitors/models.py:135` | `degraded_latency_ms` null, or at least 1 and below `timeout_s` × 1000 ([0038](0038-slow-responses-and-status-codes.md)) |

**Also checked by the code that writes the row** (a validator, the field's choices,
the service, or the worker for checks), held by the database for every writer that
skips it: the shell, data migrations, seeds, operator commands. A violation is not
mapped to a domain error; through the API it is a 500 and a bug.

| Constraint | Where | Rule | Why the database holds it too |
| --- | --- | --- | --- |
| `ck_user_email_lowercase` | `accounts/models.py:47` | an email is stored in lowercase | `A@x.com` and `a@x.com` are one account whichever code wrote the row ([0013](0013-authentication.md)) |
| `ck_invite_email_lowercase` | `orgs/models.py:199` | the same for an invite | [0040](0040-invites-without-email.md) |
| `ck_organization_schema_name_is_id` | `orgs/models.py:60` | a schema is `org_<id>`, or `public` | the schema is named from the id and nothing else ([0033](0033-organization-identity-and-slug-lifecycle.md)) |
| `ck_membership_role` | `orgs/models.py:145` | `owner`, `admin` or `member` | [0035](0035-roles-in-two-scopes.md) |
| `ck_invite_role` | `orgs/models.py:203` | `admin` or `member` | [0040](0040-invites-without-email.md) |
| `ck_team_member_role` | `teams/models.py:73` | `lead` or `member` | [0034](0034-teams.md) |
| `ck_team_name_trimmed` | `teams/models.py:35` | not empty, no whitespace at either end as Postgres's `\s` sees it | "ERP\t" could otherwise be a second ERP for any writer but the API ([0034](0034-teams.md)) |
| `ck_team_degraded_latency_range` | `teams/models.py:39` | null, or 1 to 29,999 | backs the serializer's bound ([0038](0038-slow-responses-and-status-codes.md)) |
| `ck_monitor_interval_at_most_day` | `monitors/models.py:128` | `interval_s` at most 86,400 | the amendment of 2026-11-24 |
| `ck_monitor_status_classes_valid` | `monitors/models.py:144` | known classes, one dimension | a two-dimensional list passes `contained_by`, and a monitor holding one would answer 500 to every read ([0037](0037-check-outcomes-and-expected-status.md)) |
| `ck_monitor_status_codes_valid` | `monitors/models.py:151` | codes 200 to 599, at most 20, one dimension | the same |
| `ck_monitor_expects_a_status` | `monitors/models.py:157` | at least one class or code | [0037](0037-check-outcomes-and-expected-status.md) |
| `ck_monitor_public_since` | `monitors/models.py:164` | `public_since` set exactly when the monitor is public | no writer can make a public monitor whose page lists no incident ([0035](0035-roles-in-two-scopes.md)) |
| `ck_check_outcome` | `monitors/models.py:229` | `up`, `degraded` or `down` | the worker writes these rows ([0037](0037-check-outcomes-and-expected-status.md)) |
| `ck_check_status_code` | `monitors/models.py:233` | null, or 100 to 999, what h11 lets through | the same |
| `ck_incident_kind` | `monitors/models.py:329` | `availability` or `latency` | backs the choices ([0038](0038-slow-responses-and-status-codes.md)) |

**Validators only**: checked by the serializer, the field's choices or the service;
a writer that skips them can store anything the column's type allows.

| Rule | Where | Postgres could hold it |
| --- | --- | --- |
| `users.email` is an email address | `accounts/models.py:33`, `accounts/serializers.py:26` | only its rough shape (below) |
| `invites.email` is an email address | `orgs/models.py:180`, `orgs/serializers.py:121` | only its rough shape (below) |
| `organizations.slug`'s format | `orgs/models.py:38` (`validate_slug`) | yes, a regular expression |
| `organizations.name` not empty | `orgs/models.py:37`, `accounts/serializers.py:45` | yes |
| `account_events.action` one of the actions | `accounts/models.py:128` | yes |
| `monitors.name` not empty | `monitors/models.py:70` | yes |
| `monitors.url` an `http` or `https` URL with a host and no user part | `monitors/models.py:71`, `monitors/validators.py:11` | partly: the scheme; not the host's address, which the SSRF guard judges when it resolves (`monitors/serializers.py:282`, [0015](0015-ssrf-guard.md)) |
| `monitors.method` one of the methods | `monitors/models.py:77` | yes |
| `monitors.timeout_s` 1 to 30 | `monitors/models.py:86-88` | yes |
| `monitors.interval_s` at least 10 | `monitors/models.py:89-91` | yes |
| `monitors.degraded_latency_ms` at most 29,999 | `monitors/models.py:93-97` | yes |
| `monitors.assertions`' shape and size | `monitors/serializers.py:311` | no simple form; monitors stored before the size limit can be over it ([0023](0023-json-assertions.md)) |
| `monitors.maintenance_until` in the future, and at most `MAX_MAINTENANCE` ahead, when set | `monitors/serializers.py:300` | no: it depends on the time of the write |
| `checks.error_type` one of the types | `monitors/models.py:220-221` | yes |
| `alerts.kind` and `alerts.status` one of theirs | `monitors/models.py:355-358` | yes |

**The rule for new code.**

| Option | Gives | Costs |
| --- | --- | --- |
| (a) Validator only, as the Decision and the amendment of 2026-11-24 say | no migration for a new rule; a violation is always a clean 400 | the shell, a data migration or a seed can store a value the API refuses; the next reader of the row (a status page, a check) meets it as a 500 or a wrong answer |
| **(b) A `CHECK` for every new single-row rule Postgres can express simply, next to its validator; an older validator-only rule gets its constraint when its column next changes or a bad row is found** (chosen) | AGENTS.md's invariant "rules the database can enforce are enforced there"; what most changes since 2026-12-02 did; no migration now | each new rule is stated twice (validator and constraint) and its migration must repair stored rows first (amendment of 2026-11-24); a constraint with no validator in front is a 500; the older rules above stay open until touched |
| (c) A migration now for every validator-only rule Postgres can express | the whole list closed at once | a migration per schema with a repair of stored rows for each rule, a release step and its undo, for rules no stored row is known to break |

The validator answers first and gives the 400; the constraint is the floor. The
amendment of 2026-11-24's "a new range that no stored row breaks ... stays a
validator only" is replaced by (b).

An email's format stays a validator. Postgres has no email type, and the format is
checked by Django's `EmailField` in the serializers, not by `Model.save()`. A `CHECK`
could test only the rough shape, text, an `@`, then a domain with no `@` or space
(`email ~ '^.+@[^@[:space:]]+$'`); a stricter one would refuse addresses Django
accepts, such as `"a.b"@example.com` or `user@localhost`. The lowercase constraints
are already there, and the writers that skip the serializers store addresses that
are fixed in the code (`seed_demo`, `loadtest/seed.py`) or come from a dump of rows
the API wrote (a restore), so a migration over `users` and `invites` buys nothing
today.

When to revisit: a row found that breaks a validator-only rule above, which closes
that rule under (b). The known gap is the monitor's latency pair: `timeout_s` at most
30 and `degraded_latency_ms` at most 29,999 are validators only, so a writer that
skips the serializer can store `timeout_s` 60 with `degraded_latency_ms` 45,000,
which `ck_monitor_degraded_below_timeout` accepts. For emails: the first writer
that stores addresses from outside without the serializer, such as an import or a
management command that takes one. Also revisit when a constraint's
violation reaches a user as a 500 through the API (then the validator in front of
it is missing), or when stating rules twice costs more than it catches (then (a)
again, with a check that compares validators and constraints).
