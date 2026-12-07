# Constraints (ADR 0003 and its amendments)

## Insert and map

```python
try:
    with transaction.atomic():
        monitor.save(update_fields=update_fields)
except IntegrityError as exc:
    constraint = violated_constraint(exc)
    if constraint == "uq_monitor_name":
        raise MonitorNameTaken(monitor.name) from exc
    ...
    raise
```

(`monitors/services.py` `_save`.) The savepoint keeps the outer transaction usable. Anything unmapped is re-raised:
a 500, and a bug. The serializer's generated unique validator is switched off, so the database alone decides.

## Constraint or validator

| Rule | Where | Answer |
|---|---|---|
| Unique among rows | Named `UniqueConstraint` (partial or on an expression if needed) | 409 through a domain error |
| Over two fields of one row that two requests can change separately (`timeout_s < interval_s`) | Named `CheckConstraint` only. A PATCH writes only the fields it was sent (`update_fields`), so Postgres judges against what the other request stored (amendment 2026-11-22) | 400 on the field |
| A rule on one row's own values (a range, an enum) | A validator on the field, or the service, and for a new rule Postgres can express simply a `CheckConstraint` too (ADR 0003, decision of 2026-12-07; repair stored rows first, amendment 2026-11-24). An email format stays a validator | The validator's 400; the constraint firing is a 500 (code that skipped validation) |
| A reference inside a schema | A foreign key (deferred: SKILL.md rule 5) | Mapped by name where it can race |
| A reference across schemas | No constraint: writers check, tests check (`pulse-tenancy`) | 400 (`NotAnActiveMember`, `NoActiveMemberWithEmail`) |

ADR 0003's amendment of 2026-12-07 lists every single-row rule as it is today: the 18 `CHECK` constraints and the
rules that are still validators only (an older one gets its constraint when its column next changes or a bad row is
found).

## Adding one

1. Name it `uq_<table>_<what>` or `ck_<table>_<what>`; `CheckConstraint(condition=...)`.
2. If the API can trip it, map it in the service and add a test that races two writers or writes the bad value past
   the serializer.
3. If stored rows may break it, the migration fixes them first (`migrations.md`, "Repairing rows"), and README
   "Releases" says how to go back.
4. A violation logs Postgres's "Failing row contains" detail (names, URLs): one more reason the validator answers
   first.
