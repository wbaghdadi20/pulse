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

### Where the entries live

In the organization's schema (`audit_events`), with copied emails and roles and no
foreign key to `public`: deleting an organization's schema deletes its log, and a
query can never read another organization's entries. Operator acts go to
`public.operator_events`, which outlives a purged organization.

Settled before this record; the reasons and options were written down here on 2026-12-28.
What the chosen option costs and what the refused ones give had not been recorded: added
that day.
Emails and roles are copied so that an entry stays readable after the membership is removed
or the account deactivated.

| Where the operator's acts are recorded | Gives | Costs |
|---|---|---|
| **A shared table in `public`** (chosen) | an organization's creation, deletion and purge stay on record after its schema is dropped; a command needs no membership | a second log to read |
| The organization's own log | one log | gone with the schema at the purge |
| Log lines only | nothing to build | not kept by Pulse |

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
`invite.revoked` by `system`. Removing a member reuses it for the monitors it stops
contacting and the teams it leaves (amended 2026-12-26, below).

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
  a reader (ticket 60) maps these names when it shows them.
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
  A plan, or a refused restore or undo, writes none (but see the amendment of
  2026-12-26). `make operator-log` prints
  them oldest first (`ORG=`, `SINCE=`).
- **A guard test** (`tests/audit/test_guard.py`) maps every public function of the
  services that change people, teams, monitors, keys and organizations to the
  actions it records, or to the reason it records none, and fails naming a new one
  that is neither. Every action appears in that map.

Monitoring data (checks, automatic incidents, alerts, roll-ups, a key's last use)
and a person's own account (logins, sessions: `account_events`) are not audited.

### Where the ticket met the code

- Removal, leaving and deactivation did not exist: they came on 2026-12-26 (the
  amendment of that day, below), with the criterion "a removal records which monitors
  and teams were the person's".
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
  readers of the log (ticket 60) see them, and an API key reads none of the emails
  ([ADR 0039](0039-limits-as-data-and-api-keys.md): a key never reads people's
  emails). Credentials in URLs are already refused.
- `create_organization` takes `by`: every caller names itself.

## Known limits

1. Entries and operator events can be changed or deleted by anyone with database
   access, and are kept without end, until ticket 60 adds the append-only trigger
   and retention.
2. Nobody reads entries through the API until ticket 60: they are read with SQL or
   `make psql`; operator events with `make operator-log`.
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
  `audit_events` table passes a few GB in one schema: partition by month, or move
  old entries out before ticket 60's retention removes them.
- **A customer's auditors require a log the application cannot change**: a separate
  database role that may only insert (ticket 60's second option), or shipping
  entries to a write-once store.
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

Then `make migrate`. Use them only while `audit.0002` and `notifications.0009` are the
newest migrations of their apps: each command undoes every later one too. Rotate the
token the entries' URLs held (below). The entries' part must happen before the log
becomes append-only (ticket 60), whose trigger would refuse the `UPDATE`.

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

## Amended 2026-12-26: the operator's restore of an organization

`make restore-organization` ([ADR 0061](0061-deleted-organizations.md), amended the same
day) writes one operator event for each confirmed run:

- `organization.restored` {restore_reason, reason, deleted_at, purge_after, by_user_id,
  deliveries_skipped}, with the operator's name and login. The owner's own restore keeps
  the actor `api` and `restored_by_user_id`.
- `organization.restore_refused` {outcome, public_id, restore_reason, and `error`, the
  class of one nobody expected} when nothing was
  restored: the one command whose refusals are recorded, as a restore refused past its
  deadline is what a customer asks about later.

Both, and the organization's own `organization.restored` entry by `system`, carry the
run's id as their request id. Never an email.

## Amended 2026-12-26: people who leave

`member.removed`, `member.left` and `member.deactivated` (by `system`) carry
`removed_at`, `monitors_cleared`, `teams_ended` and `invites_revoked`, the last three
lists of ids. Each of those rows then gets its own entry by `system` with the same
request id: `monitor.contact_cleared`, `team.member_removed`, `invite.revoked`.

These entries are one `INSERT` per kind (`audit.recording.record_consequences`), not one
per row: a person can be the contact of thousands of monitors, and 1,000 round trips
would hold the organization's row for as long. The bodies are those `record` writes.
The alternative, only the one entry with the ids, would hide a cleared contact from
whoever reads that monitor's history.

The operator event `user.deactivated` names the account by id and how many sessions
ended; each organization it belonged to has its own `member.deactivated`.

When to revisit: with audit reading (ticket 60), a list of thousands of ids is unusable
in one entry: count them there, and let the reader follow the request id.
