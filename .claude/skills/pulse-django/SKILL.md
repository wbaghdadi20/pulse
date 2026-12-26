---
name: pulse-django
description: How Pulse builds an endpoint - service, serializer, view, route, extend_schema and docs/openapi.yaml, the tests every route needs, which domain error gives which status, the order of 404, 400 and 403, and where a role check goes through orgs.policy. Use when adding or changing an endpoint, a serializer, a service, an error or a role action ("add a route", "new endpoint", "which status", "who may do this", "regenerate the schema"). Not for locks, constraints or migrations (pulse-data), tasks (pulse-celery) or test fixtures (pulse-testing).
metadata:
  sources: [core/exception_handler.py, core/openapi.py, core/serializers.py, config/api_description.py, config/settings.py, config/urls.py, config/urls_public.py, orgs/policy.py, orgs/permissions.py, orgs/views.py, orgs/openapi.py, accounts/permissions.py, teams/views.py, teams/services.py, docs/adr/0002-layering.md, docs/adr/0028-api-documentation.md, docs/adr/0035-roles-in-two-scopes.md, docs/adr/0036-visibility-inside-an-organization.md, docs/adr/0041-releases-that-stay-compatible.md, core/deprecation.py, core/middleware.py, .github/release-notes-template.md]
---

# Endpoints in Pulse

The layers are an invariant (AGENTS.md, ADR 0002). Copy the shape of `teams/views.py` `TeamDetailView` and
`teams/services.py`; `references/patterns-in-pulse.md` names what to copy for other shapes and what Pulse avoids on
purpose.

## Add or change an endpoint

1. **Service** (`<app>/services.py`). Takes the actor (`orgs.permissions.current_actor(request)`) or the membership
   (`current_membership`) and plain values or the validated dict, never the request; imports nothing from DRF.
   Opens its own `transaction.atomic()` (no `ATOMIC_REQUESTS`) and lets a named constraint decide races
   (`pulse-data`). Calls `policy.require(actor, Action.X, team_id)` itself (`references/policy-and-visibility.md`).
   Records a change with `audit.recording.record(actor, Audited.X, Target.x(...), before, after)` (`from audit.actions import Action as Audited`) after its
   checks, inside its atomic, with the "before" read under the row's lock (ADR 0044); a new public function goes in
   `AUDITED` or `EXEMPT` of `tests/audit/test_guard.py`, a new action in `audit.actions.Action`.
   Queues work with `orgs.tenancy.on_commit`. Raises the app's errors (`references/errors-and-statuses.md`). Reads
   go through the app's one read function (`monitors.services._monitors(caller)`, `teams.services.get_team` /
   `list_teams`), which `select_related`s what the serializer needs.
2. **Serializer.** Explicit `fields`, never `__all__`; ids a client must not set are `read_only`; DRF's generated
   unique validators off (`extra_kwargs={"name": {"validators": []}}` or `Meta.validators = []`) so the constraint
   decides. A query string is validated by a `Serializer` on `request.query_params.dict()` (`MonitorListView`).
   The serializer is the API contract (ADR 0041): a renamed column keeps its field name with `source=`.
3. **View.** One `APIView` per URL, one method per verb, no `try/except`, no queries:

   ```python
   team = services.team_by_id(pk)  # 404 before validating the body
   serializer = TeamChangeSerializer(data=request.data, partial=True)
   serializer.is_valid(raise_exception=True)
   services.change_team(current_actor(request), team, serializer.validated_data)
   return Response(
       TeamDetailSerializer(services.get_team(pk), context={"request": request}).data
   )
   ```

   The lookup first gives 404 before 400; the service's `require` gives 400 before 403. The answer re-reads through
   the read function, so it is what a `GET` returns. Actions on the organization's people are decided before the
   body, in `permission_classes`. Endpoints without a token subclass `core.views.PublicAPIView`.
4. **Route.** Where its URL is served, not where its app's tables live. Under `/t/<slug>/`: `monitors/urls.py`,
   `teams/urls.py`, `apikeys/urls.py`, `notifications/urls.py` or `orgs/tenant_urls.py`, which `config/urls.py` includes. Outside it: `accounts/urls.py` or
   `orgs/urls.py`, which `config/urls_public.py` includes. `orgs` is a shared app with tenant routes (members,
   invites): those go in `orgs/tenant_urls.py`. `core` has no `urls.py`: its public routes (`health`, `ready`, `ready/pipeline`,
   `schema`, `docs`) are declared in `config/urls_public.py` itself. A new app's file joins one of those two lists.
5. **Schema.** An `extend_schema` object in the app's `openapi.py` decorates the method; regenerate
   `docs/openapi.yaml` in this checkout and commit it (`references/openapi.md`).
6. **Tests**, the one list of what a route needs (how to write each: `pulse-testing` recipes):
   - the behaviour and the order of answers;
   - a `Case` in `TENANT_CASES` (`tests/orgs/test_every_route.py`) for a tenant route or method, its place in
     `IDEMPOTENT` or `NOT_IDEMPOTENT` there when it changes something (and its row in README), each new field of a
     query or body in `GIVEN` or `NOT_GIVEN` there, and an entry in
     `READER_MAY_CHANGE`, with its reason, only if a member in no team may call an unsafe method, or in
     `READER_MAY_NOT_READ` if a member may not read it (people, keys, destinations);
   - a route behind `RecentPassword`: its route, method and actions in the dict of
   `test_every_route_that_asks_for_a_recent_password_checks_an_action_no_key_does` (`tests/orgs/test_policy.py`), each in
     `KEY_NEVER`; a route that changes something under an action of `RECENT_PASSWORD` without asking, in
     `NOT_ASKED_BY_THE_ROUTE` there, with its reason;
   - a `Use` in `tests/orgs/test_route_actions.py` if it changes something, and its audit entry in `tests/audit/`
     (one entry with the right actor, roles and changes; none when refused or when nothing changes); a new audit
     action is also done once in `tests/audit/test_no_secrets.py`, and its service listed in `test_guard.py`;
   - its operation in `OPERATIONS` (`tests/core/test_openapi.py`);
   - `django_assert_num_queries` on list and detail reads;
   - a public route that returns organization data: check that `test_every_public_route_shows_no_other_organization`
     covers it.
7. **Docs.** README and ARCHITECTURE.md where they describe the API or the flow; `config/api_description.py` when the
   order of answers or a rule for every endpoint changes.

## Changing what clients already use (ADR 0041)

Within a version line only add. Before 1.0.0 a break needs its mark (below) and a line in the upgrade notes saying what
a client does, no notice. From 1.0.0 on, deprecate an operation, field or request parameter first, at least 90 days and
one release before it goes. To deprecate, at any version:
- An operation: `@deprecated(since=date(...), link="<notice>")` from `core.deprecation` on the view's method, above
  or below its `extend_schema`; `sunset=date(...)` only once removal is decided from the logged use (at least 90 days
  after `since`, or it fails at import). `DeprecationMiddleware` adds the headers below 400 and logs each use by an authenticated caller (membership id, or the key's id and prefix).
- A field: `extend_schema_serializer(deprecate_fields=[...])`. A request parameter: also
  `@deprecated_parameters("<name>")` on the method, which logs each request that sends it.
- The upgrade notes' "Deprecated" section names it, in the same PR (`docs/upgrade/from-v<last release>.md`, from
  `.github/release-notes-template.md`; README "When to release").
  CI's `compat` job fails an operation's removal before its `x-sunset` (from 1.0.0 on, also without one), a field's or parameter's sunset less than 90 days ahead, and
  a deprecation without a sunset (that one passes with the breaking mark).

A break itself (README "Compatibility"): mark its commit `feat!:` (or `fix(api)!:`) with a `BREAKING CHANGE:` footer.
`compat` fails what oasdiff reports under `.github/oasdiff.yaml`, warnings included, unless a commit since the
last release is so marked while the version is still that release's, or the version is already on a new line. Once
release-please cuts releases, the mark also sets the number; until then the number is set by hand (README "Cutting
one").

## Decisions the code does not show

- Every member reads every monitor and team (ADR 0036); the member list, invites, API keys, destinations and the
  delivery log are the owner's and admins', refused in `permission_classes`. Never filter reads by role in a view; a future
  per-team filter goes in the one read function.
- Synchronous only: gunicorn (WSGI) and Celery prefork. No `async def` views or tasks.
- Models hold fields, constraints, queryset filters and small derived values; rules that touch other rows, roles or
  transactions live in services. `Organization.save` refusing a slug or public id change is the one guard in a
  model (ADR 0033).

## References

| File | Read when |
|---|---|
| `references/errors-and-statuses.md` | Choosing a status or adding an error; the order of answers and its exceptions |
| `references/policy-and-visibility.md` | Where a role check goes; adding an action; who may read what |
| `references/openapi.md` | Writing an `extend_schema`; regenerating `docs/openapi.yaml`; a surprising schema diff |
| `references/patterns-in-pulse.md` | Proposing a structure: what to copy, and what Pulse avoids on purpose |
