# 52. Off-site copies of the dumps, with restic

- Status: accepted and built, 2026-12-14 (PR 1: the copy, its health and the
  restore path). The ticket's product choices (an encrypted copy of every good dump
  in another place the server cannot erase, kept 35 days, an alert when it fails or
  goes stale, a timed restore on a fresh machine, RPO and RTO proposals) were
  accepted by the owner with the phase 2 plan on 2026-12-10; the engineering
  choices below are this ADR's. The restore steps were tried on test data on
  2026-12-14; the timed drill on the operator's machine and storage is a
  handover task (docs/RESTORE.md, _To do at handover_).
- Builds on: [ADR 0029](0029-backups.md) (the dumps, their volume and the
  restores), [ADR 0042](0042-production-defaults-on-one-compose-host.md) (one
  compose host), [ADR 0043](0043-supply-chain-checks.md) (pinned images and
  binaries, Grype).

## Context

Every dump lives in the `backups` volume, on the same disk and in the same account
as the database. A lost host, disk or account loses the backups with the data, and
an intruder on the host can delete both. `make backup-export` copies dumps to a
folder by hand; nothing copies them on its own, and nothing says when a copy is
missing.

What is needed: each good dump copied, encrypted, to storage elsewhere that the
server cannot erase, kept 35 days; a signal when that copy fails or goes stale; and
a written way back on a fresh machine from that copy and keys kept apart.

## Options

### The tool

| Option | Gives | Costs |
|---|---|---|
| **restic** | encryption before upload (AES-256, every byte authenticated by a MAC: a fetched copy is the one uploaded), S3-compatible and REST backends, `check`, `forget --prune`, one static binary | a binary to pin and scan; a repository password to keep apart |
| `age` and an S3 upload in `backup.py` | no repository format | our own retries, retention and listing; an S3 SDK in a standard-library image |
| Volume or disk snapshots at the provider | nothing in Pulse | usually the same account and region: an intruder in the account deletes both |

restic 0.20.0 (2026-11-19), the newest release when this was built. The plan named
0.19.1; 0.20.0 has two security fixes to `restore` and changes none of the calls
Pulse makes, each of which was tried against the pinned binary (exit codes 10, 11
and 12, `--no-lock` on `snapshots` and `dump`, `--time`, `--group-by host`). The
binary for the build's architecture is downloaded with `ADD --checksum`, the
sha256 taken from the release's `SHA256SUMS`, whose signature was checked against
the maintainer's key (`CF8F18F2844575973F79D4E191A6868BD3F7A907`). Debian's
package was rejected: an older version, chosen by Debian. If Grype fails CI on the
binary's Go standard library, the same version is built from source in a pinned
`golang` stage (Go's checksum database checks the module); no Grype exception is
added for it.

### Where the copies go: the operator's choice

Pulse never chooses a vendor, provider or platform for the copies (the owner,
2026-12-14). Off-site ships off; the operator chooses a storage, or to keep it off
(the dumps then go with the disk). Any remote kind restic 0.20 supports works:
`rest:`, `s3:`, `sftp:`, `b2:`, `azure:`, `gs:`, `swift:`. A local path is refused
(in the container it is not off-site) and so is `rclone:` (its program is not in
the image). The three setups README, _The off-site copy_, compares, with no
recommendation:

| Setup | Gives | Costs |
|---|---|---|
| restic's rest-server with `--append-only` on a machine the operator runs elsewhere | the server can neither delete nor overwrite a copy | a machine to run and patch; pruning runs there (`PULSE_BACKUP_OFFSITE_KEEP_DAYS=0` in Pulse) |
| S3-compatible storage in another account or provider: versioning, Object Lock (compliance), a key that may put, get, list and delete | nothing to run; the server can add delete markers but never destroy a version before its lock ends | a bill; restic must delete its own lock files, so a key that cannot delete does not work; hidden objects are recovered by hand with the provider's tools |
| An SSH server the operator runs elsewhere (`sftp:`) | any machine with SSH | the account can delete and overwrite: only that machine's own snapshots protect the copies from whoever holds the Pulse host |

What protects the copies from a taken server is the storage's own setting, which
Pulse cannot see; the drill checks it on the storage in use.

### Where the address and the secrets live

| Option | Gives | Costs |
|---|---|---|
| In `.env` | one file | it reaches `api`, `worker` and `beat`, which fetch customers' URLs: one flaw there gives the means to read every copy and hide it |
| **`.env.backup`, read by the `backup` service alone** (`env_file`, `required: false`) | the copies' secrets never reach the services that talk to the internet; without the file, no copy leaves | one more file for the secret store |
| Docker secrets | files instead of variables | more moving parts; the S3 key would still be a variable or a credentials file |

`backup.py` builds restic's whole environment from these names
(`Offsite.prepared`): restic's own variables in the container are never read,
and no secret is passed on the command line, which `ps` shows.

### How the storage's credentials reach restic

| Option | Gives | Costs |
|---|---|---|
| Pulse's own names for one kind's key (`PULSE_BACKUP_OFFSITE_ACCESS_KEY_ID`, ...) | short names | one kind privileged; every other kind needs new names in Pulse |
| restic's own variables (`AWS_ACCESS_KEY_ID`, ...) read from the container as they are | restic's documentation applies word for word | whatever else sets them in the container reaches restic; a typo is silently ignored |
| **restic's names with `PULSE_BACKUP_OFFSITE_` in front, from a list of the names restic reads for its storages** | every kind restic supports, documented by restic; one namespace in `.env.backup`; an unknown name is refused at start, so a typo is seen | a list to update when restic adds a kind |

SSH and Google's client read keys from files: `PULSE_BACKUP_OFFSITE_SSH_KEY`,
`PULSE_BACKUP_OFFSITE_SSH_KNOWN_HOSTS` and
`PULSE_BACKUP_OFFSITE_GOOGLE_APPLICATION_CREDENTIALS` hold the content, written to
files only while restic runs (mode 0600, outside the `backups` volume) so that
`.env.backup` stays the one file in the secret store. ssh runs with
`StrictHostKeyChecking=yes`: a server whose host key is not the one given is
refused, never trusted on first use. The image gains Debian's `openssh-client`
for it, scanned by Grype with the rest.

The live tests cover a local repository, an append-only rest-server and an SSH
server (CI's `backup` job runs both servers); the other kinds differ only in the
variables passed, which a test checks.

### A setting that cannot work

| Option | Gives | Costs |
|---|---|---|
| The service refuses to start (the contract's first choice) | a loud failure | no local dumps until someone fixes `.env.backup`, and `list`, `check` and the restores refused too, when a restore may be why someone is there |
| **Only the off-site copy stops** | dumps and restores go on; `backup` turns unhealthy naming the variable (never its value); the off-site commands refuse | the failure is seen through health, not a stopped container |

Chosen: only the off-site copy stops, because the local backup must never stop
because of off-site settings.

### Rehearsing a restore with production's settings

A drill machine starts from production's `.env.backup` (docs/RESTORE.md, H1). If
it ran as a normal host, it would upload its own dumps under production's name,
check and prune with production's login.

| Option | Gives | Costs |
|---|---|---|
| A step that empties the address after the fetch | nothing to build | one missed step and the drill writes to production's copies |
| A login that cannot change the copies | enforced by the storage | not every storage has one (rest-server, SSH) |
| **`PULSE_BACKUP_OFFSITE_FETCH_ONLY=true`, set in H1 and checked in H2** | the machine lists and fetches and never uploads, checks, prunes, unlocks or makes a repository, on any storage; `make backups-offsite` says so on its first line | one more setting |

Chosen: the switch, with the read-only login on top where the storage offers one.

The switch protects the copies only. Past A6, the rehearsal starts `worker` and
`beat` on a restore of production with production's `.env`: they check every
customer's monitors from another network and send alerts to real destinations,
signed with production's secrets, and A7 mails owners new invitations.

| Option | Gives | Costs |
|---|---|---|
| Rehearse every step as written | the whole runbook tried | real customers alerted and mailed by a machine that is not production |
| **Stop at A6, with A4's `restore-check` as the proof; to start Pulse there at all, first point `PULSE_WEBHOOK_URL` at a port where nothing listens, replace `PULSE_SECRETS_KEY` and `PULSE_WEBHOOK_SECRET` with new values, blank the mail relay and `COMPOSE_PROFILES` (no proxy), prove the key with `make check-secrets` (`ok 0`), and skip `resend-owner-invite`** | the restore and the dump's secrets proven with production's key; a started Pulse whose every alert fails, which cannot open a destination, and sends no mail; RESTORE lists each way out with what stops it, so a new one is added there | the monitors' checks still run from the rehearsal machine, as expected; A7's people steps are not rehearsed |
| A Pulse switch that keeps `worker` and `beat` from sending | one setting | code in the alert path for a drill |

Chosen: the second, tried in docs/RESTORE.md's record. Both keys and the alert
webhook's address are required at start, so they are replaced, not blanked.

Pulse's own keys never sit beside the dumps (ADR 0046). Compose gives `backup`
every line of `.env.backup`, so `backup.py` refuses one of them there
(`PULSE_SECRETS_KEY`, `PULSE_SECRETS_KEY_PREVIOUS`, `DJANGO_SECRET_KEY`,
`PULSE_JWT_SECRET`, `PULSE_WEBHOOK_SECRET`, `PULSE_EMAIL_PASSWORD`) as it refuses any
setting that cannot work: the dumps go on, health fails naming it.

### When the copy runs

| Option | Gives | Costs |
|---|---|---|
| **In the schedule's loop, after each dump attempt, never past the next slot** | one loop to reason about; a dump is never delayed by a copy: every restic call `serve` makes, and its wait for another copy (a `make backup` running), is cut short at the next slot, logged as stopped (not failed), and goes on after that dump | a copy longer than the interval never finishes; the lateness check then fails health |
| In a thread or a second process | uploads overlap dumps | two loops sharing the volume, the record and the restic locks |

A failed copy is retried every 15 minutes until the next slot, without a new dump.
A failed dump still copies the older dumps that are missing. Missing copies go
newest first, so freshness comes back first after an outage.

### What "verified" means

| Option | Gives | Costs |
|---|---|---|
| **After each upload, `restic check` (index, snapshots, trees), then the snapshot listed** | structure checked every time, cheaply; restic's MAC authenticates every byte later read back | the data packs are not read back each time |
| `check --read-data` each time | every byte read back | egress equal to the whole repository on every run |

Proving a copy restores is the drill: `make backup-offsite-fetch`, then
`make restore-check` (docs/RESTORE.md).

### Retention

`restic forget --host <database> --tag pulse-dump --group-by host --keep-within
<N>d --prune`, at most once a day, after a good copy. `--group-by host` is needed:
each snapshot has its own path, and grouping by path would keep every one.
`--keep-within` counts from the newest snapshot, so failed uploads never age the
last good copy out. The ticket's "storage lifecycle rule" would corrupt a restic
repository, whose data packs are shared between snapshots; the bucket's own rule
only expires noncurrent versions once their lock ends. A local dump older than the
newest by more than `PULSE_BACKUP_OFFSITE_KEEP_DAYS` is not sent again after it was
forgotten off-site (`PULSE_BACKUP_KEEP_DAYS` may be longer). A prune that fails is
logged and recorded but leaves health alone: the copies are still fresh; storage
grows.

### The alert, before metrics exist

The ticket asks for a metric and an alert rule on it (ticket 39) and for 39's
`backups` readiness signal (ticket 38) to fail on a stale copy. Neither exists yet.
This change records the state in `/backups/.offsite` and makes the container's
health check fail; whichever of 39 and this merges second wires the rest. 39 reads
these fields of `.offsite`:

| Field | Meaning | 39 publishes |
|---|---|---|
| `last_good` | the newest dump whose copy was uploaded and checked | |
| `last_good_at` | that dump's start (ISO 8601) | `pulse_backup_offsite_last_success_timestamp_seconds` |
| `verified_at` | when that check passed | |
| `failing_since`, `reason` | the first failure since the last good copy, and why (redacted) | `pulse_backup_state{copies="offsite",state="failing"}` |
| `pruned_at`, `prune_tried_at`, `prune_failing_since`, `prune_reason` | retention | |

So the ticket's "raises an alert" is met in two steps: the `backup` container turns
unhealthy (here), then the metric and its alert rule (39). The ticket's "a system
check refuses an empty address outside development" is not built: the `backup`
service has no `DJANGO_DEBUG`, refusing would stop the local dumps too, and
`make up` would fail on a fresh host before the operator has chosen a storage. An unset
address logs a warning at start and health says "off-site copy off"; 38/39's
`backups` signal is where "off outside development" fails.

## Decision

The `backup` service copies each dump with restic to the remote repository the
operator names in `.env.backup` (none by default), checks the repository, records the newest
checked copy, and prunes copies older than `PULSE_BACKUP_OFFSITE_KEEP_DAYS` (35)
before the newest once a day. `backup.py health` fails from a failed copy until
one succeeds, and when no copy was checked for `PULSE_BACKUP_INTERVAL_HOURS` plus
2 hours while the service ran. `make backup-offsite-init`, `make backups-offsite`
and `make backup-offsite-fetch FILE=<dump|latest>` create the repository, list it
and bring a dump back; RESTORE.md's "After a lost host" uses them.
`make backup-offsite-check` and `make backup-offsite-unlock` run restic's `check`
and `unlock` with the same settings (DEBUGGING.md).

### RPO and RTO (proposals until acksession sets them)

- **RPO: 1 hour.** Production dumps hourly (`PULSE_BACKUP_INTERVAL_HOURS=1` in
  `.env.production.example`); the data at risk is the age of the newest dump whose
  off-site copy was uploaded and checked, not the interval.
- **RTO: 4 hours**, from a fresh machine with Docker to Pulse answering.
- **Measured restore time, on test data only (2026-12-14).** Following
  docs/RESTORE.md as a rehearsal machine, from an append-only rest-server on the
  same machine, with a 436 kB dump of three organizations and the images already
  built: from `make backups-offsite` to A6, the rehearsal's proof, 24 seconds of
  commands; A7 to `make restore-done` after step 4's key swap, 20 more; one
  organization from `make backup-offsite-fetch` to `make migrate`, 15 seconds
  (RESTORE.md, _Done once_). That proves the steps, not the RTO: a real
  restore adds the machine, Docker, the checkout and image builds, the download of
  a production-sized dump over the real link, and the people. The timed drill on
  the operator's machine and storage is in RESTORE.md, _To do at handover_.

## Consequences

- The server holds the repository password: whoever takes the server can read the
  copies, as they can read the live database. What restic still gives: the storage
  provider, and a stolen storage key alone, read nothing.
- Losing the password makes every copy unreadable. It is kept with `.env.backup`
  in the secret store, with a sealed copy apart from the server and the backups.
- Storage cost: compressed custom-format dumps barely deduplicate, so the
  repository holds about one dump per snapshot kept: hourly for 35 days is about
  840 snapshots, 42 GB at 50 MB a dump, plus the noncurrent versions the lock
  keeps.
- Local disk at hourly: `PULSE_BACKUP_KEEP_DAYS=7` keeps about 169 dumps. acksession
  may lower it, since the off-site copy holds 35 days.
- The restic cache lives in `/backups/.restic-cache` (encrypted repository files
  only); the off-site state in `/backups/.offsite`.

## Known limits

- **A failure is seen about 18 minutes late when the storage is unreachable.**
  restic retries a backend error for up to 15 minutes before it gives up, and
  none of restic 0.20.0's options bounds that (`--stuck-request-timeout` retries a
  stalled request rather than ending it; `s3.retries` sets the S3 client's
  retries inside each of restic's attempts, and only for `s3:`); health fails 3
  minutes later. Pulse does not cut restic short below that: a timeout of its own
  would count a slow but working upload as failed. The local dumps are never
  delayed by it: every call `serve` makes stops at the next slot. A wrong password,
  a missing repository or a damaged one fails at once. DEBUGGING.md says the same.
- **Until 39, only Docker's health shows an off-site failure.** Nobody is paged.
- **Immutability is the storage's.** Pulse cannot check that the storage the
  operator chose protects the copies (Object Lock on a bucket, `--append-only` on
  a rest-server); with SFTP, the account Pulse logs in with can delete them.
  README lists the settings per kind and the drill checks the storage in use.
- **Delete markers (S3-compatible storage).** With the key the server holds, an
  intruder can hide objects behind delete markers; bringing them back is done with the provider's version
  tools by hand (RESTORE.md).
- **A snapshot dated in the future** (a skewed clock, or an intruder) moves
  `--keep-within`'s reference forward and may forget good copies early.
- **One repository per database name**: two installations writing to one bucket
  with the same `POSTGRES_DB` would see each other's dumps.

- **restic never steps over a lock, however old.** A restic killed outright (an
  out-of-memory kill, a power cut, Docker's kill after its 10 s) leaves a lock
  that holds every check and prune. Each copy first runs `restic unlock`, which
  removes the locks restic counts stale (older than 30 minutes, or of a restic
  gone from the same container), so such a lock holds the copies 30 minutes at
  most. A stopped `backup` gives restic SIGTERM and up to 8 s to remove its own.
- **The `backup` container must have a hostname of its own.** restic counts a
  lock of a gone process stale by its host name and process id. That is safe only
  because each container gets its own hostname: one shared with another container
  or the host (`hostname:`, `network_mode: host`, `uts: host`) could let the
  unlock before a copy remove a live restic's lock. Such a setup is unsupported;
  `tests/test_project_files.py` checks that no compose file gives `backup` one.
- **restic runs inside `backup`'s memory limit**, `PULSE_BACKUP_MEMORY` (128 MiB
  by default on a release host): a copy and its check peaked at 56 MiB on test
  data (a 436 kB dump; docs/RESTORE.md's record). restic's memory grows with the
  repository's index, so a large repository needs more: a restic the kernel kills
  at the limit fails the copy, as `restic exited -9` unless restic printed a
  reason first, and leaves a lock the next copy removes once stale; raise
  `PULSE_BACKUP_MEMORY` in `.env` (docs/DEPLOY.md). When to revisit: a copy
  killed, or `docker stats` showing `backup` near its limit during a copy.
- **`make backup-offsite-check` holds the copies while it runs**: restic's check
  takes the repository's exclusive lock, so it needs a login that may write lock
  files, and an upload waiting on it fails after 5 minutes.

## When to revisit

- An upload takes more than a tenth of the interval (the `offsite <name>
  uploaded` line carries `duration_s`): the copy is close to being stopped at the
  next slot; move it out of the schedule's loop.
- The storage bill or the repository's size grows past what acksession expects:
  dump with `--compress=0` and let restic compress and deduplicate.
- restic adds a storage kind, or one the operator needs is missing from the list
  of names `backup.py` passes (`RESTIC_BACKEND`).
- A restic release: Dependabot does not offer it. Bump the tarball's URL and sha256
  (from the release's signed `SHA256SUMS`), and drop each `go get` line the new
  release's `go.mod` already meets.
- A Grype finding in a Go module restic uses: a `go get` line (amendment
  2026-12-17); the Go standard library's come as Dependabot's `golang` digest PR.
- acksession sets its RPO and RTO, or the drill's time exceeds the RTO.
- An RPO under an hour: WAL archiving and point-in-time recovery (ticket 68's
  research), which dumps cannot give.
- Ticket 39 merges: the metric and its alert rule replace "only Docker's health".

## Amended 2026-12-17: restic built from source

The case named under _The tool_ came on 2026-12-16: Grype found four High Go
advisories in the 0.20.0 release binary's standard library (go1.27.4, fixed in
1.27.5) and one in its `golang.org/x/net` v0.62.0 (fixed in 0.64.0), with no
restic release carrying either. The image now builds the same 0.20.0 from the
release's source tarball, checked by `ADD --checksum` against the sha256 in its
`SHA256SUMS` (signature checked against the same key), with restic's `build.go`
in a `golang:1.27.5-alpine` stage pinned by digest, after `go get
golang.org/x/net@v0.64.0`. `restic version` prints `restic 0.20.0 compiled with
go1.27.5`. The calls Pulse makes are unchanged and the backup tests pass against
it. The options and their costs are in
[ADR 0043](0043-supply-chain-checks.md), amendment 2026-12-17.

## Amended 2026-12-26: the metric and its alert rules

Both steps named under _The alert, before metrics exist_ are built
([ADR 0066](0066-metrics.md)). `api` does not read `.offsite`, which is among the dumps:
`backup.py` copies `last_good`, `last_good_at` and `failing_since` into the status file it
shares with `api`, whenever they change. The signal this ADR calls `backups` is an address of
its own, `GET /ready/backups`, so that it never hides a stopped worker: it fails on a failed
or late copy, and outside development while the copy is off, until the operator says with
`PULSE_OFFSITE_BACKUP_REQUIRED=false` that none is wanted.
