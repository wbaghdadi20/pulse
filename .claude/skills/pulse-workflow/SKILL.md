---
name: pulse-workflow
description: How a Pulse change moves from task to merge-ready - classify its risk (small, standard, high) with the steps and reviews each class needs, write or follow an implementation contract, self-verify before an independent review, when to escalate, and the bound on remediation rounds. Use when starting, planning, dispatching or closing a Pulse task ("plan this ticket", "does this need a security review", "write the contract", "is this ready to merge"). Not for doing a review (pulse-review, pulse-security-review); git, PR and report rules are in AGENTS.md.
metadata:
  sources: [AGENTS.md, .github/pull_request_template.md]
  verified-at: 3f6a33d89fe217766e270ac758487b9c9763b78f
---

# Workflow in Pulse

Git, PR, docs and reporting rules are in AGENTS.md. This skill sizes the process and defines the contract.

## Risk classes

| Class | When | Steps |
|---|---|---|
| Small | Docs, tests only, messages and help text, a refactor with no behaviour change, a dependency patch bump outside the High paths | Implement → self-verify → one independent review |
| Standard | Any other behaviour change: a field, an endpoint, a query, a task, a setting | Contract → implement → self-verify → independent review |
| High | Tenancy or isolation; authentication, authorization or object access; outbound requests; migrations that touch data; locks and concurrency; backups and restore; secrets; CI, release or Docker; anything that can lose data | Contract → implement → self-verify → independent review **and** independent security review |

High paths: every pattern in `.claude/skills/pulse-review/scripts/sensitive-paths.txt` (the one list), plus a new
`PULSE_*` secret. In doubt, take the higher class; a change found to touch a High area midway
is reclassified.

## Steps

1. **Contract before code** for Standard and High: `references/contract-template.md`, built from the code at a named
   commit and the ADRs it touches, not from the ticket alone.
2. **The implementer follows the contract.** Where it is ambiguous, insufficient or contradicts the repository, stop
   and escalate with the evidence (file, line, ADR); never reinterpret the architecture silently.
3. **Every acceptance criterion maps to a test or a check**, written first where behaviour changes.
4. **Self-verify before any independent review**: AGENTS.md "Definition of done" in your own checkout (from a second
   checkout, `pulse-testing` running.md), then each acceptance criterion by hand. An independent reviewer is never
   the first to run the tests.
5. **Independent review** (`pulse-review`), and for High a separate security review (`pulse-security-review`). When
   the head moves, `review-delta` decides whether the reviews still stand.
6. **Remediation is bounded.** Minor findings go back to the implementer. If two rounds still show confirmed defects,
   stop: reassess the plan or the approach and escalate to whoever owns the task. A security vulnerability or an
   architectural concern is escalated at once, not iterated.
   A third round happens when the second still shows a confirmed defect and the escalation lets the change go on.
   From the third round on (the owner's decision, 2026-12-14), a round whose confirmed findings are all of low
   severity, none of them a security vulnerability or an architectural concern, does not stop the change: the
   implementer fixes them, `review-delta` reports its answer and the files that changed, whoever coordinates the task
   reads the changed lines and records that reading as a `code-delta` review file at the head SHA (written with
   `new-review`, saying it is the coordinator's reading), and the change merges once the required checks (AGENTS.md,
   "Git and pull requests") are green at its head. That reading takes the place of the `code-delta` review only. A
   `security-delta` review is still due when `review-delta` answers `DELTA+SECURITY`, and for the fix of any finding
   that came from a security review, whatever paths it touches; the change merges only once it passes. Any security
   vulnerability, whatever its severity, any finding of medium severity or higher, and any architectural concern
   still stop the change and are escalated.
