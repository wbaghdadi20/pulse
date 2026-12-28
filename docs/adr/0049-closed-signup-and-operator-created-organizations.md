# 49. Closed sign-up: the operator creates each organization and invites its first owner

- Status: accepted. D2 to D6 and D8 built 2026-12-14 ("Operators create
  organizations with an invited owner"); D1 and D7, the registration mode, built
  2026-12-14 ("Sign-up closed by default"). Registration closed by default is the
  owner's decision, 2026-12-10; leaving `open` to each installation's operator,
  production included, is the owner's decision, 2026-12-14 (D1). The rest is
  engineering, each choice with its options below.
- Builds on: [ADR 0002](0002-layering.md) (services hold the rules),
  [ADR 0003](0003-database-enforced-rules.md), [ADR 0026](0026-schema-per-tenant.md),
  [ADR 0032](0032-settings-checks-at-start.md) (settings checked at start),
  [ADR 0040](0040-invites-without-email.md) (invites), [ADR 0041](0041-releases-that-stay-compatible.md),
  [ADR 0044](0044-audit-log.md) (audit and operator log). Amends ADRs 0033, 0035,
  0040 and 0044.

## Context

Anyone who reaches `POST /signup` creates an account, an organization and a
Postgres schema; only the auth rate limit (5 a minute per address) bounds it. Pulse
runs for acksession's customers, each onboarded by acksession: the owner decided
that registration is closed. The operator creates each customer organization and
invites its first owner; owners and admins invite everyone else
([ADR 0040](0040-invites-without-email.md)).

Example: acksession signs Globex. The operator runs
`make create-organization SLUG=globex NAME="Globex" OWNER=carol@globex.test`,
which prints an invitation token, and hands it to Carol. Carol signs up with it and
her own password and is Globex's owner. If Carol loses the token, the operator
runs `make resend-owner-invite SLUG=globex`. If the deal falls through before
Carol joins, `make drop-unclaimed-organization SLUG=globex CONFIRM=yes` removes
Globex.

## Options

### D1. The registration mode

| Option | Gives | Costs |
| --- | --- | --- |
| **`PULSE_SIGNUP` = `closed` (default) or `open`, the operator's choice wherever Pulse runs; any other value refused at start (pulse.E024)** (chosen) | closed unless the operator writes `open`; whether an installation runs public registration is the installation's decision, not Pulse's; development and tests keep the one-request organization | an operator can open registration with no email verification, no captcha and no limit on new organizations: the auth rate limit (5 a minute per address) is the only bound |
| `closed` (default) or `open`, `open` refused at start unless `DJANGO_DEBUG=true` | production cannot open registration by mistake | Pulse decides for every installation; public registration needs a code change |
| Remove plain sign-up | one path | a 90-day deprecation ([ADR 0041](0041-releases-that-stay-compatible.md)), every test and the release drill rewritten at once |

The owner's decision, 2026-12-14: the first row. Whether an installation runs
public registration is its operator's policy, not Pulse's, so the setting lets them
choose. The safe value is the default and the only
one in both `.env` templates, and README and SECURITY.md say what `open` costs. An
installation that must never open it can be held to that by refusing `open` without
`DJANGO_DEBUG` at start: one more settings check.

### D2. How the first owner is represented

| Option | Gives | Costs |
| --- | --- | --- |
| **A row of `invites` with role `owner`** (chosen) | one token flow, one claim and join path, the one 400 for every bad token | a migration: `ck_invite_role` widened to the three roles, and `uq_invite_one_pending_owner`, at most one pending owner invitation per organization |
| A separate owner-invitation table | nothing the invites table lacks | a second registration path to secure and test |
| The operator sets a password | one step for the owner | the operator knows it |

`INVITE_ROLES` keeps meaning what a member may invite (admin, member). Members never
list or revoke an owner invitation: `pending_invites` and `revoke_invite` filter on
`INVITE_ROLES`, so its id answers 404 there. An expired, unrevoked owner invitation
still holds the unique index: a resend revokes it first.

### D3. Where the operator's services live

| Option | Gives | Costs |
| --- | --- | --- |
| **A module of its own, `orgs/onboarding.py`, in public, no HTTP; the management commands call it** (chosen) | the rules in a service ([ADR 0002](0002-layering.md)); `orgs/services.py` keeps no import of `orgs.invites` | one more module |
| `orgs/services.py` | one module | it would import `orgs.invites`, which imports `accounts`: an import cycle with `accounts.services` |
| The commands themselves | no module | rules outside services |

### D4. What the organization's own audit log shows of the operator's acts

| Option | Gives | Costs |
| --- | --- | --- |
| **Entries by `system`: `organization.created` and `invite.created` at creation, `invite.revoked` and `invite.created` at a resend** (chosen) | the owner's log starts where a signed-up organization's does; the operator's name stays in the operator log (operators are not members) | `system` here means "the operator" |
| None | nothing to explain | the owner never sees how the organization began |
| A new actor role `operator` | a precise label | `ck_audit_event_actor_role` changed in every tenant schema, in two releases, for a label |

The operator log carries no email and no token ([ADR 0044](0044-audit-log.md), D6):
`organization.created` {name, slug}, `owner_invite.issued` {invite_id, expires_at,
revoked_invite_id on a resend}, `organization.dropped_unclaimed` {name, slug,
public_id}.

### D5. Undoing an organization nobody joined

The ticket's undo goes through organization deletion and the purge worker, neither
built yet.

| Option | Gives | Costs |
| --- | --- | --- |
| **A narrow drop now, for an organization with no membership row and no used invite** (chosen) | the undo works today; nothing anyone used is ever touched | a second deletion path, which deletion and the purge may fold in later |
| Wait for deletion and the purge | one path | no undo for weeks |
| Mark it and let the purge remove it | one deletion path | needs the states deletion adds |

The drop takes the organization's row lock, refuses if anyone has or had a
membership or used an invite, then drops the schema, its `schema_releases` row and
the organization's row in one transaction. A membership's foreign key is checked at
each statement, so a membership that got there makes the DELETE fail in the
service, not at COMMIT. The schema goes through the purge's `orgs.purge.drop_schema`
(ADR 0059, Part 4): `org_<id>` of its own id, `ORGANIZATION_LOCK` tried, refused
while `migrate_all` migrates it, and no tenant table in `public`. A schema already
missing (dropped by hand, or a restore that never made it) does not stop the drop:
the row, its invites and its release row still go, so the slug is free again.
Without `--confirm` it only says what it would drop.

### D6. The slug of a dropped organization

Free at once. [ADR 0033](0033-organization-identity-and-slug-lifecycle.md) holds
slugs because systems outside Pulse remember them; an organization nobody joined has
no destinations, keys, monitors or members, so nothing outside remembered it. Each
API process still routes the slug from its cache for up to 5 minutes: the command
says to wait 5 minutes before creating it again under the same slug.

### D7. The answer of a closed `POST /signup`

403 `signup_closed` for any body that is not a dict with the key `invite_token`,
after the auth rate limit (429) and before the body is validated: a closed endpoint
does not explain its fields. `accounts.services.signup()` refuses too, so no caller
of the service bypasses the mode.

### D8. What the create command prints

The public id (never the integer id, [ADR 0033](0033-organization-identity-and-slug-lifecycle.md)),
the owner's email and the invitation's validity, then the token alone on the last
line, where the CI image smoke and the release drill read it. The token is never
logged, never in the operator log or the audit log. Sending it by email is ticket
56's: while mail is off the command keeps printing it.

> Replaced on 2026-12-14 by [ADR 0050](0050-mail-that-carries-a-token.md) wherever mail is on: Pulse
> mails the token and the command does not print it.

## Decision

D1 to D8 as chosen above. The commands are operator acts outside any organization,
authorized by shell access to the api container, as `issue_recovery_proof` and
`end_sessions` are; no API route reaches `orgs.onboarding`, and no role action is
added.

Concurrency, each held by the organization's row lock and tested on two
connections (`tests/orgs/test_onboarding_race.py`):

| At the same moment | Outcome |
| --- | --- |
| The owner accepts, the operator drops | The drop first: the acceptance finds no organization and answers the invalid-invite 400. The acceptance first: the drop is refused |
| The owner accepts, the operator resends | The resend first: the old token is refused, the new one works. The acceptance first: the resend is refused |
| Two resends | They take turns; one owner invitation stays pending |
| `migrate_all` migrates it, the operator drops | The drop is refused at once ("Organizations are busy: run it again."), nothing changed. The drop first: `migrate_all`, once it holds the organization's lock, finds its row gone and skips it ("not migrated: dropped meanwhile") |

## Consequences

- An organization exists with no owner until its invitation is accepted (an
  amendment of [ADR 0035](0035-roles-in-two-scopes.md)).
- The operator carries the token to the owner until invitations are sent by email
  (ticket 56).
- The owned-organizations limit of one person (ticket 59) is not checked when an
  owner invitation is accepted; ticket 59 adds it in `orgs.invites.join` for the
  owner role.
- After a drop, an API process may route the slug to the dropped schema for up to
  5 minutes: its status page answers 500, a logged-in person 404.
- A full restore brings owner invitations back as the dump had them: one revoked
  by a resend after the dump works again. No owner sees it, so docs/RESTORE.md (A7)
  has the operator resend the owner invitation of every organization nobody has
  joined yet.
- `PULSE_SIGNUP=open` on a host on the internet is public registration with no
  email verification: anyone creates accounts, organizations and schemas, bounded
  only by the auth rate limit. docs/CONFIGURATION.md and SECURITY.md say so.
- The CI image smoke and the release drill create their organizations with
  `create_organization` and sign up with the printed token. The drill decides by
  the answer (403 `signup_closed`), not by the version, so a previous release with
  open sign-up is signed up as before.

## When to revisit

- An installation sets `PULSE_SIGNUP=open` outside development, or acksession
  wants prospects to try Pulse without an operator: email verification, a captcha
  and a limit on new organizations first, in a new ADR.
- Organization deletion and the purge worker (tickets 45 and 48) are built: fold the
  drop of an unclaimed organization into them.
- Limits or private-target grants are set before handover (tickets 58 and 54): the
  drop must remove or refuse their rows, which it does not know yet.
- Operators create more than a handful of organizations a week: an operator API or
  a back office instead of shell commands.
