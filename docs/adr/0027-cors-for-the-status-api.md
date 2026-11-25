# 27. CORS for the status API: each organization's exact list, read on every request

- Status: accepted, amended 2026-11-25 (roles)
- Date: 2026-11-24 (ticket 1, subtask 1.5)

## Context

A customer shows its status on its own site: a script on `https://acme.com` calls
`GET /t/acme/status`. A browser hands the answer to that script only if Pulse's
answer names `https://acme.com` in `Access-Control-Allow-Origin`. That is CORS:
the browser's rule, not Pulse's. Curl, or any program that is not a browser, reads
the page anyway, because it is public.

A script that sends `If-None-Match` (the live page's 304s, ADR 0025) makes the
browser ask first with an `OPTIONS` request, the preflight, and send the real
request only if the answer allows that header.

## Options

| Option | Gives | Costs |
| --- | --- | --- |
| `Access-Control-Allow-Origin: *` | no list to keep | any site can embed any organization's page |
| One list for the whole of Pulse, in settings | simple | an operator edits it for every customer; one customer's site may read every other's page |
| **A list per organization, `organizations.status_origins`** | each organization says who may read its own page | one query on a request that carries a well-formed `Origin` |
| Patterns (`https://*.acme.com`) | fewer entries | a pattern matches more than meant; the lists are short |
| The `django-cors-headers` library | maintained, configurable | a list per organization needs its `check_request_enabled` signal, which runs the same query; a dependency, a middleware and `CORS_URLS_REGEX` for one view |

| Reading the list | Gives | Costs |
| --- | --- | --- |
| Cached with the page or in the process, with a TTL | no query | a removed origin keeps working until the cache expires |
| Cached, and dropped on commit of a `PATCH`, as the page is (ADR 0009) | no query, and a removed origin stops on the next request | a change that skips the service (the shell, a raw `UPDATE`) leaves a removed origin working until the key goes |
| **Read on every request that carries `Origin`** | a removed origin stops on the next request, however the row changed | one query per such request; none without `Origin` |

## Decision

**An exact list per organization, read on every request that carries `Origin`.**

- `organizations.status_origins` is `jsonb`, not null, default `[]`. Each entry is
  what a browser sends in `Origin`: `http` or `https`, a host, an optional port, in
  lowercase. `orgs/origins.py` refuses anything a browser never sends, which could
  never match: a path (even `/`), a query, a fragment, user info, a wildcard, a
  duplicate, a default port (`:443` with https, `:80` with http), uppercase, a
  host that is not a name or an address written as browsers write it. Matching is
  then string equality, done by Postgres (`status_origins @> '["<origin>"]'`).
  Three forms a browser can send are refused anyway, being rare and easy to get
  wrong: a host with a trailing dot (`https://acme.com.`), an IPv4-mapped IPv6
  address (list the IPv4 one), and a name with non-ASCII letters (list its `xn--`
  form, which is what browsers send). `_` in a name is allowed: browsers send it.
- The rules are checked in `orgs.services.change_status_origins`, which raises
  `InvalidStatusOrigins` (a 400 on `status_origins`, `core/exception_handler.py`).
- `PATCH /t/<slug>/` replaces the list; a member reads it with `GET /t/<slug>/`.
  The first bad entry is named in the 400 and nothing is saved.
- `StatusPageView` (`monitors/views.py`, `with_cors`) answers a listed `Origin`
  with `Access-Control-Allow-Origin: <that origin>` and
  `Access-Control-Expose-Headers: ETag`, on the 200 and on the 304. Its `OPTIONS`
  is always a 204 with no body; from a listed origin it adds
  `Access-Control-Allow-Methods: GET, HEAD, OPTIONS`,
  `Access-Control-Allow-Headers: If-None-Match` and `Access-Control-Max-Age: 600`.
  Any other origin, `null` included, gets the same answer without them.
- Every answer of `/t/<slug>/status` carries `Vary: Origin`, its 405s included
  (`StatusPageView.finalize_response`).
- Never `Access-Control-Allow-Credentials`, and no other endpoint sends CORS
  headers: the rest need a token and are not meant for browsers.

## Consequences

- A listed site reads nothing curl cannot already read: no cookie or token is
  sent with the request, and the page holds only public monitors.
- A request without `Origin` (curl, a server, the same-origin live page) still
  costs no query on a cache hit. With `Origin` it costs one query, on the
  organization's row, after the `SET search_path` into its schema that a request's
  first query always pays: two statements where there were none. An `Origin` that
  could never be listed (`null`, anything malformed) costs none. A burst from a
  busy customer page is one indexed lookup per request.
- With `Origin`, the status API needs Postgres even when the page is cached: with
  Postgres down, a customer's page gets a 500 where curl and the live page still
  get the cached page from Redis. The script could not show much either way;
  accepted.
- The preflight is cached by the browser for 10 minutes: an origin removed from
  the list can still send `If-None-Match` that long, but it reads nothing, since
  the GET itself is refused its CORS header from the next request on.
- `Vary: Origin` keeps a shared cache from handing one site's answer to another.
  The page itself is still cached once per organization (ADR 0009): the headers
  are added per request, after the cache.
- An unknown slug is answered by the middleware, before any view: a JSON 404 with
  no CORS header, the same answer as before.
- No cap on the number of origins: not scheduled. A custom domain per customer:
  later. Who may change the list: the amendment below.

## Amended 2026-11-25 (Roles and who may do what)

`PATCH /t/<slug>/` is for the owner and admins (`Action.CHANGE_STATUS_ORIGINS` in
the role table, [ADR 0031](0031-roles.md)). A member gets 403 `role_not_allowed`
before the body is read, and nothing is saved. Reading the organization stays open
to every member.
