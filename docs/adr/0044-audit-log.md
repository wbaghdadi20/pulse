# 44. Audit log: one entry per change, in the change's transaction

- Status: accepted and built, 2026-12-10. Engineering choices, each with its options
  below; the two product questions were decided on 2026-12-10 (end of this file).
- Builds on: [ADR 0002](0002-layering.md) (services hold the rules),
  [ADR 0003](0003-database-enforced-rules.md) (rules the database can hold),
  [ADR 0026](0026-schema-per-tenant.md) (one schema per organization),
  [ADR 0035](0035-roles-in-two-scopes.md) and [ADR 0039](0039-limits-as-data-and-api-keys.md)
  (actors: people and API keys), [ADR 0041](0041-releases-that-stay-compatible.md)
  (compatible migrations). Amends ADRs 0016, 0029, 0035, 0039 and 0040.

## Context

Owners and admins could not answer "who changed this monitor's maintenance window,
from what to what" or "who made this person an admin". Changes left log lines only
(`orgs.members.log_change`, `teams.services._log_change`,
`monitors.services._log_contact`, `apikeys.services._log`), which Pulse does not keep
and customers cannot read. ADRs 0035, 0036 and 0039 already leaned on "the audit
trail" as the guard against a team member silencing monitors.

Operators act too, outside any organization: they create organizations (signup, the
demo seed), issue and end recovery proofs, end every session, restore one
organization from a dump and undo that restore. Those acts must survive the
organization they concern.

The ticket lists actions for code that does not exist yet (removing a member,
deleting an organization, limits, secret rotation, private targets). This ADR records
every change the code can make today and fixes the pattern the later tickets follow.

## Options

### Where the entry is written (D1)

| Option | Gives | Costs |
|---|---|---|
| **In the service, in its transaction, after the change and before commit** | no change without its entry and no entry without its change; the service knows the actor and the before | every service calls `record()`; a new service can forget (the guard test, below) |
| `orgs.tenancy.on_commit` | the change's transaction stays as it was | a crash between commit and write loses the entry |
| Django signals | no call in the services | `queryset.update()` and `delete_at_once` skip them, and Pulse uses both |
| A Postgres trigger per table | catches raw SQL too | knows no actor without a `set_config` per transaction; records noise columns (`next_check_at`, `last_used_at`); cannot group a cascade |

### Who the actor is (D2)

| Option | Gives | Costs |
|---|---|---|
| **`record()` takes `orgs.policy.Actor` or `SYSTEM` and reads the identity itself** (a membership's user id and email, or a key's prefix) | services and `Actor` unchanged; `orgs.policy` untouched | one indexed read per change |
| Email and prefix fields on `Actor` | no extra read | changes the role table's type and every `Actor.of` caller |
| Callers pass the email | nothing new | easy to get wrong |

The organization role recorded is the actor's role then (a team key: `member`); the
team role is the actor's role in the target's team, or empty.

### Where the entries live (ticket, kept)

In the organization's schema (`audit_events`), with copied emails and roles and no
foreign key to `public`: deleting an organization's schema deletes its log, and a
query can never read another organization's entries. Operator acts go to
`public.operator_events`, which outlives a purged organization.

### Signup in the operator log (D6)

| Option | Gives | Costs |
|---|---|---|
| **Actor `signup`; `changes` holds the name, the slug and the owner's users id** | who signed up stays identifiable while the account exists; no email copied into a table that outlives the organization | the email is found through `users`, not in the event |
| The signer's email as actor | readable at once | personal data kept past the organization |
| No event for signup | nothing to write | an organization's existence leaves no trace after a purge |

`create_organization(name, slug, *, by, owner_user_id=None)` writes the event itself,
and `by` is required: every creation path names itself (`signup`, `seed_demo`,
`loadtest`, `test`), and a later one cannot forget.

### Operator columns (D7)

`operator_events` has the ticket's columns plus `ran_by`, the host login. Recovery
commands already take both a typed name (`--operator`) and the login (`--ran-by`);
folding them into one string loses which is which. `make end-sessions` and
`make restore-tenant` pass the login from the host (`id -un`) and the name from
`OPERATOR=`; without it, the login is the name.

### Cascades (D9)

A change that changes other rows writes its own entry listing their ids, then one
entry per other row, actor `system`, with the same request id. Built here for the
invites a demotion or a transfer of ownership revokes: `member.demoted` and
`organization.ownership_transferred` carry `invites_revoked`, and each invite gets
`invite.revoked` by `system`. Removing a member (ticket 46) reuses it for the
monitors it stops contacting and the teams it leaves.

### Database rules (D10)

Checks the database can hold (ADR 0003): `ck_audit_event_actor_role` (owner, admin,
member, system), `ck_audit_event_team_role` ('', lead, member) and
`ck_audit_event_changes_object` (`changes` is a JSON object), and the same object
check on `operator_events`. `action` has no check: every later ticket adds actions,
and each would need a constraint swap in every schema (ADR 0041); the enums and the
guard test hold it. `at` is `clock_timestamp()` from the database, so entries from
the api and the worker order on one clock; ties break on `id`.

## Decision

- `audit.record(actor, action, target, before, after, subject=None)` writes one row
  of `audit_events` in the schema the connection is in. It refuses (a
  `RuntimeError`, a programming error) outside a transaction and in `public`.
  `changes` keeps only the fields whose values differ, as
  `{"field": {"before": x, "after": y}}` (only `after` on creation, only `before` on
  deletion), with `DjangoJSONEncoder` (times to the millisecond, UTC). An update or
  a role change that changes nothing writes nothing.
- **The target** is the thing whose page a reader would open (D4): a team's people
  target the team, a monitor's contact and a hand-opened incident target the
  monitor. "Everything about monitor 4" is one filter on `(target_type, target_id)`;
  the person an entry is about is `subject_email`.
- **Ids** (D5): `actor_id` is a `users` id (null for keys and `system`); `target_id`
  is the id the API shows (a membership id for `member.*`). Both are plain numbers
  kept as history: never joined, never checked, no constraint. The organization
  itself has no target id: its integer id is never shown ([ADR 0033](0033-organization-identity-and-slug-lifecycle.md)).
- **Fields** are recorded by their model names, the ones the services change:
  monitors' fifteen editable fields, never `created_at`, `last_checked_at` or
  `next_check_at`, the URL as its origin (amended 2026-12-25); teams' name and latency threshold; keys' name, prefix, team,
  role, expiry and revocation, never the hash; invites' email, role, expiry and
  revocation, never the token's hash. Where the API's answers name a field
  otherwise, or do not show it:
  - monitors: `expected_status_classes` and `expected_status_codes` are
    `expected_status` with `classes` and `codes`; `team_id` and `contact_id` are
    shown as the objects `team` and `contact` (and written as `team_id` and
    `contact_id`); `public_since` is not shown;
  - API keys: `team_id` is shown as the object `team` (written as `team_id`);
    `expires_at` is shown, and written as `expires_in_days`;
  - invites: `revoked_at` is not shown.

  Teams' fields, a member's `role` and the organization's `name` and `slug` are
  the API's names. Some keys of `changes` name the change rather than a field:
  `invites_revoked`, `invite_id`, `incident_id` (with the incident's `kind` and
  `cause`), `url_changed` and `credentials_changed` (amended 2026-12-25), and
  `owner` (the owner's email before and after a transfer). API
  names were set aside: they belong to a version of the API and may be deprecated
  and renamed (ADR 0041), while an entry is kept for as long as the organization;
  `GET /t/<slug>/audit/` maps the two that are named otherwise (amended 2026-12-26).
- **The before** of an update is read under the row lock the change takes, so two
  changes at once each record what the other left. `change_team` takes a row lock
  for that (`FOR NO KEY UPDATE`); monitors already had one.
- **Request id**: the request's, else the running Celery task's id, else empty.
- **Services in `public`** that change an organization (signup, signup with an
  invite, accepting an invite) enter its schema with `orgs.tenancy.in_schema` to
  record. So do invites, role changes and the transfer of ownership: their requests
  run there already, but a second connection (the race tests) starts in `public`.
- **Operator acts** go through `orgs.operator_log.record()` (in the act's
  transaction, in `public`): `organization.created`, `recovery.issued`,
  `recovery.ended` (when a proof was live), `sessions.ended`.
  `backup.py`, which runs without Django, writes `organization.restored_from_dump`
  and `organization.restore_undone` in its own SQL, in the restore's transaction.
  A plan, or a refused restore or undo, writes none. `make operator-log` prints
  them oldest first (`ORG=`, `SINCE=`).
- **A guard test** (`tests/audit/test_guard.py`) maps every public function of the
  services that change people, teams, monitors, keys and organizations to the
  actions it records, or to the reason it records none, and fails naming a new one
  that is neither. Every action appears in that map.

Monitoring data (checks, automatic incidents, alerts, roll-ups, a key's last use)
and a person's own account (logins, sessions: `account_events`) are not audited.

### Where the ticket met the code

- Removal, leaving and deactivation do not exist: ticket 46 builds them and records
  them with the cascade pattern above; the criterion "a removal records which
  monitors and teams were the person's" moved there.
- Organization deletion, restoring and purging, soft-deleted monitors, limits,
  secret rotation and private targets do not exist: tickets 45, 47, 48, 58, 37 and 54
  add their actions to the enums, and the guard test makes them. Ticket 45 added
  `organization.deleted` and `organization.restored`, each both an entry in the
  organization's schema and an operator event with the actor `api`
  ([ADR 0061](0061-deleted-organizations.md)); the operator action `restore-tenant`
  writes kept its value, `organization.restored_from_dump`.
- A contact stepping down is `monitor.contact_cleared` with the contact as actor.
- `restore-tenant` brings an organization's entries back as of the dump (they are in
  its schema) and does not touch `operator_events`: the live log outlived the
  organization and is append-only; copying the dump's rows back would duplicate or
  rewind it. It writes an event of its own instead.

### Built differently from the contract

- `audit/__init__.py` is empty: importing the models in the package's `__init__`
  breaks Django's app registry, so callers import `audit.recording`.
- A team's people are recorded before the row changes, so a lead leaving the team
  records the team role they acted with.

## Consequences

- Every change writes one more row and reads the actor's identity once: query counts
  of the writing services grew by two to five (the identity read, the insert, the
  team-role read and, for team changes, the new row lock).
- An organization whose schema lacks `audit_events` answers 500 to every change
  until `make migrate` completes; reads keep working (DEBUGGING.md).
- Entries hold the origin of monitor URLs (amended 2026-12-25), invitee emails and
  the actor's email:
  readers of the log see them, and an API key reads none of the emails
  ([ADR 0039](0039-limits-as-data-and-api-keys.md): a key never reads people's
  emails). Credentials in URLs are already refused.
- `create_organization` takes `by`: every caller names itself.

## Known limits

1. Whoever holds the database owner's password can drop the append-only triggers, or
   set `pulse.audit_retention` themselves, and then change or delete entries (amended
   2026-12-26, _Protection_).
2. Operator events are read with `make operator-log` only: they are the operator's,
   not an organization's.
3. `request_id` may be chosen by the caller (`X-Request-ID`): grouping by it is a
   hint, not proof.
4. A whole-database restore rewinds the operator log to the dump; `restore-tenant`
   brings an organization's entries back as of the dump (entries after it are lost
   with the rows they describe).
5. Changes made with SQL or outside the services write no entry: `seed_demo` writes
   its people and its team directly (its monitors go through the service and are
   recorded).
6. Removals, deleting and restoring organizations and monitors, limits, rotation
   and private targets are recorded when tickets 45-48, 58, 37 and 54 build them.

## When to revisit

- **A write path outside the services appears** (a bulk import, a migration that
  changes people's data, an admin site): consider triggers (D1's fourth option) for
  that table, with the actor set per transaction.
- **An organization writes more than about 100,000 entries a day**, or the
  `audit_events` table passes a few GB in one schema: partition by month (a month is
  then dropped, not deleted row by row), or move old entries out before the retention
  removes them.
- **A customer's auditors require a log the application cannot change**: a separate
  database role that may only insert (amended 2026-12-26, _Protection_), or shipping
  the `audit_event` log lines to a write-once store.
- **A reader needs the actor's name after their account is deleted**: entries copy
  the email; copy the name too.
- **Readers ask for changes grouped by request across organizations**: the request
  id is a hint (limit 3); a server-made id per request would be needed.

## Decided 2026-12-10

- `make end-sessions`, `make restore-tenant` and its undo write operator events:
  ending every session and restoring an organization are security-sensitive
  administrative operations, which the owner's brief says must be audited.
- The removal criterion moves to ticket 46 (above).

## Amended 2026-12-14: the operator's onboarding acts

Three operator commands write operator events
([ADR 0049](0049-closed-signup-and-operator-created-organizations.md)):
`organization.created` (now with the login in `ran_by`), `owner_invite.issued`
{invite_id, expires_at, revoked_invite_id on a resend} and
`organization.dropped_unclaimed` {name, slug, public_id}; never the owner's email or
the token. In the organization's own audit log the operator's acts are entries by
`system` (`organization.created`, `invite.created`, `invite.revoked`): operators are
not members, and their names stay in the operator log.

## Amended 2026-12-15: the operator's second-factor reset

`make mfa-reset` ([ADR 0056](0056-mfa.md)) writes the operator event `mfa.reset`
{user_id, sessions_ended}, with the operator's name and login, in the same
transaction as the reset; never the email, the factor's secret or a recovery code.
The person's own activity gets `mfa_reset_by_operator`. No organization's audit log
records it: the factor belongs to the account, which is in no organization.

## Amended 2026-12-17: the operator's hold on a slug

`make hold-slug` ([ADR 0059](0059-purge.md), Part 3) writes the operator event
`slug.held` {reason, slug_held_until_before}, with the operator's name and login
and the organization's id and slug, in the same transaction as the hold. A hold
asked for a slug held for ever already writes nothing. The organization's own audit
log records nothing: the hold changes nothing its members see.

## Amended 2026-12-17: an organization's purge

The purge ([ADR 0059](0059-purge.md), Part 4) writes the operator event
`organization.purged` {deleted_at, purge_after, purged_at, slug_held_until,
memberships, invites}, actor `purge`, in the transaction that drops the schema:
the organization's own audit log goes with it, and this is what stays of when and
how its data went. The slug's release later writes no event, only an INFO line
with the public id: a released slug is kept nowhere it was not already.

## Amended 2026-12-25: a URL as its origin, and whether it changed

Credentials and secrets must not enter audit records, whatever field holds them (the
owner's rule, 2026-12-18). Pulse refuses a user name or password in a monitor's URL
([ADR 0036](0036-visibility-inside-an-organization.md)) but accepts a token in its
query string or path, which it cannot tell from an ordinary parameter.
`monitor.created`, `.updated` and `.deleted` copied the URL as typed, so such a token
entered the log, and stayed in an update's `before` after the URL was changed to
remove it. `destination.*` entries held the shown URL and a fingerprint, the first 8
hex characters of the URL's SHA-256. Two URLs can share one, and then a changed
webhook wrote no entry at all.

Options for what an entry keeps of a URL:

| Option | Gives | Costs |
|---|---|---|
| (a) The URL as typed | the full history | a token enters the log and outlives its removal from the URL |
| (b) Origin and path, query values masked | the path and the parameter names | a token in the path (`/status/<key>`) still enters |
| (c) Origin and a fingerprint | shows that a URL went back to an earlier value | a short token can be guessed from it offline, for as long as the entry lives; two URLs can share one |
| (d) Origin and a keyed fingerprint (HMAC) | as (c), not guessable without the key | a key and its versions to keep; every value changes with the key |
| **(e) Origin, and whether the URL changed (chosen)** | nothing to guess, no key; the host, the part that matters when a monitor was pointed elsewhere, is kept; every change is recorded | the log does not say which path a monitor checked, nor that a URL went back to an earlier value |
| (f) Nothing of the URL | simplest | loses who pointed a monitor at which host |

Decision: (e).

- `core.shown_urls.shown_url` gives `<scheme>://<host>[:<port>]/…`, for monitors'
  entries, webhook destinations and the alert email's `URL:` line. Slack keeps its own
  shown form (ADR 0046). A URL whose host httpx cannot read is `…`.
- Whether a value changed is decided on the full values, under the row's lock, never on
  what is shown. A changed monitor URL adds `url_changed`, and changed sealed
  credentials of a destination add `credentials_changed`, both as `{"after": true}`.
  `url` or `config` is there too when its shown form changed. The same value sent again
  writes nothing. An email destination has no credentials: its new address is in
  `config`.

Data migration `audit.0002` rewrites the entries written before, in every organization,
to what the code records now: a monitor's `url` becomes its origin, a destination's
`config` loses its `url_fingerprint`, and an update of either gets its marker. It works
in batches of 1,000, each its own transaction. An entry already in the new form comes
out the same and is not written, so a rerun carries on after a failure. No other key,
column, id or time changes. It prints counts per schema, never a value. Its reverse
changes nothing: the full URLs are gone. Measured on a
busy development laptop (Postgres on tmpfs, inside a test transaction): 50,000 entries
in 17 s, about six minutes per million.

v0.2.0 has no audit table, so no release running beside the migration writes the old
form. An installation built from untagged `main` since 2026-12-10 is the exception: its
previous build keeps writing the old form until the roll ends, in entries and, as a
`url_fingerprint`, in `destinations.config` (emptied of it by `notifications.0009`,
[ADR 0046](0046-destinations.md)). Both migrations, already recorded, do not run again.
Nothing shows, logs or records a fingerprint left in `destinations.config`, but it stays
in the row and its dumps. The operator runs these two read-only queries in each
organization's schema, deleted organizations not yet purged included, once the roll has
ended (`make psql`, then `SET search_path TO org_<id>;`):

```sql
SELECT id, action, at FROM audit_events
WHERE (action IN ('monitor.created', 'monitor.updated', 'monitor.deleted')
       AND jsonb_path_exists(changes, '$.url.* ? (!(@ like_regex "^([a-z]+://[^/?#@]+/)?…$"))'))
   OR (action LIKE 'destination.%' AND jsonb_path_exists(changes, '$.config.*.url_fingerprint'));

SELECT id FROM destinations WHERE config ? 'url_fingerprint';
```

For each query that lists rows, make its migration run again in that schema, from the
directory of the installation's compose files. The first command is for entries, the
second for destinations; undoing either migration changes no data:

```bash
docker compose exec api python manage.py migrate_schemas audit 0001_initial --schema=org_<id>
docker compose exec api python manage.py migrate_schemas notifications 0008_destination_health --schema=org_<id>
```

Then `make migrate`. Each command undoes every later migration of its app too. For
entries those are `audit.0003` and `0004` (amended 2026-12-26): the append-only triggers
and two indexes go first, which is what lets `audit.0002` rewrite entries, and
`make migrate` puts them back after it. Until it has, that organization's log can be
changed. Use the commands only while no later migration of either app holds data. Rotate
the token the entries' URLs held (below).

Kept, as they are useful evidence and not credentials:

- **The whole host**, as Pulse cannot tell a secret in it from a name: a token some
  services put in a subdomain, or all of a mistyped URL with no `/` or `?`
  (`https://api.example.com&api_key=x`). An accepted limit of option (e): every member
  reads the monitor's URL anyway, and such a token is rotated like any other (below).
- **Assertions** (`{key: expected value}`): Pulse sends no credentials with a check,
  so an expected value is what the URL answers to any request that has the URL.
- **Names, an incident's `cause`, an operator's slug-hold `reason`**: labels every
  member reads (a public monitor's cause is on its status page). Pulse cannot tell a
  secret from a label, and masking them would remove the accountability the log is
  for.

A token that was in a monitor URL was readable by every member and is in every dump
taken since; the migration does not reach dumps. It is rotated at the service it
opens (SECURITY.md, _In a monitor's URL_).

When to revisit: authenticated checks add credential fields (headers, passwords):
they stay out of `AUDITED_FIELDS` and are recorded, if at all, as changed; or a
reader of the log needs the path a monitor checked: record the path with its query
dropped, accepting option (b)'s cost for path tokens.

## Amended 2026-12-26: reading, protection, retention and a copy in the logs

### Who reads what

| Option | Gives | Costs |
|---|---|---|
| **The owner and admins read everything; a member reads the entries they made (chosen)** | the people who answer for the organization can answer "who changed this"; a member can check what they did | a member asks an admin about anyone else's change |
| Every member reads everything | one rule | role changes, invitees' emails and who was removed, shown to everyone |
| A member also reads the entries about them | they see who changed their role | an entry about someone names who did it, which is the admins' to explain |

`GET /t/<slug>/audit/` serves both with two rows of the role table
([ADR 0035](0035-roles-in-two-scopes.md)): `read_audit_log` (owner, admin) and
`read_own_entries` (every role). The view asks for the second, so an owner or admin whose
session has not proven its second factor gets 403 `mfa_required`: showing them their own
entries only would look like the whole log. An API key has neither: entries hold people's
emails, which no key is shown ([ADR 0039](0039-limits-as-data-and-api-keys.md)).

"Their own" is the account's id (`actor_id`), not the email. A filter is applied after
that rule, so it can only narrow: a member who asks about a colleague gets an empty page,
as for an email nobody has.

`changes` is shown as recorded, but for the two columns the API names otherwise:
`expected_status.classes` and `expected_status.codes`. `team_id` and `contact_id` stay
ids: the team or person may be gone, and an entry never joins.

### Pages and filters

Newest first, `?before=<id>` as the delivery log, 20 entries unless asked, 100 at most
(every list's bound, `core.pagination`: a safety rule).

| The order of a page | Gives | Costs |
|---|---|---|
| **By `at`, then id (chosen)** | a time window is read from its own end, and every index of the table ends in the order it is read in | `before` is an id, so a page first looks up its time: one query by primary key |
| By id, as every other log | no lookup | `?to=` walks back from the newest entry to the window: Postgres does not know that ids and times move together |

The two orders differ only for changes made at the same moment. A `before` that the caller
cannot see, or that retention has deleted since, is compared by id.

Measured on 1,000,000 entries of one organization over 800 days (50 people unevenly
active; Postgres 16 in a container on a 16-core laptop at a load of 12, warm cache, the
median of three runs). Rows and pages read do not depend on the machine:

| Asked, a page of 20 | By id, two indexes ending in id | By time, the four indexes there were | By time, two more (chosen) |
|---|---|---|---|
| nothing; a busy person | 21 to 586 rows, 0.1 ms | the same | the same |
| `?to=`, 790 days ago | 987,521 rows, 42,019 pages, 256 ms | 21 rows, 4 pages, 0.02 ms | the same |
| one month, 330 days ago | 375,021 rows, 99 ms | 21 rows, 0.03 ms | the same |
| that month, with a busy person or an action | 375,000 rows, 61 ms | 509 rows, 0.1 ms | 22 to 509 rows, 0.1 ms |
| that month, with a rare person | 3 rows | 37,500 rows, 7 ms | none, 0.03 ms |
| a member's own entries, that month | 375,522 rows, 33 ms | 22 rows, 0.05 ms | the same |
| a page 700 days deep | 875,021 rows, 210 ms | 21 rows, 0.03 ms | the same |
| `?person=` who did little, or nothing | 3 rows, 0.03 ms | 1,000,003 rows, 186 ms | 3 rows, 0.03 ms |
| `?action=` that never happened | none, 0.02 ms | 1,000,003 rows, 96 ms | none, 0.02 ms |
| `?monitor=` | 373 rows, 0.3 ms | 22 rows, 0.04 ms | the same |

The slow ones are the questions the log is for ("what happened in March", "what did the
person who left do", "who was made an admin"), and their cost grew with the log.
`audit.0004` adds `(actor_email, at)` and `(action, at)`: 85 MB per million entries, 1 to
3 microseconds more on the 20 to 25 that an insert takes, and 2.8 s per million entries to
build, during which changes to that organization wait. Nobody has a million yet: v0.2.0
has no audit table.

### How large an entry may be

A page is bounded in entries, so an entry must be bounded in bytes. It was not: a
monitor's `assertions` had no limit of their own, and an entry holds them twice. In a
container of the released size (512 MB, two processes), two pages of 100 such entries of
2 MB, asked for at once by a member of one team, made the kernel kill a process.

| Option | Gives | Costs |
|---|---|---|
| **Bound `changes` where every entry is written, and again where a page is read (chosen)** | holds for any field, one added later included, and for an entry stored some other way | a very long value is cut in the log |
| Rely on each field's own limit | nothing is cut | the next field without one brings the problem back |
| Refuse the change | nothing is cut | the log decides what a customer may configure |
| End a page early once it is large | whole values | one entry can still be too large |

**`changes` takes 16 KiB of JSON at most** (`audit/bounds.py`: a safety rule). Over it, the
largest values are cut to their first 200 characters until the rest fits, or left out
where even that is too much, and each says so: `"shortened": true`. An object or a list that is cut becomes the beginning of its JSON as
text. An entry already stored larger answers `"shortened": true` for each field that
changed, without its values; Postgres measures it, so it never reaches the API's memory.

Why 16 KiB: a monitor with every field at its limit, before and after, takes under 12 KiB
(`tests/audit/test_bounds.py`; `assertions` are to take 2,048 bytes at most). The rest is
for a field added later. The longest page is then 1.7 MB. Under the same limits as above,
the container peaks at 277 MB with either kind of page, from 176 MB at rest, and nothing
is killed. An ordinary page of 100 is 35 to 85 KB: 347 bytes for a renamed monitor, 847
for a created one.

### Protection

| Option | Gives | Costs |
|---|---|---|
| **A trigger that refuses UPDATE, DELETE and TRUNCATE (chosen)** | a bug, a careless script or a stolen API process does not quietly rewrite history; nothing to configure | whoever owns the table can drop the trigger, or set the setting below |
| A second database role that may only insert | the application itself cannot rewrite history | two passwords, grants in every organization's schema and the template, migrations and purges under another role |
| Nothing in the database, as before | nothing to build | the log proves only that nobody touched it |

`audit.0003` protects `audit_events` in every schema and the template; `orgs.0015`
protects `account_events` and `operator_events`. An UPDATE is always refused. DELETE and
TRUNCATE pass only in a transaction that set `pulse.audit_retention` to `on` for itself.
Two things do: the retention below, and `make restore-tenant-undo`, which deletes the
accounts its restore had added, and their events with them. The purge of an organization
drops its schema, which the triggers do not see. This is a safety rule: it has no switch.

### Retention

One daily job, `core.tasks.apply_retention` (03:05 UTC), deletes entries, account events
and operator events older than `PULSE_AUDIT_RETENTION_DAYS`. `core/retention.py` lists
what it deletes, a line per kind of data, for the kinds that get a period later. It
replaces `accounts.tasks.delete_old_account_events`, kept for one release as a stub that
runs the same job: the previous release's beat may still queue it (ADR 0041).

**The period is a product policy**: the installation's operator sets it, and it may one
day differ between organizations. 400 days by default:

| Option | Gives | Costs |
|---|---|---|
| 90 days | the least data; what account events had | a yearly review finds nine months missing |
| **400 days (chosen)** | the 12 months a yearly review asks about, and a month to do it in; PCI DSS 4.0, requirement 10.5.1, asks for 12 months of audit history for such reviews (Pulse is not claimed to fall under it) | emails and addresses kept 4.4 times longer than account events were |
| For ever | everything | personal data with no end, and a table with no end |

Assumption: customers review yearly. To check it, ask the first customers' owners which
period their auditors ask for. The bounds, 90 to 3,650 days, are a safety rule: under 90
days a theft noticed weeks later leaves nothing to look at ([ADR 0030](0030-sessions.md));
over ten years is a typing mistake.

**Growth.** An ordinary entry takes about 660 bytes with its indexes (measured: 633 MB per
million, written one after another); the largest takes some 17 KB.

| Who | Entries a day | On disk a day | Kept at 400 days |
|---|---|---|---|
| ordinary: 10 people, 5 changes each | 50 | 33 KB | 20,000 entries, 13 MB |
| busy: 50 people, 20 changes each | 1,000 | 660 KB | 400,000 entries, 260 MB |
| an organization's API keys at their limit together, 600 requests a minute without stopping, one ordinary entry each | 864,000 | 570 MB | 346 million entries, 230 GB |
| the same, each entry as large as it can be | 864,000 | 15 GB | 5.9 TB |
| one member at the limit of one address, 60 a minute, each entry as large as it can be | 86,400 | 1.5 GB | 35 million entries, 590 GB |

The first two are assumptions: `SELECT date_trunc('day', at), count(*) FROM audit_events
GROUP BY 1` in a schema checks them. **The others are cases, not a ceiling: there is
none.** People are counted per address, with no total for the organization, so each more
address adds the last line again, and one request can write several entries (a demotion
writes one for each invite it revokes). Without the bound on an entry, that member stored
2 MB with each request: some 186 GB a day.

Neither retention nor a rate limit prevents this, and refusing to record is not an answer:
a change without its entry breaks this ADR's first rule. How often one thing may be
changed is to be bounded where it is changed, not in its log. The signal is above, in
_When to revisit_: 100,000 entries a day.

**A batch is 1,000 rows, each in its own transaction: a safety rule.** Measured in the
database, without the job's round trips:

| Rows a batch | Median | 99th percentile | Rows a second |
|---|---|---|---|
| 100 | 2.5 ms | 11 ms | 35,000 |
| **1,000 (chosen)** | 7 ms | 15 ms | 133,000 |
| 10,000 | 47 ms | 136 ms | 190,000 |

A larger batch gains little and holds its locks longer. The job stops after an hour
(`RETENTION_TIME_LIMIT_S`), time for some 450 million rows at that rate. A
run stopped halfway keeps what it deleted, and the next carries on. With nothing to
delete it costs an organization one index lookup. `account_events` and `operator_events`
have no index on `at` and are read whole once a day, as `account_events` was before.

### A copy in the logs

Once its change has committed, each entry is also one line, `audit_event`: its id, when,
what, on what, by whom, and what changed. Where the logs are shipped off the machine, nobody
inside the database can change that copy, and an entry's id in it leads to the rest.

| How the line names people | Gives | Costs |
|---|---|---|
| **By account id: `actor_id` and `subject_id`; a key by its prefix, `actor_key` (chosen)** | the logs hold no email, as [ADR 0017](0017-json-logs-and-request-ids.md) says: a purge does not reach them, and nothing in Pulse sets how long they are kept | the copy alone does not say who: the account's row, or the entry, does. Someone invited who has no account is named by the invite, the entry's target |
| By email | a copy that stands alone | personal data with no end, out of reach of a deletion |

| What the line shows of `changes` | Gives | Costs |
|---|---|---|
| **Numbers, times, ids and words from a fixed list; any other text only by its field's name, in `changes_withheld` (chosen)** | a field added later is withheld until someone judges it | the line says that a name changed, not to what: that is in the entry |
| Everything but a list of fields to withhold | shorter code | a field nobody listed leaks |
| Everything | a full copy | names, addresses and URLs in the logs |

The line is written whatever `PULSE_LOG_LEVEL` is. Entries without one in the containers'
logs remain, and the entry is the record in both cases:

- a process killed between the commit and the line leaves an entry alone;
- an operator's command run with `docker compose exec` writes to that person's terminal,
  not to a container's log: `make create-organization` records `organization.created` and
  `invite.created` that way.

A change rolled back leaves neither. Operator events and account events have no line of
this kind.

### The previous release on this schema

v0.2.0 deletes account events older than 90 days itself, every day at 03:05 UTC. On this
schema, during a roll that spans that minute or after a rollback, the trigger refuses it:
the task fails with one ERROR a day, `account_events is append-only: DELETE refused`, and
the events stay until this release runs again. Its `make restore-tenant-undo` is refused
too when an account it would delete has events, that is, logged in since the restore: the
undo is one transaction, so nothing is undone, and this release's `backup` image does it.
Nothing else v0.2.0 does changes or deletes rows of these tables.

### When to revisit this amendment

- A customer needs a period of its own: a limit per organization
  ([ADR 0039](0039-limits-as-data-and-api-keys.md)), read where `core/retention.py`
  computes the date.
- The `retention deleted` line comes more than ten minutes after 03:05: partition the
  table that grew by month.
- `account_events` passes 10 million rows: an index on `at`.
- Members ask what was done to them: the third option of _Who reads what_, for changes of
  their role.
