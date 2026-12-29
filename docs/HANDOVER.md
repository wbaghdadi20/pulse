# Handing Pulse over

An index for the team that takes Pulse over: where each part of the handover is
documented, what stays with Pulse's code and what is acksession's to decide and
run, the limits that remain, and the work not built yet. It restates nothing: each
line links to the section that holds the detail, and that section is the authority.

## What Pulse is

Pulse is an uptime monitor and status page for one installation run by acksession.
It checks HTTP services on a schedule, records every result, opens and resolves
incidents, sends alerts to webhook, Slack and email destinations, and serves a
public status page and a reliability report. Each organization (an internal team or
a client) is a tenant with its own Postgres schema and its own members, teams and
roles; the operator creates organizations and invites their first owner, and
signup is closed by default. It runs as Docker Compose services on one Linux host:
Django and DRF for the API, Celery workers and a scheduler, Postgres, Redis
and a backup service. What ends TLS in front of it is the host's own ([README](../README.md),
[ARCHITECTURE.md](../ARCHITECTURE.md#level-1-system-context)).

## Where each part is

| Part | Where |
| --- | --- |
| Product overview | [README](../README.md), its first section |
| Architecture: C4 levels 1 to 3, data model, flows, state machines | [ARCHITECTURE.md](../ARCHITECTURE.md); in more detail [README, _Database_](../README.md#database), [_Uptime query and its index_](../README.md#uptime-query-and-its-index), [_The latest check, without N+1_](../README.md#the-latest-check-without-n1), [_Rules the database enforces_](../README.md#rules-the-database-enforces), [_One check per interval_](../README.md#one-check-per-interval) |
| Decisions, each with its options and trade-offs, and all but ADRs 0007, 0011, 0012 and 0021 with when to revisit | [docs/adr/](adr/), indexed in [ARCHITECTURE.md, _Decisions_](../ARCHITECTURE.md#decisions) |
| Designs decided before they were built | [docs/design/](design/) |
| Trying it on a laptop | [README, _Prerequisites_](../README.md#prerequisites), [_Try it_](../README.md#try-it), [_Services and ports_](../README.md#services-and-ports), [_Quick start_](../README.md#quick-start); [docs/DEVELOPMENT.md, _Everyday commands_](DEVELOPMENT.md#everyday-commands) |
| Installing on a host, what must stand in front of it, memory limits | [docs/DEPLOY.md](DEPLOY.md): [_What Pulse ships and tests_](DEPLOY.md#what-pulse-ships-and-tests), [_The host_](DEPLOY.md#the-host), [_First deployment_](DEPLOY.md#first-deployment), [_TLS in front of Pulse_](DEPLOY.md#tls-in-front-of-pulse), [_What must stand in front of Pulse_](DEPLOY.md#what-must-stand-in-front-of-pulse), [_The two images_](DEPLOY.md#the-two-images), [ADR 0042](adr/0042-production-defaults-on-one-compose-host.md), [ADR 0053](adr/0053-deployment-artefact.md) |
| Configuration, every variable with its bounds | [docs/CONFIGURATION.md](CONFIGURATION.md) |
| Secrets: what they are, where they live, rotating them | [docs/CONFIGURATION.md, _The secrets key_](CONFIGURATION.md#the-secrets-key), [SECURITY.md, _Secrets_](../SECURITY.md#secrets) |
| Upgrading, a planned stop, rolling back | [docs/DEPLOY.md, _Running one_](DEPLOY.md#running-one), [_A planned stop_](DEPLOY.md#a-planned-stop), [_Rolling back_](DEPLOY.md#rolling-back); what each release changes: [docs/upgrade/](upgrade/) |
| Releasing a version | [README, _What a release is_](../README.md#what-a-release-is), [_Releases_](../README.md#releases), and _Releases today_ below |
| Backups and the off-site copy | [README, _Backups_](../README.md#backups), [_The off-site copy_](../README.md#the-off-site-copy), [ADR 0029](adr/0029-backups.md), [ADR 0052](adr/0052-offsite-backups.md) |
| Restoring the whole database or one organization | [docs/RESTORE.md](RESTORE.md) |
| Health, readiness and what Pulse can see of itself | [README, _Health and readiness_](../README.md#health-and-readiness), [_What Pulse can and cannot detect about itself_](../README.md#what-pulse-can-and-cannot-detect-about-itself), [_Stopping without losing work_](../README.md#stopping-without-losing-work) |
| An operator's commands | [docs/OPERATIONS.md, _Shortcuts_](OPERATIONS.md#shortcuts) |
| Logs and what is recorded | [docs/OPERATIONS.md, _Logs_](OPERATIONS.md#logs), [_What is recorded_](OPERATIONS.md#what-is-recorded) |
| Troubleshooting | [README, _Troubleshooting_](../README.md#troubleshooting), [DEBUGGING.md](../DEBUGGING.md) |
| Organizations, teams, roles, people, API keys | [docs/OPERATIONS.md, _Onboarding a customer organization_](OPERATIONS.md#onboarding-a-customer-organization), [README, _Teams_](../README.md#teams), [_Roles_](../README.md#roles), [_People_](../README.md#people-invites-the-member-list-roles-and-ownership), [_Deleting and restoring an organization_](../README.md#deleting-and-restoring-an-organization), [_API keys_](../README.md#api-keys) |
| Account recovery an operator does | [docs/OPERATIONS.md, _Resetting someone's second factor_](OPERATIONS.md#resetting-someones-second-factor), [_Letting someone in during a password flood_](OPERATIONS.md#letting-someone-in-during-a-password-flood), [_Restoring an organization its owner cannot_](OPERATIONS.md#restoring-an-organization-its-owner-cannot) |
| Monitors, incidents and maintenance | [README, _Scheduled checks and alerts_](../README.md#scheduled-checks-and-alerts), [_The expected status_](../README.md#the-expected-status), [_Slow responses_](../README.md#slow-responses), [_A monitor's breakdown_](../README.md#a-monitors-breakdown), [_The name Pulse's requests carry_](../README.md#the-name-pulses-requests-carry), [_Check now_](../README.md#check-now), [_Incidents and flap protection_](../README.md#incidents-and-flap-protection), [_Maintenance windows_](../README.md#maintenance-windows), [_Deleting a monitor_](../README.md#deleting-a-monitor), [_Restoring a deleted monitor_](../README.md#restoring-a-deleted-monitor) |
| Status page and reliability reporting | [README, _Status page_](../README.md#status-page), [_Availability targets_](../README.md#availability-targets), [_The reliability report_](../README.md#the-reliability-report) |
| Alert destinations, testing one, the delivery log | [README, _Alert destinations_](../README.md#alert-destinations), [_Sending to a destination_](../README.md#sending-to-a-destination), [_The delivery log_](../README.md#the-delivery-log); [docs/OPERATIONS.md, _Sending mail_](OPERATIONS.md#sending-mail) |
| Alerts that did not arrive | [DEBUGGING.md, _An alert did not reach a destination_](../DEBUGGING.md#an-alert-did-not-reach-a-destination), [_Mail is not arriving_](../DEBUGGING.md#mail-is-not-arriving) |
| The API and receiving webhooks | [README, _API_](../README.md#api), [_Compatibility_](../README.md#compatibility), [_API documentation_](../README.md#api-documentation), [_Which endpoints are idempotent_](../README.md#which-endpoints-are-idempotent), [_Alerts_](../README.md#alerts); the schema is [docs/openapi.yaml](openapi.yaml) |
| Security: each threat, the attack tried and the fix | [SECURITY.md](../SECURITY.md) |
| Third-party software Pulse ships, and its licences | [docs/THIRD_PARTY.md](THIRD_PARTY.md) |
| Data retention | [docs/OPERATIONS.md, _Data retention_](OPERATIONS.md#data-retention) |
| Capacity and load | [LOADTEST.md](../LOADTEST.md) |
| Automated tests and CI | [docs/DEVELOPMENT.md, _Tests_](DEVELOPMENT.md#tests), [_Continuous integration_](DEVELOPMENT.md#continuous-integration); the job `compat`: [README, _Continuous integration_](../README.md#continuous-integration) |
| Evidence so far: drills and trial runs | [docs/RESTORE.md, _Done once_](RESTORE.md#done-once), [docs/DEPLOY.md, _Tried on_](DEPLOY.md#tried-on), [LOADTEST.md, _Baseline_](../LOADTEST.md#baseline) |
| The demo targets | [docs/DEVELOPMENT.md, _Watch it work_](DEVELOPMENT.md#watch-it-work), [_flaky_](DEVELOPMENT.md#flaky-a-target-you-control), [_shop_](DEVELOPMENT.md#shop-a-target-with-real-dependencies), [_catcher_](DEVELOPMENT.md#catcher-the-alert-inbox) |
| Changing the code | [docs/DEVELOPMENT.md](DEVELOPMENT.md); the rules: [AGENTS.md](../AGENTS.md) |

The production acceptance procedure and the end-to-end demo are planned, not
built (_Production acceptance record_ and _Kept database connections, then the
end-to-end demo of phase 2_, below).

## Who owns what after handover

Pulse's code and documentation cover: monitoring correctly and securely within the
conditions the documents state, tests, the deployment artefact, backups and
restores that work, and settings with documented defaults that people configure
without a developer.

acksession runs it: hosting and access, which services to monitor, destinations
and recipients, teams and client organizations, responding to incidents and to
Pulse's own failures, support hours and on-call, any monitoring or paging outside
Pulse, checking backups and running drills, security updates, capacity, the values
of settings (retention, intervals, limits), and further development.

## Left for acksession

None of these is set by Pulse. Each line says what is true at this commit, what
there is to decide, and where it is documented.

| Item | Today | To decide | Documented in |
| --- | --- | --- | --- |
| Signing images, SBOM and provenance | SBOM and provenance are published with each image, unsigned | whether to sign, and how; `promote` in `release.yml` is where it goes | [ADR 0043](adr/0043-supply-chain-checks.md), [ADR 0053, _When to revisit_](adr/0053-deployment-artefact.md#when-to-revisit) |
| Branch protection or rulesets on `main` | one ruleset, _main: pull requests with green CI_: `main` changes only by a pull request, rebased, with `ci`, `compat`, `compose`, `backup` and `catcher` green; nobody can delete it, force-push it or bypass the rule. Reviews are not enforced: that rule is in AGENTS.md only | whether GitHub requires reviews too, once a second person can give one; keeping the rulesets (below the table) | [docs/DEVELOPMENT.md, _Continuous integration_](DEVELOPMENT.md#continuous-integration), [ADR 0020](adr/0020-ci-and-releases.md), [SECURITY.md, _What is still open_](../SECURITY.md#what-is-still-open) |
| The release's approval | release-please keeps the release pull request open with the workflow's own `GITHUB_TOKEN`. After its merge, a run waits until an approver the environment `release` names says yes, then tags the commit with a deploy key. Until both are set up, an admin tags it by hand | who approves releases (up to six people or teams). An organization created recently allows no deploy keys until an owner turns them on. After a move, once: _Allow GitHub Actions to create and approve pull requests_ is ticked, the approvers and the ruleset's exception are the new owner's, a new key replaces the old one | [docs/DEVELOPMENT.md, _The release approval_](DEVELOPMENT.md#the-release-approval), [ADR 0075](adr/0075-release-pull-request.md) |
| Environment protection | one environment, `release`: its approvers, runs on `main` only, and the key that pushes release tags | a private repository needs GitHub Enterprise for _Required reviewers_, and ignores the rules it had while public. The workflow then tags nothing by itself: an admin does | [docs/DEVELOPMENT.md, _The release approval_](DEVELOPMENT.md#the-release-approval) |
| Tag rules (`v*`) | two rulesets: _release tags are created by admins_ (a repository admin, and the release's deploy key once it is set up) and _release tags never move_ (nobody, admins included, can move or delete one); `version` refuses a commit outside `main` only from the tagged commit's own workflow | who is an admin; keeping the rulesets (below the table) | [ADR 0053, _When to revisit_](adr/0053-deployment-artefact.md#when-to-revisit), [SECURITY.md, _What is still open_](../SECURITY.md#what-is-still-open) |
| Immutable releases | on (a repository setting) | keeping it on after the repository moves | this file |
| Registry | GitHub's registry under the repository's current account: `release.yml` derives the name from the repository, and each release's `release-images.txt` records it; hosts and CI pull from that record, so no file names the account | namespace, retention and who may publish; after a move, releases go to new private packages under acksession's organization, and the old packages' owner deletes those last, once every host runs the new names | [docs/DEPLOY.md, _To do at handover_](DEPLOY.md#to-do-at-handover), [ADR 0053](adr/0053-deployment-artefact.md) |
| Scan policy | Grype fails a build on a fixable High or Critical; `.grype.yaml` holds the exceptions; released and upstream images are scanned weekly, and a scan that is not clean opens or comments on one of two `image-scan` issues: fixable vulnerabilities, or a scan that could not complete | severities, exceptions, cadence, time to fix, remediation priorities and escalation | [ADR 0043](adr/0043-supply-chain-checks.md), [DEBUGGING.md, _When a supply-chain check fails_](../DEBUGGING.md#when-a-supply-chain-check-fails) |
| Who watches the weekly scan | `image-scan.yml` runs every Monday at 05:23 UTC and opens or comments on an issue labelled `image-scan` (GitHub notifies those who watch the repository's issues); nobody closes them but a person | who watches the repository's issues and acts on them. After the repository moves, once: issues still enabled, then an _Image scan_ run on demand with `report` ticked creates or comments on the issue (green runs open none: try it on a week with a finding, or read the next scheduled run) | [docs/DEVELOPMENT.md, _The weekly image scan_](DEVELOPMENT.md#the-weekly-image-scan), [DEBUGGING.md, _When a supply-chain check fails_](../DEBUGGING.md#when-a-supply-chain-check-fails), [ADR 0053](adr/0053-deployment-artefact.md) |
| Repository and package visibility | public, repository and both packages, until `deploy/release` can send a token; then, at handover, the repository is made private and releases go to new private packages | what follows from private: branch protection needs a paid plan, CI runs on the plan's Actions minutes, each host pulls with a `read:packages` login, and `deploy/release` reads `release-images.txt` without a login, so a private repository stops every upgrade until it can send a token; GitHub cannot make a public package private, so private images mean new packages, and the releases published so far stay public until the old packages are deleted | [docs/DEPLOY.md, _The host_](DEPLOY.md#the-host), [_To do at handover_](DEPLOY.md#to-do-at-handover), [ADR 0020](adr/0020-ci-and-releases.md) |
| Licence | the repository has no licence file; the third-party software Pulse ships, its licences and what they ask of a distributor are listed | under which terms the code is held and shared; who distributes the images, and to whom; whether Redis 7.4's licence (RSALv2 or SSPLv1) suits acksession's use | this file, [docs/THIRD_PARTY.md](THIRD_PARTY.md) |
| Monitoring Pulse itself, and paging | nothing outside Pulse watches it; a complete outage silences every alert | whether to run an independent monitor (README suggests polling `/ready/pipeline` from another network and provider), and who is paged | [README, _What Pulse can and cannot detect about itself_](../README.md#what-pulse-can-and-cannot-detect-about-itself), [ADR 0058](adr/0058-readiness-and-pipeline-health.md) |
| Who operates Pulse, and how a request is checked | the operator's commands (`make restore-organization`, `deactivate-user`, `mfa-reset`, `recovery-proof`, `create-organization`) are for whoever can run commands on the host; Pulse records the name and login given and verifies neither | who may run them, how they authenticate to the host, whether a wrapper restricts and logs each run (one that restricts calls `manage.py restore_organization` with an argument list, never `make`, which runs a `$(shell ...)` written in a value; `--operation-id` links its record to a restore's), how a customer's request is verified, and any second approval | [docs/OPERATIONS.md, _Restoring an organization its owner cannot_](OPERATIONS.md#restoring-an-organization-its-owner-cannot), [SECURITY.md, _What is still open_](../SECURITY.md#what-is-still-open) |
| Backup checks and drills | off-site copies are off until `PULSE_BACKUP_OFFSITE_REPOSITORY` names a storage; the timed drill on acksession's machine and storage has not run | the storage and its protection, RPO and RTO (1 hour and 4 hours proposed), who checks backups and how often drills run | [docs/RESTORE.md, _To do at handover_](RESTORE.md#to-do-at-handover), [README, _The off-site copy_](../README.md#the-off-site-copy), [ADR 0052](adr/0052-offsite-backups.md) |
| First deployment on their own host | nobody has deployed Pulse from DEPLOY.md alone on a fresh machine | the staging host and who runs the drill | [docs/DEPLOY.md, _To do at handover_](DEPLOY.md#to-do-at-handover) |
| Hosting platform and the host's firewall | tested on Docker Compose on one Linux host; no production network rules are written | where Pulse runs and what may reach it | [docs/DEPLOY.md, _What Pulse ships and tests_](DEPLOY.md#what-pulse-ships-and-tests), [ADR 0053](adr/0053-deployment-artefact.md) |
| MFA on their GitHub accounts | Pulse requires a second factor of its owners and admins; GitHub accounts are outside Pulse | requiring it for everyone who can write to the repository or the packages | this file |
| Dependabot alerts and GitHub's refusal of unpinned actions | on (repository settings); tests and the weekly run hold the same rules | keeping them on after the repository moves | [ADR 0043](adr/0043-supply-chain-checks.md) |

The three rulesets depend on GitHub's plan: public repositories have them on every
plan, private ones only on Pro, Team or Enterprise Cloud
([GitHub](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/creating-rulesets-for-a-repository)).
So making the repository private, or transferring it as a private one to an account
on a free plan, can switch them off; GitHub's pages on
[transfers](https://docs.github.com/en/repositories/creating-and-managing-repositories/transferring-a-repository)
and on
[visibility](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/managing-repository-settings/setting-repository-visibility)
do not say what happens to rulesets. After either, check: _Settings_, _Rules_,
_Rulesets_ shows all three as active, or, in a checkout of the repository:

```bash
gh api 'repos/{owner}/{repo}/rulesets' --jq '.[] | "\(.enforcement)  \(.name)"'
```

It prints `active` and the name of each. It changes nothing.
An admin can edit or delete a ruleset, so they hold as long as the admins keep them.

## Releases today

A release is a pull request that release-please keeps open with the next number and the
changelog ([ADR 0075](adr/0075-release-pull-request.md)). Once it is merged, and an approver
said yes, the commit is tagged; the tag
starts `release.yml`, which builds, tests and tags the images, then
publishes the release page from the upgrade notes written on `main`
(`docs/upgrade/`), with the digests attached as `release-images.txt`
([README, _Cutting one_](../README.md#cutting-one)). A host runs only those digests:
`deploy/release` checks them against that file and the registry's tags before
anything runs ([docs/DEPLOY.md](DEPLOY.md), _Running one_, step 3). That check
rests on immutable releases staying on for the repository, and on each host's
checkout being cloned from the repository the releases are published in: after a
move, `git remote set-url origin <the new URL>` on every host.

## Known limitations and residual risks

The complete lists, each written in the change that created it:
[ARCHITECTURE.md, _Known limits_](../ARCHITECTURE.md#known-limits),
[SECURITY.md, _What is still open_](../SECURITY.md#what-is-still-open), the
_Known limits_ sections of ADRs 0041, 0043 to 0046, 0048, 0050 and 0052 to 0063,
and the ADRs' _When to revisit_ sections (every ADR but 0007, 0011, 0012 and
0021).

The ones with the widest effect:

- **Pulse cannot report its own complete outage.** Host, network, database or
  hosting account gone: no checks, no alerts, and missed checks are never made up
  ([README](../README.md#what-pulse-can-and-cannot-detect-about-itself)).
- **One host, no high availability.** The tested configuration is a single point of
  failure ([ADR 0053, _Known limits_](adr/0053-deployment-artefact.md#known-limits)).
- **Two slow connections stop the API** unless what stands in front of it takes requests and
  answers whole; to be settled for v1.0.0 ([docs/DEPLOY.md, _A known limit_](DEPLOY.md#a-known-limit)).
- **GitHub enforces no review, and nothing is signed.** A pull request nobody
  reviewed can be merged once its checks are green; a host trusts GitHub's release files for the digests it runs, and anyone
  who may publish a release may publish others
  ([SECURITY.md](../SECURITY.md#what-is-still-open)).
- **Backups on the server are not encrypted, and one key opens every
  organization's secrets.** Whoever reads the `backups` volume reads every
  organization; whoever holds `PULSE_SECRETS_KEY` and a dump reads every webhook
  and Slack URL ([SECURITY.md](../SECURITY.md#what-is-still-open)).
- **Retention is not complete.** Delivery history and used invites are kept until
  their organization is deleted, until _Data retention for every kind_ is built; audit
  entries and operator events are kept without end, until _Audit reading, retention and
  protection_ is built
  ([SECURITY.md](../SECURITY.md#what-is-still-open), [docs/OPERATIONS.md, _Data retention_](OPERATIONS.md#data-retention)).
- **Failures of the off-site copy show only in Docker's health** until metrics are
  built ([SECURITY.md](../SECURITY.md#what-is-still-open)).
- **One organization can slow every other's checks** while `/ready/pipeline` stays
  `ok`, until _Fair checking between organizations_ is built
  ([SECURITY.md](../SECURITY.md#what-is-still-open)).
- **An owner's or admin's API key acts without a second factor** once made
  ([ADR 0056, _Known limits_](adr/0056-mfa.md#known-limits)).
- **Never tried by acksession**: a deployment from DEPLOY.md and a timed restore on
  their own machine and storage (_Left for acksession_ above).

## Planned and not built

The open tickets, this guide's included, as of 2026-12-17. The documents call
each one "ticket N" by its number in the plan, given in the first column. Each
section that names a ticket says what is missing until it is built.

| Plan | Title |
| --- | --- |
| 37 | Secret rotation, planned and immediate |
| 39 | Metrics |
| 41 | Fair checking between organizations |
| 42 | Keep answering without Redis |
| 43 | Pulse-side network failures (in progress: part merged) |
| 49 | Organization routes, severity and the default destination |
| 50 | Tags |
| 51 | Route alerts by team |
| 52 | Personal and monitor destinations |
| 53 | Additive, override and fallback routes |
| 54 | Private targets granted per organization |
| 58 | Quotas per organization: each organization's own limits, stored on `public.organizations` and set by the operator with `make limits`; today every organization has the defaults of `orgs/limits.py` ([ADR 0039](adr/0039-limits-as-data-and-api-keys.md)) |
| 59 | Rate limits per person, counted against their organization's ceiling too; today people are counted per client address and only API keys against that ceiling ([ADR 0039](adr/0039-limits-as-data-and-api-keys.md)) |
| 60 | Audit reading, retention and protection |
| 61 | Data retention for every kind |
| 62 | Unused sessions expire |
| 63 | A session ends after 10 wrong passwords in a row |
| 64 | One status rebuild at a time |
| 65 | Stable status URLs |
| 67 | Runbook and failure drills |
| 68 | High availability and capacity research note |
| 70 | Kept database connections, then the end-to-end demo of phase 2 |
| 70a | Production acceptance record |
| - | Handover guide (this file is part of it) |

Until tickets 49 to 53, from _Organization routes, severity and the default
destination_ to _Additive, override and fallback routes_, are built, every alert of an
organization goes to each of its destinations
([README, _Alert destinations_](../README.md#alert-destinations)).

Work decided against or left for later, with the signal to revisit it, is in the
ADRs' _When to revisit_ sections and in
[docs/design/teams-roles-and-signals.md, _Deferred, with the signal to revisit_](design/teams-roles-and-signals.md#103-deferred-with-the-signal-to-revisit).
