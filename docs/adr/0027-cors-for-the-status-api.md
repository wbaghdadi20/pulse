# 27. CORS for the status API: every website may read it

- Status: accepted
- Date: 2026-11-25 (Tenancy, "Status API and CORS")

## Context

A customer shows its status on its own site: a script on `https://acme.com` calls
`GET /t/acme/status`. A browser hands the answer to that script only if Pulse's
answer allows it, in `Access-Control-Allow-Origin`. That is CORS: the browser's
rule, not Pulse's. The browser names the page's site in the request's `Origin`
header. Curl, a server, or any program that is not a browser reads the page
anyway: the status API is public, needs no token and holds only the
organization's public monitors.

A script that sends `If-None-Match` (to get the 304s of ADR 0025) makes the browser
ask first with an `OPTIONS` request, the preflight, and send the real request only
if the answer allows that header.

The first design kept an exact list of allowed websites per organization,
`status_origins`. Weighing what it cost against what it protected, the project
chose otherwise; the options below are the ones weighed.

## Options

| Option | Gives | Costs |
| --- | --- | --- |
| No CORS (before this change) | nothing to build | no customer page can read its own status in a browser; it has to go through its own server |
| A list per organization, `organizations.status_origins`, read on every request that carries `Origin` | each organization names the sites whose scripts may read its page in a browser | it protects no data: anyone reads the same JSON with curl or from a server and serves it on their own site. A column, an endpoint to change it, a validator of origins (about 100 lines), and one query per browser request, even on a cached page; with Postgres down, a widget gets a 500 where curl gets the cached page. A shared cache needs `Vary: Origin` |
| The same list, kept in the cached page entry | no query on a cache hit | the same lack of protection; a list changed outside the API keeps working until the entry expires |
| **Every website: `Access-Control-Allow-Origin: *`** | any page can read the status, as curl can; constant headers, no query, no list to keep, one answer for every caller, so no `Vary: Origin` | an organization cannot stop a site from showing its status in a browser (it never could stop it on a server) |
| The `django-cors-headers` library | maintained, configurable | a dependency and a middleware, plus `CORS_URLS_REGEX`, for five constant headers on one view |

## Decision

**Every website may read the status API, with constant headers and never
credentials.**

- Every answer of `StatusPageView` (`monitors/views.py`), the 200, the 304, HEAD,
  and its 405s, carries `Access-Control-Allow-Origin: *` and
  `Access-Control-Expose-Headers: ETag`, whatever the `Origin`, set in
  `finalize_response` so no answer of the view can miss them. An unhandled error
  (Redis down, say) is Django's 500, without them: the script sees a network
  error rather than the 500, which it could not use either. `ETag` is exposed because a
  script can otherwise read only a short list of headers.
- `OPTIONS /t/<slug>/status`, the preflight, is a 204 with no body that adds
  `Access-Control-Allow-Methods: GET, HEAD, OPTIONS`,
  `Access-Control-Allow-Headers: If-None-Match` and `Access-Control-Max-Age: 600`
  (the browser may reuse it for 10 minutes).
- Never `Access-Control-Allow-Credentials`. Browsers also refuse to combine `*`
  with credentials, so a script that asks to send cookies gets nothing.
- No other endpoint sends CORS headers: the rest need a token and are not meant
  for browsers on other sites. The tenancy test (`tests/orgs/test_every_route.py`)
  sends an `Origin` on every route and method and fails if another one does.
- An unknown slug is answered by the middleware before any view: a JSON 404 with
  no CORS headers.

Why: the status data is public, so the list protected nothing (anyone can fetch
the page on a server and show it), and it cost a query on every browser request.
The only thing it controlled was which sites could show the status from a
browser script, and that is not something the product promises.

## Consequences

- A website reads nothing curl cannot already read: no cookie or token goes with
  the request, and the page holds only public monitors.
- CORS costs no query: a cached page is answered from Redis whatever the `Origin`,
  and the preflight reads nothing. With Postgres down, a customer's widget gets
  the cached page, as curl does.
- The headers do not depend on the request, so a shared cache may keep one copy
  for everyone: no `Vary: Origin`. The page is still cached once per organization
  (ADR 0009).
- Any site can show any organization's status from a script, as any server could
  already. Embedding control, if it is ever wanted, would have to be a product
  feature with its own reason, not CORS on public data.
- No setting, column or endpoint to manage, and nothing to change when a customer
  adds a site.

## When to revisit

- The status data stops being public: private monitors on it, a token or a cookie
  to read it, or a customer asking for a status page only its staff can see. Then
  `*` is wrong (browsers refuse it with credentials anyway), and an exact list of
  origins, with credentials, is the option to build.
- A customer needs to stop other sites from showing its status from a browser, as
  a contractual requirement. A list per organization would then be the price, and
  it should be cached with the page (the query per browser request is what made
  it costly).
- Another public endpoint needs CORS: move the headers out of `monitors/views.py`
  to one place, or adopt `django-cors-headers` once the rules stop being constant.

## Amended 2026-12-26: a second address, the one to embed

The status API is also at `/s/<organization_id>/status`
([ADR 0033](0033-organization-identity-and-slug-lifecycle.md), amended the same day),
with the same constant headers and preflight, and the same 404 without them. A page on
another site should call that address: it never leads to another organization's status,
which `/t/<slug>/status` does once the slug has a new holder.

When to revisit: with the signals above; this amendment makes no choice of its own.
