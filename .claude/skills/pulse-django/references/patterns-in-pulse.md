# Patterns in Pulse

Before proposing a structure, trace the nearest existing one end to end and reuse its form. A new pattern needs a
reason in the plan, and an ADR if others must follow it.

## What to copy

| Building | Copy |
|---|---|
| An endpoint on one thing (read, change, delete) | `teams/views.py` `TeamDetailView` with `teams/services.py` |
| A list with a query string and keyset pages | `monitors/views.py` `MonitorListView` (ADR 0011); newest first, `notifications/views.py` `DeliveryListView`; one owner's rows, `MonitorIncidentListView` |
| A route on the organization's people | `orgs/views.py` `ActionsByMethod` and its subclasses |
| A task with retries | `accounts/tasks.py` (mail to a person); a delivery to a destination is `notifications/deliveries.py` (`pulse-celery`) |
| Rules as data | the tables in `orgs/policy.py`; `orgs/preflight.py` `Check` |

## Avoided on purpose

- **Django signals for domain work.** They don't fire for `delete_at_once` (raw DELETE), `QuerySet.update`,
  `bulk_create`, or SQL in migrations and restores. Signals are connected only for infrastructure (request ids,
  migration lock timeouts, settings checks at worker start). Do what follows a change in the service.
- **Generic viewsets and routers.** One `APIView` per URL, one method per verb, so each endpoint reads top to bottom
  and carries its own `extend_schema`.
- **Business rules in models** (see SKILL.md).
- **Repository classes over the ORM.** The ORM is the repository (ADR 0002); one read function per resource.
- **Check-then-insert.** The constraint decides (ADR 0003).
- **`django.tasks`.** Celery is the queue (ADR 0005).
