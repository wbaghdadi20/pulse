# 2. Thin views and tasks over a service layer, the ORM as the repository

- Status: accepted, amended 2026-11-24 (Tenancy, "Requests and the tenancy test"),
  2026-12-07 (the statuses the handler maps) and 2026-12-25 ("check now" is a
  diagnostic)
- Date: 2026-11-03 (D2), recorded 2026-11-10

## Context

The same business operations are reached two ways: over HTTP ("check now") and
from Celery (the scheduled check). D6 says so directly: reuse the check-now code,
do not copy it.

## Options

1. **`ModelViewSet` with logic in serializers and views.** The DRF default and
   the least code for CRUD. The check and incident logic would live in an HTTP
   class, where a Celery task cannot call it without faking a request.
2. **Fat models.** Django's traditional answer. `Monitor.check()` would mix the
   HTTP probe, incident rules and alert queueing into the persistence class.
3. **Views and tasks call plain functions in `services.py`** (chosen).
4. **Services plus a repository layer.** Common with SQLAlchemy. The Django ORM
   already is the abstraction over SQL; a wrapper around `Monitor.objects` would
   forward calls and hide `QuerySet` laziness the paginator relies on.

## Decision

- `views.py`: parse, call one service, shape the response. `APIView`, one method
  per verb, so each endpoint reads top to bottom.
- `tasks.py`: load the row by id, call the same service.
- `services.py`: the rules. No `Request`, no `Response`, no status codes. It
  raises domain errors (`core/errors.py`).
- `core/exception_handler.py`: the single place a domain error becomes 400, 401,
  403, 404, 409, 429 or 503 (403 and 429 since 2026-11-25: amendment of
  2026-12-07).
- `incidents.py`, `checks.py`, `alerting.py`: one concern each, called by services.

## Consequences

- "Check now" and the scheduler cannot drift apart: one function. (Since 2026-12-25,
  one probe and one verdict; only the scheduled check records: the last amendment.)
- Services are tested without HTTP, views with DRF's `APIClient`.
- More files and more explicit code than a `ModelViewSet` for the plain CRUD.
- No repository to swap out: tests that touch data use the real Postgres test
  database, which is also what catches constraint behaviour.
- `PATCH` validates with a serializer that has no instance, then the service sets
  the fields. Validation that needs the old and new value together would have to
  move into the service.

## Amended 2026-11-24 (Tenancy, "Requests and the tenancy test")

Some answers never reach `core/exception_handler.py`: an unknown slug (the tenant
middleware), an unknown path, an unhandled error, a host not allowed, a refused
CSRF token, a method the live status page refuses. Django answered those with HTML
pages, or with an empty body labelled HTML.

- `core/views.py` has Django's error handlers (`handler400`, `handler403`,
  `handler404`, `handler500` in both URLconfs, and `CSRF_FAILURE_VIEW`). Each
  answers `{"detail": ...}`, rendered as DRF renders, so a 404 there and DRF's
  `NotFound` are the same bytes. The tenant middleware returns the same 404 for an
  unknown slug instead of raising `Http404`, and the live status page refuses
  other methods than GET with `core.views.get_only`, a 405 like DRF's.
- JSON is the only renderer, and `core.negotiation.AlwaysJSON` ignores `Accept`.
  The browsable API is gone: it answered browsers in HTML, errors included, and it
  cannot send a Bearer token. With JSON only and DRF's negotiation, `Accept:
  text/html` would be a 406 before any 401 or 404.
- No 404 carries `Allow`: DRF adds one from the view's methods, so a non-member's
  404 differed from an unknown slug's. A second renderer would bring back DRF's
  `Vary: Accept` on DRF's answers only, and the two would differ again.
- `CsrfViewMiddleware` stays, although nothing it protects exists today (no
  cookies, no sessions; DRF's views are exempt): it would matter again if cookie
  authentication came back. Its refusal is a JSON 403.
- Options left: a middleware that rewrites every HTML error into JSON (it would
  also have to undo Django's debug pages); answering with JSON even with `DEBUG`
  on. Chosen: Django's own handlers. With `DEBUG` on, Django's debug pages stay
  for an unknown path (404), a refused request such as a host not allowed (400)
  and an unhandled error (500), as a development aid; the unknown slug's 404 and
  the CSRF 403 are JSON either way. Tests and CI run with `DEBUG` off.

When to revisit: cookie authentication comes back (then `CsrfViewMiddleware` protects something again, and its 403 needs tests of its own), or a client needs a format other than JSON (a second renderer brings back `Vary: Accept` on DRF's answers, and the tenancy test must compare the two 404s again).

## Amended 2026-12-07 (the statuses the handler maps)

The Decision named 400, 401, 404, 409 and 503. Two domain errors were added later,
each mapped in `core/exception_handler.py` like the others:

- `ForbiddenError`, a 403 `{"detail", "code"}`: added for a session action that
  needs a recent password (`reauth_required`, `invalid_password`,
  [ADR 0030](0030-sessions.md)), then raised by `orgs.policy` when a role refuses
  (`role_not_allowed`, [ADR 0035](0035-roles-in-two-scopes.md)).
- `TooManyAttemptsError`, a 429 with `Retry-After`: wrong passwords limited per
  email and per session ([ADR 0016](0016-rate-limiting.md)). DRF's own throttles
  answer 429 too, without a domain error.

This amendment records what was built; it makes no choice of its own.

When to revisit: a new domain error class in `core/errors.py`: it is mapped in `core/exception_handler.py` and added to the Decision's list.

## Amended 2026-12-25: "check now" is a diagnostic, not a recorded check

"Check now" called `check_monitor`, as the scheduler does, so each call was one more
check of the monitor. Ten calls that timed out, on a monitor with ten scheduled checks:
uptime from 90 % to 45 %, the error budget from 200 % used to 1,100 %. Three failing
calls opened an incident and alerted; two passing ones closed it; one passing call
between scheduled failures kept a real outage from opening; and one call made a monitor
that nobody checked look fresh. People call it mostly when something looks wrong, so its
results are not evenly spaced samples and do not belong among them.

| Option | Gives | Costs |
| --- | --- | --- |
| **The result goes to the caller only (chosen)** | no migration; no reader of `checks` changes; clean during an upgrade and after a rollback | no history of manual results: a colleague does not see one |
| A table of manual checks | a history, and still no reader changes | a model, its retention, an endpoint |
| A `source` column on `checks` | one history of everything | every reader must leave manual rows out, and one that forgets is silently wrong; the index on the largest table is rebuilt (+19 % measured on 5 million rows); during an upgrade the previous release writes its manual checks as scheduled ones, and after a rollback it counts all of them |

- `check_monitor_now` and `check_monitor` share the probe and the verdict
  (`services._probe_and_judge`), so the two still cannot disagree about what an answer
  means. Only `check_monitor` writes. The role check, the address guard, the timeout and
  the request limit are as before.
- The answer keeps its fields and adds `recorded` (always false), `state`,
  `open_incidents` and `next_check_at`, read after the probe: a passing result beside an
  open incident would otherwise look like a fault in Pulse. `open_incidents` is a list
  because a monitor can have one incident of each kind.
- What a call leaves behind is one log line, `check_now`, with the monitor's id, the
  outcome and the cause.
- Manual results recorded by earlier versions stay in the figures until their retention
  ends. Nothing marks them, so they cannot be told apart or removed.
- [ADR 0047](0047-truthful-status.md)'s database clock now orders the checks of workers
  only: a manual check has no date.

**Deferred: closing an incident by hand.** A call that passes no longer closes an
incident, so an incident ends only when enough scheduled checks in a row pass: 2 minutes
at 60 s, 2 days on a daily monitor. A close action was left out because one passing
diagnostic does not prove recovery, and because a slow monitor can be confirmed sooner
without it: shortening `interval_s` below the age of its last result makes it due at once.

When to revisit: people shorten an interval only to end an incident, or ask to close one
that checks cannot close (closing by hand, with its own closed reason and audit entry);
people ask what a colleague's manual check found (the table); a re-check that must be
stored with the scheduled one it confirms (a source on `checks`).
