# Test recipes

Each recipe names the file to copy from.

## An endpoint

`tests/monitors/test_api.py`, `tests/teams/test_team_admin.py`:

```python
def test_duplicate_name_returns_409(api, monitor):
    response = api.post(reverse("monitor-list"), MONITOR_PAYLOAD, format="json")

    assert response.status_code == 409
    assert response.json() == {"detail": 'A monitor named "backend" already exists.'}
    assert Monitor.objects.count() == 1
```

Assert the status and the whole body where it is small. The route tests every endpoint needs are listed in
`pulse-django` ("Add or change an endpoint", step 6).

## Roles

- Per role against the table: a `Use(...)` in `tests/orgs/test_route_actions.py` drives admin, lead, team member,
  another team's lead and five API keys (`KEY_CALLERS`), which get a person's answer for their roles except 403
  `key_not_allowed` on `KEY_NEVER` actions; set `key_actions=` where a key needs different actions.
- People routes: `alice`/`bob`/`carol`, and `logged_in(membership, minutes_since_login=6)` for a password that is not
  recent (403 `reauth_required`).
- Outsiders: `test_every_route.py` covers every route; add a focused test only for a new rule.

## A query count

`tests/monitors/test_latest_check.py`: parametrize over 1 and 5 rows and assert the same
`django_assert_num_queries(n)`. The count includes `SET search_path`, the token's user and membership, and `COUNT`.

## A race

Copy `tests/teams/test_team_delete_race.py` (HTTP on both sides) or `tests/monitors/test_claim.py` (a service on the
second connection). The helpers live in those files:

- A fixture on top of `committed` creates the people and rows, and deletes what it made in public afterwards.
- `while_the_first_holds(first, second, second_waits=True)`: `first` runs in an open transaction; `second` runs on
  another connection; the helper waits until `second` is blocked on a lock (`wait_until_someone_waits_for_us`,
  `tests/monitors/test_timeout_below_interval.py`) before committing, and returns what `second` answered.
- `on_another_connection(org, work)` when the second side is not an HTTP call.
- Assert both orders where both can happen, what the loser gets (409, 400, 503 or "waited"), the final rows, and that
  no 500 escapes.

## A migration

`pulse-data` migrations.md, "Testing one".

## A task

`tests/orgs/test_task_schemas.py`, `tests/monitors/test_tasks.py`:

- Where it is queued: `assert [(p.task, p.args, p.schema) for p in published] == [...]`.
- As the worker: `as_the_worker(send_delivery, globex.schema_name, delivery.pk)`; assert only globex changed.
- Outbound HTTP to a destination: the `receiver` fixture of `tests/notifications/conftest.py` answers by host
  (`receiver.answer("hooks.example.com", httpx.Response(503))`) and keeps every request; it replaces `core.outbound.client`.

## SSRF and outbound requests

`tests/core/test_outbound.py`, `tests/monitors/test_ssrf.py`, `tests/monitors/test_checks.py`: the autouse `dns`
fixture replaces `core.ssrf.resolve`; `dns["innocent.example.com"] = ["10.0.0.1"]` makes a name resolve to a private
address; assert the refusal. A direct `ssrf.safe_address` call passes its allow list (`allowed_private_hosts=`). A test that calls a real server on loopback takes the fixture `loopback_can_be_allowed`: no list opens loopback (ADR 0071). Assert the request went to the judged address with the name as
SNI (`request.url.host`, `request.extensions["sni_hostname"]`), and that a check looks the name up once.

## A setting

`tests/core/test_system_checks.py`: parametrize out-of-range values (reported, with its `pulse.E0nn` id) and the
inclusive bounds (pass). `tests/test_start_checks.py` already proves api, worker and beat refuse to start (scheduler runs the worker command).

## Logs

`logged` (`tests/core/conftest.py`), called after the requests: assert the organization's `organization_id` and slug
are there, and no URL, email or secret is.

## A property

`tests/monitors/test_incidents_properties.py`: Hypothesis over pure functions (`incidents.decide`, `verdict.judge`);
invariants, not examples.

## Values that must agree across files

`tests/test_project_files.py` keeps grace periods above time limits, the ruff versions equal, and every root package
(a root directory holding `__init__.py`) in `[tool.mypy] files` and `known-first-party`; extend it when a new pair
must agree.
