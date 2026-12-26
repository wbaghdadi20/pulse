---
name: pulse-data
description: How Pulse writes rows safely and changes its schema - insert-and-map with named constraints, savepoints, the lock order and lock strengths, deferred foreign keys, bounded lock waits, raw deletes, query shapes on the large tables, and writing, testing and undoing a migration across public, the template and every organization, with a script that checks migrations. Use when a change writes rows, takes a row lock, adds a constraint, index or migration, or queries checks or check hours ("add a migration", "race", "deadlock", "select_for_update", "row lock", "lock timeout", "IntegrityError", "slow query"). Not for Redis locks (pulse-celery), which schema a model lives in (pulse-tenancy), or race-test fixtures (pulse-testing).
metadata:
  sources: [core/db.py, core/migration_operations.py, orgs/members.py, orgs/preflight.py, orgs/releases.py, orgs/management/commands/migrate_all.py, monitors/services.py, monitors/claims.py, monitors/incident_rules.py, monitors/uptime.py, monitors/retention.py, monitors/timeline.py, teams/services.py, .claude/skills/pulse-data/scripts/check-migrations.py, docs/adr/0003-database-enforced-rules.md, docs/adr/0011-keyset-pagination.md, docs/adr/0012-latest-check-without-n-plus-one.md, docs/adr/0022-uptime-covering-index.md, docs/adr/0024-check-retention.md, docs/adr/0026-schema-per-tenant.md, docs/adr/0034-teams.md, docs/adr/0040-invites-without-email.md, docs/adr/0041-releases-that-stay-compatible.md, .github/release-notes-template.md]
---

# Data in Pulse

Postgres's default READ COMMITTED, no `ATOMIC_REQUESTS`: a service that writes more than one row, or reads then
writes, opens its own `transaction.atomic()`.

## Before review of a migration

```bash
python3 .claude/skills/pulse-data/scripts/check-migrations.py              # migrations changed against origin/main
python3 .claude/skills/pulse-data/scripts/check-migrations.py <migration files>
python3 .claude/skills/pulse-data/scripts/check-migrations.py --since <tag> # those the release <tag> lacks, as CI's compat job
python3 .claude/skills/pulse-data/scripts/check-migrations.py --all        # every migration of the root apps, as CI's ci job
```

Run from the repository root. Exit 1 on a problem: a model imported instead of `apps.get_model`, a `RunPython` or
`RunSQL` without a reverse, a concurrent index without `atomic = False` or from `django.contrib.postgres`, a plain
index on `checks` or `check_hours`, a foreign key from a tenant app to a shared one with its constraint; and,
except with `--all`, an operation the previous release cannot run on (a drop, a rename, a removed `uq_` constraint,
a `NOT NULL` column without `db_default`) without `# contract:` on its line or the line above. It also
lists what review must judge (stored rows against a new constraint, a refusal without its preflight check). CI runs
`--all` ("Migration rules (script)"), which prints one line per problem and no reminders. Two migrations released
before their rule existed are listed in the script's `RELEASED_BEFORE_THE_RULE` and print as `known`: never edit an
applied migration, and never add to that list to make a new migration pass.

## Rules

1. **A rule that can race is a named constraint** (ADR 0003), never "is it free?" then insert. The how and which rule
   goes where: `references/constraints.md`.
2. **Name every constraint and index.** The code maps violations by name, and clones of the template keep its names
   (django-tenants 4.1+; `restore_constraint_names` is the guard that gives back any a clone did not keep).
3. **The lock order** (ADRs 0034, 0040): the organization row (`orgs.members.lock_organization`, or
   `lock_this_organization()` for an `Actor` that may be an API key; `lock_organization_if_any` where the row may have
   been dropped meanwhile, as `invites.claim` and `orgs.onboarding` do), then invites, then memberships by ascending id,
   then, in the organization's schema, the team row, then team member rows (`select_for_update(of=("self",))`). After
   the first lock, re-read the caller (`members.read_again` / `require_again`, or `members.again(actor)` then
   `policy.require` for an `Actor`): a role changed since the request's own check is caught. A new service that locks more than
   one row follows this order, or its ADR says why it cannot deadlock. Recording a check locks its monitor, then writes the check, its
   incidents and their notifications in the same transaction. Deleting a monitor locks the monitor, then
   its open interval period (the trigger), its open incidents, then the pending deliveries of its opening notifications (`notifications.deliveries.skip_pending`, `FOR NO KEY UPDATE`), each in
   id order, with no organization or team lock; deleting a
   team locks its deleted monitors after the team row; restoring one locks only its row (ADR 0048); purging one locks it (`SKIP LOCKED`), then its
   notifications' deliveries `FOR NO KEY UPDATE` in id order, then their attempts (ADR 0059). Deliveries
   (ADR 0054): the organization's claim lock (`pg_advisory_xact_lock(CLAIM_LOCK, id)`), then the destination row
   (`FOR SHARE` to claim, to end one unsent and to retry by hand; `FOR NO KEY UPDATE` to record, which writes its health, to test it, and
   to change or delete it; ADR 0063), then delivery rows (a manual retry: every row of its order, in id order), then
   attempt rows; one that ends deliveries untried locks their opening notifications after the delivery rows
   (`FOR NO KEY UPDATE`, in id order), to say once that nobody was told.
   Ending a membership (`orgs.departures`): the organization row, invites, the membership `FOR UPDATE`, then in the schema
   its monitors by id. Storing a contact: the membership `FOR SHARE`, then the monitor. Making or bringing back an owner:
   the organization, then the account `FOR SHARE` (`members.hold_active_account`), which a deactivation holds alone.
   Checks (ADR 0069): the organization's claim lock (`pg_advisory_xact_lock(claims.CLAIM_LOCK, id)`, waited for 1 s), then
   monitor rows `FOR NO KEY UPDATE SKIP LOCKED`. The start of a check locks only its monitor's row.
   Deleting an organization locks only its row; restoring one locks its row, then, in its schema, its live
   monitors in id order (`FOR NO KEY UPDATE`), their open interval periods (ADR 0065: a period is locked only after its
   monitor), then the waiting delivery rows in id order, with neither the claim lock nor a destination row
   (ADR 0061); the operator's restore takes the same, each wait bounded (`bounded_lock_waits`). Purging one takes its row
   `FOR UPDATE SKIP LOCKED`, then tries `pg_try_advisory_xact_lock(ORGANIZATION_LOCK, id)` (left to the next run if
   `migrate_all` holds it), then `DROP SCHEMA` waits for every lock on its tables; then invites, memberships, the row
   (ADR 0059 Part 4). A "check now" holds two session locks and no row while it calls its target
   (`core/places.py`, ADR 0010); a slow lookup holds one (`core/lookups.py`, ADR 0015). Dropping an unclaimed organization: its row, then the same try (`orgs.purge.drop_schema`;
   refused with `OrganizationsBusy`), then `DROP SCHEMA` (ADR 0049). `make restore-tenant-undo` (backup.py, no
   Django): the clone lock, then the same try in SQL (refused), then `DROP SCHEMA`. `migrate_all` holds
   `pg_advisory_lock(ORGANIZATION_LOCK, id)` on its lock connection per organization. Holding a slug
   (`orgs.slug_holds.hold`) locks only its organization's row (ADR 0059). A target version (ADR 0065, part 3) is
   written only under its monitor's or team's row lock. Opening or resolving an incident locks its monitor first.
4. **Lock strength.** `select_for_update(no_key=True)` when only non-key columns change: plain `FOR UPDATE` also
   blocks every child INSERT's foreign key check. Plain only to block a delete or key change (`delete_team`, the
   organization row). The monitor claim uses `skip_locked=True`, so workers never wait on each other; a purge skips a locked monitor,
   destination or organization, but waits for its delivery rows; a delivery claim
   waits up to `CLAIM_LOCK_WAIT_MS` for each lock, then is `BUSY` and tried again (`notifications/deliveries.py`).
5. **Deferred foreign keys fail at COMMIT**, outside every `try`, as a 500. Where a write races a delete of the row
   it references, `core.db.check_at_each_statement(<constraint name>)` comes first in the transaction
   (`TEAM_FOREIGN_KEY` in `monitors/services.py`, `DELETED_BY_FOREIGN_KEY` in `orgs/services.py`), so the violation
   maps inside the `try`. Never `SET CONSTRAINTS
   ALL` outside tests.
6. **Bound lock waits where the caller must not hang**: `core.db.time_out_lock_waits(connection, ms,
   transaction_only=True)`, then `lock_not_granted(exc)` → 503 with `Retry-After` (signup's `OrganizationsBusy`) or
   "skip, the next run catches up" (the claim, the roll-up). Requests have no timeout (a known limit,
   ARCHITECTURE.md); a statement of a worker ends after 10 s. A lock the whole installation waits for also needs
   `time_out_idling(connection, ms)`, so a frozen holder loses it (`core.mail.reserve`).
7. **`DB_CASCADE` / `DB_SET_NULL`** where rows are deleted by SQL outside Django (`delete_at_once`, a restore's undo).
   `Monitor`'s children cascade in Python. A monitor is deleted by `services.delete_monitor`, which keeps the row
   (`deleted_at`); only the purge removes rows, with `delete_at_once`, children first (`monitors/purge.py`, ADR 0059).
   `Monitor.objects` leaves deleted monitors out, `Monitor.all_objects` does not; a join through `monitor__` is not
   filtered by either, so a query that must leave them out says `monitor__deleted_at__isnull=True` (ADR 0048).
8. **Raw SQL**: values as `%s` parameters, names through `psycopg.sql.Identifier`. An ORM subquery is inlined only with
   its own params from `query.sql_with_params()` (`monitors/uptime.py`).
9. **Races are proven on two real connections**, never mocked: `pulse-testing` recipes, "A race".
10. **Every migration works with the previous release** (ADR 0041): releases migrate first while the previous code
    serves, and a rollback is the previous image. Expand, then contract across two releases; `db_default`, never a
    plain `default=`, on a new `NOT NULL` column; no table rewrite under live traffic. One that cannot be split is a
    planned stop (`PLANNED_STOPS`). The how: `references/migrations.md`, "Writing one". CI's release drill proves it.

## References

| File | Read when |
|---|---|
| `references/constraints.md` | Adding or mapping a constraint; constraint or validator; a 500 from an `IntegrityError` |
| `references/migrations.md` | Writing, testing, releasing or undoing a migration |
| `references/queries.md` | A query on monitors, checks or check hours; a list endpoint; an index; measuring |
