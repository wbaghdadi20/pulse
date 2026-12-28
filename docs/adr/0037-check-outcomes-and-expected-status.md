# 37. A check's outcome is up, degraded or down, and the expected status is classes and codes

- Status: accepted, 2026-12-02. Decided by the owner; open to the reviewer's
  comments in this pull request. Built, amended 2026-12-02 ("A check's
  outcome": the outcome, the verdict, and checks during maintenance; below) and
  2026-12-03 ("Expected status classes and codes": the expected status; below).
  What makes a check `degraded` is ADR 0038's. The project owner decided on 2026-12-01 that a slow but correct
  answer counts as up (question Q5 of the design), and on 2026-12-02 how the
  expected status is written and which codes are allowed, expected and recorded
  (question Q4). A review of the open choices the same day added that a check
  run during maintenance is recorded as such from "A check's outcome" on, and
  left out of uptime with the maintenance share shown next to it (question
  Q10). The reviewer's review the same day settled which checks count as in
  maintenance and what maintenance does to incidents (the second table under
  Options); that a check made during an outage that began before the window is
  not left out of uptime narrows Q10, as the owner confirmed on 2026-12-02.
- Design: [docs/design/teams-roles-and-signals.md](../design/teams-roles-and-signals.md),
  sections 5.1 to 5.3, 5.5 and 5.10. The threshold that makes a check
  `degraded`, the `latency` incident and the counts kept per hour:
  [ADR 0038](0038-slow-responses-and-status-codes.md).

## Context

Decided on 2026-12-01: monitoring signals beyond up and down, now: response time
and HTTP status codes, by class (1xx to 5xx) and by specific code ("expect 200
or 301; alert on 503"). The goal is to measure degrading endpoints, not only
outages. The allowed values must be defined once in code and shown in the OpenAPI
schema.

Today `checks.probe()` both makes the call and decides `ok`
(`monitors/checks.py:48-56`): with `assertions` set the body decides, otherwise
the status code must equal the monitor's one `expected_status` (default 200). A
check row stores that one boolean; the hourly roll-up counts `NOT ok` as
`failures`; uptime is the share of `ok` checks. A boolean cannot say "answered
correctly, but slowly".

There is also a gap: the probe's total deadline is looked at between body chunks
only (`monitors/checks.py:91-95`, [ADR 0010](0010-check-deadline.md)), so an
answer with an empty body, or to a `HEAD`, can arrive after `timeout_s` and
pass.

**What a probe sees.** Pulse measures its own requests: one every `interval_s`
seconds, from the machine Pulse runs on, to one URL. A 503 in Pulse's data means
Pulse's request got a 503, not that 3% of the service's users did; a latency is
the time Pulse waited, its own network included. These are the signals of a
degrading endpoint and its trend, not an error rate or a latency percentile of
real traffic, which belong to the service's own logs or metrics.

Maintenance today (`Monitor.maintenance_until`): checks run and are saved like
any other, and their failures count in uptime (the README's "uptime stays
honest"); only the current end of a window is stored. Raw checks live 7 days and
hourly rows keep totals, so after a week nothing can say which failures fell in
a window.

## Options

Where the verdict is decided:

| Option | Gives | Costs |
| --- | --- | --- |
| Inside the probe, as today | one place | the probe mixes I/O with rules, and a new rule (a threshold) needs the network to test |
| **Observe, then judge, when the check is saved; the verdict stored with it** (chosen) | a pure function decides, tested as a table; history keeps the rule that was in force; reading costs nothing | raising a threshold does not restate last week (by design: each incident's cause names the threshold) |
| Observe, store the observation, judge when reading | one rule over all history | raw checks are gone after 7 days, so old hours cannot be judged again anyway; every read pays for judging |

How to store it:

| Option | Gives | Costs |
| --- | --- | --- |
| Keep `ok`, add nothing | no change | no `degraded` |
| Add `outcome` next to `ok`, a constraint keeping them in step | code reading `ok` keeps working | two columns saying one thing; the roll-up and the incident window must read `outcome` anyway, so the covering index changes regardless |
| **Replace `ok` with `outcome`; the API keeps `ok`, computed** (chosen) | one stored truth; the covering index carries `outcome` instead of `ok` | every writer changes once, and so do the tests that create checks (about 70 lines set `ok`) |

When Pulse could not tell whose fault a failure is:

| Option | Gives | Costs |
| --- | --- | --- |
| A fourth outcome, `invalid`, for `blocked` (the address guard refused the call), left out of uptime and incidents | Pulse's own refusal is not counted against the target | a private host is refused when the monitor is created (`monitors/serializers.py:135-151`), so a later `blocked` means the target's name now points at a private address, which its public users cannot reach either: `invalid` would silence that outage |
| DNS failures as `invalid` too | none | Pulse cannot tell its own resolver failing from the target's DNS, and users would likely fail too |
| **`blocked` stays `down`; `invalid` waits for a fault Pulse can show to be its own** (chosen) | no outage silenced; nothing stored that nothing produces | a Pulse-side failure that still writes a row counts against the target, as today |

When Pulse cannot check at all (worker or scheduler stopped) it stores nothing;
the planned `unknown` state turns that silence into a visible state.

The expected answer (question Q4, decided 2026-12-02):

| Option | Gives | Costs |
| --- | --- | --- |
| One code, as today | simple | 204 or 301 fail unless configured; no "any 2xx" |
| **A list of classes and a list of codes; an answer passes when its code is listed or its class is** (chosen) | "any 2xx", "200 or 301", "2xx or 404". Classes are an enum, codes an integer range, both visible in OpenAPI | two lists to explain |
| The lists, plus codes that fail even inside an expected class ("2xx and 4xx, but 429 fails") | exceptions | a precedence rule for a case nobody has asked for. Additive later: one more array |
| Ranges (`{"from": 200, "to": 299}`) | anything | classes become a convention, not values; harder to validate and to read in `/docs` |

Which codes a person may expect (Q4, decided):

| Option | Gives | Costs |
| --- | --- | --- |
| **Any integer from 200 to 599, never checked against the registry; `1xx` refused, as a class and as codes 100 to 199** (chosen) | codes in real use but not registered work (Cloudflare's 520 to 526, nginx's 494 to 497); nothing to keep in step with the registry; a monitor cannot be set to something that never passes | a mistyped code inside the range (209 for 200) is not caught |
| Registered codes only | typos caught | refuses codes in real use; the registry changes (104 is listed as temporary, past its date), so a code accepted one month is refused the next |
| 100 to 599, `1xx` included, as the decision of 2026-12-01 lists the classes | the decision's literal list | a monitor expecting 1xx is `down` forever: a final answer is never 1xx (RFC 9110, section 15), and httpx handles `100 Continue` and `103 Early Hints` itself |
| 100 to 999 | anything a server can send | nobody should expect a code the standard calls invalid |

What Pulse records of the code that arrived (Q4, decided):

| Option | Gives | Costs |
| --- | --- | --- |
| **Store it as it arrived, 100 to 999 (`ck_check_status_code`); 600 to 999 always `down` with `wrong_status`, assertions included; names from Python's `http.HTTPStatus`, never the server's text** (chosen) | the evidence of a misbehaving server or proxy is kept; Pulse never reports `up` for an answer the standard calls invalid; nothing to maintain; the target cannot put text into Pulse's answers | a code Python does not name (520, 999) shows `null` |
| Store nothing for a code outside 100 to 599 | no odd values | "what did the proxy answer?" has no answer |
| Judge 600 to 999 by the expectation, as any code | nothing special | with assertions set, an invalid answer could be `up` |
| Store the server's reason text | what the server said | arbitrary text from the target in Pulse's answers; servers may leave it out, and HTTP/2 has none |

What uptime means once `degraded` exists:

| Option | Gives | Costs |
| --- | --- | --- |
| **Degraded counts as up; slowness has its own figure** (chosen) | uptime keeps meaning "answered correctly", and its formula does not change; as in Datadog (a WARN counts as OK in monitor SLOs) and Statuspage ("degraded performance" is not downtime). A latency target later uses the slow share | two numbers to read |
| Degraded counts as down | one number punishes slowness | a slow day looks like an outage; changing a threshold rewrites the uptime story |
| Weighted, as Apdex (slow counts half) | one blended score | hides which half moved; a formula to explain to every reader |

Checks run during maintenance (question Q10, decided 2026-12-02 after the review
of open choices). Statuspage and UptimeRobot leave maintenance out of uptime,
Better Stack counts it apart, Datadog asks for an SLO correction:

| Option | Gives | Costs |
| --- | --- | --- |
| Counted in uptime, not marked, as today | nothing to build | planned work spends the target: a 5-minute deploy every week is about 20 minutes a month (99.95%), nearly half of a 99.9% target's 43-minute budget; the public page's uptime drops for a deploy announced in advance |
| Marked later, when a published figure is questioned (the design's first answer) | nothing now | the data is lost: after 7 days the failures that fell in a window cannot be told apart, so past figures can never be corrected |
| **Marked on each check from "A check's outcome" on; uptime leaves them out; the maintenance share shown next to it** (chosen) | planned work does not spend the target; the data exists from the first window; a long window cannot quietly flatter uptime, because its share is shown beside it | one boolean on `checks` (in the covering index this change rebuilds anyway) and two counts per hour; the uptime formula changes |
| Marked, still counted in uptime, the share shown | today's formula | uptime still punishes planned work; readers subtract by hand |

Which checks are in maintenance, and what they do to incidents (settled after
the reviewer's review of 2026-12-02). Today `evaluate_incidents` returns at once
during a window (`monitors/services.py:175`), and after it reads the last
max(N, M) checks, whatever they were:

| Option | Gives | Costs |
| --- | --- | --- |
| Every check in a window is marked; incidents frozen during it and judged on every check after it (the first answer, today's behaviour) | nothing new | maintenance set after an outage began takes the rest of it out of uptime while the page still shows `down`; an outage fixed during the window stays open, and the page `down`, until the window ends; failures at the end of a window join the first failure after it and open an incident at once |
| **A check made while an availability incident opened before the window is open is not marked; no incident opens during a window; one opened before it is still judged and may resolve, one opened by hand during it (a planned outage) waits for its end; when opening, a rule judges only the checks after the newest marked one** (chosen) | uptime follows the page's rule: an outage that began before the window still counts; a recovery during the window ends the incident, and the page shows `maintenance`; a planned outage announced by hand during a window behaves as the API documents today and stays out of uptime; after a window an incident needs N failing checks in a row made after it, the rule's protection against blips, also with M above N; the window query does not change | a deploy that ends broken is found N checks after its window rather than at the first; the window's start must be kept (`monitors.maintenance_started_at`, shared with ADR 0035's limit); during a window the open incidents are read before the check is saved (one query, reused by `evaluate_incidents`); the uptime exception narrows what Q10 leaves out, confirmed by the owner on 2026-12-02 |
| The same, with every incident open at the window's start, or opened during it, unmarking checks and resolving in the window | no window start to keep | an incident opened by hand to announce planned work would put that work back into uptime and resolve as soon as checks pass, where the API promises it stays open until the window ends |
| Marked checks left out of both opening and resolving | one filter | an incident open before the window still cannot resolve during it |
| When opening, every marked check dropped, the rest kept | one filter | with M above N, failures before and after a window join: N = 2, M = 4, [fail, marked, marked, fail] leaves two failures in a row |

## Decision

- **Observe, then judge.** `checks.probe()` returns an observation (status code,
  latency, the transport error if any, whether the assertions held). A pure
  function, `monitors/verdict.judge(observation, monitor, threshold_ms)`,
  returns the outcome and the `error_type`, in this order:
  1. No answer read (timeout, DNS, refused, TLS or other error, `blocked`):
     `down`, with that cause.
  2. `latency_ms` above `timeout_s` × 1,000: `down`, `timeout`, keeping the
     status code that came. This closes the gap above.
  3. A code from 600 to 999: `down`, `wrong_status`, whatever is expected (Q4),
     assertions included (an engineering reading of "judged down", confirmed
     by the owner on 2026-12-02).
  4. `assertions` set: the status code is ignored, as today; `down` with
     `assertion_failed` unless every key holds.
  5. Otherwise the code passes if it is in `codes` or `f"{code // 100}xx"` is
     in `classes`; else `down` with `wrong_status`.
  6. An answer that passed is `degraded` when an effective threshold is set
     (ADR 0038) and `latency_ms` is above it; else `up`.
- **`checks.outcome`** (`up`, `degraded` or `down`, `ck_check_outcome`) replaces
  `checks.ok`. The API keeps `ok` as `outcome in (up, degraded)` and adds
  `outcome` to `latest_check` and to the answer of check now. The covering index
  becomes `(monitor_id, checked_at) INCLUDE (outcome, latency_ms,
  during_maintenance)`, built concurrently
  ([ADR 0022](0022-uptime-covering-index.md)).
- **A check run during maintenance is recorded as such** (decided, Q10):
  `checks.during_maintenance`, a boolean, not null, default false, true when
  the monitor's `maintenance_until` is after the check's `checked_at`. The
  hourly row counts `maintenance_checks` and `maintenance_failures` (`down`
  checks in maintenance) and `maintenance_degraded` (`degraded` ones, read by
  nothing yet, kept for a later target on the slow share). A check made while an
  availability incident opened before the window (`opened_at` before
  `monitors.maintenance_started_at`) is open is not marked: maintenance set
  after an outage began does not take the rest of it out of uptime. Checks
  saved before this change are `false`: past windows were never recorded.
- **Incidents and maintenance** ([ADR 0004](0004-incident-detection.md)): no
  incident opens during a window, as today. One opened before the window is
  still judged, on every check, and resolves after M passing ones; one opened
  by hand during it waits for the window to end, as today. A rule with no
  incident of its kind open judges only the checks after the newest marked one
  among the last max(N, M), so after a window an incident opens only after N
  failing checks in a row made after it.
- **`checks.status_code`** keeps whatever code arrived, with
  `ck_check_status_code` (null, or 100 to 999: what h11, under httpx, lets
  through). A code's name is `http.HTTPStatus(code).phrase`, looked up when an
  answer is built, `null` where Python has none; the server's own reason text is
  never stored or shown (Q4). The breakdown of ADR 0038 is the first answer that
  shows names.
- **`blocked` stays `down`.** `invalid` is defined here and not built.

  > Since 2026-12-14 every reader leaves an `invalid` check out; nothing writes one yet
  > ([ADR 0057](0057-pulse-side-network-failures.md)).
- **The expected status (decided, Q4).** `expected_status` becomes
  `{"classes": [...], "codes": [...]}`, stored as `expected_status_classes`
  (`2xx` to `5xx`) and `expected_status_codes` (200 to 599, at most 20, never
  checked against the registry), with check constraints, and at least one of
  either. `1xx`, as a class or as codes 100 to 199, is refused. Both
  keys are required in a write, which replaces the pair; repeats are removed and
  both lists are stored sorted. A new monitor expects `{"classes": ["2xx"],
  "codes": []}`; an existing one keeps exactly its code (`{"classes": [],
  "codes": [301]}` for 301), so the same answers pass after the migration; the
  migration first refuses, naming each, a monitor that expects a code from 100
  to 199, since it could never pass. "Alert on 503" needs nothing more: with
  `2xx` expected, a 503 is `down`, and N of them in a row open an availability
  incident.
- **Uptime: `degraded` counts as up** (decided, Q5), **and checks in maintenance
  are left out** (decided, Q10). `uptime_percent` = 100 × (checks − maintenance
  checks − (down − maintenance failures)) / (checks − maintenance checks):
  today's formula, with "not ok" read as `down`, over the checks outside
  maintenance; null when there is none. `maintenance_percent` = 100 ×
  maintenance checks / checks is shown next to every `uptime_percent` (the
  uptime endpoint, the status page, the breakdown). The share of slow answers is
  ADR 0038's `slow_percent`.

  > Replaced on 2026-12-26 by [ADR 0065](0065-reports-by-time.md), part 2: shares of the
  > time the checks stand for, not of their number. What counts as up and what is left out
  > stay.
- **The roll-up**: `failures` counts `down` checks, which is what "not ok" meant;
  new `degraded`, `maintenance_checks`, `maintenance_failures` and
  `maintenance_degraded` counts sit next to it ([ADR 0024](0024-check-retention.md), ADR 0038).
- **Allowed values are `TextChoices` in code**: `Check.Outcome`,
  `StatusClass`. Their constraints, serializers and OpenAPI enums come from
  them, under fixed component names (`CheckOutcomeEnum`, `StatusClassEnum`) in
  `SPECTACULAR_SETTINGS["ENUM_NAME_OVERRIDES"]`; components that exist today
  keep their names (design, 6.1). Expected specific codes are integers with
  `minimum: 200` and `maximum: 599`, not an enum.
- Every endpoint that reports outcomes or codes says in its description that
  they come from Pulse's own probes, not from the service's users.

Why, in plain words:

- **Observe, then judge, stored once**: the rule is a pure function, tested as a
  table without a network, and history keeps the rule that was in force.
  Example: a team that raises its threshold from 800 to 1,500 ms on Monday does
  not see last week's slow checks turn fast.
- **Classes and codes, 200 to 599, no registry, no `1xx` (Q4)**: the standard asks
  a client to understand any code by its class, and real servers answer codes
  the registry does not list. Example: a service behind Cloudflare that answers
  522 while its origin is down is alerted on like any 5xx, and can be expected
  if someone wants that; a monitor set to expect `102` is refused at once
  instead of being down forever.
- **600 to 999 recorded and `down`; names from `http.HTTPStatus` (Q4)**: Pulse
  keeps the evidence and never calls an invalid answer `up`, and no text from
  the target reaches Pulse's answers. Example: a proxy that answers
  `HTTP/1.1 999 Back Soon` makes the check `down` with `wrong_status` and
  `status_code` 999; the breakdown shows it with `"name": null`, and "Back Soon"
  appears nowhere.
- **Degraded counts as up (Q5)**: slowness and outages are different problems,
  and one number would hide which one happened. Example: 100 checks, 4 down and
  6 slow give uptime 96.00 and a slow share of 6.25; with degraded as down,
  uptime would read 90.00 though 96 checks were answered correctly.
- **Maintenance recorded now, left out of uptime (Q10)**: recording later cannot
  bring the data back, and planned work announced in advance is not an outage.
  Example: a client's ERP deploy at 22:00 answers 502 for 3 minutes, checked
  every 30 s: 6 failed checks marked `during_maintenance`, no incident, and the
  month's uptime is not lowered; the monitor's `maintenance_percent` shows the
  6 checks.

## Consequences

- One stored verdict per check, decided once. A threshold or an expected status
  changed today applies to checks from now on.
- Until a threshold is set (ADR 0038), no check is `degraded`, so uptime and
  incidents are the same as today for every existing monitor.
- The migration runs in every organization's schema: `outcome` filled from `ok`
  for the raw checks kept (7 days at most), the new index built concurrently,
  then `ok` dropped. On production data that is two releases.
- An answer slower than `timeout_s` with an empty body is now `down`; a monitor
  that passed that way starts failing, correctly.
- `1xx` is a class Pulse reports (a key of the breakdown, normally 0), not one a
  monitor can expect: this refines the decision of 2026-12-01, which listed the
  classes 1xx to 5xx. Redirects are not followed, so a URL that redirects
  should expect `3xx` or the code ([ADR 0015](0015-ssrf-guard.md)).
- A check answered with a code from 600 to 999 is `down` even when its
  assertions hold.
- A code the registry does not list, such as 522, is expected or alerted on like
  any other.
- A Pulse-side failure that still writes a row (a resolver of Pulse's that
  fails) counts against the target, as today.
- The query in ADR 0004's "When to revisit" reads `checks.ok`; it becomes
  `outcome <> 'down'` with this change.
- One vantage point: a slow network at Pulse's host makes many monitors slow at
  once.
- Uptime changes meaning for checks in maintenance: a failure during a window no
  longer lowers it. A monitor kept in maintenance shows a high
  `maintenance_percent` next to its uptime, and with every check in maintenance
  its uptime is null, never 100.
- Figures from before this change still count maintenance; nothing can correct
  them.
- Maintenance set while a monitor is down does not raise its uptime: the
  outage keeps counting until its incident resolves.
- After a window, an outage is detected N checks after the window, like any
  other, and no longer at the first failure after it; an outage fixed during a
  window resolves then.

## When to revisit

- **Pulse can show a failure to be its own**, through a self-check against a
  known target or a second probe location: add `invalid`, left out of uptime and
  of the incident windows, with its own count per hour. Every part of it is
  additive.
- **Many monitors of different teams fail in the same minute**: more than a
  quarter of an organization's monitors in one minute, more than once a week
  (from `checks`, grouped by minute). Build the self-check first; it is what
  makes `invalid` possible.
- **Someone asks to fail on a code inside an expected class** (429 among 4xx):
  a deny list, one more array; or "429 is degraded", a list of degraded codes.
- **Someone needs invalid codes (600 to 999) told apart from wrong ones in
  alerts or routes**: a cause of their own in `Check.ErrorType` instead of
  `wrong_status`.
- **Someone asks for a code's name next to `latest_check` or the answer of check
  now**: the same `http.HTTPStatus` lookup there, one read-only field.
- **A published uptime figure is questioned**: two decimals round 99.995% up to
  100.0%, and the figure is per check, not per minute; each is a change to
  `monitors/uptime.py`.
- **Maintenance stands in for a pause**: a monitor with a `maintenance_percent`
  above 5% over 30 days, or windows set more than an hour before the deploy
  (scheduled starts asked for). Build pausing (no checks) or scheduled windows
  (design, 10.3).
- **History must be judged again after a rule change** (a customer contract
  measured on the new threshold): store observations only and judge when reading,
  within the 7 days of raw checks.

## Amended 2026-12-02: what "A check's outcome" built and measured

**Built.**

- `checks.probe()` returns an `Observation` (status code, latency, why no answer
  was read, whether the assertions held); `monitors/verdict.judge()` returns the
  outcome and the error type in the order of the Decision. The expected status
  is still the monitor's one code, compared exactly, until "Expected status
  classes and codes"; no monitor has a slow-response threshold yet, so nothing is
  `degraded` until "Slow responses" (ADR 0038).
- `checks.outcome` (`ck_check_outcome`) in place of `checks.ok`;
  `ck_check_status_code` (null, or 100 to 999). The API keeps `ok`, computed;
  `latest_check` and the answer of check now carry `outcome`.
- `checks.during_maintenance`; `monitors.maintenance_started_at`, set by the write
  that opens a window and kept by one that moves its end, not in the API yet
  ("Roles and who may do what" shows it and limits windows by it).
- `evaluate_incidents` as the Decision says, around a window; the open incident is
  read before the check is saved, since it decides the check's mark.
- The hourly `degraded`, `maintenance_checks`, `maintenance_failures` and
  `maintenance_degraded`; `failures` counts `down` checks.
- `uptime_percent` without the checks run during maintenance, and
  `maintenance_percent` next to it, on the uptime endpoint and the status page.
- Migrations `monitors.0018` to `0020`; the covering index swapped concurrently
  ([ADR 0022](0022-uptime-covering-index.md), amended).

**Measured**, in one organization holding 1,008,000 raw checks (500 monitors, a
week at one check every 5 minutes) and 1,008,500 hourly rows, while another
connection inserted a check every 20 ms:

| Step | Time | Inserts held back |
| --- | --- | --- |
| `0018`: `ok` nullable, `outcome` added as `up` and the failed checks set `down`, the constraints, the new columns | 1.5 s | one insert waited 0.59 s |
| `0019`: the new index built concurrently, the old one dropped concurrently | 1.5 s | none over 100 ms |
| `0020`: `ok` dropped | 0.9 s | none over 100 ms |
| `migrate_all` over the template and two organizations, the large one included | 2.1 s | one insert waited 0.50 s |
| Back to `0017`, from `0020` | 0.9 s, 1.6 s, 6.5 s | two inserts waited 0.29 s and 0.22 s while the old index was built again, one 5.5 s during the way back of `0018` |

Each step's time includes about 0.9 s of Django starting. `outcome` is added with
a default of `up`, which Postgres keeps aside instead of writing it into every
row, and only the failed checks (1% here) are written; the default is then
dropped. The table's files grew from 134 MB to 144 MB. A first version filled
every row (`CASE WHEN ok THEN 'up' ELSE 'down' END`): 6.5 s, one insert held
5.6 s, the files doubled to 312 MB. The way back still writes `ok` into every
row. After it, the uptime query of one monitor over 7 days (2,010 checks) was an
index-only scan with no heap fetch, in 0.34 ms.

**Choices made while building, with what each gives and costs.**

| Choice | Options | Chosen, and why |
| --- | --- | --- |
| How the migration ships | (a) one release: `0018` fills `outcome` inside its transaction, holding the table: every row written, or (a') `up` as a default kept aside and only the failed checks written; (b) two releases: the code writes both columns, a non-atomic migration fills in batches, the next release swaps the index and drops `ok` (design, 3.7) | (a'): Pulse has no production data, and the table is held about 0.6 s per million raw checks in one organization, where (a) held it 5.6 s and doubled its files. A held insert holds a worker process, and so delays the checks of every organization behind it. `0018` makes `ok` nullable first, so the new code saves checks in a schema as soon as `0018` is applied there; on the way back it fills `ok` from `outcome` for the checks saved without it (`degraded` becomes true) |
| Concurrent index operations and transactions | (a) Django's `AddIndexConcurrently`: refuses inside a transaction, so every test that migrates back past `0019` fails; a run stopped part-way (a build that failed leaves an invalid index; a build done, then the drop of the old one stopped) cannot run again: "already exists"; (b) tests that migrate run outside a transaction: slower, and each must undo its schema changes; (c) `core/migration_operations.py`: concurrent outside a transaction, as `migrate_all` runs it; an invalid leftover of its own name dropped and built again, a valid one kept; plain in a non-atomic migration run inside a transaction, as tests do; an atomic migration refused, as Django refuses it | (c). `migrate_all` sets a 5 s lock timeout, and a backup's `pg_dump` holds a snapshot that a concurrent build waits for: measured, the build failed after 5 s and left `checks_monitor_checked_outcome` invalid, and the next run failed with "already exists" until the leftover was dropped. Now the next run succeeds, as the README promises after a lock timeout. Cost: an index of the same name made by hand is taken as built; two runs migrating one schema at once can drop each other's build in progress, as they would collide anyway |
| When the open incident is read | (a) before the check is saved, always, in one query with the monitor's window read again; (b) only during a window, the window query first otherwise; (c) the window as loaded before the probe | (a): one code path, the same two reads as before outside a window (the open incident and the last max(N, M) checks); in a window the last checks are read only while an incident from before it is open. (c) missed a window a PATCH opened while the probe ran (up to `timeout_s`): the check was not marked and could open an incident that then counted as opened during the window |
| An incident opened by hand that outlives its window | (a) the current window's start decides: in a window opened later it counts as an outage, its checks unmarked, and resolves when checks pass; (b) a mark stored on the incident, "opened during maintenance", that keeps it waiting in any later window | (a), the design's rule as written: still open after its planned window, it is an outage. (b) is one more column, and a planned outage could then hide a real one for as long as windows follow each other |
| A window whose start is unknown | (a) its checks marked and incidents left alone, as before this change; (b) every open incident counted as from before it | (a): only a writer that skips the services can open such a window (the migration gives every open window a start); (b) would put a deploy announced by hand back into uptime |
| Where the outcome's values live | `Check.Outcome`, nested as `Check.ErrorType` is, or `CheckOutcome` at module level | `monitors.models.CheckOutcome`: `ck_check_outcome` is built from its values inside the model's `Meta`, which cannot see a class nested in the model. The OpenAPI component is `CheckOutcomeEnum`, as decided |

**When to revisit.**

- Pulse holds production data before the next migration that writes most rows
  of `checks` (its way back here does: about 6 s per million raw checks), or an
  organization holds more than about 10 million raw checks: ship such a
  migration in two releases, filling in batches outside a transaction.
- A concurrent build fails for a reason other than a lock timeout (a unique index
  over duplicates, a full disk): dropping its leftover and building again then
  fails again the same way; the operator reads the error, as before.
- Teams announce deploys with an incident opened by hand and then extend the
  work with a second window (seen in the audit log once it exists, or a team
  asking why its planned incident resolved early): store "opened during
  maintenance" on the incident (option (b) above).

## Amended 2026-12-03: what "Expected status classes and codes" built and measured

**Built.**

- `monitors.models.StatusClass` (`2xx` to `5xx`, a `TextChoices`), and in place
  of `monitors.expected_status`: `expected_status_classes` (`varchar(3)[]`, not
  null, default `{2xx}`) and `expected_status_codes` (`smallint[]`, not null,
  default `{}`). The defaults are the database's too, so a writer that names
  neither column gets any 2xx. Constraints: `ck_monitor_status_classes_valid`
  (contained in the four classes), `ck_monitor_status_codes_valid` (contained in
  200 to 599, and at most 20) and `ck_monitor_expects_a_status` (at least one of
  either). Both lists must have one dimension (`array_ndims`): `contained_by`
  ignores dimensions and Django's `len` counts the first one only, so
  `{{200,201},{202,203}}` would otherwise pass, and a monitor holding it would
  answer 500 to every read.
- The API field `expected_status`, `{"classes": [...], "codes": [...]}`, as the
  Decision says: optional on create, both lists required in every write, the
  pair replaced, repeats removed, both sorted, 400 when both are empty. In the
  OpenAPI schema: `ExpectedStatus`, `ExpectedStatusRequest` and
  `StatusClassEnum`, fixed in `SPECTACULAR_SETTINGS["ENUM_NAME_OVERRIDES"]`; the
  codes are integers with `minimum: 200` and `maximum: 599`.
- `verdict.judge()`, step 5 of the Decision.
- `monitors.0023`: it refuses first while a monitor of its schema expects a code
  outside 200 to 599, naming each; then each monitor's `expected_status` X
  becomes `codes = {X}`, `classes = {}`; then `expected_status` is dropped.
  `migrate_all`'s preflight gained the same check (`monitors/preflight.py`,
  `EXPECTED_STATUS_OUT_OF_RANGE`), so every such monitor of every organization is
  named before any schema is migrated ([ADR 0036](0036-visibility-inside-an-organization.md),
  amended 2026-12-02).
- `django.contrib.postgres` in `INSTALLED_APPS`: Django refuses to start with an
  `ArrayField` without it (system check `postgres.E005`). It has no tables.

**Measured**, in one organization holding 10,003 monitors, while another
connection read a monitor every 20 ms: `0023` took 0.53 s, of which about 0.42 s
is Django starting (a run with nothing to apply took 0.41 to 0.43 s); the
slowest read waited 115 ms. Back to `0022`: 0.60 s, the slowest read 97 ms.
`migrate_all` with the preflight, over the template and two organizations, the
large one included: 0.70 s.

**Choices made while building, with what each gives and costs.**

| Choice | Options | Chosen, and why |
| --- | --- | --- |
| How the migration ships | (a) one release: refuse, convert and drop in one migration; (b) two releases: the new columns written next to `expected_status`, then dropped (design, 3.7) | (a): the table holds one row per monitor, and is held about 0.1 s per 10,000 of them. Cost: between `up` and the end of `migrate_all`, an organization not migrated yet answers 500 on its monitor routes and its checks fail, as with teams (README, _Running one_) |
| Going back | (a) refuse while a monitor expects anything but one code; (b) no way back; (c) one code again: a monitor from before gets its own, one created or changed since the smallest code it expects, a class counting as its first code (`2xx` as 200) | (c): the release can be undone at any time, and every monitor from before keeps its exact verdict. Cost: a monitor created since that expected `2xx` and is answered 204 fails on the older version until its code is changed (README, going back) |
| A 400 on `expected_status` | (a) DRF's shape: an object per key, a list's messages by position (`{"expected_status": {"codes": {"1": [...]}}}`, as the design shows); (b) one flat list of messages, `"codes[1]: ..."`, built by hand | (a): no code, the shape the design and DRF document, and a client can find the value it sent. Cost: the documented 400 (`FieldErrors`) now says that a field's messages are a list, or an object for a field that takes one; a client that reads 400s handles both |
| Both lists in a `PATCH` | (a) DRF's partial update, which skips a key left out, so `{"classes": ["2xx"]}` would keep the stored codes; (b) each list required in every write | (b), as decided: a write replaces the pair, so nobody keeps a list they did not see. Cost: a small `ListField` that is required in a `PATCH` too (`ListInEveryWrite`) |
| What the preflight refuses | (a) codes from 100 to 199, which the validators allowed; (b) any code outside 200 to 599 | (b): the same rule as the new constraint, so a value written around the validators (0, 600) stops the release the same way instead of failing the migration halfway |

**When to revisit.**

- An organization holds more than about 100,000 monitors (`SELECT count(*) FROM
  monitors` in its schema): a migration that rewrites every monitor then holds
  the table about a second, and the scheduler's claim waits as long. Ship such a
  change in two releases.
- Clients send one list in a `PATCH` and are refused (support asked why more
  than once): accept a change of one list, the other kept.
- Generated clients cannot read a 400 that is a list or an object (a client team
  asks): a flat list of messages for nested fields, option (b) above.
- Every deployed database has applied `monitors.0023` (no deployment runs a
  version older than the one that brings it): `EXPECTED_STATUS_OUT_OF_RANGE` can
  leave `PREFLIGHT_CHECKS`, as ADR 0036 says of its own check; the migration
  keeps its refusal.

## Amended 2026-12-14: a TLS failure is `tls`

**What changed.** `Check.ErrorType` gains `tls`. `checks._classify` walks the
exception chain, as it already did for a refused connection, and an
`ssl.SSLError` anywhere in it (`SSLCertVerificationError` included) gives
`tls`. Until now those failures fell under `error`. The check stays `down`, as
before: only the cause is named. A handshake that times out stays `timeout`:
`httpx.TimeoutException` is matched first, as it was.

**Why.** A certificate the server presented, valid or not, is a fact about the
service: an expired or self-signed certificate, or one for another name, is the
service's failure and must read as such. Pulse-side network failures (ADR
0057) will judge some connection failures again; `tls` is a class they never
touch, so it has to be told apart from `error` first.

| Choice | Options | Chosen, and why |
| --- | --- | --- |
| What counts as TLS | (a) any `ssl.SSLError` in the chain; (b) certificate failures only (`SSLCertVerificationError`), other handshake errors left as `error` | (a): a protocol version or cipher the server refuses is the service's configuration too. Cost: a connection closed by a middlebox in the middle of a handshake (`SSLEOFError`) reads as `tls`, though the path may be at fault. `ConnectionResetError` is not an `SSLError` and stays `error` |
| The migration | (a) `AlterField` with the new choice; (b) a check constraint on `error_type` | (a): `error_type` has no constraint today and its values are checked by the code that writes them. `0029` changes nothing in the database (`sqlmigrate` prints a no-op) |

**What a client sees.** One more value in `error_type` (`ErrorTypeEnum`) and one
more key, `tls`, in the breakdown's `errors`. Both help texts now say values may
be added (ADR 0041). Checks stored before this release keep `error`: no row is
rewritten.

**When to revisit.** Operators ask why a failing check is `tls` when the
service's certificate is valid (a middlebox cutting handshakes): split
`SSLEOFError` out under `error`.

## Amended 2026-12-14: the outcome `invalid`, read before it is written

**What changed.** `CheckOutcome` gains `invalid`: a check that judged nothing,
because its connection failed while Pulse's own path to that network failed too
([ADR 0057](0057-pulse-side-network-failures.md)). `ck_check_outcome` allows it.
This release only reads it: no code writes it until the next one (ADR 0057, "Two
releases").

- `verdict.passed` is `outcome in (up, degraded)`. It was `outcome != down`, which
  would read `invalid` as a pass.
- The incident rules read judged checks only: an invalid check neither counts as a
  failure nor breaks a run of them.
- Uptime, coverage, the hourly roll-up and the breakdown leave it out; the roll-up
  counts it in `check_hours.invalid_checks`, every other column counting judged
  checks only, and the breakdown shows it under `outcomes.invalid`.

**What a client sees.** One more value in `outcome` and one more key in the
breakdown's `outcomes`. `checks` in the uptime and the breakdown is the number of
judged checks.

**When to revisit.** As ADR 0057.
