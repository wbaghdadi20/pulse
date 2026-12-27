# 11. Keyset pagination next to limit/offset

- Status: accepted
- Date: 2026-11-11 (D2 Extra)

## Context

`GET /monitors/` is paginated with `?limit=&offset=` and returns a total count.
That is DRF's `LimitOffsetPagination`. It has two costs that grow with the table,
measured on the 500,000-row `checks` table since `monitors` is small:

| Query                                       | Rows read | Time    |
| ------------------------------------------- | --------- | ------- |
| first page, `OFFSET 20 LIMIT 20`            | 40        | 0.08 ms |
| last page, `OFFSET 499000 LIMIT 20`         | 499,020   | 67.9 ms |
| last page by key, `WHERE id > 499000 LIMIT 20` | 20     | 0.07 ms |
| `COUNT(*)` for the total                    | 500,000   | 26.7 ms |

`OFFSET n` is not a jump: Postgres walks the index over `n` rows and throws
them away. The count is a second full pass on every request.

Offset pages also move when rows change. Delete a row the client has already
seen and every later row shifts up by one, so the next page skips one.

## Options

1. **Offset only.** Fine while tables are small, which `monitors` is.
2. **DRF's `CursorPagination`.** Built in, both directions, any stable ordering.
   Its cursor is an opaque encoded value, and it needs its own switch since the
   first page carries no cursor.
3. **`?after=<last id>`, written by hand** (chosen), as the ticket describes.
4. **Replace offset with keyset.** Breaks the D2 contract (`count`, `offset`).

## Decision

`GET /monitors/?after=<id>&limit=20` returns rows with `id > after`, ordered by
id, as `{"next": <url or null>, "results": [...]}`. `after=0` starts from the
beginning. Without `after` the endpoint behaves exactly as before.

`core.pagination.AfterIdPagination` fetches `limit + 1` rows: the extra one says
whether there is a next page, so there is no count query. `limit` is read by the
same code as offset pagination (default 20, at most 100).

## Consequences

- One query per page, and its cost does not depend on how deep the page is.
- Stable while rows are inserted or deleted: a page is defined by a value, not
  a position. A test deletes a row between two pages and shows offset skipping
  one where keyset does not.
- No total and no "page 37 of 80". A client can only walk forward.
- Tied to ordering by `id`. Ordering by name would need the cursor to carry
  `(name, id)`; at that point option 2 is the better tool.
- Two pagination styles on one endpoint to document and test.
- Not a DRF pagination class: it requires a queryset of model instances, which
  is narrower than `BasePagination`'s contract. The view picks between the two.

## Newest first (2026-12-15)

Logs read newest first: the delivery log and a monitor's alerts take
`core.pagination.BeforeIdPagination`, `?before=<id>&limit=`, the same keyset in the
other direction, with no offset form (ADR 0063, D2).
Since 2026-12-27 the delivery log finds its page's ids first (below).

## One owner's rows (2026-12-27)

A monitor's incidents are a page of one owner's rows in a table all monitors share, and
incidents are kept for good. With the foreign key's index only, Postgres walks the primary
key back until it has met enough of this monitor's rows, past every newer one of the others:
its guess assumes that they are spread evenly, and those of a monitor repaired a year ago are not.

Measured on Postgres 16: 1,105,300 incidents of 503 monitors, the newest 1,000,000 of them
other monitors', a page of 20 (21 rows). Pages of 8 kB, warm:

| The monitor has | Foreign key's index only | Index on `(monitor_id, id)` | The index, ids first |
| --- | --- | --- | --- |
| 100,000 incidents, all older | 21,976 pages, 88 to 99 ms | the same plan: 21,976 pages, 82 to 91 ms | 91 pages, 0.1 ms |
| 5,000, all older | 21,869 pages, 89 to 94 ms | 5 pages, 0.03 ms | 88 pages, 0.1 ms |
| 2,000, spread evenly | 231 pages, 1 ms | 25 pages, 0.04 ms | 89 pages, 0.1 ms |

| Option | Gives | Costs |
| --- | --- | --- |
| No index | nothing to build or keep | each page of a monitor without recent incidents reads what the whole organization had since |
| The index alone | right for nearly every monitor | not for the one with most incidents, the one people look at: 21 rows of a large share look cheap to find by the primary key |
| **The index, and the page's ids found first** (chosen) | the ids come from the index alone, which costs less than either plan above | a second paginator; 33 MB of index for 1.1 million incidents |
| `?before=` on `opened_at` | the primary key can't serve it | a cursor of two values, unlike every other list |

- `core.pagination.IdsFirstPagination` is `BeforeIdPagination` with the page's ids in a
  subquery. The cursor and the answer are the same, and so is what the list loads along or
  leaves out.
- "The index alone" needs pages that are vacuumed. An incident is written twice and then left
  alone, so autovacuum keeps up; on a table where every row had just been rewritten the
  slow plan came back (0.4 s), until the next vacuum.
- `?open=true` is answered by `uq_one_open_incident_per_kind`: two rows at most. There is no
  filter for those that ended: the index does not hold `resolved_at`, so it brings the
  slow plan back, and nobody asked for it.
- `tests/monitors/test_incident_page_plan.py` fails without the index, and without the ids first.

The delivery log had the same plan for `?destination=`, and already has the index on
`(destination_id, id)`: it takes the same paginator. Of 600,000 deliveries, a page of a
destination with 120,000, all older: 39 ms before, 0.1 ms after. In the cases measured, no other
filter got slower by more than 0.1 ms. With `kind`, `since` or `until` next to it the old plan can stay, and a rare
`?kind=` alone takes 0.2 s: the kind is the notification's, in another table.

### A monitor's alerts: planned, not built

`GET /monitors/<id>/alerts/` still walks back through the newer alerts of all monitors. An alert
names its incident, and the incident its monitor, so no index holds a monitor's alerts by id, and
finding the ids first changes nothing.

Measured on 1,100,000 incidents with two alerts each, 11 monitors with 100 to 100,000 incidents and one
with none: still busy, quiet since the oldest fifth, or quiet for the newest 50,000. Vacuumed and
warm, planning and execution, median of 3, in ms:

| The monitor's incidents | Page | Today | Sort its own alerts | Newest 20,000 alerts, then sort its own | `monitor_id` on `alerts` |
| --- | --- | --- | --- | --- | --- |
| none | first | 767 | 0.3 | 0.3 | 0.1 |
| 5,000, long quiet | first | 591 | 18 | 20 | 0.3 |
| 10,000, long quiet | first | 1,390 | 119 | 117 | 0.2 |
| 10,000, busy | first | 1.8 | **114** | 4.5 | 0.2 |
| 10,000, busy | middle | 1.7 | **79** | 4.4 | 0.2 |
| 100,000, busy | first | 0.5 | **154** | 0.6 | 0.2 |
| 100,000, lately quiet | first | 78 | **158** | **163** | 0.2 |
| 100,000, busy | last | 0.4 | 0.5 | 0.5 | 0.3 |

| Option | Gives | Costs |
| --- | --- | --- |
| Leave it (until the column) | right for a busy monitor | up to 1.4 s for a quiet one, 0.8 s for one without alerts, growing with the organization's alerts |
| Sort the monitor's own alerts | 0.3 to 148 ms for the long quiet ones | from about 1% of the organization's incidents on Postgres reads all its alerts: a busy monitor's first page, the one people open during an incident, takes 60 times as long |
| The newest 20,000 alerts first, then sort | both of the above, mostly | two statements and a threshold, and twice today's time for a large monitor that went quiet lately |
| Walk back through its incidents | 0.3 to 112 ms for the first page | up to 267 ms further back, where today takes 0.3 ms: `before` names an alert, and nothing says at which incident to begin. Right only while alerts are written in the order of their incidents, which no constraint holds |
| **`monitor_id` on `alerts`, with an index on `(monitor_id, id)`** (chosen) | 0.1 to 0.3 ms for all 31 pages measured, with the paginator above | a copied column, a trigger and a migration that fills it in |

The plan, for a pull request of its own:

1. Add `monitor_id`, nullable and without a foreign key: the incident has one, and an incident never
   changes its monitor. A `BEFORE INSERT` trigger fills it from the incident, so the previous
   release fills it too, while a release rolls and after a rollback (ADR 0041). Only
   `alerting.queue_alert` creates alerts, and it needs no change.
2. Fill in the older rows, 10,000 ids a transaction, then build the index concurrently.
3. The list filters on `monitor_id` and takes `IdsFirstPagination`.
4. In the release after, once no row can be null: `NOT NULL`.

Measured for 2,200,000 alerts: 20 s to fill in, 0.12 s for the longest batch, which holds its rows' locks; 1 s for
the index, 66 MB. The table goes from 177 to 372 MB until later rows reuse the space. A new alert
costs 0.09 ms more.

When to revisit: the plan, if it is not built, once an organization passes some 200,000 alerts: a
tenth of the measured size, so about a tenth of those times, estimated. The rest, when another list
of one owner's rows is slow for a real monitor.
