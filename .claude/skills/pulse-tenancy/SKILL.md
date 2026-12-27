---
name: pulse-tenancy
description: Pulse's schema-per-organization model (ADRs 0026, 0033) - where a new model goes, entering a schema only through orgs.tenancy, membership ids stored across schemas without a foreign key, ids and keys outside the schema, identity and the template, and the tests each kind of change must add to prove one organization cannot see or change another's data, with a script that lists boundary problems. Use when a change adds a model or app, stores a membership or organization id, switches schema, runs raw SQL, or touches signup, routing or lookups ("shared or tenant app", "which schema", "isolation test", "another organization's data"). Not for writing a task, cache entry or Redis key (pulse-celery), nor a migration (pulse-data).
metadata:
  sources: [config/settings.py, orgs/tenancy.py, orgs/lookup.py, orgs/members.py, orgs/template.py, backup/backup.py, tests/conftest.py, tests/orgs/test_every_route.py, tests/orgs/test_route_actions.py, docs/adr/0026-schema-per-tenant.md, docs/adr/0033-organization-identity-and-slug-lifecycle.md, apikeys/models.py]
  verified-at: 75bea3a1ea62c836a21de99508e08a4f98b18a85
---

# Tenancy in Pulse

One database: `public` holds the shared apps (`core`, `accounts`, `orgs`: users, organizations, memberships,
invites); each organization has a schema `org_<id>` with the tenant apps (`monitors`, `teams`, `apikeys`, `audit`,
`notifications`); `tenant_template` is
the schema every new organization is cloned from (ADR 0026).

## Before review

```bash
python3 .claude/skills/pulse-tenancy/scripts/check-tenant-boundaries.py
```

From the repository root; CI runs it on the whole tree ("Tenant boundaries (script)"). Exit 1 on a problem: a
relation between a tenant and a shared app that is a real foreign key, or a schema switch outside `orgs/tenancy.py`
and `orgs/middleware.py`, tests and migrations included. A switch is a call named `schema_context`, `tenant_context`,
`set_schema`, `set_schema_to_public` or `set_tenant`, or `.activate()` / `.deactivate()` with no arguments on anything
not imported from `django.utils` (an organization's `TenantMixin` methods; `timezone` and `translation` have their
own). A switch that must stay (a fixture that restores the connection unconditionally, a test of the library's own
bookkeeping) carries `# noqa: TID251` on one of the call's lines. ruff's TID251 bans the same switches where it can
resolve them and reports at the import, so a test file that imports a switch has the marker on its import line too.
ruff resolves through imports only: it cannot see a subscript (`connections["default"]`), a `cast(...)` or an
organization instance (`org.activate()`), which is why the script runs as well. Neither sees a switch reached through
`getattr(connection, "set_schema")` or a bound method kept in a variable and called later, nor a switch made in SQL in
a migration (`migrations.RunSQL` with `SET search_path`, or `set_config('search_path', ...)`): review.
`grep -rn "noqa: TID251"` lists every exemption. It also lists, for review, an
`execute()` or `executemany()` whose first argument is built in place (f-string, `%`, `.format()`). It does not see
`.raw()`, `RawSQL`, `extra()`, or SQL built in a variable or a module constant first. For those, list every raw-SQL
call site in the Python files the diff changes, changed lines or not, as they are at the reviewed commit:

```bash
python3 .claude/skills/pulse-tenancy/scripts/check-tenant-boundaries.py --changed <base> <sha>
```

It prints `path:line: text`, and needs no checkout of the commit. Read each call and follow its SQL back to where it is
built: a value or schema formatted into that text is the finding, even when the diff changed only the variable. For an
SQL constant the diff changes, grep for its name to find the calls in other files.

## Rules

1. **Where a model goes.** About a person's account or an organization as a whole (who belongs, invites, limits): a
   shared app, and `backup/backup.py` restores it or lists it as left out. About what an organization monitors or
   how it is organised: a tenant app. API keys are a tenant table (`apikeys`, ADR 0039): a team key references its
   team with a real foreign key, and another organization's key is unknown by construction. A shared model never
   points at a tenant one: the id means nothing without a schema. A record of an organization's changes is in its
   schema (`audit_events`); one that must outlive the organization is in `public` with the slug copied
   (`operator_events`, ADR 0044). A service running in `public` that changes an organization (signup, joining)
   records in it with `in_schema(org.schema_name)`.
2. **A tenant model pointing at a shared one** is `ForeignKey(..., on_delete=models.DO_NOTHING, db_constraint=False)`
   (`Monitor.contact`, `TeamMember.membership`). Every write checks the row after the organization lock:
   `orgs.members.require_active_member(id)` or `active_member_with_email(email)`, both in the organization the
   connection is in. The exception: the contact services (`set_contact`, `create_monitor`)
   take no organization lock; they pass `lock=True`, which holds the membership `FOR SHARE`, before the monitor's row (ADR 0014,
   amended 2026-12-26). The end of a membership is only `orgs.departures`: it clears it as contact and deletes its team
   rows in the same transaction. A new column that names a membership is cleared there too, or its ADR says why it outlives it. `ApiKey.created_by` is the third such column: nullable, written only by `apikeys.services.create_key`
   with the caller's membership read again after the organization lock, and it may name a membership that has ended
   (a key outlives its creator). A fourth, `Destination.membership_id` (for
   personal destinations), has no writer and no checker yet: the change that first writes it adds both. A new such
   column gets a checker next to `contact_problems()`,
   `team_member_problems()` and `api_key_creator_problems()` in `tests/conftest.py`, and a line in that amendment's
   SQL query.
3. **Reverse accessors from a shared model** (`membership.monitors`, `membership.team_memberships`) query whatever
   schema the connection is in: read them only inside that organization.
4. **Enter a schema only through `orgs.tenancy`** (`in_schema`, `in_public`, `with org:`, `in_each_organization`, or
   `tried_in_each_organization` for a report that names what it could not read) and
   read it with `current_schema()`. The module is short: read it before using a helper. ruff TID251 and the script
   above hold it.
5. **A raw or second connection starts wherever it starts**: `TENANT_LIMIT_SET_CALLS = True` skips `SET search_path`
   when django-tenants believes it is already there. Enter the schema explicitly.
6. **Ids repeat across organizations.** Anything keyed outside the schema (Redis and cache keys you build, file
   names) carries the schema or the organization's public id (`pulse-celery` for keys). One exception, decided in
   ADR 0039: the `ratelimit` counters of keys and organizations (`apikey:<org id>:<key id>`, `org:<org id>`) carry
   the integer id, unique across organizations and never shown. Logs name an organization by public id and slug
   (`core.logs`), never by schema name or integer id.
7. **Identity (ADR 0033).** The integer id stays in the database and in schema names; clients see `public_id` as
   `organization_id`, next to the slug. Slug, public id and schema name never change. Lookups by slug or public id
   live only in `orgs/lookup.py`: `routable` (URLs, active only), `slug_is_held` (signup), `find` (operators, any
   state), `serving` (the active organization of a schema, read fresh, for an API key's request). "Active" is
   `Organization.objects.active()`: not deleted (ADR 0061). Code that must see every organization (operators, the
   checkers in `tests/conftest.py`, `migrate_all`) uses `any_state()`. A purged organization's row may have no slug
   once released (`slug` null, ADR 0059 Part 3): code over `any_state()` says what it shows then (a log `""`,
   `str(org)` the public id); `Organization.save` refuses to give it one again. `slug_is_held` leaves out a purged row
   whose hold is over: the release (one `UPDATE`, `orgs.purge.release_slugs`) is the only way a kept row loses its slug; dropping an unclaimed organization
   (`orgs.onboarding.drop_unclaimed`) deletes the row and frees its slug at once.
8. **The template must not be behind the code, nor hold migrations the code was not proven against, nor be half
   migrated** (`check_template`, reading `public.schema_releases` through `orgs.releases`: the code's release must be
   the template's `newest_release` or `base_release`); otherwise every signup is 503.
   One release ahead (the next release migrated it first, or a rollback) is cloned, `copy_migration_records` gives
   the clone the template's records, and `releases.cloned` its row (ADRs 0026 amended 2026-12-10, 0041). Tests
   that edit the template's row use `record()` in `tests/orgs/test_schema_releases.py`. Migrating it: `pulse-data`.
   A script that creates many organizations calls `connection.close()` before each `create_organization`, outside a
   transaction (inside one it raises): the library
   replaces its clone function every time and the connection keeps the old plans (0.7 to 2.1 s each over 100 clones, ADR 0026).
9. **SQL in a schema**: enter it with `in_schema` and use unqualified names, or compose identifiers with
   `orgs.template._compose`; never a schema name from input. A query over every organization is
   `in_each_organization`, not a `UNION` over schemas.
10. **`public` holds no tenant app's table.** Postgres skips a schema of `search_path` that does not exist, so an
   unqualified name in a dropped schema falls through to `public`. Never create a tenant table there; the API,
   the worker and beat refuse to start if one is (`orgs/checks.py`, `pulse.E042`, ADR 0059 Part 3), and the purge
   and the drop of an unclaimed organization read it again before each `DROP SCHEMA` (`orgs.purge.drop_schema`), as
   `make restore-tenant-undo` does in its own SQL (backup.py, pinned by `tests/orgs/test_backup_locks.py`). A
   request or task whose schema is dropped under it fails at its next statement; the middleware and `OrganizationTask`
   turn that into the unknown slug's 404 or a stopped task only when `orgs.lookup.gone_under` says the organization is
   gone (Part 4). Migrating an organization's schema outside `migrate_all` without its `ORGANIZATION_LOCK` could run
   in a schema dropped meanwhile.

## Tests each change adds

| Change | Add |
|---|---|
| A route, tenant or public | The route tests in `pulse-django`, "Add or change an endpoint", step 6 |
| A task | The task tests in `pulse-celery`, "Add a task", step 8 |
| A tenant column holding a public id | Its checker in `tests/conftest.py`, asserted `== []` after the tests that write it |
| A shared table holding a user or organization | Restored in `backup/backup.py` (`SHARED_TABLES`; an account's own rows, such as its second factor, in `ACCOUNT_TABLES`, which come back only with an account the restore adds) or listed as left out (`tests/orgs/test_backup_shared_tables.py`) |
| A cache entry or Redis key | Written in `acme`, read in `globex`, nothing found (`redis_db` for Redis) |
| A migration of a tenant app | Forward and back in a schema (`pulse-data`); `tests/orgs/test_schemas.py` then covers the clone |

Fixtures (`acme`, `globex`, `schema_of`, `committed`, `as_the_worker`): `pulse-testing`.
