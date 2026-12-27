# 70. Alert routes

- Status: accepted. Built 2026-12-26: the tables, who an opening goes to, an incident's
  severity, what a purge does to a route; then the organization's routes and a monitor's
  severity through the API, the default route and its warning; then the
  preview of who would be told; then the fallback; then routes by team; then tags, on
  monitors and as a filter of routes. Not built: personal and monitors' own routes, and
  making a fallback route or setting `alert_mode` through the API: until then nobody can
  have a fallback.
  Changed 2026-12-27, before the merge: filters are judged before a destination's state,
  and a destination's purge leaves the routes to it enabled; a fallback tells only the
  backups chosen when the incident opened.
- Builds on: [ADR 0003](0003-database-enforced-rules.md) (rules the database holds),
  [ADR 0041](0041-releases-that-stay-compatible.md) (expand, then contract),
  [ADR 0044](0044-audit-log.md) (audit), [ADR 0046](0046-destinations.md)
  (destinations), [ADR 0054](0054-delivery-per-destination.md) (deliveries),
  [ADR 0059](0059-purge.md) (the purge; its section "Routes" is settled here).

## Context

Every active destination of an organization gets every alert. A team that wants
everything in a channel and only critical outages on its on-call receiver cannot say so,
and an alert that reaches nobody looks like one that was sent.

A route says which alerts go to a destination. It must never fail silently: not when
what it names is removed, not during an upgrade, not after a rollback.

## Decision

A route sends to one destination. Each of its filters is empty (anything) or names one
value: the monitor, its team, its contact, its tags (any of them), the incident's kind,
a lowest severity. **All its filters must match.** A destination that several routes
match is told once.

Three layers, by whose the route is:

| Layer | Sends to | Applies |
| --- | --- | --- |
| `organization` | the organization's destinations | when the monitor's `alert_mode` is `additive`; a fallback route only as below |
| `personal` | a person's own destination | when that person is the monitor's contact |
| `monitor` | the monitor's own destination | always, for that monitor |

A monitor set to `override` leaves out the organization's routes, but not its fallback
routes.

**Filters are judged first, then whether a destination can be used** (active, not
deleted). A *primary* is a destination of the organization or of the monitor that a
matching route, not a fallback one, sends to; a *backup*, one that a matching fallback
route sends to. In this order:

| An opening whose | is told to | reason |
| --- | --- | --- |
| primaries include a usable one | every usable primary; the backups stand by | none |
| primaries are all switched off, deleted or purged | the usable backups, now | `destination_not_usable` |
| monitor is set to `override` and has no enabled route of its own at all | the usable backups, now | `no_own_route` |
| event matches no route to a primary, otherwise | nobody, no backup either | `no_matching_route` |

- A route that a filter leaves out was left out on purpose: no backup takes its place,
  whatever became of its destination. Somebody disabling every route of an `override`
  monitor is the third row, not the last.
- **The contact's own destination is told besides, and decides nothing**: it is no
  primary, stops no backup and changes no reason. An alert only it receives counts as
  not covered.
- The backups that stand by are those a later failure of the primaries may tell. They are
  kept with the alert ("The fallback", below).

- A monitor has a severity, `info`, `warning` or `critical` (the default). **An incident
  keeps the one its monitor had when it opened**, and the webhook body says it
  (`severity`). The body says the monitor's team too (_The team_).
- An opening is routed by **the monitor row it locks**, not by the one its check read
  earlier: a monitor that changed team or contact meanwhile tells the new one.
- **An ending reads no route.** It goes to those told the opening (ADR 0054).
- An opening told to no destination of the organization or of the monitor writes one
  line, `alert_not_routed`, with the alert's and the monitor's ids and the reason above.

`monitors.routing.Routes.decide` is the one function that decides, for a real opening and
for what shows in advance who would be told.

### Who manages the organization's routes

The owner and admins, behind their second factor (`MANAGE_ROUTES`), at
`/t/<slug>/routes/`; members may not list them. Never an API key: a leaked one could
silence the on-call receiver, or send it nothing but noise. **No recent password**: a
route sends only to a destination the organization has, and adding one, or giving one a
new address, asks for it (ADR 0046). A stolen session can still disable routes, as it can
switch a destination off; the warning and the audit log show it.

A `PATCH` may change the destination and any filter, never the layer.

### The default route

The first destination of an organization, when no other is live, gets a route without
filters in its own transaction; a later one gets none. Nothing refuses to remove the last
route without filters: `GET /t/<slug>/` then has the warning `no_default_destination`,
which every member and key sees.

| Option for a new destination | Gives | Costs |
| --- | --- | --- |
| **Only the first gets a route** (chosen) | alerts arrive with no more setup; a second receiver gets only what somebody chose | a script that adds destinations must also add routes, said in the upgrade notes |
| Every one gets a route without filters | as before the upgrade | an on-call receiver made for critical alerts gets everything until its route is changed |
| None does | the simplest rule | a new organization is not alerted until somebody finds routes |

So that a silent destination does not look like a working one, every answer that shows a
destination has `routed`, whether an enabled route names it, and so does its test,
as it is when the test is sent. It says nothing of filters: a route to a monitor that
never fails counts.

Who is first is decided under the organization's row lock, which also makes the counts
below hold. It is `FOR NO KEY UPDATE`: a change that waits here for a purge must not hold
up what only names the organization. With `FOR UPDATE`, a mail of that organization
waited for its row, under the lock every organization's mail shares, so others' mail
waited too (reproduced beside a purge held open; `test_route_races.py` holds it). The deletion of a destination does not take that lock: when the only one is
deleted while another is made, the new one may count the old as live and get no route.
The warning says so; locking every deletion for it is not worth it.

### What a change names

Under the organization's lock, a change locks the monitor it names (`FOR KEY SHARE`, so
a purge skips it until the next night), then its destination (`FOR SHARE`, so a deletion
waits), then the route. Its tags need no lock of their own: the deletion of a tag takes
the organization's too. A deleted or unknown one is a `400` on its field, the same for
another organization's.

| Option | Gives | Costs |
| --- | --- | --- |
| **Lock what is named** (chosen) | a deleted row is seen, not only one that is gone; nothing to map from a database error | one short lock each |
| Check the foreign keys at each statement | no lock | a destination deleted (its row stays) a moment before would be accepted |

Of a team, reading it is enough: its deletion takes the organization's lock too, so none
goes between the reading and the commit.

### Deleting a destination that routes name

An enabled route that names a destination says that somebody counts on it. Its deletion
answers `409` `destination_in_use` unless the request has `?confirm=true`; while an
incident is open, `open_incidents` comes first, as before. Both carry `count` (open
incidents it was told of or may still be, "The fallback"), `routes` (enabled ones), `fallback_routes` (of those) and
`uncovered_monitors`: how many are `routed` now and would not be after the change, a
backup that takes over counted. A new address alone leaves it at 0.

`uncovered_monitors` matches every monitor of the organization, so it is worked out
before the transaction: no lock waits for it. It can be a moment old, and it never
decides the answer. It costs about what `?routed=` does (below): at most 170 ms with
1,000 monitors and 712 ms with 5,000, once for each deletion not confirmed yet.

| Request without `?confirm=true` | Answer |
| --- | --- |
| New address, open incidents | `409` `open_incidents` |
| New address, only routes | goes ahead: nobody loses an alert, and it asks for a recent password already |
| Delete, open incidents | `409` `open_incidents` |
| Delete, none open, an enabled route names it | `409` `destination_in_use` |
| Switch off | goes ahead: the way to stop a leaked URL at once. The warning shows the effect |

| Option for a deletion | Gives | Costs |
| --- | --- | --- |
| **Ask for a confirmation** (chosen) | nobody loses an alert without being told how many routes stop | a script that deletes destinations must send `?confirm=true`, said in the upgrade notes |
| Refuse until the routes are gone | no route to nothing | the default route makes every deletion two requests, and a restore brings no route back |
| Say nothing | as before | an on-call receiver goes, and the first outage shows it |

The routes are counted under the destination's lock, which a new route shares, so one
made meanwhile is either counted or refused. One enabled in that very moment may be
missed: the deletion then goes ahead unasked, and the route sends nothing until the
destination is restored.

### Enabling a route that lost its monitor

A route that a purge disabled is enabled only by a request that says `monitor_id` again,
`null` for every monitor on purpose: its filter is gone, and enabling it as it is would
send every monitor's alerts there.

### Seeing it in advance

`GET /t/<slug>/monitors/<id>/routing/` says who would be told if an incident of each kind
opened now, by which route, and why no primary. Every monitor has `routed`: whether an
availability incident would be told to a destination of the organization or of the
monitor, a fallback one included. `?routed=false` lists those that would not.

| Field, per kind | Says |
| --- | --- |
| `coverage` | `primary`, `fallback` (the backups in their place) or `none` |
| `reason` | why no primary, as in the table above; null with `primary` |
| `destinations` | those told at the opening, each by its route, with `fallback` true or false |
| `standby` | the usable backups that a later failure of every primary may tell |
| `personal_not_shown` | how many more are told: other people's own |

- **The next incident, not the open one.** An open incident keeps its severity and its
  ending reads no route, so neither it nor a maintenance window changes the answer.
  `open_incidents` counts them: a route changed now is for the one after.
- **The contact's own destination does not make a monitor `routed`.** It may be the only
  one told; its person may be asleep or gone, and nobody else would know.
- `routed` asks about availability alone: every monitor can go down, and only one with a
  slow-response threshold can be slow. The preview answers for both kinds.
- A deleted monitor's `routed` is `false`: it opens no incident.

| Who sees a destination in it | Gives | Costs |
| --- | --- | --- |
| **The organization's and the monitor's own: every reader. A personal one: its person, the owner and admins; a count for everyone else, and for every API key** (chosen) | nobody takes a monitor for silent when a colleague hears of it; no personal name is shown | a member learns that the contact has a destination of their own |
| Personal ones left out, uncounted | nothing learnt | a colleague is told and nobody can see that somebody is |
| Every one named | the simplest rule | a personal destination's name is its person's words, and may say how to reach them |

No answer has a URL or an address, not even the shortened form the owner and admins see
(ADR 0046). An owner or admin whose session has not proven the second factor sees what a
member does: `/destinations/` refuses them.

| How a page knows `routed` | Gives | Costs |
| --- | --- | --- |
| **The page's monitors matched in memory, in two queries** (chosen): their tags, the routes | the rule of a real opening; the same cost for 1 or 100 monitors | each view must ask for it; one that forgets answers an error, never a wrong `false` |
| A subquery in the monitors' query | no query more | the rules a second time, in SQL, free to disagree |
| Stored on the monitor | a plain filter | every change of a route, a destination, a tag or a contact would rewrite monitors |

`coverage`, `reason` and `standby` read the same for everybody: a colleague's own
destination, on or off, changes none of them.

`?routed=` matches every monitor the other filters leave, then reads the page. A monitor
is compared with the organization's routes, its own and its contact's, never with another
monitor's or person's: the work grows with monitors plus their own routes, not with one
times the other. Measured on Postgres 16, the matching with its queries, medians of 5
(of 3 at 5,000), 16 cores at a load of 13, so upper bounds:

| Routes | 100 monitors | 1,000 | 5,000 |
| --- | --- | --- | --- |
| One without filters | 5 ms | 20 ms | 86 ms |
| 20, with 2 tags each, none matching | 5 ms | 25 ms | 108 ms |
| 200, with 2 tags each, none matching | 10 ms | 55 ms | 247 ms |
| 200, with 100 tags each, none matching | 10 ms | 61 ms | 280 ms |
| 200 without filters, all matching | 15 ms | 98 ms | 402 ms |
| 1 of each monitor's own, none matching | 5 ms | 33 ms | 180 ms |
| 10 of each monitor's own (the limit), none matching | 8 ms | 76 ms | 452 ms |
| 10 of each of 50 contacts' own (the limit), none matching | 8 ms | 25 ms | 107 ms |
| These limits together: 200 with 100 tags, 10 own, 10 of each contact | 23 ms | 126 ms | 559 ms |

A page of 100 monitors costs 3 to 26 ms more for `routed`, whatever the organization's
size. Reading a list of N unrouted monitors page by page matches all of them once a page.

**It may not keep every API process.** An API process answers one request at a time and
there are two, so a few such requests together would keep `/health` and every other
organization waiting. `?routed=` counts as a report of ADR 0065, part 6: half a second in
any process, a second in five for all of the organization's reports and filters together,
then one of the places that leave a process free, else `429` `long_reports_at_once`; past
20 s, `503`. The page and its count are read inside that time too. The list without
`?routed=` is not held to it.

| Option | Gives | Costs |
| --- | --- | --- |
| **The reports' time, shared with them** (chosen) | one bound for all long reads of an organization; none of it is met under half a second a request and a second in five | a large one that reads its report may have to ask for the filter again, and the other way round |
| A time of its own | neither waits for the other | twice the free time for each organization, so `/health` may wait longer |
| Always in a place | simpler | a "check now" that hangs refuses everybody's filter |

Two gunicorn processes, 100 routes, 20 clients asking for `?routed=false&limit=1` without
a pause for 8 s; the longer of two runs, on a shared machine at a load of 15 on 16 cores:

| Monitors | Longest wait of `/health` without the bound | with it | Filters answered without | with |
| --- | --- | --- | --- | --- |
| 1,000 | 0.9 s | 0.8 s | 200 to 208 | 108 to 122, the others `429` |
| 5,000 | 2.7 s | 1.8 s (0.8 s in the other run) | 76 to 80 | 37 to 39, the others `429` |

The median wait at 5,000 fell from 2.5 to 2.7 s to 0.4 s. With nobody else there, one
filter took 0.13 to 0.2 s at 1,000 monitors and 0.26 to 0.28 s at 5,000, so it needed no
place.

`routed` asks for the whole decision, though the first usable route would answer it. A
shortcut would be faster where many routes match (106 ms, not 417, with 200 without
filters), and no faster in the worst case above, where reading the routes takes most of
the time. It would also be a second reading of the rules, free to disagree.

The warning `no_default_destination` does not say how many monitors are not `routed`.
`GET /t/<slug>/` is read often, and the count costs more than the rest of its answer:

| `GET /t/<slug>/`, 100 routes, medians of 15 | without the count | with it |
| --- | --- | --- |
| 1,000 monitors | 5 ms | 30 ms |
| 5,000 monitors | 7 ms | 159 ms |

`GET /t/<slug>/monitors/?routed=false&limit=1` has it, as `count`, for whoever asks.

### The fallback

An organization's route marked `is_fallback` tells its destination, a backup, only when
the primaries do not hear: at the opening when all are off, or when they are tried and
the opening **reaches none of them**. One broken receiver then does not leave an outage
unheard.

**The opening chooses, a failure only uses the choice.** With its notification, in one
statement and only once, the alert keeps:

| Column | Holds |
| --- | --- |
| `alerts.routing_reason` | why no primary was told, as above; null when one was |
| `alerts.backups` | the backups that stand by, by route: `[{"route": 4, "destination": 9}]`; at most 200, the limit of routes |

At a failure, one of them is told if its route still exists, is enabled, is a fallback
and sends to that same destination, and the destination is usable. Filters are not
matched again.

| While the incident is open | Its backups |
| --- | --- |
| A fallback route is made, widened, or sent to another destination | nobody new is told |
| A filter of a fallback route changes; the monitor changes team, contact, tags, severity or mode | those chosen at the opening still are: an ordinary change is for the next incident |
| The route is disabled or deleted, or its destination switched off or deleted | not told: taking back always wins |
| A backup that was off is switched on before the failure | told: it was chosen at the opening |

An opening made by an earlier release, or during a rollback, chose nothing: its failure
tells nobody. Nothing is guessed.

| Who a failure tells | Gives | Costs |
| --- | --- | --- |
| **The list on the alert** (chosen) | written in the opening's own transaction, by the app that owns the routes; ids only | no foreign key: an id that is gone is not used |
| The routes, matched again at the failure | nothing to store | an ordinary change during an outage sends an earlier incident to people who were never meant to hear it, such as the monitor's new team |
| A table with foreign keys | the database holds the ids | up to 200 rows an opening, and a purge rule and locks for each |
| Deliveries in a state "standby" | visible in the log | a state every query of the delivery machine must leave out |

**What counts as reaching nobody**, all of these:

- the incident is still open, and this was its opening (an ending never falls back: it
  goes to whoever was told);
- the opening had deliveries. One that no route matched did not fail
  (`alert_not_routed`);
- none is `sent`;
- and either none is still tried, or the first attempt at any of them is 5 minutes old
  (`FALLBACK_AFTER`).

**Only the organization's and the monitor's destinations count here.** The contact's own
copy, sent, waiting or failed, neither stops the backup nor starts the 5 minutes, and a
message never names or counts it. It is one person's, who may be asleep.

`expired` and `skipped` count as `failed` does: the alert reached nobody either way.

**An organization's restore ends the question for every opening before it**: nothing made
before a deletion is current after it (ADR 0061). It sets `fallback_at` on the openings
under way that have none, without a reason, so the alert's `fallback` stays null. The
deliveries it skips (`organization_was_deleted`, whoever they were for) say it too, but
an opening whose deliveries had all ended, or whose last is still being sent, has none.
They are read as well, for a restore done by the previous release, which sets no
`fallback_at`.

**Too old.** An opening past the age limit of any delivery (`PULSE_DELIVERY_MAX_AGE_HOURS`
from the event, ADR 0054) is decided and goes to nobody: its fallback would expire
untried like the others.

| When | Gives | Costs |
| --- | --- | --- |
| Only once every delivery has ended | never both told | a receiver that answers 503 is retried for 30 minutes: the fallback hears then |
| **At once when all have ended, else after 5 minutes; the retries go on** (chosen) | a refusal costs no wait; a receiver's short restart brings no second message | both are told when the first recovers later; the second's message says it is a fallback |
| At the first failure | the fastest | one 503 during a deploy tells the backup |

Five minutes: with the delays of ADR 0054, a receiver that answers at once has then
failed 5 times (200,000 simulated deliveries: mean 5.1, never fewer than 5). Counted
from the first attempt, not from the incident: while the queue is late no destination has
failed. A receiver that hangs does not hold the backup up: each destination has one
attempt at a time, and the backup's is its own. That five failures tell an outage from a
restart is an assumption: check it by counting the fallbacks whose first destination was
`sent` later.

**Decided once.** In one transaction: the incident is locked, one conditional `UPDATE`
sets `notifications.fallback_at` if all of the above still holds, and the deliveries are
inserted with `fallback` true. It is set too when there is nobody to tell, with
`fallback_reason`: `no_matching_route` (no fallback route matched, or none that did still
stands), `destination_not_usable` or `too_old`. An opening whose primaries were all off,
or an `override` without a route of its own, is decided at the opening in the same way,
with somebody to tell or not: there is no second round.

- The incident's lock makes its end wait. The ending then sees the new deliveries and
  goes to them too. Without it, the fallback was told "opened" and never "resolved"
  (reproduced on two connections). A recovery reads its clock once it has the lock, so
  it is never dated before a decision it waited for.
- Nothing in it waits for a lock: an incident another transaction holds is skipped
  (`SKIP LOCKED`) and left to the next sweep. A held row in one organization cannot hold
  the sweep of the others.
- The routes are read without a lock. One disabled while the decision runs may still be
  used; a destination switched off or deleted stops the message until its claim.
  Switching the destination off is therefore what to do in an emergency.
- A worker killed before the commit leaves nothing, and the sweep decides; killed after
  it, the deliveries are rows as any other and the sweep queues them (tried at every
  statement).
- A manual retry, a late success or a later failure changes nothing once decided.

**A backup's address.** A new address, or a deletion, asks for a confirmation
(`409` `open_incidents`) while an open incident was told to the destination or may still
fall back to it: the old alert would go to the new address.

**Who asks.** A worker, after each claim or attempt that ended without sending, unless
its message comes again in 2 seconds, in a transaction of its own; and the sweep
(ADR 0062), for what no worker decided: a worker killed, a destination switched off, five
minutes that pass between two attempts.

| Option | Gives | Costs |
| --- | --- | --- |
| Inside `record` | one transaction less | it holds a delivery and would take the incident, while deleting a monitor holds the incident and takes deliveries: a deadlock |
| A message queued for minute 5 | exact timing | it can be lost, so the sweep is needed anyway |
| **After the attempt, and the sweep** (chosen) | no state but the row; at once after a refusal | at 5 minutes, up to a minute late, or more while the `deliveries` queue is over a minute deep and no sweep runs |

The sweep queues every organization's lost messages before it decides any fallback, so
no organization's alerts wait for another's fallbacks.

**No organization always waits for another.** When many organizations' receivers fail
together (a chat provider is down), there can be more to decide than one sweep has time
for. An organization has a turn of at most 20 decisions. No turn begins once the sweep is
30 seconds old, except the first, so queueing that took all the time does not stop the
fallbacks altogether. The next sweep starts with the organization after the last that
began a turn, and goes round: each has its second turn only after all the others had one.
The place is kept before each turn, so an organization whose turn hangs until the sweep is
killed does not stop those after it.

| Where the next sweep starts | Gives | Costs |
| --- | --- | --- |
| Always with the oldest organization | nothing to keep | the newest wait until the older ones have nothing left |
| By the minute, or at random | nothing to keep | no bound on the wait: a sweep that is skipped can repeat the order, and chance can too |
| **After the last that began a turn, kept in Redis** (chosen) | the wait is bounded by the number of organizations, also when a sweep is killed | one key, written once for each turn; lost with Redis, or when that organization is deleted, one sweep starts with the oldest again |
| The same, written at the end of a sweep | one write a sweep | a sweep killed in a turn starts there again, for ever if that turn always hangs |
| The same, in a table of `public` | survives Redis | a migration and a write, for a value whose loss costs one sweep's order |

`fallbacks_swept` logs each pass that decided or left something: how many were decided,
how many organizations were left, and `duration_ms`.

**What is said.** A webhook's body has `fallback`, true or false. The words of a fallback
opening name the first shared destination that failed, a code and how many more:
"Fallback: general failed (503), and 2 more." Never where it points. The ending keeps the
mark. The delivery log shows `fallback`; an alert shows:

| Field | Values |
| --- | --- |
| `routed` | whether a destination of the organization or of the monitor was told |
| `routing_reason` | as stored; null when a primary was told, for an ending, and for an older alert |
| `fallback` | read from the fallback deliveries as they are now: `pending`, `sent` (one accepted it), `not_sent` (all ended without). With none: `fallback_reason`. null: not decided |
| `fallback_used` | true for `pending`, `sent` and `not_sent` |

`sent` means what it means on a delivery. A backup that waits for a slot of the hour reads
`pending`; one that expired untried, `not_sent`. No setting changed later changes an
answer.

`monitors` 0050 adds the two columns of `alerts`; `notifications` 0011 those of
`notifications` and 0012 `deliveries.fallback`: one served table each, as below. The
previous release leaves them at their defaults and decides nothing.

### The team

`team_id` matches the monitors that are in the team **when the incident opens**, read from
the monitor row the opening locks. A monitor added to the team later is covered with no
new route; one moved out goes by its new team from its next incident on. An incident open
during the move keeps those it told and the backups it chose (_The fallback_). One in no
team matches no route with a team.

A team that a route names cannot be deleted: `409`, with how many routes, disabled ones
too. They are counted under the organization's lock, which every change of a route takes,
so the count is exact and a route made meanwhile gets a `400`. The foreign key stays
underneath.

| Option for deleting a team that routes name | Gives | Costs |
| --- | --- | --- |
| **Refuse it** (chosen) | nothing stops being alerted, and nothing widens, without somebody deciding | the routes must be changed first; monitors and API keys ask the same |
| Disable them with a reason, as a purge does | one call | a team's on-call channel goes silent as a side effect of tidying up. A purge has nobody to ask; here the caller is there |
| Only empty the filter | one call | the route now matches **every** monitor |

The webhook body has `team`, `{"id", "name"}` or `null`, so that a receiver can sort
alerts without a list of monitors of its own.

| Option for which team it says | Gives | Costs |
| --- | --- | --- |
| **The monitor's when the alert is made** (chosen) | an opening says the team its routes matched; an ending says who has the monitor now; every retry of an alert says the same | an opening and its ending can differ, so a receiver matches them by `incident_id` |
| The one at the opening, kept on the incident | both say the same | a column; after a move, an ending names a team that no longer has the monitor |
| Read at each attempt | always the newest name | two attempts of one delivery with different bodies |

An ending reads the team again from the database: the check that ends an incident read its
monitor before it probed. It does not lock the monitor, so a move not committed yet comes
after it. That is one more query per alert.

### Tags

A tag is a label of the organization that monitors carry and routes filter on: twelve
payment monitors need one route, and the thirteenth, once tagged, is not missed.

| Who | May | Because |
| --- | --- | --- |
| Owner, admins (`MANAGE_TAGS`) | make, rename and delete tags | routes depend on this vocabulary |
| The lead of the monitor's team, and above (`TAG_MONITOR`) | put a tag on the monitor, take it off | it decides which routes reach the monitor, as its severity does |
| Every member, every key | read them | they read the monitors |

Keys may do both, as their role would: a tag names no receiver. A monitor's contact gets
no right from being it.

**A name** is lowercase `a` to `z`, digits, `-` and `_`, at most 50 characters, held by
`ck_tag_name` and `uq_tag_name`.

| Option | Gives | Costs |
| --- | --- | --- |
| **Refuse anything else, a capital too** (chosen) | two names that look the same are the same: no rule for case, accents or look-alike letters | no tag in another alphabet |
| Lowercase what is sent | `Payments` is accepted | a client gets back another name than it sent |
| Any text, unique ignoring case | every alphabet | `é` written in two ways, and a Cyrillic `а`, make two tags that look like one, and a route misses half its monitors |

**A tag that a route filters on is not deleted**, the route disabled or not: `409`
`tag_in_use` with the routes' ids. A route without its last tag would match every
monitor. The foreign key of `route_tags` refuses, checked at the `DELETE`, so no reader
has to be asked first. On monitors the tag simply goes, deleted monitors included, and
`tag.deleted` says from how many: listing them would make an entry as large as the
organization.

**On a route**, `tag_ids` is the whole list: a change replaces it, and an empty one is no
filter. The monitors that have any of the tags match. A route that a purge disabled
keeps its tags.

| Option for a change of a route's tags | Gives | Costs |
| --- | --- | --- |
| **The whole list in the `PATCH`** (chosen) | one request and one audit entry, as for the other filters | of two admins who change it at once, the last one wins |
| A `PUT` and a `DELETE` per tag, as on a monitor | two changes at once both stay | taking the last tag off by itself widens the route to every monitor |

Locks: a change of a tag takes the organization's row, then the tag `FOR UPDATE`. Tagging
a monitor takes the monitor `FOR NO KEY UPDATE`, for the count and for the team it is in
now, then the tag `FOR KEY SHARE`: a deletion waits, and takes the new link too. Without
that lock the link's foreign key failed at the commit, a 500 (`test_tag_races.py`).
A tag's deletion and a monitor's purge both delete rows of `monitor_tags` before they
touch `route_tags`: in opposite orders they deadlock when a route of the monitor's own
has the tag.

Tags are read when an incident opens. A tag put on or taken off a monitor, or a route's
`tag_ids` changed, while an incident is open adds nobody and takes nobody away: the next
incident follows it (_The fallback_).

What tags cost, with 5,000 monitors and 200 routes, Postgres 16, a shared machine at a load of
10 to 13 on 16 threads. Medians of 7 (30 for one opening, 15 for the page, 5 for the
filter), the lowest and highest of four runs, two each before and after this change. The
decision read tags before it, so those columns take all four:

| Tags on each monitor, on each route | One opening decided | All monitors matched | `?routed=false`, the whole request |
| --- | --- | --- | --- |
| None, no route matching | 3 ms | 199 to 206 ms | 238 to 313 ms |
| 5 and 2, no route matching | 3 to 4 ms | 281 to 317 ms | 364 to 409 ms |
| 20 and 80, no route matching | 6 to 10 ms | 380 to 487 ms | 445 to 625 ms |
| None, all matching | 3 to 4 ms | 308 to 402 ms | 318 to 404 ms |
| 20 and 100 (the limits), all matching | 7 to 12 ms | 410 to 568 ms | 419 to 579 ms |

At the limits, 5,000 monitors take the filter to about its free half second, and past it on
a busy machine: it then needs one of the places above. The query that reads a page of
monitors reads their tags too, however many. A page of 100 takes 24 ms without tags (20 to
23 before), 27 to 30 with 5 on each (25 to 29) and 36 to 39 with 20 (26 to 43): no more
than the noise.

## Options

### What a filter and a destination's state decide

| Option for `override` | Gives | Costs |
| --- | --- | --- |
| **Filters first, then availability** (chosen) | whether a filter leaves an alert out never depends on a destination's state | the reason must be worked out before the destinations are looked at |
| Any usable route of the monitor counts, matching or not | one question | a warning that a critical-only route leaves out reaches the backup once that route's destination is off; and an alert whose own destination is off reaches nobody while an unrelated route is usable. Both were seen on a real opening |

A critical incident therefore does not always reach everybody a lesser one does: a
warning whose primary is off goes to the backup, and as critical it may match a second,
usable primary instead. It is always covered when the lesser one is.

### One table or three

| Option | Gives | Costs |
| --- | --- | --- |
| **One table, with its layer** (chosen) | one matcher, one list, one purge rule | a check constraint keeps the filters a layer may not have empty |
| One table per layer | no such constraint | every rule written three times |

The whole schema comes at once, though endpoints write some columns only later: a
rollback between two later releases then meets no missing column. That a route sends
only to a destination of its own layer is checked when it is written and again when it
is read; neither the layer nor the destination's scope ever changes.

### Match in SQL or in Python

| Option | Gives | Costs |
| --- | --- | --- |
| One SQL predicate | a list of monitors can be filtered in the database | a subquery per monitor and route for tags; hard to read |
| **Read the routes once, match in Python** (chosen) | plain rules, tested against a second reading of them; the cost hardly depends on tags | a filter on a list computes the ids first |

Measured on Postgres 16 with 200 routes of 100 tags each, 20 tags per monitor and no
match, the worst case; medians of 5 on a busy machine, so upper bounds:

| Monitors | One event, SQL | A page of 100, SQL | A page of 100, Python |
| --- | --- | --- | --- |
| 50 | 26 ms | 841 ms | 37 ms |
| 1,000 | 10 ms | 190 ms | 56 ms |
| 5,000 | 7 ms | 172 ms | 52 ms |

An opening reads its routes in one query and its monitor's tags in another.

### Destinations that exist, or that the previous release makes

| Option | Gives | Costs |
| --- | --- | --- |
| **The migration gives each destination not purged a route without filters, and a trigger gives one to each inserted with `needs_route`** (chosen) | every destination receives what it did: an inactive or a deleted one too, once back; one made by the previous release while it serves too | a column and a trigger, dropped one release later |
| The migration alone | nothing to drop | a destination made during the upgrade or a rollback silently receives nothing |
| "No route" means "everything" | no trigger | removing a destination's last route would send it everything |

`needs_route` is true by default in the database: the previous release does not name it.

### What a purge does to a route

| Purged | The organization's route | A personal route | The monitor's route |
| --- | --- | --- | --- |
| Its destination | stays as it is, and so does the emptied row it names, until an admin deletes the route | deleted | as the organization's |
| The monitor it names | `monitor_id` null and disabled, `target_purged` | the same | deleted |

| Option for a route that names a purged monitor | Gives | Costs |
| --- | --- | --- |
| **Keep it, disabled, with the reason** (chosen) | an admin sees what stopped and why | a row somebody must delete |
| Cascade | nothing to clean | the route is gone and nobody is told |
| Only empty the filter | one statement | the route now matches **every** monitor |

| Option for a route to a purged destination | Gives | Costs |
| --- | --- | --- |
| **Leave it enabled** (chosen) | the opening goes to the backup the day after the purge as the day before: the route matches, its destination is not usable | an enabled route to a destination that is gone; the API shows it with `destination.usable` false |
| Disable it | an admin sees what stopped | the reason turns from `destination_not_usable` to `no_matching_route` that night, and the backup stops with it |
| Disable it, and match it all the same for that reason | both | one reason with two meanings: a route that lost its monitor must never match |

Every change is in the audit log, by `system`, in the purge's transaction, with the old
`monitor_id`. A purge that must wait changes no route.

A team is never purged, and one that a route names is not deleted (_The team_).

### After a rollback

The previous release's purge knows no route. Its `DELETE` of a destination or a monitor
that a route names would be refused by the foreign key: that night's run fails for the
object, and **the destination's secret is kept past its `purge_after`**, every night
until the next upgrade. Tried with that release's code: 2 of 3 due objects failed, each
night.

| Option | Gives | Costs |
| --- | --- | --- |
| Say it in the upgrade notes | nothing to build | secrets kept longer than promised |
| Foreign keys that cascade or set null | no trigger | routes vanish, or widen to every monitor, with nothing recorded |
| **Triggers that treat the routes before the row goes** (chosen) | the old purge succeeds, secrets go on time, each route's end is in the audit log | three functions, dropped one release later |

- A destination deleted: its routes are deleted and audited, then it goes. They are not
  kept disabled, since the row they name goes. Suppressing the `DELETE` and emptying the
  row instead would keep them listed, but the old purge would record `deleted` for a row
  that stays, and find it due again every night.
  Until the next upgrade nothing reads them; after it, an alert only they matched has no
  matching route, and so no backup.
- A destination emptied: as in the table above.
- A monitor deleted: as in the table above. The monitor's own destinations are marked
  deleted and due, so the destination step of the same run purges them.

This release's services treat the routes first, so the triggers find nothing left. The
exception is a monitor's own destinations: nothing makes one yet, and the change that
does must also purge them in `monitors/purge.py` before these triggers go. It must lock
those destinations before the monitor's routes (`lock_routes_naming`), since a
destination's purge locks the destination, then its routes: the other way round, two
purges at once deadlock (reproduced with rows made by hand).

The route a trigger gives a new destination has no audit entry of its own;
`destination.created` stands for it.

**Proven with the previous release's code** (main at `361286e5`) on a database this
migration had upgraded: an opening reached all four usable destinations, one made after
the rollback included; the night's purge removed or emptied everything due with no
failure, and the second night found nothing. Without the triggers the same run failed for 2 of its
3 objects. Its own tests for monitors, notifications and teams: 2,498 passed; the 35
that failed and 7 errors are tests of older migrations undone under newer tables, a
list of columns, and two tests that change a destination's id by hand.

Tried again once a route to a purged destination stayed enabled, with `main` at
`c842aed7`: two nights, no failure; the emptied destination's route was still enabled,
the deleted one's had gone, with its audit entry.

What a rollback still changes:

- **No fallback.** An incident opened meanwhile chose no backup, so it falls back to
  nobody after the next upgrade either.
- **Every alert goes to every usable organization destination again**, whatever the
  routes say. Personal and monitors' own destinations get nothing.
- Deleting a team that a route names answers 500 instead of a 409. Nothing is deleted,
  and no secret is involved. The previous release maps one constraint by name, to "has
  1 monitor", which would be false here.

### The migration itself

The new tables reference `teams`, `monitors` and `destinations`, and `incidents` and
`monitors` get columns, while the previous release writes all four. A migration that
holds one of them and waits for another can meet a transaction that did the reverse:
Postgres then ends one of the two ("deadlock detected"), the migration or a request.

| Option | Gives | Costs |
| --- | --- | --- |
| One migration, its locks in an order the previous release follows | one file | there is no such order: an opening locks `monitors`, then `incidents`; the message of a delivery reads `incidents`, then `monitors`; deleting a team locks its row, then `monitors`, then writes `teams` |
| **Four migrations, each its own transaction, each locking one of those tables** (chosen) | whatever order a transaction takes, the migration never holds what it waits for | four files; the foreign keys are added after the tables |

- `monitors` 0046: the new tables, `incidents`. 0047: `teams`. 0048: `monitors`. 0049:
  `destinations`, with the backfill. `notifications` 0010 locks `destinations` alone too;
  `monitors` 0050 `alerts`, `notifications` 0011 `notifications` and 0012 `deliveries`.
- 0049 locks `destinations` before the new tables, as the trigger of 0048 does.
- Stopped between two, the previous release goes on, and the next run does the rest.
- `tests/monitors/test_route_migration_locks.py` holds the rule: it reads what each step
  has locked, and pauses the previous release's transactions while the steps run. With
  one migration, a team's deletion and an alert's reading ended in a deadlock there.
- With that release's own code (main at `ff1e049b`) paused between its locks, in an
  opening, the deletion of a team or a monitor, both purges and a destination's change,
  the steps and the transaction both ended, in eight cases of eight.

No step rewrites a table: each new column has a constant default. How long each holds its
table, from its first lock on it to the end of its commit, per organization:

| Step | Table | Median / max |
| --- | --- | --- |
| `notifications` 0010 | `destinations` | 2.3 / 3.8 ms |
| 0046, with `incidents` in the middle | `incidents` | 159 / 253 ms |
| 0047 | `teams` | 1.6 / 2.9 ms |
| 0048 | `monitors` | 54 / 135 ms |
| 0049 | `destinations` | 25 / 31 ms |

Measured with `migrate_all` on a quiet machine, Postgres 16, 103 schemas of up to 200
monitors, no other traffic, from Postgres's statement log. The whole run took 40 s, about
0.4 s a schema.

Most of that time is Django preparing the next statements, so 0046 changes `incidents`
last. Both orders in turn on one busy machine, 200,000 incidents, 8 runs each: 310 ms at
the median with 27 statements after the first lock, 37 ms (at most 54) with 8. Reading the
rows for the check constraint grows with them: 57 ms for 1,000,000.

The three steps of the fallback, measured in the test database on a shared machine (load
15), one schema, 8 runs each, median / max:

| Step | Table | Empty | 200,000 rows |
| --- | --- | --- | --- |
| `monitors` 0050 | `alerts` | 14 / 14 ms | 37 / 39 ms |
| `notifications` 0011 | `notifications` | 10 / 17 ms | 56 / 61 ms |
| `notifications` 0012 | `deliveries` | 2.8 / 4.4 ms | 2.8 / 4.3 ms |

The first two read every row once, for their check constraint.

Not measured: many monitors or destinations in one organization, and waits under live
traffic. The checks of an organization wait while `monitors` or `incidents` is locked. A
step waits at most 5 s for its lock, then `migrate_all` stops and can be run again.

## Limits

Defaults in `orgs/limits.py`, per organization later. All but the length of `tag_ids`
are product policy, not safety rules: they may differ per organization. Each is enforced
by the change that lets people create the thing: destinations, routes and tags of the
organization are, counted under its lock when one is made or restored, and the tags of a
monitor under the monitor's; `409` `limit_reached`. An organization already over one
keeps what it has. A deleted destination does not count, one switched off does; a
disabled route counts.

The other safety rules, never negotiable, are in the database: one delivery per
destination and event (`uq_delivery_notification_destination`), at most one opening and
one ending per incident (`uq_alert_incident_kind`).

The first destination of an organization whose routes are at the limit is refused with
that limit's `409`: made and deleted again and again, it would otherwise add a route each
time, without bound.

| Limit | Default | Evidence, or the assumption and how to check it |
| --- | --- | --- |
| Organization destinations | 40 | With 40 + 5 + 5 = 50 receivers that all hang, the last one's first try comes after 253 s; with 60, after 303 s, past the 5 minutes planned before a fallback. Simulated from the pacing of ADR 0054 (4 processes, 2 at once per organization, a 10 s timeout), without the hourly quota or mail. Check with a run of a real alert storm |
| Destinations per person, and per monitor | 5, 5 | Assumed: one of each type and a spare. Check the largest counts in use |
| Organization routes | 200 | Measured above at 200 |
| Routes per person, and per monitor | 10, 10 | Assumed: two per destination. An event reads at most 200 + 10 + 10 |
| Tags | 100 | Measured above with every route carrying 100 |
| Tags in one `tag_ids` of a route | 100, for every organization | A safety rule, checked before any lookup and before any item is looked at (`CountedListField`): the list was unbounded, and 250,000 ids held the organization's lock for 0.75 s before their `400`; DRF alone counts last, and 64 KiB of items that are no ids took 153 ms and made 1.6 MB of messages (0.1 ms now). 100 is what was measured above, and all the tags an organization may have by default |
| Tags per monitor (`tags_per_monitor`) | 20 | A page of 100 monitors then carries 2,000: 50 KB more, measured with names of 3 letters; 145 KB, computed, with the longest names. Assumed enough: a monitor has a few dimensions (service, environment, customer). Check the largest count in `monitor_tags` |
| Fallback decisions per opening | 1 | `fallback_at`, set by one conditional `UPDATE` |
| Fallback decisions per organization and sweep (`BATCH`) | 20 | A turn is then under a second, below. An organization with more openings unheard at once waits for its next turn, a sweep or more later, for each 20, unless a worker's next attempt decides first. Check with `fallbacks_swept` |
| Age of the sweep at which no further turn begins (`DECIDE_FOR_S`) | 30 s | Half its hard limit of 60 s. The longest turn computed is 0.8 s, so the other half is for turns many times slower and for a slow queueing before them |

A limit per layer, not one for all: any member could otherwise fill it with personal
destinations, and an admin could not add the on-call channel.

What a sweep decides. One decision was measured with 200 routes, the publishing of its
messages to a local Redis included (median of 20, on a shared machine at load 8); the
rest is multiplied, not run:

| Fallback destinations | One decision, measured | One turn of 20 | 100 organizations with 20 each | Turns begun in 30 s |
| --- | --- | --- | --- | --- |
| 1 | 12 ms | 0.24 s | 24 s, one sweep | about 120 |
| 5 | 15 ms | 0.3 s | 30 s, one or two sweeps | about 100 |
| 39, all but one of the 40 | 39 ms | 0.8 s | 78 s, three sweeps | about 38 |

Measured while a decision still matched the 200 routes. One that reads the alert's list
instead, with 199 routes in it, took 20, 23 and 26 ms (median of 20, publishing left out,
load 20): the same order, so the table stands.

So with 100 organizations at the largest fan-out, all failing in the same minute, the
last one's turn comes two sweeps later than the first's: about two minutes. Meanwhile one
of the four `deliveries` processes is busy with it for half of each minute.

What they add up to:

- One event reaches at most 50 destinations, one delivery each; one incident, with its
  one ending, makes at most 100 deliveries.
- Fallback destinations are among the 40, so among the 50, and their attempts count in the
  same hourly 600: an organization that has used it up hears its fallback when a slot is
  free.
- If all 50 receivers fail, one event needs about 650 attempts (13 each, simulated),
  more than the organization's hourly 600 (`deliveries_per_hour`): its other alerts
  wait. Other organizations' do not.
- If they work, 600 an hour is six incidents at the largest fan-out, or fifty monitors
  going down and recovering with 6 destinations each.

## Known limits

- Whoever may change a monitor may lower its severity, and so take it out of a
  critical-only route. They could already change its URL or put it in maintenance.
  `monitor.updated` records it.
- So may the lead of its team, or a key with that role, by taking a tag off it: a route
  on that tag no longer matches. `routed` and the preview show it; nobody is told.
  `monitor.updated` records the tags before and after.
- Nothing bounds an organization's monitors yet, so nor the work of `?routed=`. Its time is
  bounded: with enough monitors it is refused while Pulse is busy.
- **A purged destination's emptied row stays, with its name**, while a route names it:
  an admin deletes the route, and the next night's purge the row, unless a delivery
  names it too. Its secret and its configuration are gone at the first purge.
- `alert_routes.contact_id` is a membership id in another schema, with no foreign key
  (ADR 0026). It is checked when written and when the route is enabled. Nothing ends a
  membership yet: the change that does also disables the routes that name it.
- A route may name a monitor and a team that the monitor is not in. It matches nothing
  until the monitor moves there, and nothing says so.
- The monitor list has no filter by tag.
- A deleted tag is not restored, and neither are its places on monitors.
- After a rollback, the audit entry of a route that the previous release's purge deletes
  does not name its tags: the triggers that write it know none.
- A route changes who hears of the next opening only. Who was told an opening still
  hears its ending, even with the route deleted.
- An `incidents` row from before this release, or written by the previous one, is
  `critical`.
- A fallback destination can fail too. There is no next level, and no escalation when
  nobody reacts to an alert that arrived.
- The name of a destination that failed is shown to the fallback one. A name can say more
  than it should.
- An opening that no route to a primary matches has no fallback: a filter left it out.
- Which of the others failed is read at each attempt: once the first was told late, a
  fallback still being tried only says that it is one.
- An opening decided just before the age limit can still expire before its fallback is
  tried; it then reads `not_sent`.
- **The 5 minutes hold only while the organization has attempts left in its hour** (600,
  `deliveries_per_hour`, ADR 0054). Each failed attempt at the first destination uses one,
  and a backup is not exempt. SIMULATED, one shared destination and one healthy backup, 20
  runs per row, minutes from the outage until the backup is sent, endings and other
  organizations left out:

  | Monitors down together | 503 at once: median / last | without the limit | hangs 5 s: median / last | without the limit |
  | --- | --- | --- | --- | --- |
  | 50 | 6.4 / 7.3 | the same | 11 / 28 | the same |
  | 85 | 6.9 / 8.4 | the same | 17 / 61 | 17 / 51 |
  | 90 | 7.0 / 60 | 7.0 / 9.0 | 17 / 67 | 17 / 51 |
  | 100 | 7.1 / 61 | 7.1 / 9.1 | 20 / 68 | 20 / 57 |
  | 150 | 61 / 66 | 7.6 / 11 | 25 / 79 | 25 / 72 |
  | 300 | 62 / 121 | 8.1 / 14 | 27 / 126 | 27 / 100 |

  The cause is in the retries, not here: retrying a destination that is down one delivery
  at a time is a change of its own, and comes before anybody can make a fallback route.

## When to revisit

- Fallbacks often followed by a late success of the first destination: wait longer than 5
  minutes. Fallbacks for one type of destination again and again: look at that type first.
- `fallbacks_swept` lines with organizations left in several sweeps in a row, or a
  `duration_ms` near 30,000: a job of its own, or organizations decided in parallel.
- A team takes over a monitor during an outage and asks why it hears nothing: an
  explicit handoff of an open incident, a named and audited act that adds to `backups`.
- An organization asks for several levels, or for somebody to be told when nobody
  reacts: that is escalation, a design of its own.
- `limit_reached` for `tags_per_monitor` or `max_tags`: raise it for that organization,
  after measuring a page of monitors and an opening with that many. Above 100 tags, one
  route can still name only 100 (`MAX_TAGS_OF_A_ROUTE`): raise it with them.
- An organization asks for tags in its own alphabet: allow more letters, normalized
  (NFKC) and compared without case by the database.
- One release after this one: drop the triggers, their functions and
  `destinations.needs_route`, marked `# contract:`.
- `alert_not_routed` lines in an organization that has destinations: somebody expects an
  alert that no route sends, and did not see `routed`. Tell them, do not only show it.
- An organization passes 5,000 monitors, or `GET /monitors/?routed=` shows over 300 ms:
  match monitors that share a team, contact, tags, severity and mode once, or store the
  answer.
- Reading the routes shows in the time of an opening: more than 200 routes, or tags on
  most of them.
- An alert storm in which first tries come later than 5 minutes: fewer destinations per
  organization, or more deliveries at once.
- An organization asks for a filter that is not "all of these": routes that exclude, or
  a rule language. Several routes to one destination already say "or".
