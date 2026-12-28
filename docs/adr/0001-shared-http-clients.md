# 1. One shared HTTP client per process, with keep-alive off for checks

- Status: accepted
- Date: 2026-11-10

## Context

Pulse makes two kinds of outbound HTTP calls: checks against monitored targets
(`monitors/checks.py`) and alert webhooks to one receiver (`monitors/alerting.py`).

Until now both built a new `httpx.Client` for every call. A client owns the
connection pool and the TLS context, so each call rebuilt both. For checks the
client was also built inside the timed window, so `latency_ms` included it
(about 3 ms per check on a laptop, 36 ms for the first one in a process).

Django has no dependency-injection container like FastAPI's `Depends`. Shared
resources are module-level objects built on first use; `django.db.connections`
and `django.core.cache.caches` work this way.

## Options

1. **A new client per call** (what we had). Simple and isolated. Rebuilds the
   pool and TLS context every time and skews the latency measurement.
2. **One shared client with default pooling for everything.** The usual advice for
   an API that calls a backend. Wrong for checks: a connection kept alive from the
   previous check skips DNS, TCP and TLS, so latency reads lower than a visitor's
   and a target whose DNS record is gone stays "up" while the old connection lasts.
3. **Two shared clients, one per purpose** (chosen).

## Decision

`monitors/clients.py` exposes two accessors, each cached per process:

- `probe_client()`: `max_keepalive_connections=0`. Every check opens a new
  connection and so still exercises DNS, TCP and TLS. Prometheus' blackbox
  exporter does the same (`WithKeepAlivesDisabled()` in `prober/http.go`).
- `webhook_client()`: default pooling, timeout from `PULSE_WEBHOOK_TIMEOUT_S`
  (default 5 s, bounded 1 to 30 at startup). One receiver, called
  repeatedly; a burst of alerts during a large outage reuses one connection.

They are built on first use, not at import. gunicorn and Celery fork their
workers after importing the code, and a client built before the fork would be
shared with the parent process. Built lazily, each worker process has its own.

> Replaced on 2026-12-14 by [ADR 0054](0054-delivery-per-destination.md): `webhook_client()` is gone, and every request to
> a customer's URL uses one client, `core.outbound.client()` (amendment of 2026-12-14).

`probe(monitor, client=None)` keeps its `client` argument: that is the
injection point, and tests pass a client built on `httpx.MockTransport`.

## Consequences

- `latency_ms` measures the request only.
- Client configuration (limits, timeouts, later a User-Agent) lives in one file.
- The clients are never closed explicitly; their sockets close when the process
  exits. Acceptable for long-lived workers.
- Checks pay a TCP and TLS handshake every time. That is the cost being measured,
  not overhead to remove.
- `timeout_s` is applied by httpx to each phase (connect, read, write) rather than
  to the whole request, so a target that trickles bytes can outlast it. Unchanged
  by this decision; addressed in [0010](0010-check-deadline.md).
- `tests/monitors/test_clients.py` pins both behaviours by counting connections
  on a loopback server: 3 checks open 3 connections, 3 webhooks open 1.
- 2026-11-22: `probe_client()` never stores or sends cookies. A check connects to an
  address ([0015](0015-ssrf-guard.md)), so the shared client's jar could send one
  site's cookie to any other on it.

## Amended 2026-12-14: the probe client is `core.outbound.client()`

`probe_client()` moved to `core/outbound.py` as `client()`, built the same way (no
keep-alive, no redirects, no proxy variables, no cookies). It is now the client of
every request to a URL a customer gave, checks first and destinations next
(ADR 0015, amended the same day). The probe client's tests moved to
`tests/core/test_outbound.py`.

Later the same day `webhook_client()` went with the operator's webhook it served:
alerts go to destinations ([ADR 0054](0054-delivery-per-destination.md)), and every
attempt, to a webhook or to Slack, uses `core.outbound.client()`. One client means
no keep-alive for deliveries either: each attempt connects, which also means each
judges the address afresh.

When to revisit: as for this ADR.

## Amended 2026-12-28: every request names Pulse

Requests went out as `python-httpx/<version>`, httpx's default. A customer could not tell
a check from a visitor's request, a filter on that value broke with a library update, and
firewalls have rules against HTTP libraries as such
([AWS](https://docs.aws.amazon.com/waf/latest/developerguide/aws-managed-rule-groups-bot.html),
`CategoryHttpLibrary`).

`judged_request` now requires a `user_agent`, one of two fixed values, and it replaces any
the caller's headers hold:

- `Pulse-UptimeCheck`: checks, scheduled and "check now".
- `Pulse-Webhook`: webhook and Slack destinations, tests included.

[RFC 9110, section 10.1.5](https://www.rfc-editor.org/rfc/rfc9110.html#section-10.1.5) asks
for product names, each with an optional version and comments, and for no needless detail.
What others document, read on 2026-12-28:

| Sender | Value | What it tells customers |
| --- | --- | --- |
| [Google Cloud uptime checks](https://docs.cloud.google.com/monitoring/uptime-checks/using-uptime-checks) | `GoogleStackdriverMonitoring-UptimeChecks(https://cloud.google.com/monitoring)` | always this value; a header of the user's that replaces it is refused |
| [Sentry](https://docs.sentry.io/product/monitors-and-alerts/monitors/uptime-monitoring/troubleshooting/) | `SentryUptimeBot/1.0 (+<address of its docs>)` | match on the name only |
| [Better Stack](https://betterstack.com/docs/uptime/frequently-asked-questions/) | `Better Stack Better Uptime Bot Mozilla/5.0 (...)` | set the firewall by it; monitors made before a change of name keep the old one |
| [UptimeRobot](https://help.uptimerobot.com/en/articles/11358489-what-is-the-uptimerobot-user-agent-string) | `Mozilla/5.0+(compatible; UptimeRobot/2.0; http://www.uptimerobot.com/)` | match the whole value; anyone can send it, so allowing its addresses is safer ([its Cloudflare guide](https://help.uptimerobot.com/en/articles/17679682-how-to-monitor-websites-behind-cloudflare)) |
| [GitHub webhooks](https://docs.github.com/en/webhooks/webhook-events-and-payloads) | `GitHub-Hookshot/044aadd` in its example | always the prefix `GitHub-Hookshot/` |

| Choice | Gives | Costs |
| --- | --- | --- |
| **Two names** (chosen) | a customer can leave checks out of traffic figures and still count webhooks, or let in one and not the other | two rules for a firewall that lets in both |
| One name | one rule | checks and webhooks cannot be told apart where one host gets both |
| **No version** (chosen) | the whole value can be matched and never changes; an installation's release stays unknown to the sites it calls | the receiver of a faulty request cannot see which release sent it |
| Pulse's release as version | that | every exact match breaks at each upgrade; the process does not know its release today, so a setting would be needed |
| A fixed `/1.0` | looks like the others | it is no version, which the RFC advises against |
| **No comment** (chosen) | nothing to keep true; the names say what the request is for | no address to ask at: Pulse has none that is the same for every installation |
| `Mozilla/5.0 (compatible; ...)` | passes a rule that only looks for a browser's prefix | claims compatibility with another product, which the RFC discourages |

Not plain `Pulse`: other products and crawlers have it in theirs, so a filter on it would
match them.

Effect on firewalls: a name alone passes no rule that blocks everything but browsers and
verified bots (AWS `SignalNonBrowserUserAgent`), and AWS also has a category for monitoring
bots. A stable name is what a customer can exempt there, from that rule only: AWS's
[`Allow`](https://docs.aws.amazon.com/waf/latest/developerguide/waf-rule-action.html) ends the
evaluation, so allowing the name alone lets anyone who sends it past every later rule. README
says what to do instead. On 2026-12-28 neither name matched the
scanner pattern of the OWASP Core Rule Set (rule file 913) or the 699 entries of the nginx
bad-bot blocker; `isbot`, a library that tells bots from people, counts both as bots, as it
should.

A monitor has no headers of its own today, so nothing overrides the name. If it gets
them, `User-Agent` stays Pulse's, as at Google: an override would take the check out of the
customer's own filters.

The values are a promise: `tests/core/test_outbound.py` pins them, and changing one is a
breaking change for customers' rules.

When to revisit: a customer whose service admits only a value they choose; receivers that
need the sender's release to report a fault; signed requests (RFC 9421), if firewalls come to
expect them of monitoring services.
