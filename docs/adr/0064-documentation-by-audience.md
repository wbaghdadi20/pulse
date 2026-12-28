# 64. Documentation by audience: a short README and one file per reader's task

- Status: accepted 2026-12-17; built in steps, one file per pull request. The
  README as a front page and docs/DEVELOPMENT.md come first. Amended 2026-12-28 (CI
  checks the references between documents).
- Builds on: [ADR 0028](0028-api-documentation.md) (the API describes itself at
  `/docs`), [ADR 0053](0053-deployment-artefact.md) (what a release ships).

## Context

By December 2026 the README had grown to 372 KB and 92 headings, and it served five
readers at once:
- someone deciding whether Pulse fits;
- a member of an organization using the API;
- the developer of an API client;
- the operator who installs, upgrades and restores;
- a Pulse developer.

Nobody reads it whole, and parts of it had gone stale. Pulse is handed to another
team, so the next people need to know where each kind of fact lives, and where a
new section goes.

## Options

### The README

| Option | Gives | Costs |
| --- | --- | --- |
| Keep one README, with a table of contents | one file to search; no links to keep | still 372 KB, read by no one whole; each reader scrolls past four other readers' sections |
| **A front page of at most 15 KB: what Pulse is and who it is for, what a release is, trying it in four commands, the services, and a map of the docs by reader** | a newcomer reads all of it; each reader goes straight to their file | links between files to keep working; a bridge for names cited by released code (below) |

### The user docs

| Option | Gives | Costs |
| --- | --- | --- |
| One `docs/USING.md` | one file, one link | about 75 KB again, for one reader |
| **A `docs/guide/` folder, one file per task area: getting started, account, organization, teams, monitors, alerts, status page, reports, with an index** | each file read whole by whoever needs that area; the areas match the handover's deliverables | about nine files and their links |
| Into the API's own description (`config/api_description.py`, served at `/docs`) | beside the contract | walk-throughs are not contract; every edit regenerates `docs/openapi.yaml` |

### The operator docs

| Option | Gives | Costs |
| --- | --- | --- |
| One `docs/OPERATIONS.md` | one place | about 75 KB |
| Folded into `docs/DEPLOY.md` | fewer files | install-once procedures mixed with day-to-day reference; every edit needs a security review, DEPLOY being a sensitive path |
| **One file per task: `docs/CONFIGURATION.md` (every setting), `docs/OPERATIONS.md` (commands, onboarding, people locked out, mail, retention, logs, what is recorded), `docs/BACKUPS.md`, `docs/HEALTH.md`; the TLS proxy into `docs/DEPLOY.md`** | each file has one job; every setting has one home, which the `.env` templates point at | four new files |

### The developer and maintainer docs

| Option | Gives | Costs |
| --- | --- | --- |
| `CONTRIBUTING.md` at the root | GitHub links it from new pull requests | reads as an invitation to outside contributors; the pull request rules are in AGENTS.md already |
| **`docs/DEVELOPMENT.md` for the code (the stack, the demo targets, the image, CI, the tests), and `docs/RELEASES.md` for cutting a release** | a developer and whoever cuts releases each have one file | two files |

## Decision

- The README is a front page of at most 15 KB, with a _Documentation_ map by reader.
- Each other section has one home, chosen by its reader, as the options in bold
  above say. A section with two readers is split by paragraph, never copied.
- What ARCHITECTURE.md or an ADR already says is linked, not repeated; a fact
  missing there is added there.
- Troubleshooting goes to DEBUGGING.md. The entries for databases from before
  v0.2.0, which `migrate_all` refuses, are deleted, and the history written as
  measurements moves to the ADRs or LOADTEST.md, dated.
- A section moves with its text unchanged, apart from its links, once its stale
  facts have been fixed. The pull request that moves it changes every reference to it
  that is not in a sensitive path; one later pull request changes the rest.
- The README keeps a _Moved sections_ table, for good: v0.2.0 hosts, released
  migrations and the shipped `.env` templates print README section names. After
  the last move it lists only the names that released code prints.

### Where a new section goes

| It tells | File |
| --- | --- |
| someone new what Pulse is, or how to try it | README |
| a member how to do something in their organization | `docs/guide/` |
| a client developer the API's rules | `docs/API.md`, and `/docs` for each endpoint |
| an operator a setting | `docs/CONFIGURATION.md` |
| an operator how to install, upgrade or roll back | `docs/DEPLOY.md` |
| an operator anything else they run | `docs/OPERATIONS.md`, `docs/BACKUPS.md`, `docs/HEALTH.md`, `docs/RESTORE.md` |
| a developer how to work on the code | `docs/DEVELOPMENT.md` |
| a maintainer how to cut a release | `docs/RELEASES.md` |
| why Pulse is built a certain way | an ADR; ARCHITECTURE.md for the whole picture |

## Consequences

- A reader opens one file for their task, and the README can be read whole.
- Every move changes the references to it in the same pull request; the bridge
  keeps the old names resolvable from released code and from links at a tag.
- On `main`, a GitHub link to a moved README heading lands at the top of the
  README. Links at a tag keep working, and the repository goes private at
  handover, so outside bookmarks are not a concern.

## When to revisit

- A file passes 50 KB: split it by task, as here.
- A new section has no reader in the table above: add a row, or a file.
- The bridge: once no host runs a release whose code, migrations or `.env`
  templates print a moved README name, the rows for those names can go.

## Amended 2026-12-28: CI checks the references between documents

Every move in this record changes links, and nothing noticed a wrong one. Now a link
to a missing file or heading fails CI, and so does a file path in backticks that names no
file. The pre-commit hook checks the links too, when a commit adds or changes a document:
one that only deletes or renames files is left to CI, as pre-commit doesn't pass deleted
files to a hook, and running it on every commit would need Docker for each one. The
meaning of the prose is still a reviewer's job.

### The link checker

Compared on 2026-12-28 on the 115 Markdown files of commit 9b526a67, and on a page of
planted mistakes (missing files, headings, images, reference links, wrong letter case):

| Option | Gives | Costs |
| --- | --- | --- |
| **[lychee](https://github.com/lycheeverse/lychee) 0.24.2, its image by digest** (chosen) | found every planted mistake; no false alarm on our files, or on those of 60 open branches; 0.5 s with the container's start; Apache-2.0 or MIT; `--offline`, and the container has no network | a 38 MB download the first time; the hook needs Docker running; nothing offers its updates |
| lychee's own pre-commit hook | no Docker | its script pipes an unpinned installer from the network into a shell, against [ADR 0043](0043-supply-chain-checks.md) |
| lychee's binary by sha256, as CI fetches gitleaks | no Docker in CI | a second pin, and a local install, to keep equal by hand |
| remark-validate-links 13.1.0 | the same mistakes found; no false alarm on our files | Node and about 200 npm packages, in a Python project; it does not know HTML anchors |
| markdown-link-check 3.15.0 | widely used | 97 npm packages; missed a wrong heading in another file, and refused a right one with an underscore |
| mlc 2.0.0 | one binary | does not check headings, as its README says |
| markdownlint's rule MD051 | many style rules beside it | headings of the same file only |

`.github/check-links` holds the one command and the one pin; the hook and CI's `ci` job
both run it. It reads every tracked document each time: a renamed heading breaks links
in files the commit does not touch. Links to other sites are not checked, since a site
that is down would block a pull request. An old lychee is a small risk, as it reads our
own files and reaches no network; bump the tag and digest by hand.

lychee also takes settings from `lychee.toml`, `.lycheeignore` and `pyproject.toml` in its
working directory: they can exclude every link, or name a command to run on each file. The
script starts it outside the repository with an empty configuration, so only a change to
the script itself, which needs a security review, can loosen the check.

### File paths in backticks

No checker above reads them, and turning about 670 of them into links would touch every
document. A test in `tests/test_project_files.py` does, in the documents that describe
Pulse as it is; decision records and designs name the files of their day. It reads a path
with a folder in it, also inside a command or before `::test` or `:12`; not a bare file
name, a pattern, or an ending no file in the repository has. Names of
`make` targets and settings are not checked: on that commit no current document had a
wrong one (`make limits` is marked planned).

### When to revisit

- The hook or the step fails on a right link: exclude that link in `.github/check-links`
  with its reason, or, if it happens often, change the tool.
- Wrong setting or target names turn up in reviews: add them to the test.
