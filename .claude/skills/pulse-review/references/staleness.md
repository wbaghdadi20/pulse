# When the head moves: does the review still stand?

A review approves a change, not a commit id. When a PR's head moves (a rebase, a fix, a docs commit):

```bash
<skill-dir>/scripts/review-delta <review-file>                 # reads the SHA, base and files from the header
<skill-dir>/scripts/review-delta <reviewed-sha> [head] [base]  # head: HEAD, base: origin/main
```

It compares the PR's own patch, from its fork point on the base to its head, as reviewed and as it is now: what a
rebase brings in from the base never counts. Read-only on git, no network, no fetch: fetch first if `origin/main` may
be stale.

| First line | Exit | Means | Next |
|---|---|---|---|
| `VALID (a)` | 0 | The PR's patch is the same (whole-diff `git patch-id --verbatim`, or file by file) | The review stands; record it against the new head |
| `VALID-NOTED (b)` | 0 | Only Markdown, `docs/` or tests changed, none of them a sensitive path | The review stands; read the small delta it prints, and ask for a delta review if it weakens a test |
| `DELTA (c)` | 3 | Code changed, in a file the review covered or not | A `code-delta` review of exactly the listed files at the new head, `--supersedes <old review>`. From the third round on, for fixes of low-severity findings only, the coordinator's reading of the changed lines, recorded as a `code-delta` review file at the head SHA, replaces it (`pulse-workflow` step 6); the fix of a finding from a security review still gets a `security-delta` review |
| `DELTA+SECURITY (d)` | 4 | As (c), and a changed file matches `sensitive-paths.txt` | A `code-delta` and a `security-delta` review. From the third round on, for fixes of low-severity findings only, the coordinator's recorded reading replaces only the `code-delta`; the `security-delta` review is still due, and the merge waits for it |
| `UNKNOWN` | 2 | The reviewed commit or base is missing, the header holds more than one `Reviewed SHA` or `Base` line, a changed path starts with `-` (no command is printed; review it by hand), or git failed | A full review of the head |

## How a file is judged

- Unchanged by the base: unchanged exactly when its content at the head equals its content at the reviewed SHA.
- Changed by the base: per-file patch-ids with three lines of context and whitespace kept (an indent is meaning in
  Python). Different, even when only the base's neighbouring lines moved: changed.
- A file the PR stopped changing counts as changed, and so does a resolution that silently undoes the base's change.
- The sensitive list wins over the docs-and-tests rule; that is why guard tests are on it.

The delta it prints: `git diff <reviewed> <head> -- <files>` when not rebased, `git range-diff` when rebased, and the
`new-review` line for the delta review.

## Accepted risk

A rebase onto changed neighbours can break behaviour while the PR's patch stays the same (the base renames something
the PR calls). CI on the new head catches what tests catch; the review claims no more.
