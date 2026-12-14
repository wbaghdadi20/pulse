# Finding classes, evidence and the verdict

Every finding gets exactly one class, decided by the **evidence you hold**, not by how bad it would be if real.
Without a class's evidence, the finding drops a class or is not written.

| Class | Means | Evidence required (all of it) | Verdict effect |
|---|---|---|---|
| **Confirmed defect** | The code at this SHA does the wrong thing | `file:line` at the SHA; **and** a reproduction: a failing test you ran, a command and its output, or a step-by-step trace through named functions; **and** the expected behaviour's source: ticket, contract, ADR, SECURITY.md or an existing test | changes needed |
| **Security vulnerability** | A defect someone can use against another tenant, member or the platform | As a defect, **plus** who can do it (role, or anonymous), from where (route, task message, Redis), what they gain, and the threat-map area it breaks (`pulse-security-review`) | changes needed; blocked if live data is exposed |
| **Plausible but unverified risk** | It could fail; you could not show that it does | The code path and the triggering condition; why you could not verify it; **what would settle it** (the test to write, the command to run) | Does not block by itself; the author settles it with evidence, or it becomes a ticket |
| **Architectural concern** | It works, but breaks a recorded rule or makes the next change harder | The rule and its source (ADR, ARCHITECTURE.md, a skill), the place, and the cost: what the next change would have to touch | changes needed only if it breaks an accepted ADR with no recorded decision |
| **Optional improvement** | Better naming, simpler code, a smaller diff | The place and the proposal | Never blocks |
| **Unsupported speculation** | A guess with no code path or evidence | None | **Not written.** Find evidence and reclassify, make it a plausible risk with what would settle it, or drop it |

## Severity (defects and vulnerabilities)

- **high**: another organization's data, wrong access, data loss, a crash or deadlock on a normal path, a migration
  that fails on real data.
- **medium**: a wrong answer or status on a reachable path, a race with a visible effect, a missing test for a stated
  acceptance criterion.
- **low**: an edge case with a workaround, a wrong message, a missing doc line for changed behaviour.

## Evidence rules

- Quote at most 10 lines of code; point to the rest with `file:line`.
- A trace names each step with its place: route → view method (`file:line`) → service (`file:line`), which calls X at
  line N before Y at line M.
- "The test passes" is evidence only if you ran it (command and result) or CI ran it at **this** SHA.
- A missing test is a defect only when the contract or a checklist rule requires it; otherwise it is a plausible risk
  with the test to write.
- Never put secrets, env values, tokens or real names in a finding: the location and the key name only.

## The verdict

- **approve**: no open confirmed defect or vulnerability, and each acceptance criterion is met with evidence.
- **changes needed**: a confirmed defect or vulnerability, an unmet criterion, or a breach of an accepted ADR. List
  what must change; other findings are for the author to accept or argue.
- **blocked**: the review could not be done (the SHA is missing, nothing builds), or a product decision is needed:
  say which, and who decides.

## Disputes and rounds

- An author who disagrees answers with evidence (a test, a trace, the ADR); the next review judges the evidence. A
  finding the evidence disproves is withdrawn in the new review, by number.
- Every round is a new file that names the one before (`--supersedes`) and lists each earlier finding as fixed (with
  the evidence), withdrawn (why) or still open.
- Two rounds in a row with confirmed defects: stop, reassess the plan and escalate. A third round happens only if the
  escalation lets the change go on; from then on, a round whose confirmed findings are all of low severity, with no
  security vulnerability and no architectural concern, is fixed and merged as `pulse-workflow` step 6 says
  (the owner's decision, 2026-12-14). Anything else still stops and escalates.
