# 64. Documentation by audience: a short README and one file per reader's task

- Status: accepted 2026-12-17; built in steps, one file per pull request. The
  README as a front page and docs/DEVELOPMENT.md come first.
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
