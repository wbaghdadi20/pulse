# 75. A release is a pull request that release-please keeps open

- Status: accepted, built 2026-12-29; the tag waits for the environment `release` to be set up ([DEVELOPMENT.md, _The
  release approval_](../DEVELOPMENT.md#the-release-approval))
- Builds on: [ADR 0053](0053-deployment-artefact.md) (what a tag starts), [ADR
  0041](0041-releases-that-stay-compatible.md) (the number and the breaking mark), [ADR 0020](0020-ci-and-releases.md)
  (a tag publishes a version)

## Context

A release took a pull request that set the number in three files by hand, then a tag pushed by hand. The number was a
person's reading of the commits, and the changelog was a list of pull request titles nobody saw before it was public.

Wanted: a pull request always open with the next number and the changelog; after its merge the tag and `release.yml`
follow without anything typed. The release itself waits for the yes of the person who decides on releases, whoever can
merge: `main` enforces no review, so a merge alone is not that yes. The upgrade notes stay written by hand and checked.
`release.yml` does not change.

## Decision

Two workflows, and nothing passes between them but the files merged on `main`:

- `release-pull-request.yml` runs [release-please](https://github.com/googleapis/release-please) 17.13.1 (its action
  5.0.4, pinned by commit) on every push to `main`, to keep the pull request. release-please's own release step is off.
- `release-tag.yml` starts when a push to `main` changes the manifest, which only a release does. Its job `check` reads
  the number from the merged files; its job `tag` waits for the approval, then tags that commit.

"Read in its code" below means release-please at that version.

### The number

release-please's default rule with `bump-minor-pre-major` is the README's _Which number_: below 1.0 a marked break or a
`feat` takes a MINOR, anything else that makes a release a PATCH; from 1.0 a break takes a MAJOR. Replayed on a clone,
the 508 commits from v0.2.0 to v0.3.0 give 0.3.0, the number a person chose.

`fix`, `perf`, `revert` and `deps` make a PATCH and are listed in the changelog. `build`, `ci`, `docs`, `test`,
`refactor`, `style` and `chore` make no release alone, unless marked breaking. How an update of a dependency is told
from the rest:

| Option | Gives | Costs |
| --- | --- | --- |
| `build` makes a release | Dependabot's prefix as it was | every change of the build or of a developer's tool makes one too |
| Only `build(deps)`, by scope | the same commits as before | release-please's configuration has no scope: it works through a field of a library underneath, documented nowhere |
| **A type of its own, `deps`** (chosen) | plain in both tools' documentation: Dependabot writes `deps:` for runtime packages and images, `build:` for development packages, `ci:` for actions | a person who updates one by hand has to know the type |

A commit that touches only `shop`, `flaky`, `catcher`, `loadtest`, `docs`, `tests`, `.github` or `.claude` counts for
nothing (`exclude-paths`): none of it is in an image Pulse publishes. That holds for a breaking mark too.

### The files that hold the number

release-please writes only its manifest, `.github/release-please-manifest.json`. `.github/release_files.py` then writes
`VERSION`, `docs/openapi.yaml` and `PREVIOUS_RELEASE`, and the workflow puts it all in the one commit.

| Option | Gives | Costs |
| --- | --- | --- |
| release-please writes all three (`extra-files`) | no script | impossible for two: it knows only the new number, and `PREVIOUS_RELEASE` is the one before; its YAML writer reformats the whole schema, which CI compares byte for byte |
| `PREVIOUS_RELEASE` worked out when Pulse runs | one value fewer to write | an image holds no tags to read it from |
| **A script after it** (chosen) | the release `compat` compares with, withdrawn ones skipped, by the same code; the same command cuts a release by hand | the branch is pushed twice at each update |

If the script fails, the pull request cannot be merged: `tests/test_release_pull_request.py` is red while the manifest
and the code name different releases.

### Who may start a release, and with what

The first version of this change gave release-please one GitHub App for everything: its pull request, the tag and a
draft of the release page. Tried with release-please 17.13.1 on a clone, it had causes of failure that patches only
cover. After the merge release-please takes the version from its pull request's text, read as HTML, which holds the
commits' words: one `<details>` in a commit's subject stopped every later run, and two in a commit's body made it tag
another version. And one token that can create a `v*` tag was there at every merge, so whoever could merge could
release.

| Option | Gives | Costs |
| --- | --- | --- |
| (a) One App for all, patched: such texts refused before the merge, main's scripts only | the tag follows the merge with no other click; checks start by themselves on the pull request | the causes stay: the text still decides the tag, the token still can release. An approval would have to stand before every merge's run. Seven steps to set up |
| **(b) The merged files decide, and a job of ours tags after an approval** (chosen) | no text read after the merge; the one credential that can release is out of reach until an approver says yes; ordinary merges wait for nobody | a click for the approval, and one to start the pull request's checks (below) |
| (c) No credential: an admin tags by hand | nothing stored, nothing to leak, no exception in the ruleset | the release needs an admin at a terminal with a checkout, and the commit typed is the commit released. The tag no longer follows by itself |

(c) is not lost: until the environment is set up, or when it asks for no approval, nothing is tagged by
itself, and an admin does it (README, _By hand_).

**`check`** compares the merged commit with what `release_files.py` writes on the commit before it, byte for byte. One
more file or line, a number not above the last release's, or a number whose tag is on another commit is refused. So a
commit added to the release pull request's branch, which anyone with write access can push to, is not released.

**The pull request's credential** is the workflow's own `GITHUB_TOKEN`.

| Option | Gives | Costs |
| --- | --- | --- |
| **`GITHUB_TOKEN`** (chosen) | nothing to create, store or leak; no more than anyone with write access has; no `v*` tag, by the ruleset | its pull request's checks wait for _Approve workflows to run_ ([GitHub](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)), once per release if nothing else is merged meanwhile; 1,000 requests an hour (_Known limits_) |
| A GitHub App | the checks start by themselves; 5,000 requests an hour | an App to create, install and hand over, and a key that never expires, to save one click per release |

**The tag's credential** is a deploy key. A tag pushed with `GITHUB_TOKEN` starts no workflow, and the ruleset would
have to let every workflow of every branch create `v*` tags.

| Option | Gives | Costs |
| --- | --- | --- |
| A GitHub App with _Contents_ | a token of one hour; no change of workflow files | the App and its key, as above; it can also publish, edit and delete release pages through the API |
| **A deploy key** (chosen) | belongs to the repository, not to a person; pushes and nothing else; deleting it ends every access at once | never expires; can push workflow files; the ruleset's exception is for all deploy keys, and there is no other |
| [Workload federation](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/creating-a-workload-federation-policy-for-a-github-app) | no key at all | an App that belongs to an organization, and this repository is under a personal account; a public preview |

A leaked key of either kind can publish a version hosts accept (SECURITY.md, _Secrets_), so what counts is who can reach
it: the environment `release` gives it to a run on `main` that an approver said yes to, in a job that runs `git` alone.

`check` asks GitHub whether that environment has an approver and names one branch, `main`, and no other. Without that,
the job would start unasked: GitHub makes an environment that does not exist, without protection, when a job names it.

### The release page

`notes` in `release.yml` writes it as before, with the list GitHub makes of the pull requests merged since
`PREVIOUS_RELEASE`. The first version of this change put release-please's changelog there, in a draft made at the merge.

| Option | Gives | Costs |
| --- | --- | --- |
| **GitHub's list** (chosen) | no draft to leave behind or make twice; complete after a withdrawn release, whose changes the next page has to tell | the pull request shows commits, the page pull requests |
| release-please's changelog | the same list in both | starts at the last number, withdrawn or not: after v0.4.0 is rolled back, v0.4.1's page would hold the fix alone; its way to the page is a text that can be edited |

There is no `CHANGELOG.md`: the release page is the one place for it.

### Keeping the pull request on `main`'s last commit

`always-update` rebuilds the branch on every push to `main`. Without it release-please leaves the pull request alone
while its text is the same, so upgrade notes merged after it was opened would never turn its CI green, and the commit
tested would not be the one released.

Its checks run only when someone starts them, so this costs no CI run per merge. An App would have: 28 job-minutes in 17
minutes (run 52475885952), at the pace of v0.3.0, 165 merges in 18 days, at most about 7,700 job-minutes a month.

release-please reads its open pull request's text at each run, and stops at a `<details>` in it. So the workflow
replaces that text before it runs, and takes the label `autorelease: pending` off a merged one, which otherwise stops
the next.

### Two defaults changed

- `commit-search-depth` is 5,000 instead of 500. v0.3.0 had 508 commits: with the default the oldest are left out, with
  a warning in a log.
- `ignore-pull-request-overrides`: otherwise text in a merged pull request's body, which its author can still edit,
  replaces the commits' messages.

## What the approver reads

Anyone with write access can create branches and tags of almost any name, and merge a `.gitattributes`, a `.gitmodules`
or a file that hides its own lines. So the commands name full refs (`refs/tags/v0.3.0`: only an admin or the release key
creates a `v*` tag, and nobody moves one), and turn off what hides a change. `tests/test_release_commands.py` runs
README's text against each of these tricks.

| Option | Gives | Costs |
| --- | --- | --- |
| GitHub's comparison page | nothing to type | leaves out what is over 300 files, 250 commits or 1 MB, and what `.gitattributes` marks; a branch named like the tag takes its place |
| `git diff` from the last release to the run's commit | the shortest: 3,371 lines under `.github/` for v0.3.0 | the commit has to be copied from the run's page, whole; it shows only the end |
| **The history of `main` since the last release** (chosen) | nothing to copy from a page, and also what was merged and taken back, whose run can still wait | half as much again: 5,046 lines, 42 commits |

## What was tried, and what was not

Tried on 2026-12-29 with release-please 17.13.1, the scripts and the workflows' own steps, on a clone, with GitHub
played by a file and nothing sent to it:

- the replay above; a runtime update, a base image, a fix, a feature, a break by `!` and one by footer; commits that
  make no release; 1.0.0. `docs/openapi.yaml` was then what the code generates;
- commits with `<details>`, two versions in markup, a heading with a version, a script tag and a subject of 4,500
  characters: the number, the tag and the next pull request are right. Without the replaced text, the second run stops;
- a release merged, approved and followed by the next; a commit merged while one waits; one declined; a spent number;
  one withdrawn; a candidate; one cut by hand; `check` run again after the tag. README's commands were taken from its
  text.

Not tried, because it needs GitHub: its calls, the approval, the deploy key passing the ruleset, and its tag starting
`release.yml`. GitHub documents that only `GITHUB_TOKEN`'s events start nothing, and [a widely used
action](https://github.com/peter-evans/create-pull-request/blob/main/docs/concepts-guidelines.md#push-using-ssh-deploy-keys)
that a deploy key's push does. To watch on the first runs:

- **GitHub refuses the push to the pull request's branch after `main` changed a workflow file.** It asks for a
  permission `GITHUB_TOKEN` cannot have when a commit changes one compared with `main`, and these do not.
- **`main`'s ruleset has _require extra approval for unattributed changes_.** GitHub says it has no effect while no
  approval is required. If the pull request is green and cannot be merged, this is why.
- **The label** `autorelease: pending` is made at first use.

## Known limits

- **A mark in the middle of a line.** release-please also takes the words of a breaking footer inside a sentence as a
  mark; `compat` does not (ADR 0041). One of the 508 commits does that. The number can only come out higher than it
  should.
- **A commit's text cannot be corrected** once on `main`, and it is the changelog. The draft can be edited before it is
  published, and the page after.
- **1,000 requests an hour**, for all of the repository's workflows, and release-please needs one for each commit that is
  not the last of its pull request. So the workflow asks first: a run that a merge started does nothing when it would not
  leave enough for one started by hand. Worked out from v0.3.0's history (163 merges, 508 commits in 18 days): 94 merges
  would have updated the pull request, 69 not, and a run by hand would have been possible after each. Above about 1,300
  commits one run needs more than an hour's requests: cut that release by hand.
- **Labels, titles and texts of pull requests** can be edited by anyone with write access. They can stop or confuse the
  pull request, never choose what is tagged.
- **A pull request merged after the last run of the workflow** can be in the release and not in the changelog
  it showed: README, _Cutting one_, step 1, says what to look at. The release page lists it.
- **An approval is as good as what the approver reads.** Workflow changes merged to `main` run with the release, and
  nobody else has to have read them. `check`'s summary lists them, but the merged commit writes that summary, so README,
  _Cutting one_, step 2, has the approver read them in a checkout (above). A harmful change that the approver reads and
  takes for a harmless one is not stopped. Required reviews on `main` would add a second reader (_When to revisit_).

## When to revisit

- **The repository moves to an organization**: workload federation replaces the key (above); a team can approve.
- **Reviews become required on `main`**: the setting that lets `GITHUB_TOKEN` open the release pull request also lets a
  workflow of any branch approve one. Give the pull request's job an App of its own, and untick the setting.
- **The repository becomes private**: _Required reviewers_ needs GitHub Enterprise there. Until then releases are tagged
  by an admin, by hand.
- **Runs fail for lack of requests in more than one release, or the click for the checks is a burden**: give the pull
  request's job an App of its own, without access to `v*` tags.
- **A changelog nobody can read** (v0.3.0's would have been 36,000 characters; GitHub cuts a pull request's text at
  65,536, and release-please then moves it to a file): release more often, or list fewer types.
- **release-please is no longer maintained**: `release_files.py` and a tag by hand still cut a release (README, _By
  hand_).
