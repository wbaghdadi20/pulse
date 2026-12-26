# Errors, statuses and the order of answers

## Which error

Raise a subclass of a `core.errors` class from the app's `errors.py`; `core/exception_handler.py` maps it.

| Situation | Raise (example) | Answer |
|---|---|---|
| The row whose id is in the URL is missing | `NotFoundError` (`MonitorNotFound`) | 404, the same body as an id that never existed |
| A row named in the body is missing | `InvalidInputError(msg, field)` (`UnknownTeam("team_id")`) | 400 on that field |
| An email that is no active member's | `NoActiveMemberWithEmail` | 400 on `email`, one answer for unknown, another organization's and an ended membership |
| A unique or exclusion constraint | `ConflictError` (`MonitorNameTaken`) | 409 |
| A check constraint over fields the client sent | `InvalidInputError` (`TimeoutNotBelowInterval`) | 400 on the field, not 409 (ADR 0003 amendment) |
| A row that still has dependents | `ConflictError` (`TeamHasMonitors`), with their ids where the client must find them (`TagInUse`: `code`, `routes`) | 409 |
| A change the client must confirm | `ConflictError(msg, code=..., **values)` (`OpenIncidents`, `DestinationInUse`: `count`, `routes`, `fallback_routes`, `uncovered_monitors`), lifted by `?confirm=true` | 409 `{detail, code, ...}`; without `code`, `{detail}` only |
| A rule a client acts on by its name | `ConflictError(msg, code=...)` (`MfaRequiredForRole`) | 409 `{detail, code}`; list the operation in `CODED_CONFLICTS` of `tests/core/test_openapi.py` |
| The role refuses | `policy.require` raises `RoleNotAllowed`, or `KeyNotAllowed` for an API key and an action in `KEY_NEVER` | 403 `{detail, code}`; codes: `role_not_allowed`, `key_not_allowed`, `mfa_required`, `mfa_enrollment_required` (an owner or admin from an unproven session, after the role's check; the schema hook `core.openapi.factor_refusals` documents them wherever `role_not_allowed` is), `reauth_required`, `invalid_password`, `invalid_mfa_code`, `signup_closed` |
| An organization limit is reached | `orgs.limits.require_below` raises `LimitReached` | 409 `{detail, code: limit_reached, limit, value}` |
| A lock wait gave up, the template is behind the code | `UnavailableError` (`OrganizationsBusy`, `TemplateNotReady`) | 503 + `Retry-After`; never a 500 |

The handler maps to 400, 401, 403, 404, 409, 429 and 503 (ADR 0002, amended 2026-12-07); 403 and 429 came later
(ADRs 0016, 0030, 0035). The handler is the truth. A non-member never gets a 403: that is the unknown slug's 404 (`IsMember`).

## The order of answers

Published in `config/api_description.py`; held by `tests/orgs/test_response_contract.py` and
`tests/orgs/test_route_actions.py`.

1. Unknown slug, or a deleted organization's: 404 (the middleware, before DRF, on a cache miss). Under a cached
   slug a deleted organization is told by the membership join, the key's `serving()` and the status page's marker;
   any 401, 405 or 429 there becomes this 404 in `core/exception_handler.py` (`BEFORE_THE_ORGANIZATION`, ADR 0061).
   A new answer given before the membership is read joins that set. Outside `/t/<slug>/`, restoring a deleted
   organization (`POST /me/organizations/<slug>/restore`) answers this same 404 to everyone the action refuses, for
   any slug that is not theirs to restore; then the owner's factor's 403, then `reauth_required`, all from the service.
2. `GET /t/<slug>/status`: 200 without a token.
3. No, invalid or expired token, or an API key that is another organization's, revoked, expired or mistyped: 401,
   identical to a bad token's.
4. Valid token, not a member: 404, identical to 1 (status, body, headers).
5. Inside: 404 for the object in the URL, then 400 for the body, then the role's 403.

Where a later answer would tell the caller about the organization's people, the 403 comes first:

- The member list, invites, promote/demote, ownership transfer, deleting the organization, API keys,
  destinations, alert routes and deliveries: decided in `permission_classes`, before the id or body is read.
- `POST /teams/<id>/members/`: 404 team, 400 body form, 403, 400 for an email that is no active member's, 409
  already in the team. Whether an email belongs to a member is only for those allowed to add.

DRF runs authentication, then permissions, then throttles: a person's non-member 404 is not rate-limited. An API key is
counted when it is authenticated: its 429, which names `limit`, comes before any other answer, refused requests included.

A route's own count (an invite's resends) is the service's: a limit in `orgs/limits.py` (`LimitName`), counted with
`core.ratelimit.fixed_window` inside `fail_closed()` (503 when Redis cannot count) after the 404 and 403s, so a refused
caller spends nothing; over it, `TooManyAttemptsError(retry_after, limit=<name>)`. Its schema answer is
`openapi.tenant_throttled("<what the route counts>", <example name>={...})` (`orgs/openapi.py` `invites_resend`).
