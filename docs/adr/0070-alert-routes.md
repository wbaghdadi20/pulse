# 70. Alert routes

- Status: accepted. Built 2026-12-26: the tables, who an opening goes to, an incident's
  severity, what a purge does to a route. No endpoint yet: until there is one, every
  destination has one route without filters and receives everything, as before.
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

A monitor set to `override` leaves out the organization's routes. Its fallback routes
stand in when the monitor has no usable route of its own at all. A route of its own that
a filter leaves out still counts: somebody chose that filter, nothing is broken.

- A monitor has a severity, `info`, `warning` or `critical` (the default). **An incident
  keeps the one its monitor had when it opened**, and the webhook body says it
  (`severity`).
- An opening is routed by **the monitor row it locks**, not by the one its check read
  earlier: a monitor that changed team or contact meanwhile tells the new one.
- **An ending reads no route.** It goes to those told the opening (ADR 0054).
- An opening that matches nothing makes its notification with no delivery, and one line,
  `alert_not_routed`, with the alert's and the monitor's ids and the reason:
  `no_matching_route`, or `destination_not_usable` when the destination of a matching
  route is switched off or deleted.

`monitors.routing.Routes` is the one function that decides, for a real opening and for
whatever will show in advance who would be told.

## Options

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
| Its destination | disabled, `target_purged`. The emptied row stays while the route names it, until an admin deletes the route | deleted | deleted |
| The monitor it names | `monitor_id` null and disabled, `target_purged` | the same | deleted |

| Option for a route that names a purged monitor | Gives | Costs |
| --- | --- | --- |
| **Keep it, disabled, with the reason** (chosen) | an admin sees what stopped and why | a row somebody must delete |
| Cascade | nothing to clean | the route is gone and nobody is told |
| Only empty the filter | one statement | the route now matches **every** monitor |

Every change is in the audit log, by `system`, in the purge's transaction, with the old
`monitor_id`. A purge that must wait changes no route.

A team that a route names cannot be deleted: its foreign key refuses.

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
- A destination emptied: as in the table above.
- A monitor deleted: as in the table above. The monitor's own destinations are marked
  deleted and due, so the destination step of the same run purges them.

This release's services treat the routes first, so the triggers find nothing left. The
exception is a monitor's own destinations: nothing makes one yet, and the change that
does must also purge them in `monitors/purge.py` before these triggers go.

**Proven with the previous release's code** (main at `361286e5`) on a database this
migration had upgraded: an opening reached all four usable destinations, one made after
the rollback included; the night's purge removed or emptied everything due with no
failure, and the second night found nothing. Without the triggers the same run failed for 2 of its
3 objects. Its own tests for monitors, notifications and teams: 2,498 passed; the 35
that failed and 7 errors are tests of older migrations undone under newer tables, a
list of columns, and two tests that change a destination's id by hand.

What a rollback still changes:

- **Every alert goes to every usable organization destination again**, whatever the
  routes say. Personal and monitors' own destinations get nothing.
- Deleting a team that a route names answers 500 instead of a 409. Nothing is deleted,
  and no secret is involved. The previous release maps one constraint by name, to "has
  1 monitor", which would be false here.

### The migration itself

It locks `teams`, `monitors`, `incidents` and `destinations` in the order an opening
takes them. Without that, an opening of the serving release and the migration waited for
each other, and Postgres ended the opening ("deadlock detected", reproduced on two
connections). With 5,001 monitors, 200,001 incidents and 43 destinations its statements
took 0.12 to 0.20 s in six runs: checks of that organization wait that long.
It rewrites no table: each new column has a constant default.

## Limits

Defaults in `orgs/limits.py`, per organization later. Only named now: each is enforced
by the change that lets people create the thing.

| Limit | Default | Evidence, or the assumption and how to check it |
| --- | --- | --- |
| Organization destinations | 40 | With 40 + 5 + 5 = 50 receivers that all hang, the last one's first try comes after 253 s; with 60, after 303 s, past the 5 minutes planned before a fallback. Simulated from the pacing of ADR 0054 (4 processes, 2 at once per organization, a 10 s timeout), without the hourly quota or mail. Check with a run of a real alert storm |
| Destinations per person, and per monitor | 5, 5 | Assumed: one of each type and a spare. Check the largest counts in use |
| Organization routes | 200 | Measured above at 200 |
| Routes per person, and per monitor | 10, 10 | Assumed: two per destination. An event reads at most 200 + 10 + 10 |
| Tags | 100 | Measured above with every route carrying 100 |
| Tags per monitor | 20 | A page of 100 monitors then carries 2,000, about 70 KB. Check on real tags |

A limit per layer, not one for all: any member could otherwise fill it with personal
destinations, and an admin could not add the on-call channel.

What they add up to:

- One event reaches at most 50 destinations, one delivery each; one incident, with its
  one ending, makes at most 100 deliveries.
- If all 50 receivers fail, one event needs about 650 attempts (13 each, simulated),
  more than the organization's hourly 600 (`deliveries_per_hour`): its other alerts
  wait. Other organizations' do not.
- If they work, 600 an hour is six incidents at the largest fan-out, or fifty monitors
  going down and recovering with 6 destinations each.

## Known limits

- Whoever may change a monitor may lower its severity, and so take it out of a
  critical-only route. They could already change its URL or put it in maintenance.
- Nothing shows a route, nor a tag, nor changes a severity, through the API yet.
- `alert_routes.contact_id` is a membership id in another schema, with no foreign key.
  Nothing writes one yet: the change that does also checks it, and disables the route
  when the person leaves.
- An `incidents` row from before this release, or written by the previous one, is
  `critical`.

## When to revisit

- One release after this one: drop the triggers, their functions and
  `destinations.needs_route`, marked `# contract:`.
- `alert_not_routed` lines in an organization that has destinations: somebody expects an
  alert that no route sends. Show it where they look, not only in the log.
- Reading the routes shows in the time of an opening: more than 200 routes, or tags on
  most of them.
- An alert storm in which first tries come later than 5 minutes: fewer destinations per
  organization, or more deliveries at once.
- An organization asks for a filter that is not "all of these": routes that exclude, or
  a rule language. Several routes to one destination already say "or".
