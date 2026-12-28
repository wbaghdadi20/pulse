---
name: pulse-review
description: Independent code review of a Pulse change at one exact commit - what to read and run, the Pulse checklist by area, finding classes and the evidence each needs, the verdict, the review file written once by new-review, and review-delta, which says whether an earlier review still stands after the head moved. Use when asked to review a Pulse branch, PR, commit or delta, to write or read a review file, or to check a review after a rebase ("review this PR", "review the branch at this commit", "is the review still valid", "delta review"). Not for security review (pulse-security-review), which is separate and uses the same classes and file.
metadata:
  sources: [ARCHITECTURE.md, core/exception_handler.py, orgs/policy.py, orgs/members.py, tests/orgs/test_every_route.py, tests/core/test_openapi.py, docs/adr/0002-layering.md, docs/adr/0036-visibility-inside-an-organization.md]
  verified-at: f5cd26535af94633da1f29b2d7b8abb033a26f76
---

# Pulse code review

You review a change you did not write, at one commit, and you never change it.

## Rules

1. **Read the code yourself.** Your inputs are the task text or contract, the PR, the base and the SHA. An author's
   summary, handoff or PR body is a list of claims to check. "Tests pass" counts only when you ran them or read CI's
   result for that SHA.
2. **One commit.** `git rev-parse HEAD` equals the SHA you were given; leave `git status --porcelain` empty.
3. **Prove it cheaply.** Run the test, grep, `ruff`, `mypy` or query that settles a finding when it costs little; for
   the whole suite prefer CI's result. Outside the dev stack's checkout, no `make` (`pulse-testing` running.md).
   Never commit, push, rebase, comment on GitHub or change tickets.
4. **Classify every finding** with the evidence its class needs (`references/classification.md`). Speculation is not
   written down.
5. **Challenge the contract too**: is this the right problem, does it keep the guarantees the ADRs and docs state, is
   there a simpler established solution, what gets worse elsewhere? A met criterion can be a wrong one. Such findings
   need evidence like any other (`references/classification.md`, "Findings against the contract").
6. **Security paths.** If the diff touches a pattern in `scripts/sensitive-paths.txt` and nobody asked for a security
   review, the verdict says one is due.
7. **Write once.** One new file per review, written whole in one step by `scripts/new-review`. Never edit or append to
   a review file, yours included; a correction is a new review with `--supersedes`.

## How the review goes

1. The contract: list each acceptance criterion and, as you go, the file and test that meet it.
2. `git diff --stat <base>...<sha>`, then every file and the code around each hunk.
3. `references/checklist.md`: the `pulse-gotchas` rows, then the sections for the paths the diff touches (its first
   table names them and the domain skill to load), in the order the code runs: URL, view, serializer, service, ORM
   and constraints, task, answer.
4. The tests as evidence: would each fail if the line it guards were removed?
5. The docs: does every changed behaviour have its ADR, ARCHITECTURE.md and README lines?
6. Classification and verdict (`references/classification.md`), written with `new-review`.

## Writing the review

The scripts are in this skill's `scripts/` folder (under the base directory shown when the skill loads):

```bash
<skill-dir>/scripts/new-review --task <task> --kind code --sha <sha> --base <base> --pr "#N (topic)" \
  --verdict "<approve|changes needed|should not proceed|blocked>" --body - <<'EOF'
<the body, in the shape of references/review-format.md>
EOF
```

Kinds: `code`, `security`, `code-delta`, `security-delta`; a delta adds `--supersedes <earlier file>` and `--files`.
The folder is `--dir <folder>` or `PULSE_REVIEWS_DIR`; the script prints the path. With neither it writes nothing and
prints the review: that text is your final message.

## When the head moves

`<skill-dir>/scripts/review-delta <review-file>` (or `<reviewed-sha> [head] [base]`; fetch first) prints `VALID (a)`,
`VALID-NOTED (b)`, `DELTA (c)` or `DELTA+SECURITY (d)`. `references/staleness.md` says what each means and what follows.

## References

| File | Read when |
|---|---|
| `references/checklist.md` | Reviewing: which sections apply, and the review-only checks in each |
| `references/classification.md` | Classifying a finding, its evidence and severity; the verdict; rounds |
| `references/review-format.md` | Writing the body of the review file |
| `references/staleness.md` | Reading review-delta's output |
