# Fixtures and helpers

In `tests/conftest.py` unless named otherwise. Read a fixture's docstring there before relying on it.

## People and clients

| Name | What |
|---|---|
| `user`, `membership` | The default owner of acme and their membership |
| `api`, `anon` | A client logged in as `user`, and one with no token; paths without `/t/` go to `/t/acme/...` |
| `client_for(user, slug, factor=)`, `token_for(user, now=, factor=)` | A client for another person or organization; a token of a session opened directly. `factor`: `"proven"` (default: a second factor, proven with a recent code), `"enrolled"` (the account has one, the session has not proven it) or `"none"` |
| `enrol(user)`, `totp(steps=, now=)`, `MFA_SECRET` | A confirmed second factor with the test secret; the code its app shows now, or `steps` steps of 30 s away (ADR 0056). Where the exact step matters, one `now` for the code and for `mfa.database_clock` |
| `membership_of(user, org=None, role=None)` | Gets or creates; the first in an organization is its owner |
| `alice` (owner), `bob` (admin), `carol` (member) | `tests/orgs/conftest.py`: accounts with a password in acme |
| `person(email, role)`, `logged_in(membership, minutes_since_login=0)` | `tests/orgs/conftest.py`: more people; a login more than 5 minutes old is not a recent password |
| `logged` | `tests/core/conftest.py`: the JSON log lines the test produced |

## Rows, checks, tasks

| Name | What |
|---|---|
| `monitor`, `create_monitor(contact="default", **fields)` | A monitor without the services' checks; `contact=None` for none, `team=` to put it in one |
| `team`, `create_team(name=..., people={membership: TeamRole.LEAD})` | A team with people in their roles |
| `fake_check` | Replaces `monitors.services.probe`: `fake_check(ok=False)`, `fake_check(error_type="dns")`, `fake_check(status_code=503)`; `.calls` |
| `published` | Records each Celery message instead of sending it; `.task`, `.args`, `.schema`, `.options` |
| `as_the_worker(task, schema, *args)` | Runs one message as the worker does, header included |
| `mark_deleted(org)`, `mark_restored(org)` | The organization's row as a deletion leaves it (`deleted_at`, `purge_after` from `PULSE_GRACE_DAYS`, the reason), or cleared again, without the services' checks or records; in the test's transaction. Through the API: `tests/orgs/test_organization_restore.py`'s `deleted_by` |
| `mark_past_grace(org)` | Deleted, its `purge_after` already passed: what ticket 48 purges, and what can no longer be restored |
| `mark_purged(org, released=False)` | The row as the purge leaves it (cleared, `purged_at`, a 90-day `slug_held_until`, an operator's longer hold kept), its schema left in place; `released=True`, as the slug's release then leaves it (`slug` null) |
| `one_clock_minute` | Every request, wrong keys included, lands in the same rate-limit window: any test that expects a 429 needs it, or a fixed `counts_clock` or `attempts_clock` where the limit reads one |
| `open_signup` | `PULSE_SIGNUP=open`: `POST /signup` without an invitation creates an organization again (closed by default, 403 `signup_closed`) |
| `create_api_key(role="admin", team=None, **fields)`, `client_with_key(secret, slug="acme")` | A saved key and its secret, without the services' checks, created by the default owner unless `created_by=` names one; a client that sends it as Bearer |

## Database state

| Name | What |
|---|---|
| `schema_of("acme")` | A schema name; never write `org_<n>` |
| `committed` | No test transaction, acme only; acme's tables emptied around it; a row left in or removed from public fails the test |
| `template_being_migrated` | Holds the template's lock in another thread; signup gives up after 200 ms here |
| `schemas_migrated` | The schemas `migrate_all` migrated, in order |
| `template_ahead` | The template holds a migration record of a newer release, as during a release or after a rollback; gone with the test's transaction |
| `contact_problems()`, `team_member_problems()`, `api_key_creator_problems()`, `owner_problems()` | Cross-schema references and the one-owner rule over every organization; assert `== []` |
| `use_public()` | Moves the connection to public for the rest of the test |

Hypothesis profiles: `dev` by default, `ci` (more examples, no deadline) with `HYPOTHESIS_PROFILE=ci`.
