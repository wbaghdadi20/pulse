# 57. Pulse-side network failures: references per scope, and checks that judge nothing

- Status: accepted. Built in parts:
  - the `tls` cause ([ADR 0037](0037-check-outcomes-and-expected-status.md),
    amended 2026-12-14);
  - the `invalid` outcome as a read: every reader leaves it out (one release);
  - the references, the probe and the writer: the release after it (Decision,
    "Two releases");
  - the `network` readiness signal and the invalid-checks metric: once readiness
    and metrics exist.

  The ticket's choices (references per network scope, a target's scope from its
  address, only connection-level failures judged again, the probe and its 30 s
  cache, `invalid` judging nothing, `tls` always the service's, bounded cost, no
  new access) were accepted by the owner with the phase 2 plan on 2026-12-10. The
  engineering choices below are this ADR's.
- Builds on: [ADR 0002](0002-layering.md) (layers), [ADR 0004](0004-incident-detection.md)
  (incident thresholds), [ADR 0015](0015-ssrf-guard.md) (the address guard),
  [ADR 0022](0022-uptime-covering-index.md) (the covering index),
  [ADR 0024](0024-check-retention.md) (the hourly roll-up),
  [ADR 0037](0037-check-outcomes-and-expected-status.md) (outcomes; it already
  named `invalid` as "a fault Pulse can show to be its own"),
  [ADR 0041](0041-releases-that-stay-compatible.md) (compatible releases),
  [ADR 0047](0047-truthful-status.md) (freshness and coverage).

## Context

A check that cannot connect is `down`. When the worker's own resolver, uplink or
firewall fails, every monitor in that network fails at once: each opens an
incident and every client is alerted for an outage that is Pulse's. One global
reference (an earlier draft) cannot cover private networks: the public internet
can work while a client's private network is unreachable, and the reverse.

What this changes is narrow. It **reduces correlated false incidents caused by
failures of Pulse's own network that Pulse can detect**. It does not find causes.
**A failing reference is evidence, not proof**: `invalid` means "Pulse could not
judge the service at that moment", never "Pulse found the cause". From one
location Pulse cannot always tell a failing service from a failing path to it.

## Options

### Where references come from (D1)

| Option | Gives | Costs |
|---|---|---|
| (a) References per network scope, `public` and `private` | a failure of the public uplink does not excuse a private network, and the reverse | one setting per scope; from per-grant private networks on, one optional field per grant |
| (b) One global set of references | one setting | wrong for private networks, where most monitors will be |
| (c) Correlation ("a large share of monitors failed at once") | no setting | it guesses, and it would hide a real shared outage of a client's infrastructure, which must be reported |
| (d) Several locations agreeing | catches more | remote probes and their infrastructure |

Chosen: (a). (d) is deferred (When to revisit).

### A target's scope (D2)

The scope is the class of the address the check connected to: `public` when the
address guard would refuse it to a check without an allow-list entry
(`ssrf.is_forbidden` false), `private` otherwise. A name that did not resolve takes
the scope of the monitor's last address, else `public`.

| Option for "the last address" | Gives | Costs |
|---|---|---|
| (a) `monitors.last_address`, a nullable `inet`, written when a check's address differs from it | per-grant references can map an address to its grant later without another migration | one nullable column; one UPDATE only when the address changes |
| (b) The scope as a string | smaller | a later per-grant scope needs the column widened |
| (c) Process memory | no column | lost on restart and not shared between worker processes: a DNS failure right after a restart is judged `public` |
| (d) "In `PULSE_ALLOWED_PRIVATE_HOSTS`" means private | no storage | does not survive per-grant networks |

Chosen: (a). `last_address` is bookkeeping: never audited, serialized, logged or
returned in an error.

### What is judged again (D3)

Only failures to make the TCP connection: `dns`, and httpx's `ConnectError` or
`ConnectTimeout` raised before TCP connected, whose class is `timeout`,
`connection_refused` or `error`. Never an answer (any status, any assertion
result), `blocked`, an invalid URL (no request was sent: it is the monitor's URL),
`tls` (a certificate the server presented is a fact about the service), or anything
once TCP connected: a TLS handshake that stalls or is reset (httpx raises
`ConnectTimeout` or `ConnectError` for it too), a timeout or a reset waiting for
the headers, or a read timeout after them.

`core.outbound.judged_request` passes httpcore a `trace` callback (`Connecting`)
that records `connect_tcp.complete`, which `outbound.tcp_connected(request)` reads.
The same callback makes TCP and the TLS handshake share one connect timeout:
httpcore gives each the whole of it, so a connect could take twice `timeout_s`.
It sets the handshake's timeout to what TCP left, in the dict httpcore hands to
`start_tls.started` and then uses (httpcore 1.0; `tests/core/test_outbound.py`
fails if that stops working). Deliveries go through `judged_request` too and get
the same bound.

| Option | Gives | Costs |
|---|---|---|
| (a) Failures to make the TCP connection only | a service that accepts connections and then hangs, in the handshake or after (a common overload), is `down`, whatever the references say: the connection proves Pulse's path to it works | a path that fails after TCP connected (a middlebox dropping a stream it let open) is the service's; reading httpcore's trace events |
| (b) Any failure before the headers | also covers paths that fail after connecting | an overloaded service turns `invalid` and opens no incident whenever the references fail at the same time; "check now" could outlive gunicorn's 60 s: a connect of nearly 30 s, 30 s more waiting for headers, then the 6 s probe |

Chosen: (a) (in review, 2026-12-14; the first version built (b)). With
it, "check now" stays within gunicorn's 60 s whenever it probes: a probe follows
only a failed TCP connect, which takes at most `timeout_s` (30 s), or a failed
lookup; then 6 s. A check that connects and then waits for its first answer can
still take twice `timeout_s` with no probe (ADR 0010).

The probe learns the judged address from the request `judged_request` sent
(`core.outbound.address_of`), since `judged_request` rewrites the URL to that
address.

| Option | Gives | Costs |
|---|---|---|
| (a) Read the address off the request sent | `judged_request`'s signature stays as it is for every other caller | a coupling to how `judged_request` builds the URL, held in `core/outbound.py` with a test |
| (b) Change what `judged_request` yields | explicit | every delivery caller changes |
| (c) Resolve the name again in the probe | simple | two lookups that may disagree: the address guard's rule is one resolution |

Chosen: (a).

### What an invalid check stores (D4)

| Option | Gives | Costs |
|---|---|---|
| (a) `outcome` `invalid`, `error_type` as observed (`dns`, `timeout`, ...); the log line says `cause=pulse_network scope=<scope>` | the evidence stays; `invalid` already says Pulse could not judge | the cause is in the log only |
| (b) A new `error_type` `pulse_network` | one field to filter on | hides what was seen, and claims a cause Pulse does not know |

Chosen: (a). `ok` is false for an invalid check: `verdict.passed` is `outcome in
(up, degraded)`, no longer `outcome != down`.

### The references and the probe (D5, D7)

`PULSE_CONNECTIVITY_TARGETS` (public) and `PULSE_PRIVATE_CONNECTIVITY_TARGETS`
(private), each up to 3 `host:port` values (IPv6 as `[addr]:port`), empty by
default: which references to use is the operator's choice. A probe resolves one
reference (3 s, in a thread: `getaddrinfo` has no timeout), opens a TCP connection
to its first address (3 s), sends nothing and closes. A scope's references are
probed concurrently; the first that answers decides. The answer, reachable or not,
is cached 30 s per process and scope, and a probe runs only after a
connection-level failure in that scope.

**No new access.** A public reference whose addresses are not all global is
ignored, with one WARNING per process. So is a private one with an address that
is global, link-local (169.254/16, fe80::/10), a cloud metadata service's outside
that range (100.100.100.200, fd00:ec2::254) or an IPv6 form that stands for an
IPv4 address elsewhere (NAT64 64:ff9b::/96 and 64:ff9b:1::/48, 6to4 2002::/16,
Teredo 2001::/32, IPv4-compatible ::/96, SIIT ::ffff:0:0:0/96); an IPv4-mapped
address is judged as its IPv4 address. A misconfiguration falls back to "judged as today",
never to silencing outages, and never connects Pulse to a metadata service.
References are never added to `PULSE_ALLOWED_PRIVATE_HOSTS`: that list is shared
by every organization's monitors, so adding a reference to it would let every
client check that host.

| Option for the timeouts and cache | Gives | Costs |
|---|---|---|
| (a) Constants: 3 s, 3 s, 30 s | the worst case is bounded (6 s more on one check), and nothing to tune wrongly | a reference that needs more than 3 s cannot be used |
| (b) Settings | tunable | an operator can make every failing check wait a minute |

Chosen: (a). **Bounded cost**: however many checks fail, a scope's references are
probed at most once per 30 s per process (a worker's, or an api process's through
"check now"): a few TCP connections a minute.
No reference is probed while the scope's checks succeed.

### Invalid judges nothing (D8)

- The check is saved, so `latest_check` shows it, but it does not move
  `last_checked_at` and does not run the incident rules: no incident opens,
  resolves or closes, no alert is sent. The monitor turns `unknown` at the
  freshness limit of ADR 0047.
- The incident rules read judged checks only: `down, down, invalid, down` opens at
  N = 3, as a missed check would.
- Uptime and coverage leave it out as if no check had run in its place: not as a
  maintenance check (the ticket's "as maintenance checks are" is read for uptime
  only, where both are left out).

| Option for `check_hours` | Gives | Costs |
|---|---|---|
| (a) Every existing column keeps meaning "judged checks"; `invalid_checks` counts the rest | the previous release reads correct uptime from new rows | an hour of invalid checks only has `checks = 0`, which the previous release's coverage reads as a maintenance hour (Known limits) |
| (b) `checks` includes invalid ones | one column fewer | the previous release counts them as up |

Chosen: (a). In coverage, an hourly row is a result only when `checks > 0`, and a
raw check only when its outcome is not `invalid`; the covering index carries
`outcome`, so both are still answered from the index.

### Two releases (D6)

The previous release reads every outcome but `down` as a pass: `verdict.passed` is
`outcome != down`, its uptime counts checks minus failures, and its roll-up counts
every row in `checks`. After a rollback (the previous image, no reverse
migration), invalid checks written by the new release would count as up for up to
`PULSE_RAW_CHECK_DAYS`.

| Option | Gives | Costs |
|---|---|---|
| (a) The readers and the migration in one release, the writer in the next | a rollback never runs code that reads `invalid` as a pass | two releases |
| (b) One release, with a known limit "after a rollback, invalid checks count as up for 7 days" | one release | breaks "missing data is never success" |
| (c) A rollback step that rewrites invalid rows | one release | a rollback is the previous image, nothing runs (ADR 0041) |

Chosen: (a). **The gate**: this release's writer merges only once the compat
baseline contains the readers, that is, a release not withdrawn that has them is
what a rollback returns to. If that release is later withdrawn (ADR 0041), the
next one ships without the writer. It is mechanical: `.github/compat_needs.py`
lists `monitors/migrations/0032_check_outcome_allows_invalid.py` as needed, and the
`compat` job (which `release.yml` runs too) fails at its last step (oasdiff, the
migrations check and the release drill still run and report) while its baseline
lacks it, on
the writer's pull request, on every pull request after it, and on the release.

| Option for the gate | Gives | Costs |
|---|---|---|
| (a) A compat step that fails while the baseline lacks a file the readers brought | can't be forgotten: every pull request and the release run it; a withdrawal turns it red again | one more script and its list; an older baseline chosen by hand fails it too |
| (b) A line in the pull request and draft status | nothing to build | a person checks it once, at merge, and a later withdrawal is not seen |
| (c) A drill step writing an `invalid` check and asserting the baseline does not count it as up | proves the behaviour, not a file | needs the writer's own code paths in the drill, and runs only where the drill runs |

Chosen: (a).

### The `network` signal (D9)

Each probe writes its scope's answer to Redis, `pulse:connectivity:<scope>` =
`reachable` or `unreachable`, for 90 s. The readiness pipeline's `network` signal
fails while any key says `unreachable`. The key has no schema in it, on purpose:
the references are the installation's, like the rate limit's keys.

| Option | Gives | Costs |
|---|---|---|
| (a) Redis, written by the probe | the API reads what the workers saw, with no extra probing | a key outside any schema |
| (b) The API probes on each readiness call | no Redis | probes while checks succeed, and the API's network is not the worker's |
| (c) Count recent invalid checks across every schema | no new state | one query per organization per call |

Chosen: (a). With Redis down the write fails (logged at DEBUG) and the check is
still judged from the process cache.

### The invalid-checks metric (D10)

`pulse_invalid_checks`, shaped like the other metrics when they exist: a counter
labelled `scope` if they are counters in the worker, else the sum of
`invalid_checks` over the last full hour.

### Settings checks and logs (D11, D12)

- An error at start (`pulse.E039`) for a reference that is not `host:port` (port 1
  to 65535, a host, an IPv6 address in brackets), more than 3 in a list, or a
  duplicate. No DNS at start: a reference is resolved when a probe needs it.
- A warning when `DJANGO_DEBUG` is false and `PULSE_CONNECTIVITY_TARGETS` is
  empty, logged when a process starts (`core/startup.py`), not returned as a
  system check's `Warning`:

  | Option | Gives | Costs |
  |---|---|---|
  | (a) A system check's `Warning` (`pulse.W004`) | listed by `manage.py check` with the others | `make deploy-check` and CI's compose job run `check --deploy --fail-level WARNING`: every installation without references, which is allowed and the default, would fail that check |
  | (b) A line logged at WARNING when a process starts | the operator sees it in each process's log; nothing refuses | not in `manage.py check`'s list |
  | (c) Nothing | quiet | production without references gives no hint that Pulse's own failures open incidents |

  Chosen: (b).
- `monitor <id>: invalid, cause=pulse_network scope=<scope> error=<error_type>` at
  INFO. A scope's cache turning unreachable or reachable again logs one WARNING per
  process. Reference hosts are operator configuration and may be logged; a
  monitor's URL or address never is.

## Decision

The options chosen above. In short: references per scope, a target's scope from
its address, only connection-level failures judged again, `invalid` storing what
was observed, a 3 s + 3 s probe cached 30 s per process and scope, references
outside every allow list, `invalid` judging nothing and counted apart, the readers
one release before the writer.

### What it does not do

| Case | What Pulse shows |
|---|---|
| A reference is down while Pulse's network works | its scope's failed checks are `invalid`; real outages there show as `unknown`, not `down`, until the reference answers; `network` fails, so the operator sees it |
| A private reference host is in maintenance | the same, for that scope only; references should be rarely down |
| The references answer, but another path fails | checks are `down`, as today: a false incident is possible |
| DNS fails while direct connections work | references are probed by name, so they fail too: `invalid` |
| No reference is configured | judged as today |

## Consequences

- API (ADR 0041, additions only): `invalid` in `outcome` (`CheckOutcomeEnum`), the
  key `outcomes.invalid` in the breakdown, whole window and per day. `checks` in the
  uptime and the breakdown now says "judged checks"; `up`, `degraded` and `down`
  add up to it, `invalid` is apart. The help texts say values may be added.
- Database: `check_hours.invalid_checks` with `db_default` 0, in an atomic
  migration (`0031`); then `ck_check_outcome` allows `invalid`, swapped `NOT VALID`
  and validated in a non-atomic one of its own (`0032`), so the previous release's
  inserts are not held up by a scan. Kept apart because `migrate_all` stops on a
  5 s lock timeout: a run stopped on the swap or the scan leaves `0031` recorded
  and the column added, and the next run starts again at `0032`, whose two
  statements can each run again.
- `monitors.last_address` (nullable, no default: the previous release never
  writes it), written only when a check's address differs, in its own migration
  (`0034`).
- A check's time limit grows by the probe's bound: `CHECK_TIME_LIMIT_S` is twice
  the longest `timeout_s`, plus 6 s, plus 15 s (81 s, from 75 s); its lock lives
  96 s, and the worker's `stop_grace_period` is 90 s, above the limit.
- Every reader of outcomes changes: `verdict.passed`, the incident rules' window,
  `uptime.Window.checks` and coverage, the roll-up, the breakdown. The state and
  the status page read through them and do not change.

### Known limits

- A failure that spares the references is reported as the service's.
- A real outage during Pulse's own network failure shows as `unknown`, not `down`.
- A scope without references is judged as before.
- After a rollback, an hour of invalid checks only reads as a maintenance hour in
  the previous release's coverage (its `checks` is 0, and the previous release
  calls an hour whose checks are all in maintenance a maintenance hour). Coverage
  moves, uptime does not.
- From one location Pulse cannot always tell where a connection failure lies.

## When to revisit

- A confirmed need to check from several locations, or evidence of false
  incidents the references did not catch (a `down` incident whose cause was
  Pulse's network while every reference answered): option (d) of D1.
- A reference that needs more than 3 s to resolve or connect: make the timeouts
  settings, with a bound.
- Invalid checks seen without a matching WARNING, or the `network` signal failing
  for more than a few minutes a week: the references are badly chosen; the README
  says what makes a good one.
