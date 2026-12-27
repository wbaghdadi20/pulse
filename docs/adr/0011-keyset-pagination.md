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

Not changed here: `GET /monitors/<id>/alerts/` has the same problem, one table further away. On
the same rows, with one alert each, its first page takes 0.67 s.

When to revisit: that list, or another one of one owner's rows, is slow for a real monitor.
