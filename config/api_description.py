"""The OpenAPI schema's description (SPECTACULAR_SETTINGS["DESCRIPTION"]): what holds
for every endpoint, written once. Markdown, shown at the top of /docs."""

API_DESCRIPTION = """
Pulse is an uptime monitor. It calls your websites on a schedule, opens an incident
when one stops answering, sends alerts and publishes a status page.

## Organizations and URLs

Each organization has a slug, its short name in every URL: Acme's is `acme`. What
belongs to an organization is under `/t/<slug>/`: `/t/acme/monitors/`. What is about
you or about Pulse itself is at the root: `/signup`, `/login`, `/token/refresh`,
`/reauth`, `/logout`, `/me/sessions`, `/me/activity`, `/me/organizations`,
`/invites/accept`, `/health`, `/ready`, `/ready/pipeline`.

Every `/t/<slug>/` URL answers in this order:

1. A slug that does not exist: `404`, for everyone, with a token or without.
2. The status API, `GET /t/<slug>/status`: `200`, no token needed.
3. Any other endpoint without a token, or with an invalid or expired one: `401`.
   An API key of another organization, or one that is revoked, expired or
   mistyped, answers the same `401`.
4. A valid token of someone who is not a member of the organization: `404`.

The 404s of rows 1 and 4 are the same answer, status, body and headers: an
organization you are not in cannot be told from one that does not exist. A
deleted organization answers as a slug that does not exist, every URL, to
everyone: row 1.

Inside an organization every member reads everything: every monitor and every
team. What you may change depends on your role in the organization (`owner`,
`admin` or `member`, in `GET /t/<slug>/`) and on your role in the monitor's team
(`lead` or `member`, in the team's roster). A change your roles do not allow on a
monitor or a team answers `403` `{"detail": "Your role does not allow this.",
"code": "role_not_allowed"}`, after the `404` of a monitor or a team that is not
there and the `400` of an invalid body. The organization's people are the owner's
and admins': its member list, its invites, promoting, demoting and removing. There the
same `403` comes first, before the body or the id is read; that only the owner
removes an admin is known once the id is. Putting someone in a team
names them by email, and whether an email is a member's is theirs and the team's
lead's to learn: the `400` of an email no active member has comes after the
`403`. The organization's API keys and its alert destinations are the owner's and
admins' too, with the same `403` first: a member may not even list them.

An owner or admin changes nothing, and reads none of what only they read, from a
session that has not proven their second factor, in a team they lead too: `403`
`mfa_enrollment_required` while they have none (set one up with `POST /me/mfa`),
`mfa_required` until the session proves it (log in with the code, or
`POST /reauth` with the password and a code). It comes where the role's `403`
would, after it: someone the role refuses is told about the role. On an action
that also needs a recent password, it comes before `reauth_required`. Members and
team leads are never asked; an API key acts without a code.

## Logging in

1. `POST /signup` with an invite's token creates your account in that
   organization; with an account already, `POST /invites/accept` adds you once you
   are logged in. A new organization is made by the operator, who gives its first
   owner an invitation. Without a token, sign-up answers `403` `signup_closed`,
   unless the operator opened it: then it creates your account and your
   organization, with you as its owner.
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
   most 10: an 11th login ends the one unused longest, unless it was used within
   an access token's lifetime and may still be in use (up to 20 sessions).
   `GET /me/activity` lists
   what happened to your account: logins, wrong passwords, logouts.
7. Some actions need your password typed in the last 5 minutes, such as
   `POST /logout/all`. Within 5 minutes of a login or of a `POST /reauth` they
   work; after that, or with a token from a refresh, they answer
   `403` `{"detail": "Confirm your password.", "code": "reauth_required"}`. Then
   `POST /reauth` with your password answers an access token that allows them for
   5 minutes, and you send the action again with it.

On `/docs`: press **Authorize**, paste the `access_token` alone (without
`Bearer`), and the calls you try from here send it. The page forgets it on reload.

## API keys

A script calls an organization's API with an API key instead of a person's token.
The owner and admins make one with `POST /t/<slug>/api-keys/`, for the whole
organization (role `admin` or `member`) or for one team (role `lead` or `member`
there), and it is shown in that answer only. Send it as the access token is sent:
`Authorization: Bearer pulse_key_...`. It works under `/t/<slug>/` only; anywhere
else it is a `401`.

A key may do what a person with its role may, except act on people (the member
list, invites, roles, the people of teams, naming a monitor's contact by id), on
keys, on alert destinations or on ownership, or anything that needs a recent password: those answer `403` `{"detail": "An API key cannot do this.",
"code": "key_not_allowed"}`. Where an answer names people, a team's leads and
roster or a monitor's contact, a key gets each by membership id with `email`
null, in membership id order; a key still names a contact by email. A key works until it is revoked
(`DELETE /t/<slug>/api-keys/<id>/`) or expires; then it answers `401`.

## Requests

Request bodies are JSON in UTF-8, sent with `Content-Type: application/json`. An endpoint
that takes a body answers `415` to a form or multipart one. Write URLs as they are
here: `/t/acme/monitors/` ends with a slash, `/t/acme/status` does not. A URL
missing its slash answers a redirect, which loses the body of a `POST`.

## Errors

Every error answer is JSON:

- `400`: one list of messages per field that was refused, all of them at once:
  `{"interval_s": ["Ensure this value is less than or equal to 86400."]}`. A field
  that takes an object answers an object of the same shape, the messages of a list
  by position:
  `{"expected_status": {"codes": {"1": ["Ensure this value is less than or equal to 599."]}}}`.
  A JSON body that does not parse, is not in UTF-8 or nests more than 100 levels
  deep is the one 400 in the other shape:
  `{"detail": "JSON parse error - Expecting value: line 1 column 1 (char 0)"}`.
- A `403` a client can act on also has a `code`: `reauth_required` (confirm your
  password with `POST /reauth`), `invalid_password`, `role_not_allowed` (your
  roles do not allow this change), `mfa_required` or `mfa_enrollment_required`
  (above), or `key_not_allowed` (no API key may do this; a person may).
- A `409` that says a limit of the organization is reached also has its `code`,
  `limit_reached`, the limit's name and its value: `{"detail": "This organization
  has reached its limit of 50 for max_api_keys.", "code": "limit_reached",
  "limit": "max_api_keys", "value": 50}`.
- Every other error: `{"detail": "<message>"}`.

Each operation lists the errors it can answer. Four can come from any of them and
are written only here:

- `405` `{"detail": "Method \\"PUT\\" not allowed."}`, with the methods allowed in
  `Allow`.
- `413` `{"detail": "The request body is over 64 KiB."}`: on an endpoint that takes a
  body; no valid request comes near.
- `415`
  `{"detail": "Unsupported media type \\"application/x-www-form-urlencoded\\" in request."}`:
  on an endpoint that takes a body, one that is not JSON, such as a form (what
  `curl -d` sends) or multipart.
- `500` `{"detail": "Server error."}`: a fault in Pulse. The details are in Pulse's
  log only, under the answer's `X-Request-ID`.

## Rate limits

Per client address and per clock minute: 60 requests on the API, and 5 on `/login`,
`/reauth` and `/signup` together, counted apart. And for wrong passwords: after 10 in
a minute on `/login` for one email, from any address, or on `/reauth` for one
session, even the right one waits for the next minute. If that keeps you out of
`/login` with no session left, the server's operator can give you a
`recovery_proof`: sent with your email and password, it skips the email's count
once. These are the defaults; a server may set others. Over a limit the answer is
`429`
`{"detail": "Request was throttled. Expected available in 42 seconds."}`, with
`Retry-After` in seconds. `/health`, `/ready`, `/ready/pipeline` and the status API
are not limited.

An API key's requests are counted per key, 120 a minute, and all the keys of an
organization together, 600 a minute, not per address, whatever the answer: a
refused request counts as an accepted one, and a key over a limit gets `429` before
any other answer. Its `429` names the limit reached in `limit`:
`api_key_requests_per_minute` or `organization_requests_per_minute`. After 10 well-formed keys that are no usable key
in a minute from one address, every key from there waits for the next minute.

When Pulse cannot count, because its Redis is down, a request whose limit must hold is
refused: `/login`, `/signup`, `/reauth`, second-factor codes, password resets, sending an
invite again, testing a destination, retrying a delivery, and saving the `url` of a
monitor or a destination answer `503`
`{"detail": "Rate limits cannot be counted right now; try again shortly."}` with
`Retry-After`. The other limits are counted by each of the server's processes alone, so
up to the limit can pass once per process.

## Request ids

Every answer carries `X-Request-ID`, the id Pulse writes on each log line of that
request. Send your own, 1 to 64 characters from `A-Z`, `a-z`, `0-9`, `.`, `_` and
`-`, and Pulse keeps it; anything else, or none, gets a new random id. Quote it
when you report a problem.

## Requests Pulse sends

Every check, scheduled or "check now", has the header `User-Agent: Pulse-UptimeCheck`;
every request to a webhook or Slack destination, `User-Agent: Pulse-Webhook`. The values
hold no version and do not change between releases, so a firewall rule or a log filter
can match them whole. Anyone can send the same header: use it to filter, never to
trust. What proves a webhook is Pulse's is its signature.

## Receiving webhooks

Each request to a webhook destination is signed as
[Standard Webhooks](https://www.standardwebhooks.com/) says, with the headers
`webhook-id`, `webhook-timestamp` and `webhook-signature`. Check it with a library of that
name, the destination's `secret` and the raw body; then check that the body's
`organization_id` is the one the secret belongs to, and drop a repeat by its `webhook-id`.
The README, _Receiving alerts_, has the code.

A receiver written for v0.2.0 changes in this order:

1. Before the upgrade: check a request that has `webhook-signature` as above, with the new
   secret only. Keep the old check, `X-Pulse-Signature` with `PULSE_WEBHOOK_SECRET`, for a
   request that has none.
2. Right after it: make the destination, `POST /t/{slug}/destinations/`. Store its `secret`,
   shown this once, and the `organization_id` of `GET /t/{slug}/` in the receiver.
3. Send a test, `POST /t/{slug}/destinations/{id}/ping/`.
4. Once a rollback is ruled out: remove the old check and the old secret.

`docs/upgrade/from-v0.2.0.md`, _Webhook receivers_, has each step's commands, one function
that takes both releases, and what else changed in a request.

## Compatibility

Within a version line changes are additive: new endpoints, new optional request
fields, new response fields. Ignore response fields you do not know. Anything
else, such as a removed or renamed field or a new required one, comes with a new
version line: a new minor version below 1.0, a new major version from 1.0 on.
Every version below 1.0.0 is a beta: it may break the API or the webhooks without
notice, and its upgrade notes then say what a client has to do. From 1.0.0 on,
nothing is removed without notice first, and in a beta it may be given: an operation
to be removed is marked `deprecated` here, and its successful answers carry
`Deprecation` (RFC 9745) and `Link: <...>; rel="deprecation"`. Once its removal
date is decided, at least 90 days and one release after the deprecation, it is in
`x-sunset` and in a `Sunset` header (RFC 8594). A change to a webhook's body, headers or
signature that breaks a receiver is announced in the release notes with the same notice
from 1.0.0 on; before that, the upgrade notes say what to do. The README, _API_,
_Compatibility_, has the whole promise.

## Not described here

- `/t/<slug>/status/live`: the status page as HTML, for a browser.
- `OPTIONS /t/<slug>/status`: a browser's CORS preflight; it answers `204`.
- `HEAD` on every `GET` endpoint, and `OPTIONS` elsewhere: as HTTP defines them.
- These docs: `/schema` (this schema, YAML; `?format=json` for JSON) and `/docs`
  (Swagger UI). They need no token and count against the rate limit.
"""
