"""The OpenAPI schema's description (SPECTACULAR_SETTINGS["DESCRIPTION"]): what holds
for every endpoint, written once. Markdown, shown at the top of /docs and /redoc."""

API_DESCRIPTION = """
Pulse is an uptime monitor. It calls your websites on a schedule, opens an incident
when one stops answering, sends alerts and publishes a status page.

## Organizations and URLs

Each organization has a slug, its short name in every URL: Acme's is `acme`. What
belongs to an organization is under `/t/<slug>/`: `/t/acme/monitors/`. What is about
you or about Pulse itself is at the root: `/signup`, `/login`, `/token/refresh`,
`/reauth`, `/logout`, `/me/sessions`, `/me/activity`, `/me/organizations`, `/health`,
`/ready`.

Every `/t/<slug>/` URL answers in this order:

1. A slug that does not exist: `404`, for everyone, with a token or without.
2. The status API, `GET /t/<slug>/status`: `200`, no token needed.
3. Any other endpoint without a token, or with an invalid or expired one: `401`.
4. A valid token of someone who is not a member of the organization: `404`.
5. A role that does not allow the action: `403` `role_not_allowed` (_Roles_).

The 404s of rows 1 and 4 are the same answer, status, body and headers: an
organization you are not in cannot be told from one that does not exist. Inside an
organization, a monitor your role does not let you see answers the same `404` as
an id that was never used.

## Roles

Each member of an organization has one role there, read afresh on every request:
`GET /me/organizations` and `GET /t/<slug>/` say which.

- `owner`: one per organization, at first the person who created it. Everything.
- `admin`: sees, changes, checks and deletes every monitor, unassigned ones
  included, and changes the organization's `status_origins`.
- `member`: sees, changes, checks and deletes the monitors assigned to them;
  every other monitor answers `404`.

A new monitor is assigned to whoever creates it. An action your role does not
allow answers `403`
`{"detail": "Your role in this organization does not allow this.", "code": "role_not_allowed"}`,
after rows 1 to 4 above and before the body is read or a recent password is asked
for: confirming your password would not change it.

## Logging in

1. `POST /signup` creates your account and your organization, with you as its owner.
2. `POST /login` with the same email and password opens a session and answers an
   `access_token`, valid for `expires_in` seconds (15 minutes unless the server is
   set otherwise), and a `refresh_token`.
3. Send the access token on every other call: `Authorization: Bearer <access_token>`.
4. Before it expires, `POST /token/refresh` with the refresh token answers new ones.
   Each refresh token works once: keep the newest, and refresh one at a time. One
   sent again ends the session, as a stolen copy would.
5. A session ends 30 days after its login, however often it is refreshed: then log
   in again.
6. `POST /logout` ends it sooner. `GET /me/sessions` lists your sessions, and
   `DELETE /me/sessions/<id>` ends one, for example a lost device's. You have at
   most 10: an 11th login ends the one unused longest. `GET /me/activity` lists
   what happened to your account: logins, wrong passwords, logouts.
7. Some actions need your password typed in the last 5 minutes, such as
   `POST /logout/all`. Within 5 minutes of a login or of a `POST /reauth` they
   work; after that, or with a token from a refresh, they answer
   `403` `{"detail": "Confirm your password.", "code": "reauth_required"}`. Then
   `POST /reauth` with your password answers an access token that allows them for
   5 minutes, and you send the action again with it.

On `/docs`: press **Authorize**, paste the `access_token` alone (without
`Bearer`), and the calls you try from here send it. The page forgets it on reload.

## Requests

Request bodies are JSON, sent with `Content-Type: application/json`. Write URLs as
they are here: `/t/acme/monitors/` ends with a slash, `/t/acme/status` does not. A
URL missing its slash answers a redirect, which loses the body of a `POST`.

## Errors

Every error answer is JSON:

- `400`: one list of messages per field that was refused, all of them at once:
  `{"interval_s": ["Ensure this value is less than or equal to 86400."]}`. A body
  that is not JSON at all is the one 400 in the other shape:
  `{"detail": "JSON parse error - Expecting value: line 1 column 1 (char 0)"}`.
- A `403` has a `code` a client can act on: `role_not_allowed` (your role here may
  not do this), `reauth_required` (confirm your password with `POST /reauth`) or
  `invalid_password`.
- Every other error: `{"detail": "<message>"}`.

Each operation lists the errors it can answer. Three can come from any of them and
are written only here:

- `405` `{"detail": "Method \\"PUT\\" not allowed."}`, with the methods allowed in
  `Allow`.
- `415` `{"detail": "Unsupported media type \\"text/plain\\" in request."}`: a body
  of a type Pulse does not read.
- `500` `{"detail": "Server error."}`: a fault in Pulse. The details are in Pulse's
  log only, under the answer's `X-Request-ID`.

## Rate limits

Per client address and per clock minute: 60 requests on the API, and 5 on `/login`,
`/reauth` and `/signup` together, counted apart. And for wrong passwords: after 10 in
a minute on `/login` for one email, from any address, or on `/reauth` for one
session, even the right one waits for the next minute. These are the defaults; a
server may set others. Over a limit the answer is `429`
`{"detail": "Request was throttled. Expected available in 42 seconds."}`, with
`Retry-After` in seconds. `/health`, `/ready` and the status API are not limited.

## Request ids

Every answer carries `X-Request-ID`, a random id that Pulse also writes on each log
line of that request. Quote it when you report a problem.

## Not described here

- `/t/<slug>/status/live`: the status page as HTML, for a browser.
- `OPTIONS /t/<slug>/status`: a browser's CORS preflight; it answers `204`.
- `HEAD` on every `GET` endpoint, and `OPTIONS` elsewhere: as HTTP defines them.
- These docs: `/schema` (this schema, YAML; `?format=json` for JSON), `/docs`
  (Swagger UI) and `/redoc` (ReDoc). They need no token and count against the rate
  limit.
"""
