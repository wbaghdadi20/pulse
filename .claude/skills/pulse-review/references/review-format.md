# The review file

One review is one Markdown file, written whole, once, by `scripts/new-review`, and never changed after.

## Name and place

`<reviews folder>/<task>/<UTC yyyymmddThhmmssZ>-<kind>-<sha7>.md`

- The folder is `--dir` or `PULSE_REVIEWS_DIR`: give every checkout the same absolute path, outside any worktree.
  With neither, nothing is written: the script prints the review, and that text is your final message.
- `<task>`: lowercase letters, digits, `.`, `_`, `-` (`api-keys`). `<kind>`: `code`, `security`, `code-delta`,
  `security-delta`. A taken name gets `-2`, `-3`; an existing file is never written to.

## The header

new-review writes it from git: task, kind, PR, `Base: <ref> @ <merge-base>`, `Reviewed SHA`, round, supersedes, time,
verdict (`--verdict`, the same as the last section's), then `## Files covered (N)` with each file's status. It refuses a newline or other control character in any argument
that becomes a header line, and a value that starts with `-`. `review-delta` reads `Reviewed SHA`, `Base` and `Files covered`: never change them.

## The body (passed with `--body -`)

```markdown
## What I read and ran
- The contract: <path or ticket>. Criteria: 1 <met: file, test>, 2 <met>, 3 <not met: finding 2>.
- Commands, each with its result in a few words: `pytest tests/teams -q` → 48 passed; `ruff check` → clean.
- For a delta: the earlier review (its path), and the range read (`git range-diff ...`).

## Findings
| # | Class | Severity | Where | Finding | Evidence |
|---|---|---|---|---|---|
| 1 | Confirmed defect | high | teams/services.py:174 | ... | trace: ...; failing test: ... |
| 2 | Plausible but unverified risk | | orgs/members.py:120 | ... | path ...; settle with a two-connection test of ... |

## Comments the change makes unnecessary
- monitors/services.py:212 "# loop over the teams": says what the next line says.

## Earlier findings (delta and later rounds only)
- Review <path>, finding 1: fixed in <sha7> (test ... now passes). Finding 2: still open.

## Not covered
- What you did not read or could not run, and why.

## Verdict
changes needed: finding 1. Security review due: orgs/policy.py is a sensitive path.
```

A security review adds a "Threat areas" section: each area as checked (what you read and tried) or not applicable
(why).

No secrets, env values, tokens, private paths, transcripts or real names. No diff or log over 20 lines: summarize,
and give the command that shows it.
