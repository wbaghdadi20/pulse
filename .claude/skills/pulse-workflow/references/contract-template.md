# Implementation contract

A planner writes one per Standard or High task, from the code at a named commit. The implementer can build from it
without asking anything; a reviewer checks the change against it. Every section is filled, or says "none" and why.
Cite files, symbols and ADRs; quote code only where a pattern must be shown.

```markdown
# <Task title>: implementation contract

Base commit: <sha>   Risk class: <small | standard | high> (<the trigger>)
Task source: <ticket or design doc>   Output paths: <where the implementer writes its report, if not the final message>

## 1. Problem and objective
## 2. Relevant architecture
## 3. Approved design
## 4. Required behaviour
## 5. Affected components
## 6. Invariants
## 7. Database and transactions
## 8. Security constraints
## 9. Failure scenarios
## 10. Concurrency
## 11. Edge cases
## 12. Acceptance criteria
## 13. Required test scenarios
## 14. Non-goals
## 15. Escalation conditions
```

## What each section holds

| Section | Holds |
|---|---|
| 1. Problem and objective | Who needs what and why, in plain words; the observable outcome |
| 2. Relevant architecture | The path the change runs through today, traced end to end: route, view, service, ORM, task; public or tenant schema; the ADRs that bind it |
| 3. Approved design | The decision, the options rejected and why, or the ADR or design doc that holds it. A new invariant needs an ADR or amendment in the same PR |
| 4. Required behaviour | Each behaviour as request → answer or event → effect, with statuses, exact messages and the order of answers; for a change to the public API, how it follows the deprecation policy (ADR 0041 part B) |
| 5. Affected components | Files and symbols to add or change, and those that must not change: tests, `docs/openapi.yaml`, README sections, ADRs, `core/system_checks.py` for a setting |
| 6. Invariants | What must stay true, and what holds each (constraint, lock, test) |
| 7. Database and transactions | Transactions, row locks in the lock order, constraints by name and their mapping, migrations (tenant or shared, data or schema; how each works with the previous release: expand, a `# contract:` step, or a planned stop, ADR 0041), preflight, indexes, the way back |
| 8. Security constraints | The actions in the role table, what is never returned or logged, outbound rules, secrets; for High, the SECURITY.md sections touched |
| 9. Failure scenarios | What happens when Postgres, Redis, the broker, the target or a lock wait fails |
| 10. Concurrency | The races possible, which mechanism wins each, and the race test that proves it |
| 11. Edge cases | Empty, maximum, null, deleted meanwhile, another organization's id, a member in no team, an ended membership: each with its answer |
| 12. Acceptance criteria | Numbered, testable statements, each mapped to a test or a check; "the required checks green" and "`docs/openapi.yaml` regenerated" where they apply |
| 13. Required test scenarios | The tests to write, by file, as sentences |
| 14. Non-goals | What this change does not do, and where it goes instead (a follow-up ticket, never only chat) |
| 15. Escalation conditions | When the implementer stops and asks: the code contradicts the contract; a needed change touches a High area not listed; a test needs weakening; a migration cannot be undone |

## Checks before handing it over

- Every behaviour in 4 has a criterion in 12 and a test in 13.
- Every file in 5 exists at the base commit (or is marked new), and every symbol is spelled as in the code.
- 7 names every lock and constraint; a High task's 8 names the SECURITY.md sections it touches.
- 14 and 15 are not empty.
- Nothing in it names a real person, a private path or a personal tool.
