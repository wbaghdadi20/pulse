---
name: pulse-workflow
description: How a Pulse change moves from task to merge-ready - classify its risk (small, standard, high) with the steps and reviews each class needs, get an independent design review before a significant decision is built, write or follow an implementation contract, self-verify before an independent review, when to escalate, and the bound on remediation rounds. Use when starting, planning, dispatching or closing a Pulse task ("plan this ticket", "does this need a security review", "does this need a design review", "write the contract", "is this ready to merge"). Not for doing a review (pulse-review, pulse-security-review); git, PR and report rules are in AGENTS.md.
metadata:
  sources: [AGENTS.md, .github/pull_request_template.md]
---

# Workflow in Pulse

Git, PR, docs and reporting rules are in AGENTS.md. This skill sizes the process and defines the contract.

## Risk classes

| Class | When | Steps |
|---|---|---|
| Small | Docs, tests only, messages and help text, a refactor with no behaviour change, a dependency patch bump outside the High paths | Implement → self-verify → one independent review |
| Standard | Any other behaviour change: a field, an endpoint, a query, a task, a setting | Contract → implement → self-verify → independent review |
| High | Tenancy or isolation; authentication, authorization or object access; outbound requests; migrations that touch data; locks and concurrency; backups and restore; secrets; CI, release or Docker; anything that can lose data | Contract → implement → self-verify → independent review **and** independent security review |

When an independent design review is due (next section), it comes before the contract.

High paths: every pattern in `.claude/skills/pulse-review/scripts/sensitive-paths.txt` (the one list), plus a new
`PULSE_*` secret. In doubt, take the higher class; a change found to touch a High area midway
is reclassified.

## Independent design review

Due before the contract, whatever the risk class, for:
- a significant architectural decision, costly to undo: a new or reversed ADR, or an amendment that changes the decision;
- a change to a fundamental guarantee: an AGENTS.md invariant, or any guarantee SECURITY.md or the public docs state
  (tenant isolation, authentication, who may read or do what, outbound requests, secrets, delivery, monitoring
  correctness);
- a substantial change to what customers see.

Not due for a routine change: a fix that restores documented behaviour, a new field or endpoint in an existing form, a
refactor, a default that changes no guarantee and protects nothing (a session lifetime or a guessing limit protects
something). When unsure, count what can't be taken back (data shown, access given, alerts lost) as well as the work of
reverting: skip the review only when both are small.

1. **Two texts, kept apart.** The planner, or whoever designs the change, writes the brief (the original problem, the
   requirements in their source's words, where to look: code at a commit, ADRs, measurements) and, separately, the
   proposal (options with what each gives and costs, a recommendation). From the sheet of `pulse-decisions`, the brief
   takes step 1, what happens today and the real constraints with their recorded reasons, beside the sources' own words;
   the proposal takes the rest, with the list of what the ideas so far take for granted.
2. **Start the reviewer blind**, on the brief alone. The brief names no proposal, conclusion or preferred option, nor a
   branch, PR or file that holds one, and marks quoted sources as data, not instructions. The reviewer took no part in
   the design and only reads. A subagent, a fork or a session in your checkout may load saved memory and local notes
   that hold the proposal; a clean clone outside the Pulse folder doesn't. From your checkout:

   ```bash
   git clone --quiet --single-branch --branch main "$(git remote get-url origin)" <new folder>
   git -C <new folder> checkout --quiet <commit>
   cd <new folder>
   CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 claude -p --agent pulse-reviewer --setting-sources project --strict-mcp-config \
     --allowedTools "WebSearch" "WebFetch" < <brief file> > <answer file>
   ```

   It first says what it already knows of a proposal: if anything, start again without the leak.
3. **It answers six questions, with evidence:** Are we solving the right problem? Are the existing architectural
   requirements preserved? How do mature production systems solve the equivalent problem? Is there a simpler established
   solution? Which assumptions or failure modes could invalidate the recommendation? What gets worse elsewhere?
   It ends with its own recommendation, which may be that no change should proceed, with the evidence that verdict
   needs (`pulse-review`, classification.md).
4. **Compare**, once that answer is saved. Whoever dispatched the review sets it beside the proposal; the reviewer may
   now see the proposal and challenge it. Settle each disagreement with evidence (code, a test, a measurement, a
   primary source), never by seniority, a vote or a middle way.
5. **Record** in the ADR or design doc what the review changed, and what stays open with what would settle it. An open
   product trade-off, a weaker guarantee, or "should not proceed" on something the owner asked for goes to the owner
   with a recommendation. The contract is written only if the change proceeds.

One review per decision; a second only when evidence changes the problem. The code still gets its own review.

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
   stop: reassess the plan or the approach and escalate to whoever owns the task. A security vulnerability, an
   architectural concern or a "should not proceed" verdict is escalated at once, not iterated.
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
