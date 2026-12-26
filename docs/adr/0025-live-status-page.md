# 25. The status page updates by polling, and `/status` answers 304 when nothing changed

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas") and 2026-11-25 (Tenancy, "Status API and CORS"); a change accepted 2026-12-02 and built 2026-12-03 (two more states, `degraded` and `maintenance`, ADR 0038)
- Date: 2026-11-15 (D10 Extra)

## Context

`/status` was JSON that someone had to ask for again to see a change. A status
page is looked at during an outage, by people waiting for it to turn green.

`api` runs gunicorn with sync workers: a worker serves one request from start to
finish and nothing else meanwhile. The load test ran with 4 of them.

## Options

1. **Reload the whole page on a timer** (`<meta http-equiv="refresh">`). No
   script. Every viewer downloads and redraws everything every few seconds,
   changed or not.
2. **Poll the JSON, with a conditional request** (chosen). The page asks
   `/status` every 5 seconds and sends the ETag of the copy it has. Unchanged:
   `304 Not Modified`, no body, nothing redrawn.
3. **Server-Sent Events.** The server pushes a change the moment it happens,
   over one connection per viewer that stays open. With sync workers every open
   tab would hold a worker for as long as it is open: four viewers and the API
   stops answering. It needs an ASGI server (uvicorn or daphne), async views,
   and something to wake each connection when an incident changes (Redis
   pub/sub). A different way of running the whole API, for one page.
4. **WebSockets** (Django Channels). The same cost as option 3 and a channel
   back from the browser that nothing would use.
5. **Long polling.** The request is held until something changes. It holds a
   worker exactly as option 3 does.

## Decision

`GET /status` carries an `ETag` and `Cache-Control: no-cache`. The tag is a hash
of the page's monitors and is kept in the cache next to the page, so a request
that hits the cache computes nothing. `generated_at` is left out of the hash: it
changes every time the page is rebuilt, and a rebuilt page that says the same is
not a change. Two such pages are equivalent but not identical bytes, which is
what a weak tag (`W/"..."`) means. Matching `If-None-Match` is left to Django's
`get_conditional_response`, which knows lists of tags, weak tags and `*`.

`GET /status/live` is a small HTML page with no data in it. Its script asks
`/status` every 5 seconds, redraws on a 200 and does nothing on a 304. It stops
asking while the tab is hidden. Names are written with `textContent`, and the
response carries a Content-Security-Policy that allows only the page's own
script and style (a nonce, new for every response) and requests to Pulse itself.

## Consequences

- An incident shows within 5 seconds with nobody touching anything: opening or
  resolving one already drops the cached page (ADR 0009), and the next poll
  gets the new one.
- A viewer costs one request every 5 seconds, each of them one Redis read: in
  the load test `/status` took 1 ms inside Django. `/status` is not rate
  limited, as before.
- How often the answer is a 304 depends on the monitors. The cached page lives
  15 seconds, so two polls in three are a 304 at least. After a rebuild it is a
  304 only if no number moved, and `uptime_percent` has two decimals: a monitor
  that is not at 100% moves a little with nearly every check.
- The saving per 304 is small today, about 500 bytes for three monitors, and
  grows with the number of public monitors.
- Up to 5 seconds late, where option 3 would be immediate. If that ever
  matters, the price is the move to ASGI described there.
- The page needs JavaScript. Without it a line points to `/status`.
- `/status` stays what it was for every other client: the same JSON, two more
  headers.

## Amended 2026-11-20 (Tenancy, "Organizations and their schemas")

The page is per organization: `/t/<slug>/status/live`, and it asks that
organization's `/t/<slug>/status` (the template builds the URL with `{% url %}`,
so it follows the route). "Status API and CORS" turns `/status` into the status API with
CORS, and this page stays as its demo ([ADR 0026](0026-schema-per-tenant.md)).

When to revisit: only if [ADR 0026](0026-schema-per-tenant.md) is reopened; this amendment makes no choice of its own.

## Amended 2026-11-25 (Tenancy, "Status API and CORS")

Each organization's live page asks only its own status API, `/t/<slug>/status`,
from Pulse's own origin: the request needs no CORS, and the page's
Content-Security-Policy (`connect-src 'self'`) allows nothing else. Tests pin it
for acme and for globex. Pages on other sites call the same API with the CORS of
[ADR 0027](0027-cors-for-the-status-api.md); their `If-None-Match` is why the API
answers a preflight. `OPTIONS /t/<slug>/status` is now a 204 with no body.

When to revisit: with [ADR 0027](0027-cors-for-the-status-api.md): if the live page is ever served from another origin than the API, it needs that ADR's CORS too.

## Accepted 2026-12-02, planned: two more states, `degraded` and `maintenance` ([ADR 0038](0038-slow-responses-and-status-codes.md))

Not built yet. When ADR 0038 is built, a public monitor's `state` is `down`
while an availability incident is open, else `degraded` while a latency incident
is open, else `maintenance` while its `maintenance_until` is ahead, else `up`;
the planned `unknown` state comes later. The public page shows `degraded` and
publishes a latency incident's cause, as decided by the project owner on
2026-12-02 (question Q7 of the design), and shows `maintenance` (question Q10).
The live page draws `degraded` in amber and `maintenance` in blue. The `ETag` already changes with any change of state, since
it is a hash of the page's monitors. A page on another site that handles only
`up` and `down` must learn the new values; the release notes name them.

When to revisit: when ADR 0038 is built (its pull request amends this note with what was built) or reopened; this note makes no choice of its own.

## Amended 2026-12-03: `degraded` and `maintenance` built ([ADR 0038](0038-slow-responses-and-status-codes.md))

Built as accepted above: `monitors.status_page.State` holds the four values, and
`_state` picks one in the order of the note above. The live page draws `up` green, `degraded`
amber (`#9a6700`), `maintenance` blue (`#0969da`) and `down` red, the same
palette's text colours as the two before. The `ETag` changes with a state, as a
test holds.

Its first line, which counted the monitors `down` only:

| Option | Gives | Costs |
| --- | --- | --- |
| **The count of each state that is not `up`, the worst first, coloured as the worst** (chosen): "Of 4: 1 down, 1 degraded" | a page of slow monitors no longer says "All systems up"; a state the page does not know yet is counted under its own name, uncoloured, after the known ones | a longer line with several states |
| The count of `down` only, as before | unchanged | slow or maintained monitors under "All systems up" |
| One line per state | each state on its own | more lines than monitors on a small page |

The first line's logic has no automated test: the suite has no JavaScript
runner. It was run under Node against pages of every mix of states, an unknown
one included, before this was merged.

**When to revisit.** A fifth state (the planned `unknown`): it is counted and
drawn uncoloured until its colour is added here. Someone reads the colours only:
each monitor's state is also printed as a word; a legend if asked.

## Amended 2026-12-14: `unknown` and `stale` ([ADR 0047](0047-truthful-status.md))

The fifth state this ADR planned for is built. The live page draws `unknown`
grey (`#6e7781`, the page's muted text colour), and counts it after `degraded`
and before `maintenance` in the first line: not knowing is worse than a planned
window. "All systems up" still needs every monitor `up`. Under its name, an
`unknown` monitor says "not checked recently, last check <time>", or "not checked
yet"; a `stale` one (an open incident nobody is checking) says "not checked since
<time>".

The status API's `not_checked_since` carries the last result's time only while a
monitor is `unknown` or `stale`, when it no longer moves. The last check's time on
every monitor would change the ETag with every check and turn the 304s this ADR
relies on into 200s. The ETag changes when a monitor turns `unknown` and when an
incident turns `stale`, as tests hold.

As before, the first line's logic has no automated test (no JavaScript runner);
it was run under Node against pages mixing every state, `unknown` included.

When to revisit: as above, and ADR 0047's signals.

## Amended 2026-12-26: a second address

The live page is also at `/s/<organization_id>/status/live`, the address that never
changes ([ADR 0033](0033-organization-identity-and-slug-lifecycle.md)). Each live page asks
the status API under the prefix it was opened at: `/s/<organization_id>/status` or
`/t/<slug>/status`. The view builds that address from its own route and gives it to the
template. A tab left open on the `/s/` page therefore never starts to show another
organization.

When to revisit: with ADR 0033's signals; this amendment makes no choice of its own.
