# 13. Email accounts, a signed token per request, and no Django admin

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas")
  and 2026-11-27 (Rotating sessions)
- Date: 2026-11-12 (D8)

## Context

Until D8 anyone who could reach the API could create, change and delete every
monitor. Monitors need an owner, so callers need an identity: an account, a way
to log in, and something to send with each request.

## Options for the credential

1. **Django sessions and a cookie.** Built in and revocable. A cookie is sent by
   the browser on its own, so it needs CSRF protection, and API clients have to
   keep a cookie jar.
2. **DRF `TokenAuthentication`.** A random token stored in a table. Revocable, one
   query per request, no expiry unless added.
3. **`djangorestframework-simplejwt`.** JWTs with refresh tokens, rotation and a
   blacklist. More than is needed here, and the mechanics are hidden.
4. **A JWT made with PyJWT and a small DRF authentication class** (chosen). About
   forty lines, every one of them visible: `accounts/tokens.py` and
   `accounts/authentication.py`.

## Options for the user model

1. **Django's built-in `User`.** Logs in by username and carries staff, superuser,
   group and permission fields that nothing here uses.
2. **A custom model on `AbstractBaseUser`** (chosen): `email`, the password hash,
   `created_at`. Django cannot switch user models after the first migration, so
   this meant recreating the development database.

## Decision

- `accounts.User`: unique lowercase `email` (`uq_user_email`, and
  `ck_user_email_lowercase` so the database refuses any other case), the hash in
  `password_hash`, `created_at`.
- Hashing and checking are Django's: `PASSWORD_HASHERS` is argon2id only, signup
  runs `AUTH_PASSWORD_VALIDATORS`, and login calls `authenticate()`, which hashes a
  password even when the email is unknown. Both failures give one 401.
- A token is a JWT with `sub` (user id), `iat` and `exp`, signed with HS256 and
  `PULSE_JWT_SECRET`, valid `PULSE_JWT_TTL_SECONDS` (default 3600). Verification
  names the algorithm and requires `exp` and `sub`: a token cannot choose how it
  is checked.

  > Replaced on 2026-11-27 by [ADR 0030](0030-sessions.md): `PULSE_JWT_TTL_SECONDS`
  > defaults to 900, and the token also names its session (`sid`), its login and how it was
  > obtained.
- `PULSE_JWT_SECRET` is its own variable, not `DJANGO_SECRET_KEY`, and a startup
  check refuses one shorter than 32 characters.
- `IsAuthenticated` and `JWTAuthentication` are DRF's defaults. A view is public
  only by subclassing `core.views.PublicAPIView`. The authentication class sets
  `WWW-Authenticate: Bearer`; without it DRF answers 403 instead of 401.
- The user is loaded on every request, so a token whose account was deleted stops
  working at once.

## The Django admin is removed

`django.contrib.admin`, `sessions` and `messages`, and their middleware, are gone.

- **Why:** no model was registered in it. Its login form is a second way in, with
  cookies and sessions, that the token check and the rate limit (ADR 0016) do not
  cover. Without it the user model needs no staff or permission fields.
- **What it costs:** no web UI for looking at rows. `manage.py shell` and `psql`
  remain.
- **To bring it back**, none of which needs a database reset:
  1. On `User`: add `PermissionsMixin`, `is_staff` and `is_active`; add
     `create_superuser` to `UserManager`; make the migration.
  2. In settings: put `django.contrib.admin`, `sessions` and `messages` back in
     `INSTALLED_APPS`, `SessionMiddleware`, `AuthenticationMiddleware` and
     `MessageMiddleware` back in `MIDDLEWARE`, and the messages context processor
     in `TEMPLATES`.
  3. Add `path("admin/", admin.site.urls)` and register the models, with a
     `UserAdmin` written for this user model.
  4. Protect its login separately: it is not a DRF view, so no throttle applies.
     Rate limit it in middleware or with `django-axes`, or keep `/admin/` off the
     public network.

## Consequences

- A token cannot be revoked before it expires: there is no logout, and changing a
  password does not end existing tokens. The lifetime is the exposure, which is
  why it is bounded at one day by a startup check.
- Rotating `PULSE_JWT_SECRET` logs everyone out.

  > Neither holds since 2026-11-27 ([ADR 0030](0030-sessions.md)): an ended session's token
  > is refused at its next request, and `make end-sessions` logs everyone out.
- One query per request loads the user. Query-count tests include it.
- `/signup` answers 409 for a registered email, which reveals who has an account.
  Hiding that needs email verification. Not built, and neither is password reset.

  > Password reset was built on 2026-12-14 ([ADR 0050](0050-mail-that-carries-a-token.md)).
- Every endpoint added later is closed until someone makes it public on purpose.
  `tests/accounts/test_authentication.py` holds the list of public routes.

## Amended 2026-11-20 (Tenancy, "Organizations and their schemas")

Signup also takes `organization_name` and `slug`, and creates the account, the
organization with its schema, and the account's owner membership in one
transaction ([ADR 0026](0026-schema-per-tenant.md)); a taken slug is a 409 like a
taken email. Inside `/t/<slug>/`, `JWTAuthentication` loads the token's user
together with their active membership there, still one query, and a valid token
that is not a member gets 404 (`orgs.permissions.IsMember`).

When to revisit: only if [ADR 0026](0026-schema-per-tenant.md) is reopened; this amendment makes no choice of its own.

## Amended 2026-11-27 (Rotating sessions)

Login opens a session and answers an access token of 15 minutes and a refresh
token ([ADR 0030](0030-sessions.md)). The token's claims are `sub`, `sid`,
`auth_time`, `via`, `iat` and `exp`, all required: one without `sid` is refused.
`PULSE_JWT_TTL_SECONDS` defaults to 900, still 60 to 86,400. The query that loads
the user also checks the token's session, so of the consequences above, "a token
cannot be revoked" no longer holds: an ended session's token answers 401 from its
next request, and the exposure of a stolen access token is 15 minutes by default,
at most a day. Rotating `PULSE_JWT_SECRET` no longer logs everyone out: refresh
tokens are not signed with it; `make end-sessions` does. `request.auth` is an
`Access`, the token's claims and inside `/t/<slug>/` the membership;
`current_membership` moved to `orgs.permissions`.

When to revisit: only if [ADR 0030](0030-sessions.md) is reopened; this amendment
makes no choice of its own.
