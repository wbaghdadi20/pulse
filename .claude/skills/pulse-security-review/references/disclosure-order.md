# What an answer reveals, and the order of errors

An error answers a question the caller may not be allowed to ask; the order of the checks decides what each caller
learns. The orders themselves are in `pulse-django` errors-and-statuses.md (sources: SECURITY.md 2 "The response
contract", ADR 0036 amended 2026-12-03). This file is what to check against them.

## Outside an organization

A non-member's 404 and an unknown slug's must not differ in status, body or headers: `core/exception_handler.py` drops
DRF's `Allow` on every 404, and the tenant middleware sits inside every middleware that adds headers except `DeprecationMiddleware`, which adds them only
below 400 (`tests/core/test_deprecation.py`). Accepted: that a
slug exists can be learnt (its status page, the 401, the slash redirect, timing); slugs are not secret.

A deleted organization answers as an unknown slug too, under a cached slug: the membership join, the key's
`serving()`, the status page's marker, and `BEFORE_THE_ORGANIZATION` in `core/exception_handler.py` for every answer
given before the membership is read (401, 405, 429; ADR 0061). Its restore route (`/me/organizations/<slug>/restore`)
answers one 404 to every caller but its owner, who alone then hears the factor's or the password's 403.

**Look for**: a middleware or decorator that answers before the tenant middleware, or adds a header to one 404 only;
a view raising `Http404` with its own message; a 403 for non-members, which confirms the organization exists; a new
answer given before the membership is read that is not in `BEFORE_THE_ORGANIZATION`.

## Inside an organization

404, then 400, then 403 is safe because every member reads every monitor and team (ADR 0036); on the member list, invites, API keys, destinations and the delivery log the 403 comes first: the 404 and 400 tell a member
nothing reading would not. A refused change confirms, inside the organization only, that a monitor exists: accepted.
An API key reads people only as membership ids, `email` null and in id order (`shown_email`, which needs the request in
the serializer context); accepted: a lead or admin key can test an email by naming it as a contact.

Where a later check would reveal the organization's people, the 403 comes first. Putting someone in a team checks the
role before the email is looked up (`teams.services.add_team_member` calls `policy.require` before
`members.active_member_with_email`; `tests/teams/test_team_members.py`), so only those allowed to add can tell "no
active member has this email" from a success. Setting a monitor's contact by email or id does the same
(`monitors.services.set_contact`, and `create_monitor` with `contact_id`; `tests/monitors/test_monitor_contact.py`).
An answer that shows a person's email counts too: a lead whose organization role is member names someone else by
email only, since by id the 200 would read the member list to them (`NAME_CONTACT_BY_ID`, ADR 0036 amendment
2026-12-10).
A transfer of ownership answers one 400 for every wrong target (`orgs.members.transfer_ownership`).

Accepted (SECURITY.md "What is still open"): a monitor's URL is judged before the role, so a member whose role
refuses can still learn from the 400 that an internal name resolves.

## People, invites, tokens (ADR 0040)

- Making an invite answers the same, headers included, whether or not the email has an account; a 409 only for an
  active member of this organization, whom the inviter can list anyway.
- An unknown, used, revoked, expired or other-email token gets one 400, the same bytes, at sign-up and at accept.
- The member list and pending invites answer `Cache-Control: no-store`.
- Accepted: Where sign-up is open, `/signup` answers 409 for a registered email and for a taken slug (no email verification). Closed (the default), it answers 403 `signup_closed` without an invitation; a working invitation still gets the email's 409.
- Tokens (access, refresh, invite) are never in logs, errors, lists or a URL's path or query (a mailed link carries its token in the fragment); invite and refresh tokens are kept as
  sha256 only. Logs name an organization by public id and slug, monitors by id, never a member's email.

## For any new or changed endpoint, write down

1. Each answer it can give (status, body shape, headers), in the order the code checks them.
2. For each answer, which caller can get it: anonymous, another organization's member, a member in no team, the role
   that may act.
3. Whether any answer lets a caller learn about a person (an email, a membership, a role, a team) their role cannot
   already read. If one does, the role check comes before that lookup, and a test holds the order.
4. Whether two answers that must be the same differ in headers, body or timing on a path an attacker controls.

Breaking one of these is a vulnerability when a caller learns about another organization, or about people their role
cannot read; otherwise an architectural concern citing ADR 0036.
