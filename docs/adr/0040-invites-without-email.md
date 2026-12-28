# 40. Invites without email: a one-time token the inviter hands over

- Status: accepted and built, 2026-12-03 ("Invites and role changes"). The
  choices settled before it are the owner's; the choices made while building it
  are engineering, each with its options below.
- Design: [docs/design/teams-roles-and-signals.md](../design/teams-roles-and-signals.md),
  sections 4.3 to 4.5 and 8.2. Roles: [ADR 0035](0035-roles-in-two-scopes.md).
  Sessions and a recent password: [ADR 0030](0030-sessions.md). Backups:
  [ADR 0029](0029-backups.md), its amendment of 2026-12-03.

## Context

Sign-up creates an organization with one person, its owner, and nothing else
adds anyone: roles in two scopes ([ADR 0035](0035-roles-in-two-scopes.md))
exist, but every organization has one member. Pulse sends no email and has no
email system. The owner must be able to bring in admins and members without
learning their passwords, and without anyone learning from Pulse which emails
have accounts.

Example: Alice, owner of Acme, invites `dan@example.com` as a member and hands
him the token in chat. Dan has no account: he signs up with the token and his
own password and lands in Acme, in no team, with no organization of his own.
She also invites `erin@example.com`, who already has an account in Globex: Erin
logs in and accepts her token; Globex is untouched.

## Options settled before this record

| How an invite reaches the person | Gives | Costs |
| --- | --- | --- |
| **A one-time token, answered once to the inviter, who hands it over; the invitee sets their own password** (chosen) | no email system; nobody but the invitee knows the password; the answer is the same for every email | the inviter carries the token to the person (chat, a call); no proof that the person owns the email |
| Email the token | the usual flow, and proof of the email | an email system to run, with its deliverability, bounces and secrets; not in the MVP |
| A temporary password set by the inviter | one step for the invitee | the inviter knows the password; the answer differs for emails that have accounts |
| Add an existing account directly | no token | joins someone to an organization without their consent, and tells the inviter the email has an account |

> Replaced on 2026-12-14 by [ADR 0050](0050-mail-that-carries-a-token.md) wherever mail is
> on: Pulse mails the token and the inviter never sees it. With mail off this holds.

| What the inviter learns | Gives | Costs |
| --- | --- | --- |
| **The same answer whether or not the email has an account; 409 only for an active member here** (chosen) | making an invite tells nobody which emails are registered; the 409 tells the inviter nothing the member list does not | two branches for the invitee: sign up with the token, or log in and accept. The inviter holds the token, and sign-up with it answers 409 for an email that has an account, as plain `POST /signup` already does for anyone |
| Say whether the email has an account | the inviter knows which link to send | an enumeration oracle for every owner and admin of every organization |

The token is the proof, not the email: nothing verifies that the invitee owns
the email; the account's email must equal the invite's. An invite works 7 days
(`INVITE_TTL`; why seven isn't recorded). Several pending invites for one email
may exist; the first used joins, the others then answer 409 as for an active
member. A demoted admin's pending invites are revoked with the demotion: they were
made with a power the person no longer has.

## Options decided while building it

| The actions in the role table | Gives | Costs |
| --- | --- | --- |
| **One per power: `SEE_MEMBERS`, `INVITE_MEMBER`, `INVITE_ADMIN`, `SET_ADMIN`; revoking an invite takes the action of the role it gives** (chosen) | four rows, each a distinct power, parallel to `SET_TEAM_LEAD` (making and unmaking a lead); the owner-only set is two actions | a later role that may invite but not revoke, or promote but not demote, splits a row |
| One per verb, as the parked work had: `INVITE_MEMBER`, `REVOKE_MEMBER_INVITE`, `INVITE_ADMIN`, `REVOKE_ADMIN_INVITE`, `PROMOTE_MEMBER`, `DEMOTE_ADMIN`, `SEE_MEMBERS` | each route its own action, for an audit or a split later | seven rows where pairs always hold the same roles; 27 more cells in `test_policy.py` that repeat others |

| Where an admin invite's recent password is checked | Gives | Costs |
| --- | --- | --- |
| **In the service, which the view tells whether the token's password is recent** (chosen) | the two rules of an admin invite (the owner's, and a recent password) sit together, after the lock; the role's 403 comes first, so an admin hears about the role, not the password | the service takes a fact about the request |
| In the view, after the body: the role checked there, then the password, then the service checks the role again | the service knows nothing of tokens | the role is checked twice, in two layers, for one route |
| The service calls `accounts.services.require_recent_password(claims)`, as `accounts/permissions.py` suggests for a need known after a lookup | the rule where the need is known, through the existing function | `orgs.invites` would import `accounts.services`, which imports `orgs.invites` for sign-up: a cycle; and `orgs` would take the token's claims |
| A permission class (`sensitive`) on every `POST /invites/` | one line | member invites, which need no recent password, would need one |

Promoting and demoting need a recent password whatever the body says, so that
route uses `sensitive(Allows(SET_ADMIN))`, as `POST /logout/all` does.

| How a token works once | Gives | Costs |
| --- | --- | --- |
| **The organization's row locked `FOR UPDATE`, then the invite read again `FOR UPDATE` as pending** (chosen) | every change to an organization's people (invites, joins, role changes, later team memberships and removal) takes turns on one row; a use or a revocation committed meanwhile is seen; the lock order of the ticket | joins to one organization are serialized, a few milliseconds each |
| The invite row alone, `FOR UPDATE` and read again | finer | a join could interleave with a demotion that revokes the same invite, or with a removal later |
| The unique membership (user, organization) only | no lock | the second accept fails with an integrity error, a 500, and the invite's state depends on which commits first |

| An organization restored on its own (`make restore-tenant`) | Gives | Costs |
| --- | --- | --- |
| **Without its invites** (chosen; `tests/orgs/test_backup_shared_tables.py` lists them as left out) | an invite used or revoked after the dump cannot work again; `backup.py` unchanged | pending invites from before the loss are gone: the owner and admins invite again |
| With them | the pending invites come back | a revoked invite, or one already used by someone who then left, works again until it expires |

A full restore brings invites back as the dump had them; [ADR 0029](0029-backups.md)
says what to do about it.

| `memberships.invited_by` | Gives | Costs |
| --- | --- | --- |
| **Python's `SET_NULL`, as `memberships.user`** (chosen) | the same kind as the model's other references, `user` and `organization`: Django refuses a model whose references mix the database's and Python's kinds (check `models.E050`) | an SQL `DELETE` of an account that invited someone fails on the foreign key at commit; no code path deletes such an account with SQL while memberships cannot be removed (they can end since 2026-12-26: the note of 2026-12-28, last section) |
| The database's `SET_NULL` | an SQL delete empties it | refused by Django unless `user` and `organization` move to the database's kinds too: a migration of the most read table, and a change of what deleting an organization through Django does, for a column nothing deletes with SQL yet |

`invites` references are the database's (`DB_CASCADE` with the organization,
`DB_SET_NULL` with the inviter's account), like the sessions tables: nothing
references an invite.

| How the token is kept | Gives | Costs |
| --- | --- | --- |
| **sha256 of 32 random bytes, `char(64)`, unique** (chosen; as refresh tokens) | a leaked table gives no token; the lookup is one index probe; 256 bits cannot be guessed, so a slow hash adds nothing | none for a random token |
| An HMAC with a server key | a leaked table and its hashes are useless without the key | a key to keep and rotate, for no gain over 256 random bits |
| argon2, as passwords | slow to test guesses | a slow lookup per accept, and the token must then carry an id to find its row |

Where accepting lives: `POST /invites/accept`, outside `/t/<slug>/`, since the
person is not a member there yet and the token names its organization; a slug in
the URL would be one more thing to match, and a non-member's 404 under
`/t/<slug>/` is the tenancy contract. Sign-up with an invite is `POST /signup`
with `invite_token` instead of `organization_name` and `slug`, as the ticket
says; sending either with the token is a 400 on that field.

## Decision

- `invites` in `public` (migration `orgs.0008_invites`): organization, email in
  lowercase (`ck_invite_email_lowercase`), role `admin` or `member`
  (`ck_invite_role`), the token's sha256 (`uq_invite_token_hash`), who made it,
  when it was made, expires, was used or revoked. Pending means not used, not
  revoked and `expires_at` in the future. `memberships.invited_by_id` names whose
  invite a member joined by.
- `POST /t/<slug>/invites/` answers 201 with the token once (`Cache-Control:
  no-store`); `GET /t/<slug>/invites/` lists the pending ones, never a token;
  `DELETE /t/<slug>/invites/<id>/` revokes one (404 unless pending here).
  Inviting and revoking a member's invite: owner and admins. An admin's: the
  owner alone, with a recent password to invite.
- Joining: `POST /signup` with `invite_token`, or `POST /invites/accept` with
  `token` when logged in. The new member has the invite's role and is in no
  team. Every token that does not work answers one 400, the same bytes; an
  active member gets 409 and the invite stays unused.
- `GET /t/<slug>/members/`: owner and admins. `PATCH /t/<slug>/members/<id>/`:
  the owner alone, with a recent password; `owner`, and the owner's own entry,
  are 400; a demotion revokes the person's pending invites.
- Every service that changes people locks the organization's row, then invite
  rows, then memberships, and reads the caller's role again after the lock
  (`members.require_again`). Each change writes one log line with who, what and
  where, never a token, until "Audit recording".

## Consequences

- An invitee needs the token from the inviter by some other channel; whoever
  holds it and controls an account with that email can join. SECURITY.md lists
  it as a known limit.
- Used, revoked and expired invites stay in `invites` with the invitee's email
  until the organization is deleted: a record of who invited whom, until "Audit
  recording" keeps one, and personal data kept with no end.
- A token is unguessable and stored hashed; it is in no log line, URL or list. A
  test reads every captured log record for it and its hash.
- A sign-up with an invite waits at most `PULSE_SIGNUP_LOCK_TIMEOUT_MS` for the
  organization's row, then answers sign-up's 503, whose text speaks of creating
  organizations.
- The member list is the owner's and admins'; every member still reads each
  team's roster, emails included (ADR 0036).
- A dump made before this release has `memberships` without `invited_by_id`:
  `make restore-tenant` refuses it as from another version of Pulse; restore it
  whole, or use a dump made after the release.
- Nothing limits how many invites an organization makes beyond the request rate
  of the inviter's address.
- The migration adds `memberships.invited_by_id` with its foreign key, which locks
  `memberships`, read by every authenticated request, while it waits for its
  locks on `users` and `organizations`; `migrate_all` gives up after 5 s and is
  run again, as for `orgs.0007`. Splitting it in two would shorten the wait on
  `organizations` only.
- A token that never existed is refused before the organization's lock, one that
  is used, revoked, expired or for another email after it: 7 queries against 9,
  the answers byte for byte the same. Only someone holding a 256-bit token can
  measure it, and it tells them only that the token once existed.
- Sign-up with an invite hashes the password (argon2, about 30 ms) while it holds
  the organization's row lock, so other changes to that organization's people
  wait that long. Only a working token gets there, once per invite.
- A demotion revokes the person's pending invites; a deleted account's invites
  stay pending with no maker. A removal, leaving and a deactivation revoke them in the
  same transaction (built 2026-12-26, ADR 0014), as a transfer of ownership does the
  former owner's admin invites.

## When to revisit

- **An email system exists** (for alerts or password resets): send the token by
  email, and check the email at accept, which closes the known limit.
- **A token reported as forwarded or leaked** before it was used: a shorter
  `INVITE_TTL`, or invites bound to the first account that opens them.
- **More than about 100 pending invites in one organization, or invites made in
  bursts** (from the log lines `invite_created`): a cap per organization through
  `limits_of()` ([ADR 0039](0039-limits-as-data-and-api-keys.md)), and one
  pending invite per email.
- **The `invites` table holds more than a few thousand rows of used, revoked or
  expired invites, or someone asks for an invitee's email to be forgotten**:
  delete them after 90 days, as account events, once "Audit recording" keeps the
  history.
- **New people are added to a team right after joining, most of the time** (a
  team membership created within an hour of `invite_accepted` for most joins):
  invites that name a team (design, 10.3).
- **Leads need to invite**: a team action, with the member list opened to them
  or invites by email only, as adding a team member is.
- **Joins to one organization queue behind each other** (a lock wait on the
  organization's row longer than 100 ms in the logs): hash the password before
  the transaction.
- **A later role must invite but not revoke, or promote but not demote**: split
  the action.

## Amended 2026-12-10: the transfer of ownership, built

`POST /t/<slug>/ownership/` (`orgs.members.transfer_ownership`) hands the
organization to another active admin in one transaction, with the locks of the
Decision in their order:

1. the organization's row `FOR UPDATE`, then the caller read again and
   `TRANSFER_OWNERSHIP` checked (`require_again`): the second of two transfers at
   once finds its caller an admin and gets 403;
2. the former owner's pending admin invites revoked (`UPDATE invites`), as a
   demotion revokes a demoted admin's: they were made with a power the person no
   longer has. Their member invites stay pending; the log line counts what was
   revoked;
3. both memberships `FOR UPDATE`, by ascending id. The organization's lock
   already orders changes to people, but deleting an account from the shell
   empties `user_id` without it, so the rows checked are the rows written;
4. the target checked on its locked row: another active admin of this
   organization, otherwise one 400 on `membership_id` for every reason, so the
   answer tells nothing about who else exists;
5. the owner made an admin, then the target made the owner: the partial unique
   index `uq_membership_one_owner` is checked at each statement, and never sees
   two owners; the one transaction never leaves none.

Options weighed: checking the target before revoking the invites (two reads on
the error path, and the invites still taken after the memberships if done the
other way, against this ADR's order); revoking every pending invite of the
former owner (their member invites are a power admins keep). Only another admin
may receive the organization: they already hold every power but the owner's,
so the step is the smallest. A member is made an admin first.

**When to revisit**: an owner who wants to hand over to a member in one step
(requests for it, or transfers following a promotion within minutes in the logs);
a handover the receiver must accept; "Rate limits per person" applying its limit
on organizations one person owns to a transfer.

## Amended 2026-12-10: the invite lifecycle, audited

Creating, revoking and accepting an invite, a role change and the transfer of
ownership each write an audit entry; invites revoked by a demotion or a transfer
get one each, by `system`, with the same request id. Used, revoked and expired
invite rows are still kept until the organization is deleted (their retention is
ticket 61's); the record of who invited whom is now the audit log ([ADR 0044](0044-audit-log.md)).

## Amended 2026-12-14: the owner invitation

An invite may give the role owner, made by no one, only by the operator for a new
organization's first owner ([ADR 0049](0049-closed-signup-and-operator-created-organizations.md)).
It works as any invite: the same token, claim and join, the same 400 for every bad
token; joining by it makes the owner, with no inviter. At most one is pending per
organization (`uq_invite_one_pending_owner`). Members never list or revoke one: the
list and the revocation read admin and member invites only, so its id answers 404.
`create_invite` still refuses owner (`OwnerRoleFixed`). `claim()` answers the
invalid-invite 400 for an organization dropped while it waited for the lock.

## Amended 2026-12-14: invites by email

When Pulse sends mail, the token is no longer handed over: the mail task makes it
and mails it to the invited address, the create answer's `token` is null, and
`mail_status` says where the mail is; a resend mails a new one
([ADR 0050](0050-mail-that-carries-a-token.md), "Amended 2026-12-14"). With mail
off, everything above holds unchanged.

## Amended 2026-12-26: people who leave

"The others then answer 409 as for an active member" held while no membership could
end. Now one can, and an invite still pending to a person's email would let them back
in, with its role. The end of a membership revokes them, with those the person made
([ADR 0014](0014-ownership.md), amended 2026-12-26).

Noted 2026-12-28: `memberships.invited_by` was left to Python's `SET_NULL` "while
memberships cannot be removed". They can end now, and the choice stands: an ended
membership keeps its row and its inviter, and neither its end nor a deactivation deletes
an account. The one code path that deletes accounts with SQL, the undo of a restored
organization (`backup/backup.py`), deletes that organization's memberships first and
spares every account that still has one, ended ones included.
