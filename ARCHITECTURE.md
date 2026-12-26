# Architecture

Pulse described with the [C4 model](https://c4model.com/): context, containers,
components. Level 4 (code) is the code itself; in its place are the data model, the
three flows worth tracing end to end, and the two state machines.

The diagrams are Mermaid, so they live in Git, are reviewed in the same PR as the
code they describe, and render on GitHub without a build step. Decisions and their
alternatives are in [`docs/adr/`](docs/adr/).

Box notation: **name**, [type: technology], what it does. Arrow labels: what
travels, [protocol].

Sections headed **Planned** show a design that is decided and not built: roles
in two scopes, managing teams and their people, and limits stored per
organization and counted per person ([ADRs 0034 to 0039](docs/adr/),
accepted on 2026-12-02; the whole design in
[docs/design/teams-roles-and-signals.md](docs/design/teams-roles-and-signals.md)).
In their diagrams a dashed border marks what is new. Everything outside them
describes Pulse as it runs today, teams included: the `teams` app, a monitor's
team and contact, reading teams, creating, renaming and deleting them, moving
a monitor between them, and a team's people (adding by email, changing a role,
taking out, leaving) are built (ADR 0034), and so are a check's
outcome, the checks run during maintenance and the expected status as classes
and codes (ADR 0037), slow answers judged `degraded` against a threshold, the
`latency` incident they open, the status page's `degraded` and `maintenance`
states and the counts per code and cause (ADR 0038), the three
organization roles, the role table of `orgs/policy.py`, every member reading
every monitor and every change to a monitor held to the caller's roles (ADRs
0035 and 0036), with the maintenance limits, and API keys for scripts, counted
per key and per organization against limits read through `orgs/limits.py`
(ADR 0039).

## Level 1: system context

Who uses Pulse and what it talks to.

```mermaid
flowchart TB
    operator["<b>Organization member</b><br/>[Person]<br/>Joins with an invitation, logs in,<br/>reads every monitor, changes those<br/>their roles allow. One login,<br/>a membership in each organization"]
    oncall["<b>On-call engineer</b><br/>[Person]<br/>Reads alerts"]
    visitor["<b>Visitor</b><br/>[Person]<br/>Reads an organization's public status page,<br/>on Pulse or on any other site"]
    pulseop["<b>Pulse operator</b><br/>[Person]<br/>Runs Pulse's host: creates organizations<br/>and invites their owners, migrations,<br/>backups and restores, ending every session,<br/>recovery proofs for people kept out"]
    pulse["<b>Pulse</b><br/>[Software system]<br/>One Postgres schema per organization.<br/>Checks HTTP services on a schedule,<br/>records every result, opens and resolves<br/>incidents, sends signed alerts,<br/>serves a status page per organization"]
    targets["<b>Monitored services</b><br/>[External systems]<br/>flaky and shop today"]
    receiver["<b>Alert destinations</b><br/>[External systems]<br/>each organization's webhooks and<br/>Slack channels; catcher in development"]
    relay["<b>SMTP relay</b><br/>[External system]<br/>The operator's choice (a workspace's<br/>relay, SES, Postmark); Mailpit<br/>in development"]
    offsite["<b>Off-site storage</b><br/>[External system]<br/>any remote restic repository<br/>the operator chose: rest-server,<br/>S3-compatible, SFTP, others"]

    operator -- "/signup, /login, /token/refresh, /reauth, /logout, /me/...,<br/>then /t/{slug}/...<br/>[JSON over HTTP, bearer token]" --> pulse
    visitor -- "GET /t/{slug}/status, no login:<br/>public monitors only, CORS for<br/>every website [JSON over HTTP]" --> pulse
    pulse -- "checks, public addresses and<br/>allow-listed targets only<br/>[HTTP GET or HEAD]" --> targets
    pulse -- "incident opened, resolved or closed,<br/>to each destination [signed webhook<br/>or Slack message, HTTP POST]" --> receiver
    oncall -- "reads alerts<br/>[HTTP]" --> receiver
    pulse -- "mail, plain text, one connection each<br/>[SMTP, STARTTLS or TLS, verified certificate]" --> relay
    pulseop -- "make targets<br/>[shell on the host,<br/>docker compose exec]" --> pulse
    pulse -- "each dump, encrypted before it leaves<br/>[restic over HTTPS or SSH]" --> offsite

    classDef person fill:#08427b,stroke:#052e56,color:#ffffff
    classDef system fill:#1168bd,stroke:#0b4884,color:#ffffff
    classDef external fill:#6b6b6b,stroke:#4a4a4a,color:#ffffff
    class operator,oncall,visitor,pulseop person
    class pulse system
    class targets,receiver,relay,offsite external
```

Pulse only reaches services over HTTP, sends mail only to the one relay its
operator configures (docs/OPERATIONS.md, _Sending mail_), and copies its dumps only to the
off-site storage named in `.env.backup` (ADR 0052). It never sees a target's database or cache:
it learns about them through the target's own deep health check.

Trust boundaries: a person is whoever holds a valid token. The Pulse operator is
outside that rule: whoever has a shell on the host holds the database and every
secret, and can end every session or issue a recovery proof that lets one person's
login, with their password, past a flood on their email (SECURITY.md, _What is
still open_). Inside `/t/<slug>/`
they reach an organization only as one of its members, and every query runs in
that organization's schema, so another organization's rows are not there to be
read. Inside it, every member reads every monitor, and a change goes through the
role table: the caller's organization role, and their role in the monitor's team
(`orgs/policy.py`). A monitor's URL is untrusted input that Pulse itself will request,
so the host is resolved and judged before every check ([SECURITY.md](SECURITY.md)).

### Planned: people inside an organization (ADRs 0034 to 0036)

Built: an organization has teams, which own its monitors
([ADR 0034](docs/adr/0034-teams.md)). A person keeps one membership per
organization, with an organization role (owner, admin, member), and may be in
any number of its teams with a team role in each (lead, member)
([ADR 0035](docs/adr/0035-roles-in-two-scopes.md)). A monitor is in at most
one team; one in no team is the organization's, changed by the owner and admins
only. The person to ask about a monitor is its `contact` (the assignee, renamed
when teams were built), which gives no rights. The organization stays the wall between parties: a
client whose staff log in gets an organization of its own. Every member reads
everything in the organization, through one read function, so a per-team
"members only" switch can be added later; it is not built
([ADR 0036](docs/adr/0036-visibility-inside-an-organization.md)). A monitor URL
with a user name or password is refused, since every member reads it. The owner
and admins create and delete teams and move monitors between them, or to
organization level; a lead renames their team. A team's lead puts members in it
by email and takes them out; the owner and admins do that for anyone and alone
make or unmake leads; anyone leaves a team. A team may have no lead. The lead of a
monitor's team, admins and the owner set its contact; the contact steps down. The
owner hands the organization to an admin, and becomes one.

In the diagram below, what each person does today is plain text and what is
planned is marked.

```mermaid
flowchart TB
    admins["<b>Owner and admins</b><br/>[Person]<br/>Every monitor of the organization;<br/>create and delete teams, move monitors,<br/>make leads, put anyone in a team;<br/>invite people, only the owner makes admins<br/>and hands the organization to one;<br/>the API keys and the alert destinations"]
    lead["<b>Team lead</b><br/>[Person]<br/>Publishes and deletes the team's monitors,<br/>maintenance beyond 24 hours, renames<br/>the team and sets its slow-response<br/>default, puts members in it and takes<br/>them out, sets the monitors' contact.<br/>Planned: destinations"]
    member["<b>Team member</b><br/>[Person]<br/>Creates and changes the team's monitors,<br/>checks now, maintenance up to<br/>24 hours from the window's start;<br/>leaves the team"]
    reader["<b>Member in no team</b><br/>[Person]<br/>Reads every monitor<br/>of the organization, changes none;<br/>steps down as a monitor's contact"]
    visitor["<b>Visitor</b><br/>[Person]<br/>Reads the public status page"]
    pulse["<b>Pulse</b><br/>[Software system]<br/>Teams own monitors. Each check judged<br/>and stored up, degraded (slower than its<br/>threshold) or down, maintenance left out<br/>of uptime; a run of failures opens an availability<br/>incident, a run of slow answers a latency one;<br/>status codes and causes counted per hour<br/>and read back by outcome, class, code and cause"]
    targets["<b>Monitored services</b><br/>[External systems]"]
    receiver["<b>Alert destinations</b><br/>[External systems]"]

    admins -- "people, teams, every monitor<br/>[JSON over HTTP, bearer token]" --> pulse
    lead -- "their team's people and monitors<br/>[JSON over HTTP, bearer token]" --> pulse
    member -- "reads all; changes their team's monitors<br/>[JSON over HTTP, bearer token]" --> pulse
    reader -- "reads the organization and every monitor<br/>[JSON over HTTP, bearer token]" --> pulse
    visitor -- "GET /t/{slug}/status: up, degraded,<br/>maintenance or down [JSON over HTTP]" --> pulse
    pulse -- "checks<br/>[HTTP GET or HEAD]" --> targets
    pulse -- "availability and latency incidents<br/>[signed webhook or Slack message, HTTP POST]" --> receiver

    classDef person fill:#08427b,stroke:#052e56,color:#ffffff
    classDef system fill:#1168bd,stroke:#0b4884,color:#ffffff
    classDef external fill:#6b6b6b,stroke:#4a4a4a,color:#ffffff
    classDef planned stroke:#d97706,stroke-width:3px,stroke-dasharray: 6 4
    class admins,lead,member,reader,visitor person
    class pulse system
    class targets,receiver external
    class lead planned
```

The order "owner > admin > team lead > member", decided on 2026-12-01, holds as
an order of power: the owner and admins may do everything a lead may, in every
team; a lead's extra powers stop at the edge of their team. Powers add up: a
person who leads Payroll and is a member of ERP has a lead's powers in Payroll
and a member's in ERP.

## Level 2: containers

What runs. `api`, `worker`, `deliveries`, `scheduler` and `beat` are the same image and codebase
started with five different commands.

```mermaid
flowchart TB
    operator["<b>Organization owner</b><br/>[Person]"]
    visitor["<b>Visitor</b><br/>[Person]"]

    subgraph pulse ["Pulse"]
        api["<b>api</b><br/>[Container: Django + DRF on gunicorn, django-tenants]<br/>REST API: signup with an invitation, login, token refresh,<br/>reauth, logout, your sessions and activity;<br/>under /t/{slug}/, in that organization's schema:<br/>the organization, monitors, check now, uptime,<br/>incidents, status page, API keys"]
        beat["<b>beat</b><br/>[Container: Celery beat]<br/>The clock. Queues enqueue_due_checks<br/>every 10 s, sweep_deliveries every minute,<br/>roll_up_checks every hour,<br/>delete_ended_sessions at 03:00 UTC,<br/>delete_old_account_events at 03:05,<br/>delete_old_recovery_proofs at 03:10,<br/>delete_ended_keys at 03:15,<br/>delete_old_outgoing_mail at 03:20<br/>and purge_deleted at 03:30"]
        worker["<b>worker</b><br/>[Container: Celery worker, tenant-schemas-celery]<br/>Runs each task in the schema of the<br/>organization that queued it: checks,<br/>availability and latency incidents, alerts.<br/>The session cleanup runs in public"]
        deliveries["<b>deliveries</b><br/>[Container: Celery worker, queue deliveries]<br/>Sends each delivery to its destination,<br/>one attempt under a lease, retried on<br/>its own (ADR 0054)"]
        scheduler["<b>scheduler</b><br/>[Container: Celery worker, queue scheduler, one process]<br/>Runs the tick alone: visits every<br/>organization, claims its due monitors<br/>and queues one run_check each"]
        redis[("<b>redis</b><br/>[Container: Redis 7]<br/>db 0: Celery broker, the task queue<br/>db 1: status page cache and check locks,<br/>keyed by schema; rate limit counters")]
        postgres[("<b>postgres</b><br/>[Container: PostgreSQL 16]<br/>public: users, organizations, memberships,<br/>outgoing_mail<br/>tenant_template, and one schema per<br/>organization: monitors, teams, API keys,<br/>checks, incidents, alerts, destinations,<br/>notifications, deliveries")]
        backup["<b>backup</b><br/>[Container: Python, pg_dump 16]<br/>Dumps the whole database at 02:00 UTC,<br/>keeps a week of dumps in its own volume,<br/>copies each off-site with restic;<br/>the restores run in it"]
    end

    targets["<b>flaky, shop</b><br/>[External systems: FastAPI, Django]<br/>Monitored services"]
    catcher["<b>catcher</b><br/>[External system: FastAPI]<br/>Alert inbox, verifies signatures"]
    relay["<b>SMTP relay</b><br/>[External system]<br/>The operator's; mailpit in development"]
    offsite["<b>Off-site storage</b><br/>[External system]<br/>a remote restic repository"]

    operator -- "REST calls with a bearer token<br/>or an API key<br/>[JSON over HTTP, host port 8100]" --> api
    visitor -- "GET /t/{slug}/status, CORS for every website<br/>[JSON over HTTP]" --> api
    api -- "reads and fills the status page cache,<br/>counts requests per client address,<br/>per API key and per organization<br/>[Redis protocol]" --> redis
    api -- "public, then SET search_path to the<br/>organization's schema [SQL, psycopg]" --> postgres
    api -- "queues send_delivery, the schema<br/>in a header [Redis protocol]" --> redis
    api -- "check now<br/>[HTTP]" --> targets
    beat -- "queues enqueue_due_checks,<br/>sweep_deliveries, roll_up_checks and<br/>the daily deletions<br/>[Redis protocol]" --> redis
    worker -- "takes tasks, queues send_delivery,<br/>locks a monitor while checking it,<br/>drops the cached page [Redis protocol]" --> redis
    scheduler -- "takes the tick, queues run_check<br/>[Redis protocol]" --> redis
    scheduler -- "claims due monitors in each<br/>organization's schema [SQL, psycopg]" --> postgres
    worker -- "the task's organization's schema<br/>[SQL, psycopg]" --> postgres
    worker -- "scheduled checks<br/>[HTTP]" --> targets
    worker -- "core.mail.send from a task<br/>[SMTP, STARTTLS or TLS]" --> relay
    deliveries -- "takes send_delivery, ping_destination and<br/>sweep_deliveries from the queue deliveries, queues<br/>retries, the next in order and what the sweep finds<br/>[Redis protocol]" --> redis
    deliveries -- "claims and records deliveries<br/>in the task's organization's schema<br/>[SQL, psycopg]" --> postgres
    deliveries -- "signed webhook to a destination<br/>[HTTP POST, HMAC-SHA256]" --> catcher
    deliveries -- "email destinations, core.mail.send<br/>[SMTP, STARTTLS or TLS]" --> relay
    backup -- "pg_dump, pg_restore<br/>[SQL]" --> postgres
    backup -- "each dump, check, forget, fetch<br/>[restic over HTTPS or SSH, .env.backup's login]" --> offsite

    classDef person fill:#08427b,stroke:#052e56,color:#ffffff
    classDef container fill:#438dd5,stroke:#2e6295,color:#ffffff
    classDef store fill:#438dd5,stroke:#2e6295,color:#ffffff
    classDef external fill:#6b6b6b,stroke:#4a4a4a,color:#ffffff
    class operator,visitor person
    class api,beat,worker,deliveries,scheduler,backup container
    class redis,postgres store
    class targets,catcher,relay,offsite external
```

Mail is sent by tasks in `worker`, never by a request (`core/mail.py`); the
operator's `make send-test-email` sends one from the `api` container.

| Container  | Scales how                                   | State                         |
| ---------- | -------------------------------------------- | ----------------------------- |
| `api`      | more replicas behind a load balancer         | none                          |
| `worker`   | `--scale worker=N`                           | none                          |
| `deliveries` | `--scale deliveries=N`: pacing and order are decided in Postgres | none |
| `scheduler` | exactly one process is enough: the tick claims with `SKIP LOCKED`, so a second would only share the work | none |
| `beat`     | exactly one, two would queue everything twice | schedule file in `/tmp`       |
| `redis`    | single instance                              | queued tasks, locks, the cached page and rate limit counters; no named volume, all of it can be lost |
| `postgres` | single instance                              | the system of record (volume `pgdata`): `public`, the template schema, one schema per organization |
| `backup`   | exactly one: two would dump twice             | the dumps (volume `backups`, mounted by nothing else), mode 0600; the off-site state (`.offsite`) and restic's cache there; the only service given `.env.backup` |

`api` can queue a task as well as `worker`: an incident opened by hand queues its
alert from the request.

`api` keeps nothing between requests: the token sent with each request names a
session kept in Postgres, so any replica can answer any request. Only `api` checks tokens and counts requests.
`worker` acts for the system and for every organization, each in its own schema.

### Planned: what each container takes on (ADRs 0034 to 0039)

No container is added or removed; `beat` and `redis` do not change.

```mermaid
flowchart TB
    people["<b>Owner, admins, leads, members</b><br/>[Person]"]

    subgraph pulse ["Pulse: the planned changes only"]
        api["<b>api</b><br/>[Container: Django + DRF on gunicorn, django-tenants]<br/>Planned: people counted against their<br/>organization's ceiling, limits stored<br/>per organization"]
        postgres[("<b>postgres</b><br/>[Container: PostgreSQL 16]<br/>Planned: public: memberships with the roles<br/>owner, admin and member, an organization's<br/>limits")]
    end

    people -- "REST calls with a bearer token<br/>[JSON over HTTP, host port 8100]" --> api
    api -- "the caller's membership, then their<br/>team roles when a change needs them<br/>[SQL, psycopg]" --> postgres

    classDef person fill:#08427b,stroke:#052e56,color:#ffffff
    classDef container fill:#438dd5,stroke:#2e6295,color:#ffffff
    classDef store fill:#438dd5,stroke:#2e6295,color:#ffffff
    class people person
    class api container
    class postgres store
```

Teams live in each organization's schema, not in `public`: a forgotten filter
cannot show one organization another's teams, and a monitor's team is a real
foreign key ([ADR 0034](docs/adr/0034-teams.md)).

### Deployment: every service, and who talks to whom

Fifteen services in two Compose projects. `flaky`, `catcher` and `mailpit` are
services of the `pulse` project for convenience, in its Compose profile `demo`, which development
starts and a production host never has; Pulse treats them as outsiders. `proxy`, the
optional TLS proxy, is in profile `proxy`, which only a production host may turn on. `shop` is a
separate project, like a service another team operates.

```mermaid
flowchart LR
    subgraph pulseproj ["Compose project: pulse (network pulse_default)"]
        beat["<b>beat</b>"]
        api["<b>api</b><br/>host port 127.0.0.1:8100"]
        worker["<b>worker</b>"]
        deliveries["<b>deliveries</b>"]
        scheduler["<b>scheduler</b>"]
        redis[("<b>redis</b><br/>volume redisdata, append-only")]
        postgres[("<b>postgres</b><br/>host port 127.0.0.1:5433")]
        flaky["<b>flaky</b><br/>host port 8200, profile demo"]
        catcher["<b>catcher</b><br/>host port 8400, profile demo"]
        mailpit["<b>mailpit</b><br/>host port 127.0.0.1:8025, profile demo"]
        backup["<b>backup</b>"]
        proxy["<b>proxy</b> (Caddy)<br/>host ports 80 and 443 (IPv4), profile proxy,<br/>network pulse_edge with api only"]
    end

    subgraph shopproj ["Compose project: shop (network shop_default)"]
        shop["<b>shop</b><br/>host port 8300"]
        shopdb[("<b>shop-db</b>")]
        shopredis[("<b>shop-redis</b>")]
    end

    beat -- "queues the 10 s tick, the hourly<br/>roll-up and the daily session cleanup" --> redis
    api -- "reads and writes" --> postgres
    api -- "status page cache, rate limit counters,<br/>queues alerts" --> redis
    worker -- "reads and writes" --> postgres
    worker -- "takes and queues tasks,<br/>check locks, drops the cached page" --> redis
    scheduler -- "claims due monitors" --> postgres
    scheduler -- "takes the tick, queues the checks" --> redis
    api -- "check now" --> flaky
    worker -- "scheduled checks" --> flaky
    worker -- "signed alerts" --> catcher
    worker -- "mail, SMTP on 1025" --> mailpit
    deliveries -- "claims, records" --> postgres
    deliveries -- "takes send_delivery, ping_destination" --> redis
    deliveries -- "signed webhooks, to an inbox;<br/>Slack messages, to the fake Slack" --> catcher
    deliveries -- "email destinations, SMTP on 1025" --> mailpit
    backup -- "dumps, restores" --> postgres
    proxy -- "HTTPS ended, forwarded<br/>with X-Forwarded-*" --> api
    api -. "check now" .-> shop
    worker -. "scheduled checks" .-> shop
    shop -- "catalogue, /ht/" --> shopdb
    shop -- "cache, /ht/" --> shopredis

    classDef shared stroke:#d97706,stroke-width:4px
    class api,worker,shop shared
```

A thick border marks the three services on the shared `pulse-targets` network,
and a dotted arrow is traffic that crosses it. Every other arrow stays inside
one project's own network. Nothing points at `beat`, and nothing but `shop`
points at `shop-db` or `shop-redis`.

| Network         | Members                                                   | Purpose                                 |
| --------------- | --------------------------------------------------------- | --------------------------------------- |
| `pulse_default` | api, worker, deliveries, scheduler, beat, redis, postgres, flaky, catcher, mailpit, backup | Pulse's own traffic |
| `pulse_edge`    | proxy, and api on a release host                          | the proxy to the api, nothing else      |
| `pulse-targets` | api, worker, shop (development only)                      | the only path from Pulse to shop        |
| `shop_default`  | shop, shop-db, shop-redis                                 | shop's private dependencies             |

`pulse-targets` is created by hand (`docker network create pulse-targets`) and
declared `external` in both Compose files. `shop-db` and `shop-redis` are
unreachable from Pulse by design: it learns about them only through what `shop`
answers. When Pulse monitors its own `/ready`, `worker` calls `api` like any
other target.

`api`, `worker`, `deliveries`, `scheduler`, `beat`, `redis`, `postgres` and `backup` restart unless stopped, and
each has a health check that gates `up --wait` and shows in `docker compose ps`; a
health check restarts nothing ([ADR 0042](docs/adr/0042-production-defaults-on-one-compose-host.md),
README _Health and readiness_). Redis keeps the queue in the named volume `redisdata`
with an append-only file, so a crash loses at most about a second of it. On a
production host a TLS proxy reaches `api` on the host's loopback (docs/DEPLOY.md _TLS in
front of Pulse_), and mail goes to the operator's relay, outside both projects, instead of
`mailpit` (docs/OPERATIONS.md _Sending mail_).

A release host runs `compose.yaml` with `compose.release.yaml` on top, through
`deploy/release compose` ([ADR 0053](docs/adr/0053-deployment-artefact.md), [docs/DEPLOY.md](docs/DEPLOY.md)): the
images come from the registry by the digests the release published, checked against
its `release-images.txt` and the registry's tags before anything runs, and nothing of
Pulse's is built; api, worker, deliveries,
scheduler, beat, redis, backup and the proxy each have a memory limit (Postgres none);
the worker runs a fixed
number of checks at once; api and worker leave `pulse-targets`, and api joins `pulse_edge`,
the proxy's network, so on that host no container outside Pulse's own reaches `api:8000` and
the proxy reaches nothing but the api. The proxy, Caddy (`proxy` profile, off unless `.env`
turns it on), answers 80 and 443 on the host's IPv4 addresses, ends TLS for
`PULSE_DOMAIN`, and forwards to `api:8000` with its own `X-Forwarded-*`. A host with a
proxy or load balancer of its own leaves it off.

### Build and release

`api`, `worker`, `deliveries`, `scheduler` and `beat` run one image, `pulse`; `backup` runs another,
`pulse-backup`. A pull request is merged only once CI is green on its head: a
ruleset on `main` enforces it (docs/HANDOVER.md). A version
tag on `main` builds both images once, pushes them by digest, runs CI on those
exact bytes, only then tags them, and publishes the release page with their digests
and the upgrade notes written on `main` (ADR 0053); a host runs only those digests.
CI also compares
every commit with the last release: its API, its new migrations, and its image
running on the commit's schema, before and after a rollback (ADR 0041).

```mermaid
flowchart LR
    pr["<b>Pull request</b><br/>or push to main"]
    ci["<b>CI</b><br/>[GitHub Actions: ci.yml]<br/>pip-audit, ruff, mypy, migrations check,<br/>API schema current,<br/>pytest with Postgres and Redis<br/>as service containers,<br/>build the image and run it,<br/>Grype on the image and the backup image;<br/>also every Monday"]
    tag["<b>Tag vX.Y.Z</b><br/>on main"]
    version["<b>version</b><br/>[release.yml]<br/>the tag is the API version"]
    build["<b>build</b><br/>[release.yml, packages: write]<br/>pulse and pulse-backup,<br/>pushed by digest, untagged,<br/>with an SBOM and provenance"]
    rci["<b>ci</b><br/>[release.yml calls ci.yml, packages: read]<br/>every CI job and compat<br/>on the pulled digests"]
    promote["<b>promote</b><br/>[release.yml, packages: write]<br/>tags the tested digests,<br/>never moves a version's tag,<br/>prints them in the summary"]
    notes["<b>notes</b><br/>[release.yml, contents: write]<br/>release page: docs/upgrade notes,<br/>digests, changelog;<br/>release-images.txt"]
    releases[("<b>GitHub release</b><br/>[immutable once published]<br/>vX.Y.Z page and its asset")]
    registry[("<b>ghcr.io/#lt;owner#gt;</b><br/>[Container registry]<br/>pulse and pulse-backup<br/>:vX.Y.Z and :latest")]
    verify["<b>deploy/release verify</b><br/>[on the host, before anything runs]<br/>release-images.txt's names and digests,<br/>pulled by digest, the tag the same;<br/>recorded in .release-images"]
    run["<b>compose.release.yaml</b><br/>[through deploy/release compose]<br/>api, worker, deliveries, scheduler, beat and backup<br/>as name:tag@digest, the recorded digests"]

    dependabot["<b>Dependabot</b><br/>[GitHub]<br/>PRs for packages, base images,<br/>compose images and actions"]

    dependabot -- "opens" --> pr

    compat["<b>compat</b><br/>[GitHub Actions: ci.yml]<br/>the last release's API (oasdiff),<br/>new migrations, and its image<br/>on this schema, then a rollback"]

    pr --> ci
    pr --> compat
    registry -- "the last release" --> compat
    ci -- "green: may be merged" --> tag
    compat -- "green" --> tag
    tag --> version --> build
    build -- "push by digest" --> registry
    registry -- "pull by digest" --> rci
    rci -- "green" --> promote
    promote -- "imagetools create" --> registry
    promote -- "tagged" --> notes
    notes -- "draft, asset, publish" --> releases
    releases -- "release-images.txt over HTTPS" --> verify
    registry -- "pull by digest, then the tag" --> verify
    verify -- "recorded digests" --> run
    registry -- "docker pull by digest" --> run
```

Every action is pinned by commit and every base image by digest, so CI and the
release start from the same bytes, and Dependabot moves them in reviewed PRs
([ADR 0043](docs/adr/0043-supply-chain-checks.md)).

The `Dockerfile` has two targets: `runtime`, the published one, with only what
runs, and `dev`, with the test and lint tools and the whole repository, which
`compose.override.yaml` builds ([ADR 0019](docs/adr/0019-image-stages-and-requirements.md)).
Both run `collectstatic` into `/static`, outside `/app`: the files the API's docs
pages load, served by WhiteNoise from gunicorn.

### Starting

Every bound on a setting is a Django system check in `core/system_checks.py`,
registered under the tag `pulse_settings`. Besides `manage.py check`, `migrate_all`
and `runserver`, each process runs those checks, and only those, once as it starts,
before it answers a request or connects to the broker (`core/startup.py`,
[ADR 0032](docs/adr/0032-settings-checks-at-start.md)). They read settings only,
so they need neither Postgres nor Redis.

| Container | Runs them                                              | On an error                                         |
| --------- | ------------------------------------------------------ | --------------------------------------------------- |
| `api`     | `config/wsgi.py`, as each gunicorn worker loads the app | the worker fails to boot and gunicorn exits, with 3 or 1 |
| `worker`  | `config/celery.py`, on Celery's `import_modules` signal | logs the message at CRITICAL and exits with 1      |
| `deliveries` | the same signal                                      | the same                                            |
| `scheduler` | the same signal                                       | the same                                            |
| `beat`    | the same signal                                         | the same                                            |

After an exit on an error, Docker starts the container again (`restart: unless-stopped`),
and it exits again with the same message, until `.env` is fixed: `up --wait` fails as
soon as Compose sees it unhealthy.

A warning is logged and the process starts. Nothing runs per request or per task.
In development `api` runs `runserver` (`compose.override.yaml`), which runs every
check itself: on an error it prints them and keeps running without serving.

### Stopping

`docker compose stop`, and so every deploy, sends SIGTERM to PID 1 of each
container and SIGKILL when `stop_grace_period` runs out. Every command is in exec
form, so PID 1 is the process itself and not a shell that would keep the signal.

| Container | On SIGTERM                                                              | Given |
| --------- | ----------------------------------------------------------------------- | ----- |
| `api`     | gunicorn takes no new request and answers those in flight, for up to 30 s | 35 s  |
| `worker`  | Celery's warm shutdown: takes no new task, finishes the running ones    | 80 s, above the 75 s limit of a check |
| `deliveries` | the same: running attempts finish and are recorded                   | 145 s, above an attempt's limit at most (a mail's 135 s) |
| `scheduler` | Celery's warm shutdown: finishes a running tick                       | 80 s, above the 60 s limit of a tick |
| `beat`    | exits; the tick it misses is caught by the next one                     | Docker's default, 10 s |
| `backup`  | exits; a dump in progress is stopped and its partial file removed, and a slot missed while stopped is dumped at the next start; a restic call in progress gets SIGTERM and up to 8 s to remove its lock before `backup` exits (a killed restic's lock holds every check and prune until the next copy removes it, once restic counts it stale: 30 minutes at most), and the copy goes on at the next start | Docker's default, 10 s |

What a kill costs instead: [ADR 0021](docs/adr/0021-early-ack-and-grace-period.md).

## Level 3: components

Inside the Django codebase that `api` and `worker` both run. Arrows point from
caller to callee. An HTTP request enters at the top left and passes DRF's gate
(who is calling, may they, how often) before any view runs. A Celery task enters
at the top right. Both meet in `services`.

```mermaid
flowchart TB
    http(["HTTP request"])
    task(["Celery task message"])
    command(["Operator command<br/>(make recovery-proof, end-sessions,<br/>operator-log)"])

    subgraph around ["Around every request: Django middleware"]
        reqid["<b>core/middleware.py</b><br/>[Django middleware]<br/>Picks the request id, returns it in<br/>X-Request-ID, logs one line per request"]
        whitenoise["<b>WhiteNoise</b><br/>[Django middleware]<br/>/static/: the files the docs pages load,<br/>answered before the rest of the app"]
        tenant["<b>orgs/middleware.py</b><br/>[Django middleware]<br/>/t/{slug}/ to the organization's schema<br/>(read through orgs/lookup.py, kept per<br/>process for at most 300 s), its URLconf,<br/>public id and slug for the logs; unknown<br/>slug 404; anything else public"]
    end

    subgraph gate ["Before every view: DRF defaults from settings"]
        authn["<b>accounts/authentication.py</b><br/>[DRF authentication class]<br/>Bearer token to request.user and request.auth:<br/>the claims and, inside /t/{slug}/, the caller's<br/>membership with its organization; the session<br/>checked in the same query"]
        keyauth["<b>apikeys/authentication.py</b><br/>[DRF authentication class, asked first]<br/>Bearer pulse_key_..., under /t/{slug}/ only:<br/>format and checksum with no query, then the<br/>usable key by its sha256 and its organization<br/>to request.user and request.auth"]
        perms["<b>Permissions</b><br/>[DRF permissions]<br/>IsAuthenticated (DRF's), or 401; then<br/>orgs/permissions.py IsMember:<br/>not a member of this organization, 404;<br/>a key: its own organization's schema only"]
        throttling["<b>orgs/throttling.py, core/throttling.py</b><br/>[DRF throttles]<br/>A person per client address:<br/>429 with Retry-After. A key is counted<br/>by its authentication instead"]
    end

    subgraph entry ["Entry points: no business rules"]
        coreviews["<b>core/views.py</b><br/>[PublicAPIView]<br/>GET /health, GET /ready,<br/>GET /ready/pipeline"]
        docs["<b>core/docs.py</b><br/>[drf-spectacular views]<br/>GET /schema, /docs (Swagger UI):<br/>public, rate limited,<br/>the page under a CSP"]
        openapi["<b>core/openapi.py, each app's openapi.py</b><br/>[drf-spectacular]<br/>extend_schema on every view method;<br/>shared errors (core), the slug (orgs);<br/>the generator over config/urls_schema.py"]
        accviews["<b>accounts/views.py, serializers.py</b><br/>[PublicAPIView, DRF APIView]<br/>POST /signup (with an invite's token too), POST /login,<br/>POST /token/refresh (public);<br/>POST /reauth, POST /logout, POST /logout/all,<br/>GET /me/sessions, DELETE /me/sessions/{id},<br/>GET /me/activity; RecentPassword (permissions.py)"]
        views["<b>monitors/views.py</b><br/>[DRF APIView]<br/>Parse, call a service with the caller<br/>(orgs/permissions.py current_actor),<br/>shape the response; CORS on the status API"]
        orgviews["<b>orgs/views.py, serializers.py</b><br/>[DRF APIView]<br/>GET /me/organizations, POST /invites/accept,<br/>GET /t/{slug}/ with the caller's teams,<br/>the invites and members under it;<br/>Allows(action) by method"]
        teamviews["<b>teams/views.py, serializers.py</b><br/>[DRF APIView]<br/>GET and POST /t/{slug}/teams/,<br/>GET, PATCH and DELETE<br/>/t/{slug}/teams/{id}/; POST .../members/,<br/>PATCH and DELETE .../members/{membership_id}/"]
        keyviews["<b>apikeys/views.py, serializers.py</b><br/>[DRF APIView]<br/>GET and POST /t/{slug}/api-keys/,<br/>DELETE /t/{slug}/api-keys/{id}/;<br/>MANAGE_API_KEYS checked before the body"]
        destviews["<b>notifications/views.py, serializers.py</b><br/>[DRF APIView]<br/>GET and POST /t/{slug}/destinations/,<br/>GET .../deleted/, GET, PATCH and DELETE<br/>.../{id}/, POST .../{id}/restore/;<br/>RecentPassword on create, restore<br/>and DELETE, in the service for a new URL;<br/>GET /t/{slug}/deliveries/ and .../{id}/,<br/>newest first (ADR 0063)"]
        routeviews["<b>monitors/route_views.py,<br/>route_serializers.py</b><br/>[DRF APIView]<br/>GET and POST /t/{slug}/routes/,<br/>GET, PATCH and DELETE .../{id}/;<br/>MANAGE_ROUTES checked before the body"]
        tagviews["<b>monitors/tag_views.py,<br/>tag_serializers.py</b><br/>[DRF APIView]<br/>GET and POST /t/{slug}/tags/,<br/>PATCH and DELETE .../{id}/; PUT and DELETE<br/>/t/{slug}/monitors/{id}/tags/{tag_id}/"]
        serializers["<b>monitors/serializers.py</b><br/>[DRF serializers]<br/>Validate input, shape output"]
        handler["<b>core/exception_handler.py</b><br/>Domain errors to 400, 401, 403, 404, 409, 429 and 503"]
        tasks["<b>monitors/tasks.py, accounts/tasks.py,<br/>core/tasks.py</b><br/>[Celery tasks, orgs/worker.py's class]<br/>run in their message's schema, or fail<br/>if it is no organization's: enqueue_due_checks<br/>(every organization), run_check, send_alert (one release:<br/>an earlier release's alert handed over);<br/>delete_ended_sessions,<br/>delete_old_account_events and<br/>delete_old_recovery_proofs, in public;<br/>apikeys/tasks.py delete_ended_keys<br/>(every organization); delete_old_outgoing_mail,<br/>in public; notifications/tasks.py send_delivery,<br/>ping_destination and sweep_deliveries<br/>(every organization), on the queue deliveries"]
        recoverycmd["<b>accounts/management/commands/<br/>issue_recovery_proof.py</b><br/>[Django command]<br/>checks --operator and --ran-by,<br/>prints the proof once; --end"]
        oplogcmd["<b>orgs/management/commands/<br/>operator_log.py</b><br/>[Django command]<br/>prints operator events oldest first,<br/>--org, --since"]
    end

    subgraph domain ["Domain: no HTTP in, no Celery in"]
        accservices["<b>accounts/services.py</b><br/>signup (closed unless PULSE_SIGNUP<br/>is open: account, organization and<br/>owner membership, one transaction), login<br/>(a session, at most 10 a person<br/>besides those in use, 20 in all), refresh<br/>(rotation, reuse ends it), reauth and the<br/>recent-password rule, wrong passwords<br/>counted per email and per session (a live<br/>recovery proof skips the email's), logout and<br/>ending a session, activity, deleting ended<br/>sessions and old events"]
        accrecovery["<b>accounts/recovery.py</b><br/>Recovery proofs: issue and end (the<br/>person's row locked first), claim an<br/>attempt before the password check (one<br/>UPDATE, at most 3), spend it in the<br/>session's transaction, delete old ones"]
        orgservices["<b>orgs/services.py</b><br/>create_organization: slug checked and not<br/>held, the id taken first, a schema named after<br/>the id cloned from the template; active_tenants.<br/>orgs/lookup.py: every lookup by slug or public id"]
        orgmembers["<b>orgs/members.py</b><br/>active_membership (the session joined),<br/>memberships_of, add_member,<br/>require_active_member, active_member_with_email;<br/>members_of, lock_organization, read_again<br/>and require_again (the role read again<br/>after the lock), change_role, log_change"]
        orginvites["<b>orgs/invites.py</b><br/>create, list, revoke and resend invites;<br/>queue_mail; claim (a token's invite, once,<br/>under the organization's lock), join, accept_invite"]
        policy["<b>orgs/policy.py</b><br/>The role table in two scopes: Action,<br/>its Scope, Actor, allows, require.<br/>A member's team roles read once,<br/>when an action first needs them.<br/>Keys: Actor.of_key, KEY_RULES, KEY_NEVER.<br/>An owner or admin: a proven second factor"]
        limits["<b>orgs/limits.py</b><br/>limits_of(organization): an organization's<br/>limits, defaults in code; require_below<br/>raises LimitReached"]
        keyservices["<b>apikeys/services.py</b><br/>create_key (under the organization's lock,<br/>the team's row, at most 50 not revoked),<br/>list_keys, revoke_key, delete_ended_keys;<br/>usable_key: failures per address,<br/>last_used_at at most once a minute"]
        keyformat["<b>apikeys/keys.py</b><br/>[Pure function]<br/>generate, checksum (CRC32 in base62),<br/>is_well_formed, prefix_of, hash_of"]
        routeservices["<b>monitors/routes.py</b><br/>list, create, change and delete the<br/>organization's alert routes, the first<br/>destination's own, and what a purge does<br/>to a route (ADR 0070)"]
        tagservices["<b>monitors/tags.py</b><br/>list, create, rename and delete the<br/>organization's tags; put one on a monitor,<br/>take it off, under the monitor's lock (ADR 0070)"]
        destservices["<b>notifications/services.py</b><br/>list, create, change, delete and restore<br/>an organization's destinations: the URL<br/>judged before the transaction, the row under<br/>FOR NO KEY UPDATE, names by the unique index;<br/>a new URL or address needs a recent password,<br/>and ?confirm=true while incidents are open;<br/>a deletion, while an enabled route names it too;<br/>notify and notify_ending: a notification and<br/>its deliveries in the producer's transaction"]
        strategies["<b>notifications/strategies.py</b><br/>[Strategy]<br/>webhook, slack, email: validate a type's<br/>fields, what is shown, what is sealed,<br/>a new webhook's secret; send one message<br/>and classify the answer"]
        deliverylog["<b>notifications/log.py</b><br/>the delivery log: deliveries filtered,<br/>one with its attempts, its cycles; what an<br/>item derives (next attempt, retry window,<br/>expiry, who accepted it); reads only"]
        delivering["<b>notifications/deliveries.py</b><br/>claim under the organization's lock, the<br/>destination FOR SHARE, the delivery FOR NO KEY<br/>UPDATE; attempt outside any transaction;<br/>record while the lease is this attempt's, the<br/>destination FOR NO KEY UPDATE, its health;<br/>the retry policy, order and pacing"]
        resending["<b>notifications/resend.py</b><br/>a failed or expired delivery sent again:<br/>checked, counted per organization, checked<br/>again under the destination FOR SHARE and<br/>its order's deliveries FOR NO KEY UPDATE;<br/>a new cycle, its ending brought after it,<br/>delivery.retried entries, queued after commit"]
        pinging["<b>notifications/ping.py</b><br/>a destination's test: counted per destination,<br/>queued after commit, sent by the worker<br/>through the type's strategy; its result<br/>and the health written on the destination"]
        fallingback["<b>notifications/fallback.py</b><br/>an opening that reached nobody: decided once,<br/>its incident held through notifications/router.py;<br/>its fallback deliveries in the same transaction"]
        messages["<b>notifications/messages.py</b><br/>[Registry]<br/>a renderer per kind, registered by the<br/>app that produces it; the payload's own<br/>wording otherwise"]
        orgtemplate["<b>orgs/template.py</b><br/>The template schema: migrate_template,<br/>check_template; lock_for_clone (its lock<br/>shared, then the clone lock), clone_into<br/>(the schema, the template's<br/>migration records, constraint names restored)"]
        tokens["<b>accounts/tokens.py</b><br/>[PyJWT]<br/>issue and verify a signed access token;<br/>refresh tokens and their sha256"]
        ratelimit["<b>core/ratelimit.py</b><br/>[Strategy]<br/>fixed_window: count one request;<br/>give_back: take one back;<br/>peek: read without counting"]
        readiness["<b>core/readiness.py</b><br/>SELECT 1 on Postgres, PING on Redis,<br/>each with a timeout"]
        pipeline["<b>core/pipeline.py</b><br/>[Registry]<br/>SIGNALS: scheduler, checking, redis,<br/>delivering;<br/>checking from the worker's record in Redis,<br/>scheduler over every organization, each within<br/>PULSE_DEPENDENCY_TIMEOUT_S, kept 10 s<br/>per process, changes logged"]
        services["<b>monitors/services.py</b><br/>Business rules: every monitor read through<br/>_monitors(caller); each change checks its<br/>own action first; a team or none on create,<br/>the team filter, move_monitor, claim_due_monitors,<br/>check_monitor (the scheduled check),<br/>check_monitor_now (a diagnostic, not recorded),<br/>open_incident_by_hand, uptime, the breakdown"]
        routing["<b>monitors/routing.py, preview.py</b><br/>Routes: the alert routes read once, matched<br/>with no query. For a real opening, and for the<br/>preview, routed and ?routed= (ADR 0070)"]
        incidentrules["<b>monitors/incident_rules.py</b><br/>The incident rules' I/O: the window and the<br/>open incidents read again, the latest checks,<br/>decide once per kind (around maintenance<br/>windows too), then open or resolve"]
        teamservices["<b>teams/services.py</b><br/>list_teams, get_team (each with its size,<br/>leads and roster in a fixed number of<br/>queries); given_team: a team named in a<br/>body or a query; teams_of a person;<br/>create_team, change_team; under the<br/>organization's lock, then the team's row:<br/>delete_team, add_team_member,<br/>change_team_member, remove_team_member"]
        lookups["<b>core/lookups.py, core/places.py</b><br/>a URL's host judged during a request:<br/>a deadline, a place past half a second,<br/>an organization's time each minute"]
        ssrf["<b>core/ssrf.py</b><br/>safe_address: resolve the host, judge<br/>every address against the caller's<br/>allow list, return the one to call"]
        outbound["<b>core/outbound.py</b><br/>[httpx]<br/>client: no keep-alive, redirects, proxies<br/>or cookies; judged_request: judge, then<br/>connect to that address (Host, SNI);<br/>read_within: the body under a deadline,<br/>up to 1 MiB decompressed"]
        statuspage["<b>monitors/status_page.py</b><br/>Build the public page in at most nine<br/>queries from public monitors, each up,<br/>degraded, maintenance, down or unknown,<br/>with its coverage; cache it,<br/>invalidate it"]
        thresholds["<b>monitors/thresholds.py</b><br/>degraded_latency: the slow-response<br/>threshold, the monitor's or else its team's"]
        uptime["<b>monitors/uptime.py</b><br/>Uptime, coverage and the maintenance share<br/>from the time each check stands for<br/>(one statement); the counts and p95;<br/>Window: where the last 7, 30 or 90 days are read from"]
        rollup["<b>monitors/rollup.py, retention.py, daily.py</b><br/>The hourly job, one transaction per organization:<br/>hours, then complete days, summed up;<br/>then checks, hours and days deleted.<br/>timeline.py: the time each check stands for;<br/>estimates.py: v0.2.0's hours nothing can measure.<br/>Then folding.py: the interval changes inside a past<br/>hour become one row, in small transactions.<br/>daily.figures: a day's figures per monitor<br/>and team (one statement, the report's too)"]
        reliability["<b>monitors/reliability.py</b><br/>The reliability report: the organization,<br/>a page of teams or a page of monitors,<br/>each target judged"]
        report_sums["<b>monitors/report_sums.py</b><br/>Its sums, all made by Postgres: stored days<br/>from check_days, the others from daily.statement;<br/>incidents to the team of their opening"]
        report_time["<b>monitors/report_time.py</b><br/>half a second in any process,<br/>then a place (core/places.py)"]
        breakdown["<b>monitors/breakdown.py</b><br/>A monitor's checks by outcome, status<br/>class and code, and cause, over the<br/>window uptime reads; per UTC day"]
        verdict["<b>monitors/verdict.py</b><br/>[Pure function]<br/>judge: up, degraded or down, and the cause;<br/>during_maintenance: the check's mark"]
        incidents["<b>monitors/incidents.py</b><br/>[Pure function]<br/>decide: open, resolve or nothing"]
        alerting["<b>monitors/alerting.py</b><br/>Record an alert, sign it, deliver it,<br/>retry policy"]
        checks["<b>monitors/checks.py</b><br/>probe: one HTTP call with a deadline,<br/>what came back as an Observation,<br/>no verdict"]
        audit["<b>audit/recording.py</b><br/>record: one entry in the organization's<br/>schema, in the change's transaction;<br/>the actor's email or key prefix read once;<br/>only the fields that changed"]
        oplog["<b>orgs/operator_log.py</b><br/>record: one operator event in public,<br/>in the act's transaction"]
        sealed["<b>orgs/sealed.py</b><br/>reencrypt_secrets, check_secrets: public,<br/>then every organization; batches of 500<br/>under FOR NO KEY UPDATE, 2 s lock bound"]
    end

    subgraph infra ["Infrastructure"]
        accmodels["<b>accounts/models.py</b><br/>[Django ORM, argon2]<br/>User: email and password hash;<br/>Session, RefreshToken, AccountEvent,<br/>RecoveryProof"]
        orgmodels["<b>orgs/models.py</b><br/>[Django ORM, django-tenants]<br/>Organization (objects.active(): those<br/>that can be served), Membership, Invite,<br/>in public"]
        models["<b>monitors/models.py</b><br/>[Django ORM]<br/>Monitor with its team and contact, Check<br/>with its outcome, CheckHour, CheckDay,<br/>MonitorTeamPeriod, MonitorIntervalPeriod,<br/>FoldedHour, MonitorTargetVersion, Incident<br/>(availability or latency), Alert,<br/>in each organization's schema"]
        teammodels["<b>teams/models.py</b><br/>[Django ORM]<br/>Team (with its slow-response default),<br/>TeamTargetVersion,<br/>TeamMember (a membership id and a role),<br/>in each organization's schema"]
        keymodels["<b>apikeys/models.py</b><br/>[Django ORM]<br/>ApiKey: prefix, sha256, a team or none,<br/>a role, its creator's membership id;<br/>in each organization's schema"]
        clients["<b>monitors/clients.py</b><br/>[httpx, redis-py]<br/>redis_client"]
        locks["<b>monitors/locks.py</b><br/>[Redis SET NX EX, Lua]<br/>acquire, release if still ours"]
        cache["<b>Django cache framework</b><br/>[Redis backend]"]
        db["<b>core/db.py</b><br/>PercentileDisc, violated_constraint,<br/>check_at_each_statement"]
        logs["<b>core/logs.py</b><br/>[logging, ContextVar, Celery signals]<br/>JSON on stdout; request id, organization<br/>and task id added to every record"]
        encryption["<b>core/encryption.py</b><br/>[cryptography: Fernet]<br/>seal, unseal, reseal with PULSE_SECRETS_KEY<br/>and the previous key; encrypted_models"]
        destmodels["<b>notifications/models.py</b><br/>[Django ORM]<br/>Destination: scope, type, the shown config,<br/>credentials sealed with their key id;<br/>Notification, Delivery, DeliveryAttempt;<br/>in each organization's schema"]
        mail["<b>core/mail.py</b><br/>[Django mail, smtplib]<br/>send: never in a request or the caller's<br/>transaction; a slot under both limits<br/>(advisory lock), the relay, the outcome in<br/>outgoing_mail. transport: one plain-text<br/>message, headers made safe"]
    end

    http --> reqid
    reqid -. "sets the request id" .-> logs
    reqid --> whitenoise
    whitenoise --> tenant
    tenant -. "sets the organization" .-> logs
    tenant --> orgmodels
    http --> keyauth
    keyauth --> keyservices
    http --> authn
    http --> perms
    http --> throttling
    http --> coreviews
    coreviews --> readiness
    coreviews --> pipeline
    http --> docs
    docs --> openapi
    authn --> tokens
    authn --> accmodels
    authn --> orgmembers
    throttling --> ratelimit
    throttling -- "a key's limits" --> limits
    accservices -- "wrong passwords" --> ratelimit
    ratelimit --> cache
    http --> accviews
    accviews --> accservices
    accservices --> tokens
    accservices --> accmodels
    accservices -- "claim, spend" --> accrecovery
    command --> recoverycmd
    recoverycmd -- "issue, end" --> accrecovery
    command --> oplogcmd
    oplogcmd --> orgmodels
    services -- "each change" --> audit
    teamservices -- "each change" --> audit
    keyservices -- "each change" --> audit
    orgmembers -- "each change" --> audit
    orginvites -- "each change" --> audit
    accservices -- "signup, in the new schema" --> audit
    audit --> db
    orgservices -- "organization.created" --> oplog
    accrecovery -- "issued, ended" --> oplog
    accservices -- "sessions.ended" --> oplog
    oplog --> orgmodels
    sealed --> encryption
    sealed -- "secrets.reencrypted" --> oplog
    destmodels -. "credentials sealed by" .-> encryption
    accrecovery --> accmodels
    tasks -- "delete old proofs" --> accrecovery
    accservices --> orgservices
    accservices --> orgmembers
    orgservices --> orgtemplate
    orgservices --> orgmodels
    orgservices --> db
    orgmembers --> orgmodels
    orgmembers --> accmodels
    orgservices -. "raises SlugTaken, InvalidSlug,<br/>OrganizationsBusy" .-> handler
    orgtemplate -. "raises TemplateNotReady" .-> handler
    orgmembers -. "raises NotAnActiveMember,<br/>MemberNotFound, OwnerRoleFixed" .-> handler
    http --> orgviews
    orgviews --> orgmembers
    orgviews -- "the caller's teams" --> teamservices
    orgviews --> orginvites
    accservices -- "signup with an invite" --> orginvites
    orginvites --> orgmembers
    orginvites --> orgmodels
    orgmembers -- "require(actor, action)" --> policy
    orginvites -. "raises InvalidInvite, AlreadyAMember,<br/>InviteNotFound" .-> handler
    http --> teamviews
    teamviews --> teamservices
    teamservices --> teammodels
    teamservices -- "require(actor, action, team)" --> policy
    teamservices -- "the organization's lock, the caller<br/>again, a member by email" --> orgmembers
    teamservices -- "the monitors' team<br/>foreign key, at once" --> db
    teamservices -. "raises TeamNotFound, UnknownTeam,<br/>TeamNameTaken, TeamHasMonitors, TeamHasKeys,<br/>TeamHasRoutes, TeamMemberNotFound, AlreadyInTeam" .-> handler
    teamservices -- "the team's keys" --> keymodels
    routeservices -- "a team by id" --> teamservices
    http --> keyviews
    keyviews --> keyservices
    http --> routeviews
    routeviews --> routeservices
    routeservices -- "require(actor, MANAGE_ROUTES)" --> policy
    routeservices -- "the organization's lock,<br/>the caller again" --> orgmembers
    routeservices -- "at most 200" --> limits
    routeservices -- "route.*" --> audit
    http --> tagviews
    tagviews --> tagservices
    tagservices -- "require(actor, MANAGE_TAGS),<br/>TAG_MONITOR on the monitor's team" --> policy
    tagservices -- "the organization's lock,<br/>the caller again" --> orgmembers
    tagservices -- "at most 100, and 20 on a monitor" --> limits
    tagservices -- "tag.*, monitor.updated" --> audit
    http --> destviews
    destviews --> destservices
    destservices -- "destination_created, by the port<br/>notifications/router.py" --> routeservices
    destservices -- "at most 40, under the<br/>organization's lock" --> limits
    destviews --> deliverylog
    deliverylog --> destmodels
    destservices -- "require(actor, MANAGE_DESTINATIONS)" --> policy
    destservices --> strategies
    strategies -- "judge(destination allow list)" --> lookups
    destservices --> destmodels
    tasks -- "send_delivery" --> delivering
    tasks -- "ping_destination" --> pinging
    destviews -- "ping" --> pinging
    destviews -- "retry" --> resending
    resending -- "its_order, rearm, bring_the_ending, queue" --> delivering
    resending -- "require(actor, MANAGE_DESTINATIONS)" --> policy
    resending -- "delivery.retried" --> audit
    deliverylog -- "cycles: delivery.retried entries" --> audit
    pinging -- "opened_credentials, send_with, observed" --> delivering
    tasks -- "nothing sent; the sweep" --> fallingback
    fallingback -- "deliver, fallback" --> destservices
    fallingback --> destmodels
    delivering --> destmodels
    delivering --> messages
    delivering -- "send(destination, credentials, message)" --> strategies
    strategies -- "judged_request(client())" --> outbound
    destservices -- "destination.*" --> audit
    keyservices --> keyformat
    keyservices -- "failures per address" --> ratelimit
    keyservices --> keymodels
    keyservices -- "the organization, read now" --> orgmodels
    keyservices -- "the organization's lock,<br/>the caller again" --> orgmembers
    keyservices -- "at most 50" --> limits
    mail -- "emails_per_hour" --> limits
    mail -. "refuses while the request<br/>middleware serves" .-> reqid
    keyservices -- "require(actor, MANAGE_API_KEYS)" --> policy
    keymodels -- "team" --> teammodels
    keyservices -. "raises InvalidKey, ApiKeyNotFound,<br/>LimitReached, TooManyAttemptsError" .-> handler
    accservices -. "raises EmailTaken,<br/>InvalidCredentials, InvalidRefreshToken,<br/>NoSuchSession" .-> handler
    http --> views
    views --> serializers
    serializers --> lookups
    lookups --> ssrf
    lookups --> ratelimit
    views --> services
    views --> statuspage
    services -- "alerts_of: a monitor's alerts<br/>and their deliveries" --> destmodels
    services -. "raises MonitorNotFound,<br/>MonitorNameTaken" .-> handler
    incidentrules -. "raises IncidentAlreadyOpen" .-> handler
    services -- "require(actor, action, team)" --> policy
    policy -- "a member's team roles" --> teammodels
    policy -. "raises KeyNotAllowed,<br/>RoleNotAllowed" .-> handler
    task --> tasks
    task -. "task id, the request id from the<br/>message headers, the organization<br/>from its schema" .-> logs
    tasks --> services
    tasks -- "each organization" --> orgservices
    tasks --> accservices
    tasks -- "ended keys, in each organization" --> keyservices
    tasks --> alerting
    tasks --> locks
    tasks -- "roll_up_checks" --> rollup
    rollup -- "the judged hours" --> uptime
    rollup --> models
    rollup --> db
    services --> checks
    services --> thresholds
    services --> verdict
    services -- "check_monitor, a hand-opened incident" --> incidentrules
    incidentrules --> thresholds
    incidentrules --> verdict
    incidentrules --> incidents
    incidentrules --> alerting
    incidentrules --> models
    incidentrules --> db
    services --> models
    services -- "contact" --> orgmembers
    services -- "team" --> teamservices
    models -- "team" --> teammodels
    services --> db
    services --> uptime
    services --> breakdown
    services --> reliability
    reliability --> report_sums
    reliability --> report_time
    views -- "the list with ?routed=" --> report_time
    report_time -- "a place" --> lookups
    report_time --> db
    report_sums -- "daily.statement" --> rollup
    report_sums --> models
    report_sums --> db
    breakdown -- "Window, the uptime figures" --> uptime
    breakdown --> models
    breakdown --> db
    services -. "invalidate after commit" .-> statuspage
    incidentrules -. "invalidate after commit" .-> statuspage
    statuspage --> uptime
    statuspage --> models
    statuspage --> cache
    locks --> clients
    alerting --> models
    alerting -- "who an opening goes to" --> routing
    views -- "who would be told" --> routing
    services -- "?routed=" --> routing
    routing --> models
    routing -- "may a personal destination be named" --> policy
    alerting -- "notify, notify_ending:<br/>the notification and its deliveries" --> destservices
    checks --> outbound
    outbound --> ssrf
```

| Rule                                                        | Kept by                                              |
| ----------------------------------------------------------- | ---------------------------------------------------- |
| Views and tasks hold no business rules                      | both call `services`; "check now" and the scheduled check share the probe and the verdict |
| `services` knows nothing about HTTP status codes            | it raises domain errors; `core/exception_handler.py` maps them |
| `incidents.decide` has no I/O                               | it takes a list of booleans and returns an enum      |
| `verdict.judge` has no I/O                                  | it takes the observation, the monitor and its threshold, and returns the outcome and its cause; the threshold is resolved by `thresholds.degraded_latency` from the monitor already loaded with its team; `tests/monitors/test_verdict.py` is a table with no database |
| Rules that two requests could break at once live in Postgres | named constraints; `violated_constraint` reads which one fired |
| Every endpoint needs a token unless it says otherwise       | `IsAuthenticated` is DRF's default; only a `PublicAPIView` subclass is open, and a test holds the list |
| A request sees one organization's rows, and only as its member | the middleware sets the schema from `/t/<slug>/`; `IsMember` answers 404 to anyone without an active membership there |
| Inside it, every member reads every monitor, and a change is allowed by the caller's roles only | `services._monitors(caller)` is the one read; each write service checks its own action against the monitor's team with `orgs.policy` (ADR 0036); being a monitor's contact allows only stepping down |
| A monitor's team is one of its organization's, and a team with monitors is never deleted | `monitors.team_id` is a foreign key inside the schema (`PROTECT`); `create_monitor`, `move_monitor` and `delete_team` set it `IMMEDIATE` by name, so a team deleted after it was read fails the INSERT or the UPDATE as a 400 on `team_id`, and a team that a monitor was written into while it was being deleted fails the DELETE as a 409 |
| A membership id stored in a tenant row is one of this organization's | no foreign key crosses schemas, so `orgs.members.require_active_member` is called by every service that sets one |
| A task runs in the schema it was queued from                | `tenant-schemas-celery` puts the schema in each message; without one a task runs in `public`, where tenant tables do not exist, and fails. A schema no organization has: `orgs/worker.py` fails the task before it runs, where the library alone would run it in `public` |
| Work after a commit runs in the schema it was registered in | `orgs.tenancy.on_commit` notes the schema; ruff's `TID251` bans Django's `transaction.on_commit` and `connection.on_commit` everywhere else; the task class routes Celery's `delay_on_commit` and `apply_async_on_commit` through it |
| Work after a commit never fails what was committed | `orgs.tenancy.on_commit` logs a callback that raises (`after_commit_failed`, ERROR, with the organization) and runs the next one; the request, task or command answers as it would have (ADR 0062). In tests, a fixture fails any test where that line is logged, unless it is marked `after_commit_may_fail` |
| A request to a URL a customer gave connects only to an address that was judged | one outbound path: `core.outbound.judged_request` calls `core.ssrf.safe_address` with the caller's allow list and requests the address it returns, never the name, through `core.outbound.client()` (no redirects, proxies or cookies); `probe` uses it on every check; `core/ssrf.py` and `core/outbound.py` import no Pulse app (`tests/core/test_imports.py`) |
| The rate limit algorithm can change without touching views  | throttles are handed a `Limiter` function; `fixed_window` is the only one |
| Every limit that can differ per organization is read through `orgs.limits.limits_of(organization)` | no feature compares against a number of its own (`max_api_keys`, `api_key_requests_per_minute`, `organization_requests_per_minute`, defaults in code); limits that protect Pulse as a whole or concern a person (the per-person rate, wrong passwords and wrong keys per address, owned organizations, sign-ups) stay settings; `require_below` raises the one 409, `limit_reached` |
| Every request is counted once: a person's in the throttle, after permissions; a key's when it is authenticated, before permissions | `orgs.throttling.RequestThrottle`: a person per address. `apikeys.services.count_request`, called by the key authentication: a key per key (`apikey:<organization id>:<key id>`), then against its organization's ceiling (`org:<organization id>`), never per address, refused requests included; the 429 names the limit in `limit` and comes before any other answer. The key authentication counts its own failures: a key with a valid checksum and no usable match costs one of 10 attempts a minute for the address (`badkey:<address>`), read with `peek` before the lookup, so over it key requests from there answer 429 with no query |
| A key acts through the role table as a person with the same roles, and never beyond | the `Actor` holds an organization role (none for a team key), team roles and who acts, a membership or a key (`Actor.of_key`); `allows()` refuses to a key every action of `KEY_NEVER` (the organization's people, keys, anything that asks for a recent password) before it reads a role, and `require()` raises `KeyNotAllowed`; `tests/orgs/test_policy.py` checks every cell for five kinds of key, and `test_route_actions.py` calls every route with them |
| A team with monitors, with keys neither revoked nor expired, or that an alert route filters on, is not deleted | `delete_team` counts the team's usable keys under the organization's lock and the team's row lock: 409 `TeamHasKeys`; then the routes that filter on it, disabled ones too: 409 `TeamHasRoutes`, exact because every change of a route takes the organization's lock (ADR 0070); then the monitors' 409; its ended keys are deleted with it. The deferred foreign keys `monitors.team_id` and `api_keys.team_id`, checked at each statement by name, refuse a monitor or a key written into the team meanwhile (Django's `PROTECT` plays no part: teams are deleted in SQL) |
| A key is `pulse_key_` + 46 base62 characters, the last 6 a CRC32 checksum | `apikeys.keys.is_well_formed` is checked before any database read; the key is stored as its sha256 and shown once, in the answer that makes it; a gitleaks rule finds it in pre-commit and in CI |
| Kinds of keys are rows of `KEY_RULES[kind]`, next to the role tables in `orgs/policy.py` | one row, the service key of the organization or a team: who creates it (`MANAGE_API_KEYS`), its longest chosen expiry (365 days), its rate limit's name, `KEY_NEVER` |
| Every change an organization's people, keys or Pulse make writes one audit entry, in the change's transaction | `audit.record()` refuses outside a transaction and in `public`; each service calls it after its checks, so a refusal writes nothing; `tests/audit/test_guard.py` fails naming a public service function that neither records nor is exempt with its reason (ADR 0044) |
| Every log line can be tied to the request or task it came from, and to its organization | one handler with `ContextFilter`; the middlewares, the task class, the loop over organizations and Celery's signals set what it reads, so no call site passes an id |
| Mail is sent only from a task: never while serving a request, never inside the caller's transaction, and within the installation's and the organization's limits | `core.mail.send` raises in a request (a flag the request id middleware sets and clears) and opens its reservation `durable`; the limits are counted in `outgoing_mail` under one advisory lock (`MAIL_LOCK`), so two workers never take the same last slot (ADR 0045) |
| `/health` never depends on Postgres or Redis                | it calls nothing; `/ready` is where `core/readiness.py` is asked, and a test fails if `/health` runs a query |
| `/ready/pipeline` tells anyone only `ok` or `degraded`, and never answers 500 | the signals only to the metrics token; a wrong token answers as none; a signal that times out or raises is `failed` (`tests/core/test_pipeline.py`) |
| Every endpoint is in the OpenAPI schema, with its errors and an example | `extend_schema` on every view method (missing on a plain `APIView`, it is a schema warning); CI regenerates `docs/openapi.yaml` and fails on a warning or a difference; `tests/core/test_openapi.py` walks the URLconfs and fails naming a route that is not in it, and fails for an operation without its summary, description, example or listed id (ADR 0028) |

`core/` holds what any app could use (errors, pagination, the exception handler,
database helpers, startup checks of settings (which read the apps' limits, such
as `MAX_INTERVAL_S`), the public view base class, rate limiting, the logging
setup, the request id middleware, outgoing mail (`core/mail.py`, which reads an
organization's `emails_per_hour` through `orgs.limits`, and its `outgoing_mail`
table in `public`), `/health`, `/ready` and `/ready/pipeline` (`core/pipeline.py`), and the API's
documentation: `core/docs.py` serves it, `core/openapi.py` holds what
every operation shares). Each app's `openapi.py` documents its own views;
`orgs/openapi.py` also holds the `slug` parameter of every `/t/<slug>/` operation.
`accounts/` is users, their sessions and tokens. `orgs/` is organizations, their
schemas and memberships, the tenant middleware, and the operator log
(`orgs/operator_log.py`). `audit/` is the audit log, a tenant app: its table is in
each organization's schema, and `audit.recording.record()` is the only writer. `teams/` is the teams of an
organization and who is in them, in its schema. `config/` is the project:
settings, the public and the tenant URLs, `config/urls_schema.py` (both, the tenant
ones under `t/<slug>/`, used only to build the schema), the schema's description,
the Celery app, typed environment readers.

### Planned: components (ADRs 0034 to 0039)

Only the components that are added or change, and the arrows between them; the
rest of the diagram above stays as it is. The tenant app `teams` sits next to
`monitors`; its services read memberships from `orgs/members.py` when they add
people (built).

```mermaid
flowchart TB
    subgraph entry ["Entry points: no business rules"]
        teamviews["<b>teams/views.py, serializers.py</b><br/>[DRF APIView]<br/>Teams, rosters and their people"]
    end

    subgraph domain ["Domain: no HTTP in, no Celery in"]
        policy["<b>orgs/policy.py</b><br/>The role table in two scopes, organization<br/>and team; Actor, allows, require.<br/>RoleNotAllowed is a 403, then the<br/>second factor's for an owner or admin.<br/>Every monitor write is checked by it"]
        members["<b>orgs/members.py</b><br/>Memberships: active_membership,<br/>require_active_member,<br/>active_member_with_email"]
        teamservices["<b>teams/services.py</b><br/>Teams; adding a member by email,<br/>changing a role, removing, leaving"]
        services["<b>monitors/services.py</b><br/>Every write service checks its action"]
    end

    subgraph infra ["Infrastructure"]
        teammodels["<b>teams/models.py</b><br/>[Django ORM]<br/>Team, TeamMember, in each<br/>organization's schema"]
    end

    teamviews --> policy
    teamviews --> teamservices
    teamservices --> policy
    teamservices -- "an active member,<br/>under the organization's lock" --> members
    teamservices --> teammodels
    services --> policy
```

| Rule (planned, except where it says built)                   | Kept by                                              |
| ------------------------------------------------------------ | ---------------------------------------------------- |
| Only `orgs/policy.py` decides by role (built)                | one mapping per scope; `tests/orgs/test_policy.py` writes the table out again, one test per cell; a test fails for an action without a scope |
| A change reaches a monitor only after its own action is checked (built) | every write service (`update_monitor`, `delete_monitor`, `check_monitor_now`, `open_incident_by_hand`, `create_monitor`, `move_monitor`; and the team services, `create_team`, `change_team`, `delete_team`, `add_team_member`, `change_team_member`, `remove_team_member`) takes the actor and calls `policy.require` for its action before writing; the tenancy test's member in no team gets 403 on every unsafe method of every route under `/t/<slug>/` but a written list; `tests/orgs/test_route_actions.py`, built from the map of routes to actions, catches a wrong action |
| A team action checked without its team fails closed (built)  | `require` then falls back to the organization table: for a member, a 403 |
| A team membership's membership id is an active member here   | `teams.services.add_team_member` finds the person among the active members under the organization's row lock (built); removal from the organization will delete the person's team rows in the same transaction; `team_member_problems()` after every test of `tests/teams/test_team_members.py` and `test_team_member_races.py` (built), and of every lifecycle test |
| A monitor in no team is changed by the owner and admins only (built) | every action on it is checked with no team, so the organization table decides; the per-role test includes such a monitor |

### Planned: limits per organization and per person (ADR 0039)

API keys and `limits_of()` with defaults in code are built (above). Still to be
built, by "Quotas per organization" and "Rate limits per person"
([ADR 0039](docs/adr/0039-limits-as-data-and-api-keys.md)):

| Rule (planned) | Kept by |
| -------------- | ------- |
| What the operator sets lives on `public.organizations`; what an organization's admins choose lives in its schema | the operator's limits (quotas, rates, later a plan) cannot be changed by the organization, nor by restoring one organization's dump; its own settings (later an organization latency default) travel with its data; values per organization behind `limits_of()`, set with `make limits` |
| People are counted per person and against their organization's ceiling | the throttle counts a person under their own counter and under `org:<organization id>`, the counter keys already share |

## Data model

`users`, `sessions`, `refresh_tokens`, `account_events`, `recovery_proofs`,
`mfa_factors`, `mfa_recovery_codes`, `organizations`, `memberships`, `invites`, `schema_releases`, `operator_events` and
`outgoing_mail` are in `public`.
`schema_releases` holds, per schema, the release whose `migrate_all` last finished
it, the newest release that ever did, the release that newest one was proven
against, and `migrating` or `ready`; a clone reads the template's (ADR 0041).
Every other table is in each organization's schema, and in the template
schema new organizations are cloned from. A tenant table may point at a shared
one, by id and without a foreign key (`monitors.contact_id`,
`team_members.membership_id`, `api_keys.created_by_id`,
`destinations.membership_id`, `alert_routes.contact_id`); a shared one never points into a tenant.
A column that holds a sealed secret is declared on its model (`ENCRYPTED`,
ADR 0046): `destinations.credentials_ciphertext` and
`mfa_factors.secret_ciphertext`, each with its `key_id`.

```mermaid
erDiagram
    USER |o--o{ MEMBERSHIP : "has"
    USER ||--o{ SESSION : "logs in as"
    SESSION ||--o{ REFRESH_TOKEN : "rotates"
    USER ||--o{ ACCOUNT_EVENT : "has"
    USER ||--o{ RECOVERY_PROOF : "is issued"
    USER ||--o{ MFA_FACTOR : "proves with"
    USER ||--o{ MFA_RECOVERY_CODE : "holds"
    ORGANIZATION ||--o{ MEMBERSHIP : "has"
    ORGANIZATION ||--o{ INVITE : "has"
    USER |o--o{ INVITE : "made"
    USER |o--o{ MEMBERSHIP : "invited"
    MEMBERSHIP |o--o{ MONITOR : "is the contact of, across schemas"
    MEMBERSHIP ||--o{ TEAM_MEMBER : "is in teams as, across schemas"
    TEAM ||--o{ TEAM_MEMBER : "has"
    TEAM |o--o{ MONITOR : "owns"
    TEAM |o--o{ API_KEY : "has"
    MEMBERSHIP |o--o{ API_KEY : "created, across schemas"
    MEMBERSHIP |o--o{ DESTINATION : "owns a personal one, across schemas"
    NOTIFICATION ||--o{ DELIVERY : "is sent as"
    DESTINATION ||--o{ DELIVERY : "receives"
    DESTINATION ||--o{ ALERT_ROUTE : "is sent alerts by"
    MONITOR |o--o{ ALERT_ROUTE : "filters, or owns"
    TEAM |o--o{ ALERT_ROUTE : "filters"
    TAG }o--o{ ALERT_ROUTE : "filters, by route_tags"
    TAG }o--o{ MONITOR : "labels, by monitor_tags"
    MONITOR |o--o{ DESTINATION : "has its own, by monitor_destinations"
    DELIVERY ||--o{ DELIVERY_ATTEMPT : "is tried as"
    MONITOR ||--o{ CHECK : "is checked by"
    MONITOR ||--o{ CHECK_HOUR : "is summed up in"
    MONITOR ||--o{ MONITOR_TEAM_PERIOD : "was in teams, by id"
    MONITOR ||--o{ MONITOR_INTERVAL_PERIOD : "was monitored, by id"
    MONITOR ||--o{ FOLDED_HOUR : "changed its interval within, by id"
    MONITOR ||--o{ MONITOR_TARGET_VERSION : "had targets, by id"
    TEAM ||--o{ TEAM_TARGET_VERSION : "had targets, by id"
    MONITOR ||--o{ CHECK_DAY : "is summed up daily in, by id"
    MONITOR ||--o| PURGED_MONITOR : "leaves when purged, by id"
    MONITOR ||--o{ INCIDENT_SUMMARY : "leaves one per incident when purged, by id"
    MONITOR ||--o{ INCIDENT : "has"
    INCIDENT ||--o{ ALERT : "produces"
    NOTIFICATION ||--o{ ALERT : "announces"

    USER {
        bigint id PK
        varchar email UK "lowercase"
        varchar password_hash "argon2id"
        timestamptz created_at
    }
    SESSION {
        uuid id PK "the sid claim"
        bigint user_id FK "cascade"
        varchar label "the User-Agent, 100 characters"
        timestamptz created_at "the login, the auth_time claim"
        timestamptz last_used_at "login and refresh only"
        timestamptz expires_at "created_at plus 30 days, never moved"
        timestamptz revoked_at "nullable"
        timestamptz mfa_at "nullable: when a second factor was last proven, database clock"
    }
    MFA_FACTOR {
        bigint id PK
        bigint user_id FK "cascade"
        bytea secret_ciphertext "the TOTP secret, sealed"
        varchar key_id "the key that sealed it"
        timestamptz confirmed_at "nullable: pending until the first code"
        bigint last_step "the newest TOTP step accepted, 0 before"
        timestamptz created_at
    }
    MFA_RECOVERY_CODE {
        bigint id PK
        bigint user_id FK "cascade"
        char code_hash "sha256"
        timestamptz used_at "nullable"
        timestamptz created_at
    }
    REFRESH_TOKEN {
        bigint id PK
        bigint session_id FK "cascade"
        char token_hash UK "sha256 hex; the token is never stored"
        timestamptz created_at
        timestamptz used_at "nullable; set once"
        timestamptz expires_at "its own: 30 days or the session's end, the earlier"
    }
    ACCOUNT_EVENT {
        bigint id PK
        bigint user_id FK "cascade"
        varchar action "login, login_failed, logout, refresh_reused, reauth, reauth_failed, recovery_issued, recovery_login, password_reset, mfa_enrolled, mfa_replaced, mfa_removed, mfa_code_required, mfa_code_failed, mfa_recovery_code_used, mfa_recovery_codes_replaced, mfa_reset_by_operator"
        inet address "nullable"
        varchar request_id
        timestamptz at
    }
    RECOVERY_PROOF {
        bigint id PK
        bigint user_id FK "cascade"
        char proof_hash UK "sha256 of the proof"
        varchar issued_by "the operator's name, as given"
        varchar ran_by "the host login that ran it"
        timestamptz created_at
        timestamptz expires_at "created_at plus 15 minutes"
        smallint attempts "0 to 3, claimed before each password check"
        timestamptz used_at "nullable"
        timestamptz ended_at "nullable, a newer proof or --end"
    }
    ORGANIZATION {
        bigint id PK
        varchar name
        uuid public_id UK "random, never changes: what leaves Pulse"
        varchar slug UK "in every URL, never changes"
        varchar schema_name UK "org_ and the id (check)"
        timestamptz created_at
        timestamptz deleted_at "nullable, set with purge_after (check)"
        timestamptz purge_after "nullable, the grace period's end"
        bigint deleted_by_id FK "nullable, ON DELETE SET NULL"
        varchar delete_reason "nullable: deleted or last_member_left"
    }
    MEMBERSHIP {
        bigint id PK
        bigint user_id FK "nullable, SET NULL"
        bigint organization_id FK
        varchar role "owner, admin or member; one owner"
        timestamptz created_at
        bigint invited_by_id FK "nullable, SET NULL: whose invite it joined by"
    }
    INVITE {
        bigint id PK
        bigint organization_id FK "ON DELETE CASCADE"
        varchar email "lowercase"
        varchar role "admin or member, never owner"
        char token_hash UK "nullable: no token until its mail task makes one; sha256 hex, the token never stored"
        bigint created_by_id FK "nullable, ON DELETE SET NULL"
        timestamptz created_at
        timestamptz expires_at "created_at plus 7 days"
        timestamptz used_at "nullable; set once"
        timestamptz revoked_at "nullable"
        varchar mail_status "queued, sent, refused or not_sent"
        smallint mail_round "0 until mailed; one more for each resend"
    }
    TEAM {
        bigint id PK
        varchar name "unique ignoring case, trimmed"
        int degraded_latency_ms "nullable: its monitors' slow-response default"
        numeric availability_target "nullable: 90 to 99.999, its mean's target"
        timestamptz created_at
    }
    TEAM_MEMBER {
        bigint id PK
        bigint team_id FK "ON DELETE CASCADE"
        bigint membership_id "a memberships id, no constraint"
        varchar role "lead or member"
        timestamptz created_at "added to the team"
    }
    API_KEY {
        bigint id PK
        varchar name "trimmed, 100 characters"
        char prefix UK "the 8 characters shown"
        char key_hash UK "sha256 hex; the key is never stored"
        bigint team_id FK "nullable: the organization's key"
        varchar role "admin or member; lead or member for a team key"
        bigint created_by_id "a memberships id, no constraint, nullable"
        timestamptz created_at
        timestamptz expires_at "nullable: never"
        timestamptz last_used_at "nullable; written at most once a minute"
        timestamptz revoked_at "nullable"
    }
    DESTINATION {
        bigint id PK
        varchar scope "organization, personal or resource"
        bigint membership_id "personal only, a memberships id, no constraint"
        varchar name "not blank; unique among live ones of its scope"
        varchar type "webhook, slack or email"
        jsonb config "only what may be shown"
        varchar status "active or inactive"
        varchar status_reason "blank by default"
        bytea credentials_ciphertext "Fernet token; null for email"
        varchar key_id "the sealing key's id; blank for email"
        timestamptz secret_created_at "nullable"
        timestamptz created_at
        timestamptz deleted_at "nullable"
        timestamptz purge_after "set with deleted_at"
        timestamptz purged_at "nullable: emptied by the purge, kept as a name"
        timestamptz last_ping_at "the last test; nullable"
        smallint last_ping_status_code "nullable"
        int last_ping_ms "nullable"
        varchar last_ping_error "a code or a status; blank when taken"
        varchar last_outcome "ok, failed, or blank before any"
        timestamptz last_outcome_at "null exactly when last_outcome is blank"
        varchar last_outcome_reason "a code; blank unless failed"
        timestamptz health_since "when last_outcome last changed"
        boolean needs_route "true gets one from a trigger; dropped a release later (ADR 0070)"
    }
    NOTIFICATION {
        bigint id PK
        uuid public_id UK "event_id, uuid4"
        varchar kind "incident.opened, ..."
        jsonb payload "built once by the producer; {} once its monitor is purged"
        varchar dedup_key UK "a producer's repeat creates nothing"
        varchar ordering_key "incident:<id>"
        smallint sequence "positive, the order within its key"
        boolean closes "the last of its key"
        varchar group_key "monitor:<id>, blank allowed"
        timestamptz occurred_at
        timestamptz created_at
        timestamptz content_purged_at "nullable: stripped by its monitor's purge, never sent again"
        timestamptz fallback_at "nullable: when its fallback was decided, once (ADR 0070)"
        varchar fallback_reason "why it told nobody: a code, else blank"
    }
    DELIVERY {
        bigint id PK
        uuid public_id UK "delivery_id, sent as webhook-id"
        bigint notification_id FK "cascade"
        bigint destination_id FK "protect"
        varchar ordering_key "the notification's, for the order reads"
        smallint sequence "the notification's"
        varchar status "pending, sending, sent, failed, expired or skipped"
        varchar reason "a code, blank until it ends unsent"
        int attempts
        int cycle_attempts "in this retry window"
        timestamptz cycle_started_at "nullable"
        timestamptz next_attempt_at
        uuid lease_token "nullable, with lease_expires_at"
        timestamptz lease_expires_at "nullable"
        timestamptz age_from "the event, for the age limit"
        smallint last_status_code "nullable"
        varchar last_error "a code, never a URL"
        timestamptz sent_at "set with sent"
        boolean fallback "told because the others were not (ADR 0070)"
        timestamptz created_at
    }
    DELIVERY_ATTEMPT {
        bigint id PK
        bigint delivery_id FK "cascade"
        int number "unique within its delivery"
        timestamptz started_at
        timestamptz finished_at "nullable, with outcome"
        varchar outcome "sent, rejected, error, blocked or lease_lost"
        smallint status_code "nullable"
        int duration_ms
        varchar error "a code or the HTTP status"
        varchar target_shown "the shown host or address"
    }
    MONITOR {
        bigint id PK
        bigint team_id FK "nullable: the organization's own; PROTECT"
        bigint contact_id "a memberships id, no constraint, nullable"
        varchar name "unique among the organization's monitors not deleted"
        varchar url
        boolean is_public "default false"
        timestamptz public_since "set when made public, null while private"
        varchar method "GET or HEAD"
        varchar expected_status_classes "array of 2xx to 5xx, default 2xx"
        smallint expected_status_codes "array of 200 to 599, at most 20"
        smallint timeout_s "1 to 30, less than interval_s"
        int interval_s "10 to 86400, a day"
        int degraded_latency_ms "nullable: the team's; below timeout_s x 1000"
        numeric availability_target "nullable: 90 to 99.999, never the team's"
        jsonb assertions "nullable"
        timestamptz created_at
        timestamptz last_checked_at "nullable"
        timestamptz next_check_at "indexed, the scheduler cursor"
        timestamptz maintenance_until "nullable"
        timestamptz maintenance_started_at "nullable: start of the last window"
        timestamptz deleted_at "null while live"
        timestamptz purge_after "set with deleted_at: restorable until then"
        timestamptz restored_at "last restore: incident rules count checks since"
        smallint severity "10 info, 20 warning, 30 critical (the default)"
        varchar alert_mode "additive or override (ADR 0070)"
    }
    ALERT_ROUTE {
        bigint id PK
        varchar layer "organization, personal or monitor"
        bigint destination_id FK "protect"
        boolean is_fallback "organization layer only"
        bigint monitor_id FK "protect; nullable: any"
        bigint team_id FK "protect; nullable: any"
        bigint contact_id "nullable: any; a memberships id, no constraint"
        varchar incident_kind "blank: any"
        smallint min_severity "10 by default: any"
        boolean enabled
        varchar disabled_reason "target_purged or contact_removed; blank while enabled"
        timestamptz created_at
    }
    TAG {
        bigint id PK
        varchar name UK
        timestamptz created_at
    }
    CHECK {
        bigint id PK
        bigint monitor_id FK
        timestamptz checked_at
        varchar outcome "up, degraded, down or invalid (judged nothing)"
        smallint status_code "nullable, 100 to 999, as it came"
        int latency_ms
        varchar error_type "nullable, blocked since D8, tls since ADR 0037 amended"
        boolean during_maintenance "left out of uptime; false during an earlier outage"
    }
    CHECK_HOUR {
        bigint id PK
        bigint monitor_id FK
        timestamptz hour "start of the hour, UTC"
        int checks
        int failures "down checks"
        int degraded
        int maintenance_checks
        int maintenance_failures "down checks in maintenance"
        int maintenance_degraded "degraded checks in maintenance"
        jsonb latency_buckets "bucket to count"
        jsonb passing_latency_buckets "the same, up and degraded checks only"
        jsonb status_counts "status code to count"
        jsonb error_counts "error_type to count"
        int invalid_checks "in no other column, which count judged checks"
        int judged_ms "the time its checks stand for, with down_ms, degraded_ms and maintenance_ms; null for v0.2.0's hours until the next run"
        boolean time_estimated "shared out by the counts, not measured"
    }
    CHECK_DAY {
        bigint id PK
        bigint monitor_id "no foreign key: outlives the purge"
        bigint team_id "nullable: organization level; no foreign key"
        date day "UTC"
        int checks "and the other counts of CHECK_HOUR"
        int invalid_checks "no result"
        int eligible_ms "monitored, outside maintenance"
        int judged_ms "the time its checks stand for, with down_ms, degraded_ms and maintenance_ms"
        int checks_due "what its interval asked for"
        boolean time_estimated "one of its hours was"
        smallint coverage_line "the percent of its eligible time to observe, as set when it was stored"
        jsonb latency_buckets "and the other jsonb counts of CHECK_HOUR"
    }
    MONITOR_TEAM_PERIOD {
        bigint id PK
        bigint monitor_id "no foreign key: outlives the purge"
        bigint team_id "nullable: organization level; no foreign key"
        timestamptz since
        timestamptz until "nullable: the current team"
    }
    MONITOR_INTERVAL_PERIOD {
        bigint id PK
        bigint monitor_id "no foreign key: outlives the purge"
        int interval_s
        timestamptz since
        timestamptz until "nullable: still monitored"
        timestamptz counts_from "one grace after the creation or restore; the same in every period until a deletion"
    }
    FOLDED_HOUR {
        bigint id PK
        bigint monitor_id "no foreign key: outlives the purge"
        timestamptz hour "start of the hour, UTC"
        int monitored_ms "of the periods folded into it"
        int checks_due "in them"
        int shortest_interval_s "of them"
    }
    MONITOR_TARGET_VERSION {
        bigint id PK
        bigint monitor_id "no foreign key: outlives the purge"
        date effective_from "UTC; one version a day"
        numeric availability_target "nullable: none from that day"
        timestamptz set_at
    }
    TEAM_TARGET_VERSION {
        bigint id PK
        bigint team_id "no foreign key: outlives the team"
        date effective_from "UTC; one version a day"
        numeric availability_target "nullable: none from that day"
        timestamptz set_at
    }
    PURGED_MONITOR {
        bigint id PK "the purged monitor's"
        bigint team_id "nullable: organization level; no foreign key"
        timestamptz deleted_at
        timestamptz purge_after
        timestamptz purged_at
    }
    INCIDENT_SUMMARY {
        bigint id PK "the incident's"
        bigint monitor_id "no foreign key"
        varchar kind "availability or latency"
        timestamptz opened_at
        timestamptz resolved_at
        varchar closed_reason "recovered or monitor_deleted"
    }
    INCIDENT {
        bigint id PK
        bigint monitor_id FK
        varchar kind "availability or latency"
        smallint severity "10 info, 20 warning, 30 critical: the monitor's when it opened"
        timestamptz opened_at
        timestamptz resolved_at "null while open; when it ended, either way"
        varchar closed_reason "recovered or monitor_deleted; null while open"
        varchar cause
        varchar pattern "outage, repeat or intermittent; null by hand"
        smallint recovery_passes "passes in a row that end it"
        timestamptz first_failed_at "first check counted; null by hand, as below"
        varchar error_type "of the check that opened it"
        smallint status_code "of the check that opened it"
        smallint fail_threshold "failures it took to open"
        int interval_s "the monitor's when it opened"
    }
    ALERT {
        bigint id PK
        bigint incident_id FK
        varchar kind "opened, resolved or closed"
        bigint notification_id FK "protect; null for an earlier release's alert"
        varchar routing_reason "nullable: why an opening was told to no primary destination (ADR 0070)"
        jsonb backups "nullable: the fallback routes and destinations an opening chose"
        timestamptz created_at
    }
```

| Table       | Index or constraint                                                          | Serves                                         |
| ----------- | ---------------------------------------------------------------------------- | ---------------------------------------------- |
| `users`     | `uq_user_email` unique `(email)`                                             | signing up twice is a 409, decided by Postgres |
| `users`     | `ck_user_email_lowercase` check `email = lower(email)`                       | one account per address whatever its case      |
| `organizations` | `uq_organization_slug` unique `(slug)`, `uq_organization_public_id` unique `(public_id)`, `uq_organization_schema_name` unique `(schema_name)`, `ck_organization_schema_name_is_id` check `schema_name = 'public' OR schema_name = 'org_' \|\| id` | one organization per URL, per public id and per schema, the schema named after the id; a taken slug is a 409, a clash of schema names a 500 |
| `organizations` | `ck_organization_deleted` check `deleted_at` and `purge_after` both null or both set; `ck_organization_delete_reason` check null, or `deleted`/`last_member_left` on a deleted row; `fk_organization_deleted_by` `ON DELETE SET NULL`, added in SQL (ADR 0061) | a deleted organization always has the end of its grace period; who deleted it empties when that account goes |
| `organizations` | `ck_organization_purged` check a purged row is deleted, past `purge_after` at `purged_at`, has a `slug_held_until`, and no name, `created_at`, `deleted_by_id` or `delete_reason`; `ck_organization_created_at` check `created_at` null only when purged; `ck_organization_slug_released` check `slug` null exactly when `slug_released_at` is set, and only on a purged row (ADR 0059, Part 3) | a purged organization keeps only its ids, schema name, dates and its slug until the release; a slug ends only by its release, and released ones never collide |
| `memberships` | `uq_membership_user_organization` unique `(user_id, organization_id)`      | one role per person per organization; also the index behind "this user's membership here" |
| `memberships` | `ck_membership_role` check `owner`, `admin` or `member`; `uq_membership_one_owner` unique `(organization_id)` where `role = 'owner'` | three roles; at most one owner (sign-up makes the first; at least one is the services' to keep) |
| `invites`   | `uq_invite_token_hash` unique `(token_hash)`, NULLs apart; `ck_invite_email_lowercase`; `ck_invite_role` check `owner`, `admin` or `member`; `ck_invite_mail_status` check `queued`, `sent`, `refused` or `not_sent`; `ck_invite_mail_round` check `>= 0`; `uq_invite_one_pending_owner` unique `(organization_id)` where role is `owner` and neither used nor revoked; indexes on `(organization_id)` and `(created_by_id)` | a token finds its invite by hash, and two invites never share one; an organization's pending invites; a demoted admin's pending invites, revoked; at most one pending invitation of a new organization's first owner, the operator's (ADR 0049) |
| `sessions`  | primary key `(id)`; `ix_session_user_open` on `(user_id)` where `revoked_at IS NULL` | the session check of every request, by its id; a person's open sessions: the list, logging out everywhere, the limit of 10 at login. The daily deletion reads the whole table, which holds at most 20 open sessions a person and 30 days of ended ones |
| `refresh_tokens` | `uq_refresh_token_hash` unique `(token_hash)`; index on `(session_id)` | a refresh finds its token by hash; two rows can never share a token; a session's tokens |
| `account_events` | `ix_account_event_user_at` on `(user_id, at desc)`                      | a person's events, newest first |
| `mfa_factors` | `uq_mfa_factor_confirmed_per_user` unique `(user_id)` where `confirmed_at IS NOT NULL`; `uq_mfa_factor_pending_per_user` unique `(user_id)` where `confirmed_at IS NULL`; `ck_mfa_factor_last_step` check `>= 0` | at most one confirmed and one pending factor per account, which also index it by account; a replacement needs no new constraint (ADR 0056) |
| `mfa_recovery_codes` | `uq_mfa_recovery_code_user_hash` unique `(user_id, code_hash)` | a code is found by its account and hash, and spent once by a conditional `UPDATE` |
| `recovery_proofs` | `uq_recovery_proof_hash` unique `(proof_hash)`; `uq_recovery_proof_live_per_user` unique `(user_id)` where `used_at IS NULL AND ended_at IS NULL`; `ck_recovery_proof_attempts` check `attempts` 0 to 3; `ck_recovery_proof_used_or_ended` check not both | a login finds its proof by hash; one live proof per person, also if two operators issue at once; never more than 3 passwords checked with one proof; a proof is used or ended, not both |
| `monitors`  | `uq_monitor_name` unique `(name)` where `deleted_at IS NULL` (a partial unique index), in each organization's schema | a duplicate name among live monitors is a 409 in that organization, whoever has the other one; a deleted monitor's name is free |
| `monitors`  | `ck_monitor_deleted`: `deleted_at` and `purge_after` both null or both set | a deletion always has its date to purge after |
| `monitors`  | `ck_monitor_timeout_below_interval` check `timeout_s < interval_s`           | `timeout_s` is below `interval_s`, also when two PATCHes each send one of them |
| `monitors`  | `ck_monitor_interval_at_most_day` check `interval_s <= 86400`                | no writer stores an interval above a day, the shell and seeds included; the API's validator answers 400 first |
| `monitors`  | `ck_monitor_degraded_below_timeout` check `degraded_latency_ms` null, or from 1 to below `timeout_s * 1000` | a threshold an answer can cross before it is a timeout, also when two PATCHes each send one of the two; a 400 on `degraded_latency_ms` |
| `monitors`  | `ck_monitor_status_classes_valid` check classes contained in `2xx` to `5xx`; `ck_monitor_status_codes_valid` check codes contained in 200 to 599, at most 20; both one-dimensional; `ck_monitor_expects_a_status` check at least one class or code | no writer stores an expectation no answer can meet, a 1xx included; the serializer answers 400 first |
| `monitors`  | index on `(contact_id)`, and no foreign key: it would cross schemas          | "the monitors whose contact I am"; `require_active_member` stands in for the constraint |
| `monitors`  | `monitors_team_id_idx` on `(team_id)`; foreign key `monitors_team_id_ae0fe8c0_fk_teams_id`, `PROTECT` | `?team=<id>` and `?team=none` (Postgres indexes nulls); a team with monitors is not deleted |
| `teams`     | `uq_team_name` unique index on `lower(name)`; `ck_team_name_trimmed` check: not empty, no whitespace at either end (`name !~ '^\s\|\s$'`) | "ERP" and "erp" are one team, in every organization (a clone keeps an index's name); the list's order |
| `teams`     | `ck_team_degraded_latency_range` check null or 1 to 29,999                   | a team default no writer can set out of range; the serializer answers 400 first |
| `monitors`, `teams` | `ck_monitor_availability_target_range`, `ck_team_availability_target_range` check null or 90 to 99.999 | no writer stores a target that would leave no error budget (100) or is outside the range; the serializers answer 400 first (ADR 0060) |
| `team_members` | `uq_team_member` unique `(team_id, membership_id)`; `ck_team_member_role` check `lead` or `member`; `team_members_membership_idx` on `(membership_id)` | one role per person per team, and the index behind a team's roster; a person's teams, when removing them |
| `api_keys`  | `uq_api_key_hash` unique `(key_hash)`; `uq_api_key_prefix` unique `(prefix)`; `ck_api_key_hash_format` 64 hex characters; `ck_api_key_prefix_format` 8 base62 characters | a request finds its key by hash through the index; two keys never share a hash or the characters shown (a collision is made again, up to three times) |
| `api_keys`  | `ck_api_key_role` check an organization key `admin` or `member`, a team key `lead` or `member`; `ck_api_key_name_trimmed`; `ck_api_key_expiry_after_creation` check null or after `created_at` | no writer stores a role its scope has not, or a key that ends before it begins; the serializer answers 400 first |
| `api_keys`  | foreign key `api_keys_team_id_29e42555_fk_teams_id`, deferred, checked at each statement by `create_key` and `delete_team`; Django's indexes on `(team_id)` and `(created_by_id)`, which has no foreign key | a key's team is one of this organization's, and a key written into a team being deleted fails as a 400 on `team_id` or a 409 |
| `monitors`  | index on `(next_check_at)`                                                   | "which monitors are due" every 10 s            |
| `checks`    | `checks_monitor_checked_outcome` on `(monitor_id, checked_at)`, carrying `outcome`, `latency_ms` and `during_maintenance` | the uptime query (answered from the index alone), "last N checks", the status page |
| `checks`    | `ck_check_outcome` check `up`, `degraded`, `down` or `invalid`; `ck_check_status_code` check null or 100 to 999 | no writer stores another outcome, or a code no answer can carry |
| `check_hours` | `uq_check_hour_monitor_hour` unique `(monitor_id, hour)`                   | summing an hour up twice replaces its row; also the index behind a monitor's hours |
| `check_hours` | index on `(hour)`                                                          | "how far has the roll-up got": the newest hour |
| `check_hours` | `ck_check_hour_time` check on `judged_ms`, `down_ms`, `degraded_ms`, `maintenance_ms` | all four null (summed up by v0.2.0, neither measured nor estimated yet), or none negative, down and slow within judged, judged and maintenance within the hour; `ix_check_hour_waiting` on `(hour)`, only those with none: a read asks whether one is left (ADR 0065) |
| `check_days` | `uq_check_day` unique `(monitor_id, day, team_id)`, nulls not distinct; `check_days_day_idx` on `(day)` | a day is stored once, however often the roll-up runs or races (`ON CONFLICT DO NOTHING`); a report's period, and "how far has the daily roll-up got" (ADR 0055) |
| `check_days` | `ck_check_day_coverage_line` check | the coverage a stored day requires is 50 to 100, the setting's own bounds (ADR 0065, part 4) |
| `monitor_team_periods` | `uq_monitor_team_open` unique `(monitor_id)` where `until IS NULL`; `ck_monitor_team_period` check `until` null or `>= since`; `team_periods_monitor_since_idx` on `(monitor_id, since)`; triggers `monitor_team_created` and `monitor_team_changed` on `monitors` | one current team per monitor, whoever writes `monitors.team_id` (the previous release and a psql prompt included); "which team was it in at this moment" (ADR 0055) |
| `monitor_interval_periods` | `ex_monitor_interval_overlap` exclusion (GiST) on the monitor and `tstzrange(since, until)`; `ck_monitor_interval_period` check `until` null or `>= since`; `interval_periods_since_idx` on `(monitor_id, since)`; triggers `monitor_interval_created`, `monitor_interval_changed` and `monitor_interval_removed` on `monitors` | a monitor's periods never overlap and at most one is open, whoever writes `monitors.interval_s` or `deleted_at` or removes the row (the previous release and a psql prompt included) (ADR 0065) |
| `folded_hours` | `uq_folded_hour` unique `(monitor_id, hour)`; `ck_folded_hour_time` check on `monitored_ms` | the interval periods that began and ended inside one past hour add up in one row; also the index behind a monitor's folded hours (ADR 0065) |
| `monitor_target_versions`, `team_target_versions` | `uq_monitor_target_version` unique `(monitor_id, effective_from)`, `uq_team_target_version` unique `(team_id, effective_from)`; `ck_monitor_target_version_range`, `ck_team_target_version_range` check null or 90 to 99.999 | a monitor or a team has one target a day, however many changes race; also the index behind "the target of this day" (ADR 0065) |
| `incident_summaries` | `ck_incident_summary_kind` check `availability` or `latency`; `ck_incident_summary_ending` check `recovered` or `monitor_deleted`; `summaries_resolved_at_idx` on `(resolved_at)`, `summaries_monitor_id_idx` on `(monitor_id)` | a purged monitor's incidents counted by the report as before; the report's period and the horizon's deletion (ADR 0059) |
| `incidents` | `uq_one_open_incident_per_kind` unique `(monitor_id, kind)` where `resolved_at IS NULL` | at most one open incident per monitor and kind |
| `incidents` | `ck_incident_kind` check `availability` or `latency`                         | no writer stores a kind no rule judges          |
| `incidents` | `ck_incident_pattern` check null, `outage`, `repeat` or `intermittent`; `ck_incident_recovery_passes` check null or at least 1 | how it opened, and the passes that end it: an incident no pass could end would stay open for ever. Null on rows the previous release wrote (ADR 0004) |
| `incidents` | `ck_incident_closed_reason` check null, or `recovered` or `monitor_deleted` once `resolved_at` is set | how an incident ended is known only once it has; until the next release's contract step, an ended row may have none and reads `recovered` (ADR 0048) |
| `alert_routes` | `ck_route_filters` (a personal or a monitor's route has no team, contact or fallback; a monitor's has its monitor); `ck_route_disabled` (a reason only on a disabled one); `ck_route_layer`, `ck_route_incident_kind`, `ck_route_severity`; foreign keys that refuse the deletion of a destination, monitor or team it names; `ix_route_contact` on `(contact_id)` where not null | a route no reader could understand is never stored, and none loses what it names unnoticed (ADR 0070) |
| `tags`, `monitor_tags`, `route_tags`, `monitor_destinations` | `uq_tag_name`, `ck_tag_name` (lowercase letters, digits, `-`, `_`); `uq_monitor_tag`, `uq_route_tag`; one monitor per destination | a tag once on each monitor and route; a destination belongs to at most one monitor |
| `destinations`, `monitors` | triggers `destination_without_route`, `destination_leaves_routes`, `destination_emptied`, `monitor_leaves_routes` | the previous release, which knows no route: its new destinations get one, its purge is not refused by one; dropped one release later (ADR 0070) |
| `monitors`, `incidents` | `ck_monitor_severity`, `ck_incident_severity`, `ck_monitor_alert_mode` | only severities and modes the routes know |
| `alerts`    | `uq_alert_incident_kind` unique `(incident_id, kind)`                        | one alert per incident event, however often it is queued |
| `alerts`    | `ck_alert_routing_reason` check null or a code | why an opening was told to no primary destination is a reason the API documents (ADR 0070) |
| `notifications` | `uq_notification_dedup_key` unique `(dedup_key)`; `uq_notification_public_id` | a producer's repeat creates no second notification; the event id is never shared |
| `notifications` | `ck_notification_content_purged` check `content_purged_at` null or `payload` `{}` | a stripped notification holds no content (ADR 0059) |
| `notifications` | `ck_notification_fallback_reason` check blank, or a code once `fallback_at` is set | only a decided fallback says why it told nobody (ADR 0070) |
| `deliveries` | `uq_delivery_notification_destination` unique `(notification_id, destination_id)`; `ck_delivery_status`; `ck_delivery_lease` (`sending` has a token and an expiry, other statuses none); `ck_delivery_sent` (`sent` with `sent_at`); `ck_delivery_reason` (`failed`, `expired`, `skipped` with a reason); `ck_delivery_reason_code` (`reason` empty or a `Reason` code) | one delivery per destination and event; no lease without its expiry; an ended delivery says why, as a code, never a receiver's words (ADRs 0054, 0059) |
| `deliveries` | `ix_delivery_destination_order` on `(destination_id, ordering_key, sequence)`; `ix_delivery_sending` on `(destination_id)` where `sending`; `ix_delivery_due` and `ix_delivery_age` on the waiting ones; `ix_delivery_destination_recent` | the order and pacing reads at each claim; the sweep's reads (ADR 0062) |
| `delivery_attempts` | `uq_attempt_delivery_number` unique `(delivery_id, number)`; `ck_attempt_finished` (`outcome` with `finished_at`); `ix_attempt_started_at` | one row per attempt; the hourly count reads the last hour |
| `deliveries` | `ix_delivery_not_sent` on `(id DESC)` where `failed`, `expired` or `skipped`; `ix_delivery_created` on `(created_at)`, both built concurrently | the delivery log's dead-letter filter and its time window (ADR 0063) |
| `audit_events` | `ck_audit_event_actor_role` check `owner`, `admin`, `member` or `system`; `ck_audit_event_team_role` check empty, `lead` or `member`; `ck_audit_event_changes_object` check `jsonb_typeof(changes) = 'object'`; no check on `action` (every ticket adds actions) | no writer stores a role the role table has not, or changes that are not field to before and after |
| `audit_events` | `audit_events_at_id_idx` on `(at DESC, id DESC)`; indexes on `(actor_id, at)`, `(subject_email, at)`, `(target_type, target_id, at)` | the newest first, and "what did this person do", "what happened to this person", "everything about monitor 4" (ticket 60's filters); `at` is the database's `clock_timestamp()`, so the api and the worker order on one clock |
| `outgoing_mail` | `ck_outgoing_mail_kind`, `ck_outgoing_mail_result` and `ck_outgoing_mail_reply_code` (null or 200 to 599); `ix_outgoing_mail_created` on `(created_at)`, `ix_outgoing_mail_org_created` on `(organization_id, created_at)`; `organization_id` `ON DELETE SET NULL` | the installation's last minute and an organization's last hour, counted at each message; the daily deletion |
| `operator_events` | `ck_operator_event_changes_object`; `operator_events_org_at_idx` on `(organization_id, at)`; no foreign key to `organizations` | `make operator-log ORG=<slug>`, for an organization that is gone too: the slug is copied |

Nothing in `public` reaches into a tenant schema: deleting a user deletes their
sessions, refresh tokens and account events (in the database: `ON DELETE
CASCADE`, so an SQL `DELETE` does too), and would keep their memberships, with `user_id` set to null, their monitors, whose contact
those memberships stay, and their places in teams; the invites they made stay, with
`created_by_id` emptied by the database, and the members they invited keep their
membership with `invited_by_id` emptied. No API call deletes an account (Known limits). Deleting a
monitor cascades to its checks, hourly sums, incidents and alerts. Deleting a team
deletes its `team_members` rows in Postgres, and is refused while a monitor, or an
API key neither revoked nor expired, is in it, or an alert route filters on it; its ended keys are deleted with it.
An API key is kept 90 days after it is revoked or expires, then deleted by a daily
task in each organization. A session is
kept for 30 days after it ends, then deleted by a daily task with its refresh
tokens; a person has at most 10 open, besides those used in the last access-token
lifetime, and never more than 20. A check is kept
for a week and its hour's sums for 91 days, so `checks` and `check_hours` depend on
the number of monitors and not on how long Pulse has run
([ADR 0024](docs/adr/0024-check-retention.md)). An hour's sums hold counts, and the
milliseconds its checks stand for: judged, down, slow, in maintenance. A check stands
for the time until the next one, at most its interval and a grace of 10 s or half the
interval, and its slot is cut at each hour; so an hour can have a row with no check of
its own. No figure reads the time yet
([ADR 0065](docs/adr/0065-reports-by-time.md), part 2).

A monitor's team history (`monitor_team_periods`, in the organization's schema)
is written only by Postgres: after a monitor is inserted, and after its `team_id`
changes, the function `monitor_team_history()` closes the open period and opens
the next at one `clock_timestamp()`. Periods reference nothing, so they outlive
the monitor's purge and the team's deletion; history before the migration that
added them starts from each monitor's team then
([ADR 0055](docs/adr/0055-reliability-reporting.md)). When it was monitored, and
at which interval, is kept the same way in `monitor_interval_periods`
(`monitor_interval_history()`, on every write of `interval_s` or `deleted_at` and
when a row is removed), from the migration that added it on: two periods that touch
are a change of interval, a gap is time it was deleted. Restoring an organization
makes the time it was deleted such a gap (`monitors.intervals.resume`). Coverage
is measured against it. Once an hour is summed up, the periods that began and ended
inside it are folded into its row of `folded_hours`
([ADR 0065](docs/adr/0065-reports-by-time.md)).

The `availability_target` of a monitor and of a team is the one last set. From
which UTC day each one applies is in `monitor_target_versions` and
`team_target_versions`, written by the services with the column
(`monitors/target_history.py`): a change applies from the next day, a target given
at a monitor's creation from that day, and null ends one. A day's target is the
version with the newest `effective_from` on or before it; no job runs at midnight.
The API shows it as `availability_target_from` and `availability_target_in_force`;
the report sums each stretch of days with one target apart and judges it alone (ADR 0065,
part 3).

Each monitor's complete UTC
days are summed up once into `check_days`, a row per team it was in that day, and
never changed: they reference nothing either, and are kept
`PULSE_DAILY_ROLLUP_DAYS` days (400), with the team and interval periods that ended within them and the target
versions in force on them.
A purged monitor leaves a `purged_monitors` row (ids and times) and one
`incident_summaries` row per incident (kind, times, how it ended; no cause), so the
report gives the same figures for the periods it lived in; both go at the same
horizon ([ADR 0059](docs/adr/0059-purge.md)).

A purge removes content, not history: deleting a monitor does not erase Pulse's
record of whether it tried to notify someone and how that went. A purged monitor's
notifications, deliveries and attempts stay, stripped to an allowlist (ids, codes,
counts and times; the payload, error texts and shown targets cleared), until
delivery retention or their organization's deletion, and are never sent again
(`content_purged_at`). They are stripped, not anonymous: their ids and times can
still be joined to other records ([ADR 0059](docs/adr/0059-purge.md), "Delivery
history after a purge").

An audit entry (`audit_events`, in the organization's schema) copies who acted (a
`users` id and email, or `key:<prefix>`, or `system`), their organization and team
role then, the action, the target's type and id, the person it is about, the fields
that changed with their before and after, and the request id. It references
nothing: deleting a monitor, a team or an account leaves its entries as they were,
and deleting the organization's schema deletes them all. An operator event
(`operator_events`, in `public`) copies the organization's id and slug, so it
outlives the organization ([ADR 0044](docs/adr/0044-audit-log.md)). Neither is
deleted yet (Known limits).

An outgoing mail row (`outgoing_mail`, in `public`) says what one message became:
its kind (`alert`, `invite`, `password_reset`, `account_notice`), the
organization it was sent for or none, the recipient's domain, the result and the
relay's code, at the database's time. Never the address, the subject or the body.
It is kept 30 days, outlives its organization without it, and a restore leaves it
out ([ADR 0045](docs/adr/0045-outgoing-email.md)).

### Existing rows, as the teams and signals work migrated them (ADRs 0034, 0037 and 0038)

ADR 0034's step: every monitor was left in no team with its contact, the
assignee renamed. Built (ADR 0037, amended
2026-12-03): a monitor's `expected_status` X became the code list `[X]` with no
class, so the same answers pass; new monitors expect `2xx`. `migrate_all`
refuses to migrate any schema while a monitor of any organization expects a
code outside 200 to 599 or has a user name or password in its URL, and names
every one (a preflight over every organization, ADR 0036, amended 2026-12-02;
each migration keeps the refusal as a backstop). Built (ADR 0037, amended
2026-12-02): `checks.ok` became `outcome` (`up` or `down`) for the raw checks
kept, `during_maintenance` is false for them (past windows were never
recorded), and the hourly counts of `degraded` and maintenance are 0 for hours
rolled up before. Built (ADR 0038, amended 2026-12-03): hours rolled up before
the counts per code and cause existed have `{}` for them and for the latencies of
correct answers, and every monitor and team starts with no slow-response
threshold, so no check is `degraded` until someone sets one. The steps, and how each splits into two releases on
production data, are in the design, 3.7.

## Flows

### Login, then a request with the token

```mermaid
sequenceDiagram
    actor Operator
    participant M as orgs.TenantMiddleware
    participant T as throttles
    participant L as accounts.LoginView
    participant S as accounts.services
    participant J as accounts.tokens
    participant A as JWTAuthentication
    participant V as a monitors view
    participant C as Redis db 1, counters
    participant DB as Postgres

    Operator->>T: POST /login, email and password
    T->>C: add rl:auth:address:minute, INCR
    alt more than 5 this minute
        T-->>Operator: 429, Retry-After: seconds left in the minute
    else allowed
        T->>L: post
        L->>S: login(email, password, User-Agent, address)
        S->>C: add rl:email:HMAC of the email:minute, INCR
        alt more than 10 wrong passwords for this email this minute
            S-->>Operator: 429, Retry-After: seconds left in the minute, even with the right password
        else counted
            S->>DB: SELECT user by lowercase email
            Note over S: authenticate hashes with argon2 even if no user was found
            alt wrong password or unknown email
                S->>DB: an existing account: INSERT the login_failed event
                S-->>Operator: 401, one message for both, and the count stays
            else match
                S->>C: DECR: a right password is not a failure
                S->>DB: one transaction: lock the user's row (FOR NO KEY UPDATE), end the open sessions beyond the 9 most recently used, INSERT session (ends in 30 days), its first refresh token's sha256, the login event
                S->>J: issue(sub, sid, auth_time the login, via password)
                J-->>Operator: 200, JWT of 15 minutes signed HS256, and the refresh token, Cache-Control no-store
            end
        end
    end

    Operator->>M: GET /t/acme/monitors/, Authorization: Bearer token
    alt acme not known to this process, or read more than 300 s ago
        M->>DB: lookup.routable: id, public id and schema of organization acme, in public
        Note over M: unknown slug: JSON 404, the same as a non-member's. Known ones are kept 300 s at most
    end
    M->>A: the connection is in org_17, lines carry acme's public id and slug
    A->>J: verify: signature, algorithm, exp, sub, sid, auth_time, via
    A->>DB: SET search_path org_17, public, then SELECT membership JOIN user JOIN organization JOIN sessions WHERE user = sub AND schema_name = org_17 AND session = sid, not revoked, not past its end
    Note over A: bad or expired token, an ended session, or no such user: 401 with WWW-Authenticate. A user who is not a member: 404 (IsMember)
    A->>T: request.user, request.auth the claims and the membership
    T->>C: add rl:api:address:minute, INCR
    T->>V: get
    V->>DB: every monitor, in org_17 only: no role is read for a read
    V-->>Operator: 200, the organization's monitors
```

DRF runs authentication, then permissions, then throttles, then the view. `/login`
has no authentication step, so its throttle is the first thing that runs. A
request makes one statement more than before tenants, the `SET search_path`, and
none when it asks the database nothing (a cached status page). In the load test
a signed-in request took about 0.75 ms more inside Django, and the monitor list
served 94% of the requests a second it did before tenants, five runs a side
([LOADTEST.md](LOADTEST.md), _Organizations_).

Every `/t/<slug>/` URL answers in one order: an unknown slug 404 (the middleware,
before DRF); the status API 200, its preflight 204 (no authentication at all); no token or an invalid
one 401 (`JWTAuthentication`, `IsAuthenticated`); a valid token that is not an
active member 404 (`IsMember`). The two 404s are the same body and headers for the
same request (Known limits: an organization's existence can be told without a token). DRF's
`Allow` header is left off every 404 (`core/exception_handler.py`), and the
middleware sits inside `CommonMiddleware`, so both get its `Content-Length`. What
Django answers outside DRF's views (an unknown path, an unhandled error, a refused
host or CSRF token) comes from `core/views.py`'s handlers, in JSON; with `DEBUG`
on, the 400, 404 and 500 among them are Django's debug pages instead (README, API;
ADR 0002). Every answer passes `RequestIDMiddleware` on the way out, so each
has its `X-Request-ID` and its `request finished` line. A request for `/static/` is
answered by WhiteNoise, right after `SecurityMiddleware`, before the tenant
middleware and DRF: no query, no token, no rate limit, and still its own log line.
`/schema` and `/docs` are public DRF views outside `/t/`, with the
per-address rate limit and no authentication (ADR 0028). `tests/orgs/test_every_route.py`
calls every route and method, as three callers, from the URL configuration, and
checks that each tenant view, once DRF's checks have run, has the connection in
the request's schema.

`GET /me/organizations` is outside `/t/`: the token's session with its user (the
statement every authenticated request makes), then the user's active memberships
with their organizations, by name, in one query. `GET /me/sessions` is the same
statement, then the user's open sessions in one query.

A login takes `SELECT ... FROM users WHERE id = ? FOR NO KEY UPDATE` first in its
transaction: logins of one person take turns. It then reads the person's open
sessions, most recently used first, and ends any beyond the 9th, so the new one is
the 10th: an 11th login ends the session unused longest. A session whose
`last_used_at` is within `PULSE_JWT_TTL_SECONDS` stays, up to 20 open sessions:
every access token is issued as `last_used_at` is set, so it may hold one still in
use. NO KEY leaves inserts that
reference the person, such as another session's events, free to go on.

### Login with a recovery proof

The operator issues it: `make recovery-proof EMAIL=<email> OPERATOR=<name>` runs
`manage.py issue_recovery_proof` in the `api` container, which in one transaction
locks the person's `users` row (`FOR NO KEY UPDATE`), ends their live proof,
inserts the new one's sha256 and writes `recovery_issued`, then prints the proof
once. The person sends it to `/login`:

```mermaid
sequenceDiagram
    actor Person
    participant T as throttles
    participant S as accounts.services
    participant R as accounts.recovery
    participant C as Redis db 1, counters
    participant DB as Postgres

    Person->>T: POST /login, email, password and recovery_proof
    T->>C: add rl:auth:address:minute, INCR
    alt more than 5 this minute
        T-->>Person: 429: the proof is not looked at
    else allowed
        T->>S: login(email, password, recovery_proof)
        S->>R: claim_attempt(proof, email, now)
        R->>DB: UPDATE recovery_proofs SET attempts + 1 FROM users WHERE hash, email, live, unexpired, attempts < 3 RETURNING id (autocommit)
        alt no row: not a live proof of this email
            Note over S: an ordinary login from here (Login, then a request with the token): the per-email count, the same answers and events
        else claimed: the per-email count is not taken
            S->>DB: SELECT user, argon2
            alt wrong password
                S->>DB: INSERT login_failed
                S-->>Person: 401, the attempt stays used
            else match
                S->>DB: one transaction: lock the user's row, UPDATE the proof SET used_at WHERE still live, the session and its refresh token, login and recovery_login events
                alt the proof was spent or ended since the claim
                    Note over S: rolled back, then an ordinary login: the per-email count (429 during the flood), then a session without recovery_login
                else spent
                    S-->>Person: 200, tokens of a password login, Cache-Control no-store
                    Note over S: after commit: INFO recovery proof used, user, proof and session ids
                end
            end
        end
    end
```

The claim is committed before the password is checked: requests sent at once with
one proof wait on its row's lock, and Postgres checks `attempts < 3` again on the
row each finds, so at most 3 passwords are checked. Issuing, ending and spending all
take the person's row first and the proof's after: one lock order, no deadlock
([ADR 0016](docs/adr/0016-rate-limiting.md), amended 2026-12-10).

### Login with a second factor

For an account with a confirmed factor ([ADR 0056](docs/adr/0056-mfa.md)) the right
password gives no tokens, but a challenge for the second step:

```mermaid
sequenceDiagram
    actor Person
    participant S as accounts.services
    participant Ch as accounts.challenge
    participant M as accounts.mfa
    participant Ca as Redis db 1, cache
    participant C as Redis db 1, counters
    participant DB as Postgres

    Person->>S: POST /login, email and password (the ordinary checks and counts)
    S->>DB: the account's confirmed factor?
    S->>Ch: issue(user, the factor, the claimed recovery proof, if any)
    Ch->>Ca: SET mfa-challenge:sha256(challenge) = user, HMAC of the password hash, factor id, proof, 300 s
    S->>DB: INSERT mfa_code_required
    S-->>Person: 401 mfa_code_required with the challenge, Cache-Control no-store
    Person->>S: POST /login/mfa, challenge and code (MfaCodeThrottle per address first)
    S->>Ch: pending(challenge)
    alt unknown or expired
        S-->>Person: 401 mfa_challenge_expired, uncounted
    else live
        S->>M: count_attempt(user): INCR mfa-code:user for the hour, fail-closed
        S->>DB: one transaction: lock the user's row; same password hash and still the same factor?
        alt no
            S-->>Person: 401 mfa_challenge_expired, the count given back
        else yes
            S->>M: spend(code): UPDATE last_step WHERE last_step < step, or a recovery code's used_at WHERE NULL
            alt not accepted
                S->>DB: after the transaction (nothing changed), INSERT mfa_code_failed
                S-->>Person: 401 invalid_mfa_code; the challenge still works until it expires
            else accepted
                S->>Ch: DEL the challenge: only one request gets 1
                S->>DB: the session with mfa_at = now(), its refresh token, login (and recovery_login, mfa_recovery_code_used)
                S-->>Person: 200, tokens with mfa_time, Cache-Control no-store
            end
        end
    end
```

Two right codes sent with one challenge at once wait on the person's row lock; the
second finds the challenge gone and rolls back, its code unspent. A password
changed between the steps, or the factor removed or replaced, makes the challenge
dead.

### Refresh: `POST /token/refresh`

```mermaid
sequenceDiagram
    actor Client
    participant T as throttle
    participant S as accounts.services
    participant DB as Postgres

    Client->>T: POST /token/refresh, refresh_token, no access token
    T->>S: refresh(token), within the API's 60 a minute per address
    S->>DB: BEGIN, then UPDATE refresh_tokens SET used_at = now WHERE hash = sha256(token) AND used_at IS NULL AND not past its end, of a session not revoked and not past its end, RETURNING the session
    alt a row came back: the first use
        S->>DB: UPDATE sessions SET last_used_at WHERE still open, INSERT the next refresh token, COMMIT
        S-->>Client: 200, a new access token (auth_time the login, via refresh) and refresh token
    else no row, and a SELECT finds the token used before, in an open session
        S->>DB: UPDATE sessions SET revoked_at WHERE still open, INSERT refresh_reused with the address, COMMIT
        Note over S: WARNING with user id and session id
        S-->>Client: 401
    else unknown, expired, or of an ended session
        S-->>Client: 401, the same body, nothing written
    end
```

Of two refreshes with one token at the same moment, exactly one gets tokens and the
other is a reuse; a revocation that commits during a refresh wins. Why the claim
is one raw `UPDATE`: [ADR 0030](docs/adr/0030-sessions.md).

### Logout and ending a session

`POST /logout`, `POST /logout/all` and `DELETE /me/sessions/<id>` each run one
`UPDATE sessions SET revoked_at = now` (the token's session; every open one of the
caller; the one named, if it is the caller's and open) and `INSERT` one `logout`
event, in one transaction. Nothing else is needed: the session check of every
request, in every process, refuses the ended session's access token from its next
request, and the refresh claim refuses its refresh token. An id that matched no
open session of the caller is a 404.

`POST /logout/all`, and `DELETE /me/sessions/<id>` of a session other than the
token's own, first go through `accounts.permissions.RecentPassword`, which reads
only the token's claims: `via` must be `password`, and `auth_time` or
`reauth_time` at most 5 minutes old, or the answer is 403 `reauth_required`, with
no query beyond the token check of every request. `/logout/all` lists it in
`permission_classes` (`sensitive()`); the session view adds it in
`get_permissions` for a DELETE of another id, so it runs before the session named
in the URL is looked up.

### Resetting a forgotten password (ADR 0050)

Only while mail is on; otherwise both routes answer 404 to `POST`.

```mermaid
sequenceDiagram
    actor Person
    participant V as accounts.views
    participant P as accounts.password_reset
    participant C as Redis db 1, counters
    participant Q as Celery, default queue
    participant W as worker, in public
    participant DB as Postgres
    participant R as SMTP relay

    Person->>V: POST /password-reset, email
    V->>P: ask(email, address)
    P->>C: INCR rl:reset-address:<address>:<minute>, then rl:reset-email:<hmac>:<hour>
    alt Redis fails
        P-->>Person: 503, Retry-After 5
    else over either count
        P-->>Person: 202, nothing queued
    else counted
        P->>DB: the account's id by its email (the same read for every address)
        P->>Q: send_password_reset(id, or None: then the task does nothing)
        P-->>Person: 202, the same bytes for every address
    end
    Q->>W: send_password_reset(id)
    W->>DB: one transaction: the user's row FOR NO KEY UPDATE; gone, or no usable password: stop, INFO with no address
    W->>DB: upsert password_resets: sha256 of a new token, expires in 30 minutes
    W->>R: core.mail.send(the account's address, the link #token=..., password_reset)
    alt unavailable, limited or a temporary refusal
        Note over W: retried after 30, 60, 120 s, each attempt a new token; then the row is deleted, WARNING with the user id
    end
    Person->>V: POST /password-reset/confirm, token, password (per-address throttle, fail closed)
    V->>P: confirm(token, password)
    P->>DB: a live row by hash (expiry on the database's clock), else 400 on token
    P->>P: sign-up's password rules with that account's email, else 400 on password
    P->>DB: one transaction: the user's row FOR NO KEY UPDATE, DELETE password_resets WHERE hash, user, unexpired RETURNING (none: 400), the new hash, UPDATE sessions SET revoked_at, INSERT password_reset event
    P->>Q: after commit: send_password_notice(user id)
    P-->>Person: 204
```

Every access token of the account fails at its next request (the session check)
and every refresh token at its claim. A login that checked the old password just
before the reset committed reads the stored hash again under the person's lock and
answers 401 instead of opening a session.

### Confirming the password: `POST /reauth`

The token is checked as on every request. The session's counter,
`rl:reauth:<sid>:<minute>`, is incremented (429 over 10); `check_password` runs
argon2 against the caller's hash; a wrong one writes a `reauth_failed` event, is
403 `invalid_password` and keeps its count; a right one gives it back. Wrong
passwords at `/login` are counted elsewhere, per email, so they cannot block it.
Then one transaction: `UPDATE sessions SET last_used_at = now` while the
session is still open (else 401: it ended meanwhile), and `INSERT` the `reauth`
event. The answer is an access token of the same session with the login's
`auth_time`, `reauth_time` now and `via: password`. The refresh token is untouched,
and its next refresh carries no `reauth_time`.

### Check now: `POST /t/<slug>/monitors/<id>/check/`

```mermaid
sequenceDiagram
    actor Operator
    participant V as views.MonitorCheckView
    participant S as services
    participant P as checks.probe
    participant J as verdict
    participant T as Target
    participant DB as Postgres

    Operator->>V: POST /t/acme/monitors/5/check/ with a token
    V->>S: get_monitor(5, the caller)
    S->>DB: SELECT monitor WHERE id = 5, in org_17
    Note over V,S: no such id: MonitorNotFound, mapped to 404
    V->>S: check_monitor_now(caller, monitor)
    S->>S: require(caller, CHECK_MONITOR, its team): 403 otherwise
    S->>DB: pg_try_advisory_lock: the organization's place, then one of WEB_CONCURRENCY - 1
    Note over S,DB: none free: 429, limit checks_now_at_once
    S->>P: probe(monitor)
    P->>P: outbound.judged_request: ssrf.safe_address resolves the host once, judges every address
    alt an address is internal and the host is not allow-listed
        Note over P: blocked, nothing is sent
    else safe
        P->>T: GET to that address, Host header = the name, no redirects
        T-->>P: response, or timeout, refused
    end
    P-->>S: an Observation, never an exception
    S->>J: judge(observation, monitor, its threshold)
    J-->>S: up, degraded or down, and the cause
    S->>DB: pg_advisory_unlock, both
    Note over S: one log line, check_now. Nothing is written
    S->>DB: SELECT the monitor again, then its open incidents
    Note over S,DB: deleted meanwhile: 404
    S-->>V: CheckNowResult
    V-->>Operator: 200 with the result, recorded false,<br/>and the monitor's state, open_incidents, next_check_at
```

A diagnostic ([ADR 0002](docs/adr/0002-layering.md), amended 2026-12-25): the
result goes to the caller only, and no monitor, check, incident, alert or figure
changes. The answer is 200 whatever the target did: a target that is down is the
result, not an error in Pulse.

### Scheduled check

```mermaid
sequenceDiagram
    participant B as beat
    participant R0 as Redis db 0, queues
    participant S as scheduler
    participant W as worker
    participant DB as Postgres
    participant R1 as Redis db 1, locks
    participant T as Target

    loop every 10 s
        B->>R0: enqueue_due_checks on queue scheduler, expires after 10 s
    end
    R0->>S: enqueue_due_checks, in public
    S->>DB: SELECT the organizations
    loop each organization
        S->>DB: SET search_path to its schema, BEGIN, lock_timeout 1 s
        Note over S,DB: a lock not obtained in 1 s: this organization fails, logged, and the loop goes on
        S->>DB: SELECT id, interval_s WHERE next_check_at has passed FOR UPDATE SKIP LOCKED
        S->>DB: UPDATE next_check_at = now + interval_s for those rows
        S->>DB: COMMIT
        Note over S,DB: claimed. No other caller gets these monitors before their next slot
        loop each claimed monitor
            S->>R0: run_check(monitor_id) on the default queue, the schema in a header, expires after interval_s
        end
    end
    R0->>W: run_check(monitor_id), in the header's schema
    W->>R1: SET lock:schema:monitor:id token NX EX 90
    alt key already there
        Note over W: another worker is checking this monitor, skip
    else lock taken
        W->>DB: SELECT monitor
        W->>DB: SELECT clock_timestamp(): checked_at, before the probe
        W->>T: probe: resolve and judge the host, then request that address
        T-->>W: result, or blocked without a request
        W->>W: verdict.judge: up, degraded or down, and the cause
        W->>DB: SELECT the monitor's window and interval again,<br/>with each kind's open incident and the end of its latest one
        Note over W: verdict.during_maintenance: in a window, and no availability<br/>incident open since before it, the check is marked
        W->>DB: INSERT check with its outcome and mark,<br/>UPDATE last_checked_at = GREATEST(it, checked_at)
        alt in a window, and no incident of either kind open since before it
            Note over W: nothing opens or resolves
        else otherwise
            W->>DB: SELECT the window's checks (30, fewer on a slow monitor)
            Note over W: once per kind (latency: with a threshold or one open, down checks left out).<br/>One open: incidents.decide, on the passes it was opened with.<br/>None open: incidents.opening, on the checks since the previous one ended<br/>and since the newest marked one: outage, repeat, intermittent or nothing
            opt an incident opens
                W->>DB: BEGIN, INSERT incident with its evidence, alert, notification, a delivery per destination, COMMIT
                W->>R0: after commit, queue send_delivery(delivery_id) for each
            end
        end
        W->>R1: delete the key if it still holds our token
    end
```

The probe and the verdict are the ones "check now" uses (`services._probe_and_judge`);
only this path records the result.
Ids repeat across organizations, so the lock key carries the schema.
Task arguments are ids, never objects: they cross Redis as JSON and the row is
loaded fresh when the task runs. Celery kills a `run_check` after 75 s, so a lock
(90 s) cannot expire under a check that is still running.

### Alert delivery

```mermaid
sequenceDiagram
    participant S as incident_rules
    participant A as alerting
    participant N as notifications.services
    participant DB as Postgres
    participant R as Redis
    participant D as deliveries running send_delivery
    participant C as a destination (catcher)

    S->>DB: BEGIN
    S->>DB: INSERT or UPDATE incident
    S->>A: queue_alert(incident, kind)
    A->>DB: INSERT alert
    Note over A,DB: a duplicate hits uq_alert_incident_kind: nothing more is made
    A->>DB: read the monitor's team, for the body
    A->>DB: opened: read the routes and the monitor's tags, match (monitors.routing)
    A->>N: notify (opened: the matched destinations, none is logged) or notify_ending (those told the opening)
    N->>DB: INSERT notification, a pending delivery per destination
    A->>DB: UPDATE alert SET notification_id
    S->>DB: COMMIT
    N->>R: after commit, in the alert's schema: send_delivery(delivery_id) for each
    R->>D: send_delivery(delivery_id), in the header's schema
    D->>DB: claim: lease, attempt row (ADR 0054)
    Note over D: render the message from the incident as it is now
    D->>C: POST, signed, webhook-id = delivery_id
    D->>DB: record the attempt: sent, retried later or failed
```

Delivery is at least once: every attempt of one delivery carries the same
`webhook-id`, and receivers drop repeats by it (README, _Alerts_, _Receiving alerts: dropping repeats_). The
claim, the lease, the retries and the order per destination are ADR 0054's and
the state machine "Delivery (ADR 0054)" below. `orgs.tenancy.on_commit` notes the schema the alert
was written in and queues from there once the transaction commits, whichever
schema the connection is in by then, so the message names it. The payload, read
from the organization's row when the alert is made, is stored once; each attempt
words the message again from the incident.

A delivery whose message is lost (the broker down at the commit, Redis emptied, a
worker killed mid-attempt) is found by the sweep (ADR 0062):

```mermaid
sequenceDiagram
    participant B as beat
    participant R as Redis db 0, queues
    participant D as deliveries
    participant DB as Postgres

    loop every 60 s
        B->>R: sweep_deliveries on queue deliveries, expires after 60 s
    end
    R->>D: sweep_deliveries, in public
    loop each organization
        D->>DB: SELECT clock_timestamp()
        D->>DB: SELECT pending deliveries 2 minutes past due, waiting for no earlier one (at most 1000)
        D->>DB: SELECT sending deliveries whose lease ran out (at most 1000)
        D->>R: send_delivery(delivery_id) for each, the schema in a header
    end
    R->>D: send_delivery(delivery_id): the claim sends, takes over, skips or expires it
```

This part of the task takes no lock and writes no row; deciding fallbacks, below, comes
after it, for its first 30 seconds, and the next sweep goes on after the last organization
that began a turn. A message for a delivery that was only slow finds it in flight, ended or not due, and does nothing. A claim refused for
pacing or a busy lock sets the delivery's `next_attempt_at` to its own time, its
message coming again in 2 s, so the sweep never queues a second one beside it.

An opening that reached none of its destinations goes to its fallback ones, once
(ADR 0070):

```mermaid
sequenceDiagram
    participant D as deliveries running send_delivery, or the sweep
    participant F as notifications.fallback
    participant M as monitors.routes, through notifications.router
    participant DB as Postgres
    participant R as Redis

    D->>F: after an attempt or a claim that sent nothing (committed), or every minute
    F->>DB: SELECT: none sent, and none still tried or the first try 5 minutes old?
    F->>DB: BEGIN
    F->>M: fallback_for(notification)
    M->>DB: SELECT the open incident FOR NO KEY UPDATE SKIP LOCKED
    Note over M,DB: ended, or held: nothing now
    M->>DB: SELECT the backups kept with its alert
    M->>DB: SELECT which of their routes still stand, which destinations are usable
    F->>DB: UPDATE notification SET fallback_at, fallback_reason, if all of it still holds
    Note over F,DB: no row: decided by another
    F->>DB: INSERT a delivery, fallback true, per destination
    F->>DB: COMMIT
    F->>R: after commit: send_delivery(delivery_id) for each
```

The incident's lock makes a recovery wait, and then tell the fallback destinations too.

A failed or expired delivery sent again by hand (ADR 0063):

```mermaid
sequenceDiagram
    participant O as an owner or admin
    participant V as DeliveryRetryView
    participant S as resend.retry_delivery
    participant DB as Postgres
    participant R as Redis
    participant D as deliveries

    O->>V: POST /t/<slug>/deliveries/<id>/retry/
    V->>S: retry_delivery(actor, id)
    S->>DB: read the delivery, its destination, its order: refuse 404 or 409
    S->>R: count manual_retries_per_hour (key with the schema): 429, or 503 without Redis
    S->>DB: BEGIN; the destination FOR SHARE, its order's deliveries FOR NO KEY UPDATE by id
    S->>DB: SELECT content_purged_at of its notification; the same checks again
    S->>DB: UPDATE the delivery to pending, a new cycle (status failed or expired)
    S->>DB: re-arm a failed or expired ending, or INSERT the ending owed
    S->>DB: INSERT delivery.retried (the person's; the system's for the ending); COMMIT
    S->>R: after commit: send_delivery(id)
    S-->>O: 202 {"id", "status": "pending"}
    R->>D: send_delivery(id): claim, attempt, record; ending it queues the ending
```

Deleting a monitor writes in the same way, in its own transaction: it locks the
monitor, closes its open incidents (`monitor_deleted`), skips the monitor's
`opened` deliveries not yet attempted (`monitor_deleted`), and inserts a `closed`
alert through `queue_alert` for each closed incident; its deliveries go to each
destination told the opening, queued after the commit like any alert (ADRs 0048,
0054).

### Status page: `GET /t/<slug>/status`

```mermaid
sequenceDiagram
    actor Visitor
    participant V as views.StatusPageView
    participant P as status_page
    participant C as Redis db 1, cache
    participant DB as Postgres
    participant S as services

    Visitor->>V: GET /t/acme/status, in org_17
    V->>P: get_status_page()
    P->>C: GET org_17::1:status:page:<release>
    alt hit
        C-->>P: the page
    else miss
        P->>DB: checks and p95 per public monitor over 90 days
        P->>DB: the time their checks stand for, per day: uptime, coverage, maintenance
        P->>DB: their open incidents
        P->>DB: their latest 3 incidents each
        P->>DB: public monitors, with last_checked_at and interval_s
        Note over P: each one's state from state.state_of(monitor, its open kinds, now)
        P->>C: SET org_17::1:status:page:<release>, expires in 15 s
    end
    P-->>V: page
    V-->>Visitor: 200, or 304 for a matching If-None-Match,<br/>with Access-Control-Allow-Origin: *

    Note over S,C: meanwhile, an incident opens or resolves,<br/>or a public monitor is created, changed, made private or deleted
    S->>DB: BEGIN, write, COMMIT
    S->>C: after commit, DEL org_17::1:status:page:<release>,<br/>and the previous release's key
    Note over Visitor,C: the next request is a miss and shows the change
```

The page is the one place the monitors of every member of an organization are
read together, and only those with `is_public` set. The cache key starts with the
schema, so each organization has its own page and its own invalidation.

Every answer of the status API carries the same CORS headers, whatever the
`Origin` (`StatusPageView.finalize_response`): `Access-Control-Allow-Origin: *`
and `Access-Control-Expose-Headers: ETag`, never credentials. They read nothing,
so a cached page still costs no query, and since they never vary there is no
`Vary: Origin`. `OPTIONS` is the browser's preflight, a 204. No other view sends
CORS headers ([ADR 0027](docs/adr/0027-cors-for-the-status-api.md)).

### A change checked against the caller's role (ADRs 0035 and 0036)

Every member reads every monitor of the organization (ADR 0036), and every
service that changes a monitor checks its own action before writing. Erin leads
ERP, and monitor 41 is one of ERP's.

```mermaid
sequenceDiagram
    actor Erin as Erin, lead of ERP
    participant MW as orgs.TenantMiddleware
    participant A as JWTAuthentication and IsMember
    participant V as MonitorDetailView.patch
    participant S as monitors.services
    participant P as orgs.policy
    participant DB as Postgres

    Erin->>MW: PATCH /t/acme/monitors/41/ with is_public true
    MW->>A: the connection is in org_17
    A->>DB: user, active membership and open session, one query as today
    A->>V: request.auth.membership, organization role member
    V->>S: get_monitor(41, actor), the actor from current_actor(request)
    S->>DB: monitor 41 with its team, contact and latest check, one query
    S-->>V: monitor 41
    Note over V: the body validated: 400 before any 403
    V->>S: update_monitor(actor, monitor, is_public true)
    S->>DB: in a transaction: monitor 41's team, name and is_public again, its row locked (FOR NO KEY UPDATE)
    S->>P: require(actor, CHANGE_MONITOR, team 3)
    P->>DB: the team roles of membership 12, one query, the first time only
    alt none of the caller's roles allows it
        P-->>V: RoleNotAllowed, through the service
        V-->>Erin: 403 role_not_allowed, from core/exception_handler.py
    else lead of team 3
        P-->>S: allowed
        S->>P: require(actor, PUBLISH_MONITOR, team 3), roles already read
        S->>DB: UPDATE with public_since now, commit, then drop the cached status page
        V-->>Erin: 200 with the monitor
    end
```

A read (`GET /t/acme/monitors/41/`) stops after the monitor's query: no role is
read, and it costs no more queries than today. Every read goes through
`_monitors(caller)`, where a per-team "members only" switch would add its
filter if it is ever built. Owners and admins never need
their team roles; the organization table already allows them everything a team
role could.

### A request with an API key (ADRs 0016 and 0039)

A script sends an organization `member` key of Acme. The authentication classes
are asked in order: the key's class answers only for `Bearer pulse_key_...`, so
every other token goes to the JWT class as before.

```mermaid
sequenceDiagram
    actor Script as A dashboard script
    participant MW as orgs.TenantMiddleware
    participant K as APIKeyAuthentication
    participant RL as ratelimit cache (Redis)
    participant DB as Postgres
    participant P as IsMember, Allows and orgs.policy
    participant V as MonitorListView.get

    Script->>MW: GET /t/acme/monitors/ with Bearer pulse_key_...
    MW->>K: the connection is in org_17
    alt not under /t/{slug}/, not one key, not ASCII, or a bad checksum
        K-->>Script: 401 as a bad token, no query, nothing counted
    end
    K->>RL: peek badkey:{address}, nothing added
    alt 10 failures from this address this minute
        K-->>Script: 429 with Retry-After, no query
    end
    K->>DB: the usable key by its sha256 (not revoked, not expired)
    alt none
        K->>RL: count one failure under badkey:{address}
        K-->>Script: 401 as a bad token
    end
    K->>DB: the active organization of this schema, read now
    opt the key's last_used_at is a minute old or more (read with the lookup)
        K->>DB: UPDATE last_used_at
    end
    Note over K: the key's id and prefix on every log line of the request
    K->>RL: count apikey:{org id}:{key id} against 120
    K->>RL: then org:{org id} against 600
    alt over either
        K-->>Script: 429 with Retry-After and the limit's name in limit
    end
    K->>P: request.auth: the key and its organization
    P->>P: IsMember: the key's organization is this schema's, else 404
    P->>P: Actor.of_key, KEY_NEVER first (403 key_not_allowed), then the role table
    P->>V: allowed: the view, as for a person with the same roles
    V-->>Script: 200 with the monitors
```

A key costs two statements before the view: the lookup, which also says whether
`last_used_at` is due, and the organization. Once a minute a third, the `UPDATE`
of `last_used_at`. A refused key
answers exactly as a bad token does, status, body and `WWW-Authenticate`, so an
unknown, a revoked and an expired key cannot be told apart. A key from another
organization is unknown here: keys live in their organization's schema. A usable
key is counted when it is authenticated, before permissions, so its refused
requests count too and its 429 comes before any other answer.

### Joining with an invite (ADRs 0040, 0050)

Alice, owner of Acme, invites Dan; Dan has no account, so he signs up with the
token. Erin, who has an account, would `POST /invites/accept` with it instead,
logged in: the same `claim` and `join`, without the account's creation.

```mermaid
sequenceDiagram
    actor Alice as Alice, owner of Acme
    actor Dan
    participant V as orgs and accounts views
    participant AS as accounts.services
    participant I as orgs.invites
    participant M as orgs.members
    participant T as orgs.invite_mail, in the worker
    participant DB as Postgres

    Alice->>V: POST /t/acme/invites/ email dan, role member
    Note over V: RoleAllows(INVITE_MEMBER): the role alone, then the body validated
    V->>I: create_invite(caller, email, role, recent_password, factor)
    I->>DB: SELECT organization FOR UPDATE
    I->>M: require_again: the caller's membership read again, INVITE_MEMBER (INVITE_ADMIN for an admin) checked, then the second factor of an owner or admin
    I->>DB: is the email an active member here? no: INSERT the invite with the token's sha256
    alt mail off
        V-->>Alice: 201 with the token, once, Cache-Control no-store
        Alice-->>Dan: the token, by chat
    else mail on
        I->>DB: no hash yet, mail_round 1, queued; the task queued in acme after the commit
        V-->>Alice: 201, token null, mail_status queued
        T->>DB: organization FOR UPDATE, the invite FOR UPDATE if pending and still round 1: the new token's sha256
        T-->>Dan: the link with the token after #, through core.mail
        T->>DB: sent (or refused, or not_sent after the retries, the hash cleared) where the round is still 1
    end
    Dan->>V: POST /signup email, password, invite_token
    V->>AS: signup_by_invite(email, password, token)
    AS->>I: claim(token, email), in a transaction
    I->>DB: the invite's organization by the token's hash, then that organization FOR UPDATE
    I->>DB: the invite again FOR UPDATE, pending only, and its email compared
    alt unknown, used, revoked, expired or for another email
        V-->>Dan: 400 invite_token not valid, the same bytes for each
    else pending, for this email
        AS->>DB: INSERT the account
        AS->>I: join: INSERT the membership with the invite's role and invited_by, UPDATE the invite used
        V-->>Dan: 201 with the account and Acme, role member, in no team
    end
```

A second use of the token waits for the organization's lock, then finds the
invite used: the 400. A resend (ADR 0050) takes the same lock, clears the hash and
moves the round on, so the token mailed before stops working at once and a task of
the earlier round does nothing. A demotion takes the same lock before it revokes the demoted
admin's pending invites, so it never interleaves with a join.

### An organization the operator creates (ADR 0049)

acksession signs Globex. The operator creates it with no member and hands the
printed token to Carol, who signs up with it and becomes the owner. Had she an
account, she would `POST /invites/accept` with it instead.

```mermaid
sequenceDiagram
    actor Op as Operator
    actor Carol
    participant C as create_organization command
    participant O as orgs.onboarding
    participant V as accounts views
    participant I as orgs.invites
    participant DB as Postgres

    Op->>C: make create-organization SLUG=globex NAME=Globex OWNER=carol
    C->>O: create_with_owner_invite: name, slug and email checked before any SQL
    O->>DB: one transaction: the row, the schema cloned from the template
    O->>DB: INSERT the owner invite, made by no one, 7 days
    O->>DB: audit entries by system in globex's schema; operator events organization.created, owner_invite.issued
    C-->>Op: the public id, then the token alone on the last line
    Op-->>Carol: the token
    Carol->>V: POST /signup email, password, invite_token
    V->>I: claim, as for any invite: the organization FOR UPDATE, then the invite
    I->>DB: INSERT the account and the owner membership, the invite used
    V-->>Carol: 201, globex, role owner
```

Before Carol joins, `make resend-owner-invite` revokes the invitation and issues a
new one, and `make drop-unclaimed-organization` drops the schema and the row; both
take the organization's row lock first, so an acceptance at the same moment either
goes first and makes them refuse, or waits and finds its token no longer works.

### Transfer of ownership (ADR 0040)

Alice, owner of Acme, hands it to Bob, an admin. One transaction, its locks in the
order every change to people takes them: the organization's row, invites, then
memberships by ascending id.

```mermaid
sequenceDiagram
    actor Alice as Alice, owner of Acme
    participant V as OwnershipView.post
    participant M as orgs.members
    participant DB as Postgres

    Alice->>V: POST /t/acme/ownership/ membership_id bob
    Note over V: Allows(TRANSFER_OWNERSHIP): 403 role_not_allowed, then mfa_enrollment_required or mfa_required, then RecentPassword: 403 reauth_required, then the body: 400
    V->>M: transfer_ownership(caller, bob)
    M->>DB: SELECT organization FOR UPDATE
    M->>M: require_again: Alice's membership read again, TRANSFER_OWNERSHIP checked: 403 if she is no longer the owner
    M->>DB: UPDATE invites SET revoked_at: Alice's pending admin invites
    M->>DB: SELECT Alice's and Bob's memberships FOR UPDATE, by id
    alt Bob is not another active admin of Acme
        V-->>Alice: 400 membership_id, one message for every case; the transaction rolls back
    else
        M->>DB: UPDATE Alice to admin, then UPDATE Bob to owner
        M->>M: log_change ownership_transferred, with the number of invites revoked
        V-->>Alice: 200 with Bob's member entry, role owner
    end
```

Demoting first keeps `uq_membership_one_owner`, checked at each statement, from
ever seeing two owners; the single transaction keeps it from seeing none. A second
transfer by Alice waits for the organization's row, then reads her as an admin:
403. An admin invite of hers accepted meanwhile waits for the same row and finds
it revoked: the one 400 of a token that does not work. Her memberships are locked
too because an account deleted from the shell empties `user_id` without the
organization's lock.

### Deleting and restoring an organization (ADR 0061)

Alice, owner of Acme, deletes it, then restores it within its grace period. Each
is one transaction that takes the organization's row first.

```mermaid
sequenceDiagram
    actor Alice as Alice, owner of Acme
    participant V as OrganizationView.delete / RestoreOrganizationView.post
    participant S as orgs.services
    participant DB as Postgres
    participant R as Redis

    Alice->>V: DELETE /t/acme/
    Note over V: Allows(DELETE_ORGANIZATION): 403 key_not_allowed or role_not_allowed, then the factor's 403, then RecentPassword: 403 reauth_required
    V->>S: delete_organization(caller)
    S->>DB: SET CONSTRAINTS fk_organization_deleted_by IMMEDIATE
    S->>DB: SELECT organization FOR UPDATE: already deleted, 404
    S->>S: require_again: 403 if Alice is no longer the owner
    S->>DB: UPDATE organizations SET deleted_at, purge_after (database clock + PULSE_GRACE_DAYS), deleted_by_id, delete_reason
    S->>DB: INSERT audit_events (in org_<id>), INSERT operator_events (public)
    S-->>R: after commit: status page marker, previous release's page dropped
    V-->>Alice: 202 organization_id, slug, name, deleted_at, purge_after
    Alice->>V: POST /me/organizations/acme/restore
    V->>S: restore_organization(user, "acme", factor, recent_password)
    S->>DB: SELECT organization FOR UPDATE WHERE deleted and purge_after > clock_timestamp()
    S->>DB: SELECT Alice's active membership there
    Note over S: no such row, or a role DELETE_ORGANIZATION refuses: 404, as an unknown slug; then the factor's 403, then reauth_required
    S->>DB: UPDATE organizations SET the four columns to null
    S->>DB: UPDATE notifications SET fallback_at: the undecided openings of open incidents (ADR 0070)
    S->>DB: UPDATE deliveries pending, or sending past their lease: skipped, organization_was_deleted (in org_<id>, by id)
    S->>DB: INSERT audit_events, INSERT operator_events
    S-->>R: after commit: both status page keys dropped
    V-->>Alice: 200 her membership: organization_id, slug, name, role
```

A second deletion waits for the row and finds it deleted: 404. A restore that
reads the row while a deletion is still uncommitted finds it active: 404, and the
deletion commits. A deletion whose request passed routing before a restore
began waits for the row, finds it active, and deletes it again. A transfer of
ownership committed first leaves Alice an admin: her deletion is 403.

### A monitor's contact (ADRs 0035 and 0036)

`PUT` and `DELETE /t/<slug>/monitors/<id>/contact/` lock the monitor's row `FOR NO
KEY UPDATE` and read its team and contact again under the lock, so the role is
checked on the team the monitor is in now and the previous contact logged is the
one replaced. Only `contact_id` is written. The new contact is looked up after the
role's 403 (`require_active_member`, or `active_member_with_email` by email); the
contact themselves may clear it without `SET_CONTACT`. No organization lock is
taken: removing that person from the organization ("Remove, leave, rejoin,
deactivate") will take its locks before the monitor's row.

### A team's people (ADRs 0034 and 0035)

Erin leads ERP (team 3) and adds Dan, an active member of Acme in no team, by his
email. Changing a role and taking someone out follow the same steps, with the
person's place locked after the team's row and before the action is checked
again; a change always needs `SET_TEAM_LEAD`, a removal the action of the role
the person holds there, and leaving none.

```mermaid
sequenceDiagram
    actor Erin as Erin, lead of ERP
    participant V as TeamMemberListView.post
    participant S as teams.services
    participant P as orgs.policy
    participant M as orgs.members
    participant DB as Postgres

    Erin->>V: POST /t/acme/teams/3/members/ email dan, role member
    V->>S: team_by_id(3): 404 if it is not there
    Note over V: the body validated: 400 for the email's form or the role
    V->>S: add_team_member(caller, team 3, email, member)
    S->>P: require(actor, ADD_TEAM_MEMBER, team 3): 403 before any lock
    S->>M: lock_organization: SELECT organization FOR UPDATE
    S->>M: read_again: the caller's membership, active
    S->>DB: SELECT team 3 FOR NO KEY UPDATE: 404 if deleted meanwhile
    S->>P: require again on what was read under the locks
    P->>DB: Erin's team roles, read again
    S->>M: active_member_with_email(dan), in acme's schema: 400 if no active member has it
    S->>DB: INSERT team_members in a savepoint: uq_team_member is the 409
    S->>M: log_change team_member_added, with team_id and membership_id
    V-->>Erin: 201 with the roster entry
```

A second add of Dan waits for the organization's row, then hits `uq_team_member`:
409. Erin made a member by an admin while her add waits is refused once the
locks are held: 403. Removal from the organization ("Remove, leave, rejoin,
deactivate") will take the organization's row first too, so it never interleaves
with an add. Leaving needs no action: the caller's own place.

### A change and its audit entry (ADR 0044)

Carol, a lead of the ERP team in Acme, moves the end of a monitor's maintenance
window. The entry is written by the service, in the change's transaction: both
commit, or neither.

```mermaid
sequenceDiagram
    actor Carol as Carol, lead of ERP in Acme
    participant V as MonitorDetailView.patch
    participant S as monitors.services
    participant A as audit.record
    participant DB as Postgres, schema of Acme

    Carol->>V: PATCH /t/acme/monitors/4/ maintenance_until
    V->>S: update_monitor(actor, monitor, changes)
    S->>DB: BEGIN; SELECT the monitor's fields FOR NO KEY UPDATE
    Note over S: require(actor, CHANGE_MONITOR, team): 403; the limits: 400. Refusals write nothing
    S->>DB: UPDATE monitors SET maintenance_until, maintenance_started_at
    S->>A: record(actor, monitor.updated, Target.monitor, before (read under the lock), after)
    A->>DB: SELECT the user's id and email of Carol's membership
    A->>DB: INSERT INTO audit_events (only the fields that changed)
    S->>DB: COMMIT
    V-->>Carol: 200, the monitor as GET shows it
```

The "before" is read under the row lock, so a second PATCH waiting on it records
what the first left. A change that changes nothing writes no entry. A service that
runs in `public` (signup, signup with an invite, accepting an invite) enters the
organization's schema with `orgs.tenancy.in_schema` to record. An API key is
recorded as `key:<prefix>` with no read of a person; Pulse itself (invites revoked
by a demotion) as `system`. `record()` outside a transaction, or in `public`, raises
at once: a programming error.

### A check judged (ADRs 0037 and 0038)

The probe only observes; `verdict.judge`, a pure function, decides, and the
outcome of a scheduled check is stored with it. Check now goes through the same
two steps (`services._probe_and_judge`) and stores nothing.

```mermaid
flowchart TD
    A["Observation: status code, latency,<br/>transport error, assertions held?"] --> C{"An answer read,<br/>within timeout_s?"}
    C -- "no: timeout, dns, refused, blocked, tls, error" --> DOWN["down"]
    C -- yes --> X{"code from<br/>600 to 999?"}
    X -- yes --> DOWN
    X -- no --> D{"assertions set?"}
    D -- yes --> E{"every key holds?"}
    E -- no --> DOWN
    D -- no --> F{"code listed, or<br/>its class listed?"}
    F -- no --> DOWN
    E -- yes --> S{"slower than<br/>its threshold?"}
    F -- yes --> S
    S -- "yes" --> DEGRADED["degraded"]
    S -- "no, or no threshold" --> UP["up"]
```

An answer that came after `timeout_s` is `down` with `timeout`, its status code
kept. A code passes when it is in the monitor's `expected_status_codes`, or its
class (`f"{code // 100}xx"`) is in `expected_status_classes`. An answer that
passed is `degraded` when its `latency_ms` is above the threshold that
`thresholds.degraded_latency` resolves: the monitor's `degraded_latency_ms`, else
its team's.

### A run of slow answers (ADR 0038)

The threshold is the monitor's `degraded_latency_ms`, else its team's; with
neither, no check is `degraded`. Three slow answers in a row from a monitor of
ERP, whose team default is 800 ms:

```mermaid
sequenceDiagram
    participant R0 as Redis db 0, queue
    participant W as worker
    participant T as Target
    participant DB as Postgres, org_17
    participant R1 as Redis db 1

    R0->>W: run_check(41), in the header's schema
    W->>DB: SELECT monitor 41 joined with its team
    W->>T: GET to the judged address
    T-->>W: 200 after 1,200 ms
    Note over W: judge: 200 is in 2xx, as expected. Threshold 800 ms from the team, 1,200 ms is above it: degraded
    W->>DB: SELECT its maintenance window again, with the open incidents of both kinds: none
    W->>DB: INSERT check, outcome degraded, then UPDATE last_checked_at
    W->>DB: SELECT the window's checks: up, ..., up, degraded, degraded, degraded
    Note over W: availability: none is down, nothing opens. Latency: no down check to leave out, three slow in a row: an outage opens
    W->>DB: one transaction: INSERT incident, kind latency, ends after 2 passes, INSERT alert opened
    W->>R1: after commit, drop the cached status page
    W->>R0: after commit, send_delivery(delivery id) per destination
```

Two queries to judge incidents, as before latency existed: one query finds the
open incidents of both kinds with the window, and one read of the last checks
serves both rules. The webhook its delivery sends carries
`incident_kind: latency` and the cause "3 checks in a row slower than 800 ms
(team default)". The status page now shows this monitor `degraded`; two fast
answers in a row resolve the incident. Slow answers scattered among fast ones open
one too, at 9 of the last 30, and it takes ten fast ones to end.

### The hourly roll-up and the daily figures (ADR 0055)

At ten past every hour, in each organization, in one transaction that waits at
most 1 s for a lock:

```mermaid
sequenceDiagram
    participant B as beat
    participant W as worker
    participant DB as Postgres, org_17

    B->>W: roll_up_checks, from public
    W->>DB: BEGIN; lock_timeout 1 s
    W->>DB: INSERT INTO check_hours, every settled hour not summed up yet: counts, and the time its checks stand for
    Note over W,DB: after a rollback, again from the first hour v0.2.0 summed up that still has its checks
    W->>DB: UPSERT check_hours, the time of the other rows v0.2.0 wrote, estimated and marked (the oldest 31 days)
    W->>DB: newest check_days.day, then the oldest monitor alive since
    W->>DB: INSERT INTO check_days, the next complete days (31 at most, none with an hour left to estimate), ON CONFLICT DO NOTHING
    W->>DB: DELETE checks kept long enough and not needed by the next run, check_hours past 91 days
    W->>DB: DELETE check_days, ended team and interval periods, folded hours, incident summaries, purged monitors and target versions no day kept needs, past PULSE_DAILY_ROLLUP_DAYS
    W->>DB: COMMIT
    loop batches of 50,000 interval periods, for 20 s at most; the next run goes on
        W->>DB: DELETE the periods inside an hour summed up, their sums INTO folded_hours (one statement)
    end
    Note over W: one log line: hours and days summed up, checks, hours and days deleted
```

A day's row comes from one statement (`monitors/daily.py`): each hour the monitor
was monitored in, its time from the same SQL as the uptime endpoint's
(`uptime.time_statement`), given to the team the monitor was in when the hour began,
with the counts of `check_hours` before the roll-up's end and of raw checks after.
The report runs the same statement for the days not stored yet, so a day reads the
same before and after it is stored. A lock not granted skips the whole run; the
next one catches up.

### The purge (ADR 0059)

At 03:30 UTC, in each organization, for each deleted monitor past `purge_after`
(oldest first), in a transaction of its own:

```mermaid
sequenceDiagram
    participant B as beat
    participant W as worker
    participant DB as Postgres, org_17

    B->>W: purge_deleted, from public
    W->>DB: deleted monitors past purge_after (clock_timestamp())
    loop each monitor
        W->>DB: BEGIN; the monitor FOR UPDATE SKIP LOCKED, still past purge_after
        W->>DB: the routes naming it, then its notifications' deliveries, FOR NO KEY UPDATE, in id order
        Note over W: waits (nothing changed) if its last day is not in check_days or a delivery is sending under a lease that holds
        W->>DB: pending and abandoned deliveries end skipped (monitor_deleted), open attempts lease_lost
        W->>DB: INSERT incident_summaries from its incidents, INSERT purged_monitors, close its team period
        W->>DB: DELETE alerts, incidents, checks, check_hours, its own routes
        W->>DB: other routes naming it: monitor_id NULL, disabled (target_purged); DELETE the monitor
        W->>DB: UPDATE notifications (payload {}, content_purged_at), deliveries (last_error), attempts (error, target_shown)
        W->>DB: INSERT audit_events monitor.purged (system); COMMIT
    end
    W->>DB: deleted destinations past purge_after, but emptied ones a delivery or a route names
    loop each destination
        W->>DB: BEGIN; the destination FOR UPDATE SKIP LOCKED, the routes to it, its deliveries, FOR NO KEY UPDATE, in id order
        Note over W: waits if one is sending under a lease that holds
        W->>DB: pending and abandoned deliveries end skipped (destination_deleted)
        W->>DB: UPDATE its deliveries (last_error), their attempts (error, target_shown); notifications untouched
        W->>DB: a person's routes to it deleted, others left as they are
        W->>DB: DELETE the destination when no delivery and no route names it, else empty it (purged_at)
        W->>DB: INSERT audit_events destination.purged (system); COMMIT
    end
    Note over W: one line per monitor purged or waiting, one summary; the task fails naming each monitor that failed
```

Before the tenant steps, from `public` (ADR 0059, Part 4):

```mermaid
sequenceDiagram
    participant W as worker
    participant DB as Postgres, public
    participant M as migrate_all, its lock connection

    W->>DB: deleted organizations past purge_after (clock_timestamp()), oldest first
    loop each organization
        W->>DB: BEGIN; its row FOR UPDATE SKIP LOCKED, still due; schema_name is org_<id>
        W->>DB: pg_try_advisory_xact_lock(ORGANIZATION_LOCK, id)
        Note over W,M: not granted while migrate_all holds it: left to the next night
        W->>DB: public holds no tenant table (else nothing is dropped)
        W->>DB: DROP SCHEMA org_<id> CASCADE (waits for every lock on its tables)
        W->>DB: DELETE its schema_releases row, invites, memberships
        W->>DB: UPDATE its row: cleared, purged_at, slug_held_until = greatest(held, now + PULSE_SLUG_REUSE_DAYS)
        W->>DB: INSERT operator_events organization.purged; COMMIT; its status page leaves the cache
    end
    W->>DB: UPDATE organizations SET slug NULL, slug_released_at WHERE the hold is over RETURNING public_id
```

A request or task still running in the dropped schema fails at its next statement
with "relation does not exist" (`public` holds no tenant table, `pulse.E042`): the
tenant middleware answers the unknown slug's 404, `OrganizationTask` stops without
a retry, each after reading in `public` that the organization is gone
(`orgs.lookup.gone_under`). `migrate_all` holds `pg_advisory_lock(ORGANIZATION_LOCK,
id)` on its lock connection while it migrates that schema, so no migration runs in
a schema dropped under it (it would create tenant tables in `public`). The drop of
an unclaimed organization goes through the same `orgs.purge.drop_schema`, its lock
and its checks; refused while `migrate_all` holds the lock. `make restore-tenant-undo`
takes the same lock and checks in the backup service's own SQL.

A restore needs `purge_after` later than the clock and the purge not later, both
under the monitor's row lock: at most one of them applies. A monitor someone holds
(a restore, a team deletion, another run) is skipped and taken by the next run.
`PULSE_PURGE_ENABLED=false` lists what would go and changes nothing. A
destination's purge strips its own deliveries and never a notification, which
other destinations share; the two steps leave the same rows in either order. A worker
reads its delivery once more right before the request (`deliveries.still_holds`):
a stripped notification, a deleted destination or a lease that passed sends
nothing.

## State machines

### Incident, per monitor and kind

```mermaid
stateDiagram-v2
    [*] --> NoIncident
    NoIncident --> Open: N failed in a row (outage, or repeat soon after the last one),<br/>K of the last W failed (intermittent), or opened by hand
    Open --> NoIncident: its last recovery_passes checks all passed
    NoIncident --> NoIncident: anything else
    Open --> Open: anything else
    Open --> Closed: monitor deleted
    Closed --> [*]
```

N is `PULSE_FAIL_THRESHOLD` (3), M is `PULSE_OK_THRESHOLD` (2). K of W is 9 of 30,
and fewer on a monitor slower than 5.6 hours (`incidents.rule_for`). What ends an
incident is stored when it opens, in `recovery_passes`, and never changes: M for an
`outage` or one opened by hand, 10 (3 on a daily monitor) for a `repeat` or an
`intermittent` one. A lost check counts neither way
([ADR 0004](docs/adr/0004-incident-detection.md), amended 2026-12-25). The state is
not a column: a monitor is in `Open` when it has an incident row with `resolved_at IS
NULL`. An incident ends once: resolving it is an UPDATE on `resolved_at IS NULL`
that writes `closed_reason = recovered` (ADR 0048). During a maintenance window
nothing opens, and only an incident opened before the window can resolve; one
opened by hand during it waits for its end. With no incident open, the machine
reads only the checks after the newest one run during maintenance, so after a
window it takes failures made after it (ADR 0037, ADR 0004's amendment of
2026-12-02).

`Closed` is an ended incident with `closed_reason = monitor_deleted`: its monitor
was deleted while it was open, in the deletion's transaction, `resolved_at` the
deletion time. It stays closed after a restore; the next failing checks open a new
incident (ADR 0048).

### The second kind, `latency` (ADR 0038)

The machine above is the `availability` kind: a failed check is a `down` one. A
second machine runs beside it on the same checks, for each monitor with a
slow-response threshold or an open latency incident:

```mermaid
stateDiagram-v2
    [*] --> NoIncident
    NoIncident --> Open: N degraded in a row, K of the last W, or opened by hand
    Open --> NoIncident: its last recovery_passes answers all up
    NoIncident --> NoIncident: anything else
    Open --> Open: anything else
    Open --> Closed: monitor deleted
    Closed --> [*]
```

An answer is a check that is not `down`: the latency rule reads the same
checks and leaves the `down` ones out, since the availability rule owns
them. With N at least M, as by default, N slow answers in a row open nothing while a
`down` check is among the last N. It opens only while a threshold is set; one whose
threshold is removed resolves after its `recovery_passes` new checks, all `up`. Both
kinds can be open at once, and neither opens, ends or makes a `repeat` of the other.
Maintenance acts on the latency kind as on availability above.

The state a public monitor shows on the status page:

| Open incidents                     | `state`    |
| ---------------------------------- | ---------- |
| an `availability` one              | `down`, and `stale` when no result is newer than the freshness limit |
| a `latency` one only               | `degraded`, with the latency incident's cause, on the public page too; `stale` as for `down` |
| none, during maintenance           | `maintenance` |
| none, no result newer than the freshness limit, or none at all | `unknown` |
| none                               | `up`       |

The freshness limit is the larger of 3 × `interval_s` and 180 s
(`monitors.state`, [ADR 0047](docs/adr/0047-truthful-status.md)). The monitor API
(`state`, `stale`) and the status API show the same state for the same monitor
and clock: both call `state.state_of`. `unknown` is a state, never an incident: it
opens, resolves and alerts nothing, so an incident left unchecked stays open and
`stale`. A check is dated when its probe starts, on the database clock, and
`last_checked_at` never moves back, so a result that finishes late never
overrides a newer one. Beside uptime, `coverage_percent` and `unobserved_minutes`
say how much of the monitored time the checks stand for (ADR 0065, part 2; not the
freshness rule, which is only about now): time nobody observed is counted apart,
never as up.

An open incident wins over maintenance: an outage that began before the window
is still an outage. Checks run during maintenance are stored with
`during_maintenance` and left out of uptime, with `maintenance_percent` next to
it on the page, except while an availability incident opened before the window
is open, for the same reason
([ADR 0037](docs/adr/0037-check-outcomes-and-expected-status.md)); a latency
incident does not change which checks are marked. The
page lists only the incidents opened since a monitor was last made public, so a cause typed
while it was private never appears ([ADR 0035](docs/adr/0035-roles-in-two-scopes.md)).

### Alert

An alert has no state of its own: it records the event once and names its
notification, whose deliveries carry the state, one per destination (below). An
`opened` delivery not yet attempted when its monitor is deleted is `skipped`
(`monitor_deleted`); the incident's `closed` goes to each destination its opening
was owed to. Endings (`resolved`, `closed`) are never skipped for the monitor's
deletion (ADRs 0048, 0054).

### Delivery (ADR 0054)

```mermaid
stateDiagram-v2
    [*] --> pending: notify, in the producer's transaction
    [*] --> skipped: an ending owed to a deleted or inactive destination
    pending --> sending: claimed (due, its order and pacing allow), an attempt row, a lease
    pending --> expired: claimed past PULSE_DELIVERY_MAX_AGE_HOURS, also when the sweep queues it
    pending --> skipped: destination deleted or switched off
    pending --> failed: hourly limit past its window
    sending --> sent: 2xx
    sending --> pending: temporary failure within the window, or the lease taken over
    sending --> failed: a final answer, a blocked address, unreadable credentials, or the window ended
    sending --> skipped: temporary failure, the destination deleted or switched off meanwhile
    failed --> pending: sent again by hand (POST .../retry/), a new cycle
    expired --> pending: sent again by hand, aged from then
    sent --> [*]
    failed --> [*]
    expired --> [*]
    skipped --> [*]
```

Only the worker holding the lease records, and only while its attempt is
unfinished; after a takeover its late result changes nothing. Ending a delivery
queues the next one of its order for the same destination.

### Monitor

```mermaid
stateDiagram-v2
    [*] --> live: POST /monitors/
    live --> deleted: DELETE, sets deleted_at and purge_after
    deleted --> live: POST restore/, before purge_after
    deleted --> [*]: purged the night after purge_after (ADR 0059)
```

A deleted monitor is left out of every read through `Monitor.objects`, its
`next_check_at` is set to 9999-12-31 so no release claims it, and its history
stays. Restore clears both columns and makes it due at once, under the lock of
the monitor row; a monitor that took its name meanwhile makes it 409, through the
same partial unique index. The incidents its deletion closed stay closed, and it
sets `restored_at`: the incident rules count only checks made since.

### Organization (ADR 0061)

```mermaid
stateDiagram-v2
    [*] --> active: created by the operator, or signup
    active --> deleted: sets deleted_at, purge_after, deleted_by_id, delete_reason
    deleted --> active: restored by its owner, before purge_after
    deleted --> purged: the night after purge_after: schema dropped, row kept (ADR 0059)
    purged --> released: the night after slug_held_until (PULSE_SLUG_REUSE_DAYS)
    released --> [*]
```

A deleted organization keeps its row, its schema and its memberships. It is left
out of `Organization.objects.active()`, so of routing, `lookup.serving` and every
loop over organizations (beat's tick, the roll-up, the key cleanup); each of its
tasks stops where it starts, whenever it was queued; `migrate_all` still migrates
it, and skips one whose schema is gone. It holds its slug. Every request under
its slug answers as an unknown slug, in every process, though each keeps the slug
cached: the membership join, an API key's `serving()`, the status page's marker
and the exception handler's rule for 401, 405 and 429 each tell it (ADR 0061,
Part 2). Its owner deletes it with `DELETE /t/<slug>/` and restores it with
`POST /me/organizations/<slug>/restore` (Part 3; the flow above).

A purged organization keeps its row only: id, public id, schema name, dates and
its slug until the release (ADR 0059, Parts 3 and 4); its schema, memberships and
invites are gone. A released row has no slug, and its ids are never given again.

## Decisions

The six that shape Pulse most, in short. Each links to its full record, and the
table after them lists every record.

### One Postgres schema per organization

- **Context.** Each customer is an organization, and one forgotten
  `WHERE organization_id = ...` in shared tables would show one customer
  another's monitors.
- **Decision.** django-tenants: users, organizations and memberships in `public`,
  everything about monitors in one schema per organization, entered from
  `/t/<slug>/` by setting `search_path`. A new organization's schema is cloned
  from a template inside the signup transaction. A monitor's contact, and a team's
  member, is a membership id with no foreign key across schemas; a service checks
  it instead.
- **Alternatives considered.** Shared tables with a filter in every query: the
  simplest, and one missing filter is a leak. A database per organization:
  stronger, with connections and backups per organization. Migrating each new
  schema instead of cloning: as fast today, but it cannot run in a transaction.
- **Consequences.** Better: a query cannot read another organization's rows; an
  organization is one schema to export or drop; a task without its organization
  fails instead of reading the wrong one. Worse: one `SET search_path` more per
  request; migrations run once per schema, the template first; every task must
  carry its schema; the contact and the people of teams are kept valid by code,
  not by Postgres; signups queue on Pulse's clone lock.
- Full record: [0026](docs/adr/0026-schema-per-tenant.md).

### Scheduling: Celery workers and one beat tick

- **Context.** Every monitor has to be checked every `interval_s` seconds with
  nobody asking, and monitors are created, changed and deleted at runtime
  through the API.
- **Decision.** `beat` queues one task every 10 s, on the queue `scheduler`, which
  only the `scheduler` container takes. That task asks Postgres which monitors are
  due and queues one `run_check` for each; `worker` processes run them. The schedule
  is the `monitors` table.
- **Alternatives considered.** A loop or APScheduler inside the web process:
  every gunicorn worker would run its own scheduler, and a slow check would hold
  a request worker. One beat entry per monitor: beat's schedule is static, so
  changing it at runtime needs `django-celery-beat` and its tables. RabbitMQ as
  the broker: durable queues for work where a lost check is simply replaced by
  the next one.
- **Consequences.** Better: checks never run in a request worker, workers scale
  with `--scale worker=N`, and a monitor created through the API is checked
  within one tick with no redeploy. Worse: three more processes and Redis to
  run; an interval is rounded to the 10 s tick; `beat` is a single instance, and
  if it stops, checks stop with nothing inside Pulse to notice.
- Full records: [0005](docs/adr/0005-scheduling.md),
  [0021](docs/adr/0021-early-ack-and-grace-period.md),
  [0058](docs/adr/0058-readiness-and-pipeline-health.md) (the tick's own container).

### One open incident per monitor: a partial unique index

- **Context.** A monitor must never have two open incidents of the same kind,
  and two things can try to open one at the same moment: a scheduled check and
  a person opening one by hand, or two workers.
- **Decision.** `uq_one_open_incident_per_kind` is a unique index on
  `(monitor, kind)` over the rows `WHERE resolved_at IS NULL`. The code inserts
  without looking first, and a violation becomes `IncidentAlreadyOpen`.
- **Alternatives considered.** Look, then insert, in Python: two callers can
  both see "none open" and both insert. Lock the monitor row first
  (`select_for_update`): correct, but every writer has to remember the lock,
  and it makes writers wait that would not have conflicted. A plain unique
  constraint on `(monitor, kind)`: it would also forbid the second incident a
  monitor ever has.
- **Consequences.** Better: the rule holds however many writers there are and
  whichever code path they take, with no lock, and resolved incidents are not
  limited. Worse: it is Postgres only (a partial index, and the constraint's
  name read from the driver's error); every insert pays a savepoint; whoever
  opens an incident has to handle losing the race.
- Full record: [0003](docs/adr/0003-database-enforced-rules.md).

### Flap protection: three failures in a row, or nine of thirty

- **Context.** Networks blip. An alert on every failed check teaches people to
  ignore alerts; an alert that comes too late is a dashboard.
- **Decision.** An incident opens after N failed checks in a row and resolves
  after M passing ones, N = 3 and M = 2, global settings bounded 1 to 10. It also
  opens when the newest check failed and 9 of the last 30 did. One that opened that
  way, or within 30 checks of the previous one's end, resolves after 10 passes; an
  incident stores that number when it opens. Slower monitors use the same
  proportions of fewer checks. The rule is a pure function over the last check rows,
  30 at most by default, recomputed on every check. Those rows are raw checks, kept `PULSE_RAW_CHECK_DAYS` days, so
  Pulse refuses to start when N or M × 86,400 s (the longest `interval_s`) is
  more than that (`pulse.E014`): at the default 7 days, N and M are at most 7.
  Every monitor answer shows `time_to_detect_s` (N × `interval_s`) and
  `time_to_resolve_s` (M × `interval_s`).
- **Alternatives considered.** Alert on the first failure: about 80% of single
  failures are gone on a retry (Azure's figure). Counters stored on the monitor
  row: derived data that two checks finishing together can leave wrong for
  good. A duration instead of a count (Prometheus `for:`), thresholds per monitor,
  thresholds learned from history: all need incident data Pulse does not have yet.
  Other shares and recoveries (6 of 20, 12 of 40, 10 passes always): simulated, in
  ADR 0004's amendment of 2026-12-25. For
  thresholds that a daily monitor's kept checks cannot reach: refusing such an
  interval per monitor, keeping more raw checks, deriving N from the interval,
  time-based confirmation with quick re-checks (the later ticket of that name;
  ADR 0004, amendment of 2026-11-25).
- **Consequences.** Better: one failed check does nothing, the rule is tested
  exhaustively (properties and mutation testing), and a crash between saving a
  check and judging it is repaired by the next check. Worse: detection takes
  N × `interval_s`, 90 s at a 30 s interval and three days at a day, shown on
  every monitor rather than refused; N and M above `PULSE_RAW_CHECK_DAYS` need
  more raw checks kept, even with no daily monitor; a target that fails fewer than
  3 checks in 10, never 3 in a row, opens no incident; an intermittent fault shows
  `down` although some requests succeed; one N and M for every monitor, whatever it watches. 3 and 2 are HAProxy's
  `fall` and `rise` defaults, a convention and not something derived from
  Pulse's targets (docs/CONFIGURATION.md, _Choosing N and M_).
- Full record: [0004](docs/adr/0004-incident-detection.md).

### Deep health checks: JSON assertions instead of the status code

- **Context.** shop's `/ht/` answers 500 as soon as any dependency it tests
  fails, including ones whose failure is not an outage. Its `/health` stays 200
  with `shop-redis` stopped. Neither status code says what the operator wants
  to know.
- **Decision.** A monitor may carry `assertions`, `{"<key>": "<expected value>"}`.
  The check then asks for JSON, ignores the status code and passes only if every
  listed key has its expected value. Otherwise it records `assertion_failed`.
- **Alternatives considered.** Trust the status code: one unimportant component
  marks the service down. A regular expression over the body: easy to match too
  much, and costly to run on a body the target controls. JSONPath or JMESPath:
  a dependency and a language to validate, for bodies that are flat. Ask the
  service for a narrower endpoint: not ours to change.
- **Consequences.** Better: whoever sets up the monitor decides which dependencies mean
  "down", and stopping `shop-redis` fails the deep monitor while the shallow one
  stays green. Worse: the monitor is tied to the target's key names and breaks
  if they change (as a failed check, never a silent pass); a check says that an
  assertion failed, not which; a 500 caused by a component nobody listed passes.
- Full record: [0023](docs/adr/0023-json-assertions.md).

### One check per interval: a claim in Postgres and a lock in Redis

- **Context.** With several workers a monitor was checked more often than its
  interval, and by two workers at once: six checks in one second after the
  workers had been stopped for 38 s.
- **Decision.** Two mechanisms for two problems. The scheduler *claims* due
  monitors with `SELECT ... FOR UPDATE SKIP LOCKED` and moves `next_check_at` to
  the next slot in the same transaction, so an interval is queued once.
  `run_check` takes a Redis lock (`SET NX EX` with a random token, released by a
  Lua script that checks the token), so two checks of one monitor never run
  together. A check is killed at 75 s; the lock lives 90 s.
- **Alternatives considered.** The lock alone: duplicates are still queued and
  delivered, only then dropped, and it is correct only while the TTL outlasts
  every check. The claim alone: it cannot stop a check that outlasts its own
  interval from overlapping the next. Refusing a `timeout_s` at or above
  `interval_s`, as Prometheus does above it: built since, not enough alone, see the
  record.
- **Consequences.** Better: measured with three workers for ten minutes, no
  duplicate and no overlap, and a 10 s monitor is checked every 10.0 s. Worse:
  checks are at most once per interval, so a crash between claiming and queueing
  loses that one; a worker that dies mid-check leaves its lock for up to 90 s;
  the lock is a bet on time, and a process paused for longer than the TTL would
  still write. Acceptable for a check row, not for a payment.
- Full record: [0008](docs/adr/0008-one-check-per-interval.md).

### Every record

| ADR | Decision |
| --- | -------- |
| [0001](docs/adr/0001-shared-http-clients.md) | One shared HTTP client per process, keep-alive off for checks |
| [0002](docs/adr/0002-layering.md) | Thin views and tasks over a service layer, the ORM as the repository; amended: "check now" is a diagnostic that records nothing |
| [0003](docs/adr/0003-database-enforced-rules.md) | Rules that can race are enforced by Postgres constraints |
| [0004](docs/adr/0004-incident-detection.md) | Incident detection is a pure function over the last checks; amended: thresholds that fit the kept checks, and each monitor's time to detect; amended: incidents around maintenance windows (ADR 0037); amended: a second kind, `latency`, by the same `decide()` (ADR 0038); amended: intermittent failures open an incident (9 of the last 30), one that opened that way or soon after another ends after 10 passes, and an incident stores its pattern, its passes and its evidence |
| [0005](docs/adr/0005-scheduling.md) | Celery with Redis, one beat tick that queues what is due |
| [0006](docs/adr/0006-alert-delivery.md) | Alerts: row first, queue on commit, at-least-once delivery; amended: repeats told apart by `organization_id`, for now |
| [0007](docs/adr/0007-targets-as-separate-services.md) | Targets and the receiver are separate services |
| [0008](docs/adr/0008-one-check-per-interval.md) | One check per interval: claim in Postgres, lock in Redis; amended: "check now" stays outside the lock, and records nothing |
| [0009](docs/adr/0009-status-page-cache.md) | The status page is cached by key and dropped when an incident changes; amended: a window that ends by itself shows `maintenance` up to one TTL longer |
| [0010](docs/adr/0010-check-deadline.md) | A check has a total deadline, not only a timeout per wait; amended: an answer after `timeout_s` is judged a timeout (ADR 0037); amended: a body is read up to 1 MiB, decompressed; amended: one "check now" at a time in an organization, and one API process always left free |
| [0011](docs/adr/0011-keyset-pagination.md) | Keyset pagination next to limit/offset |
| [0012](docs/adr/0012-latest-check-without-n-plus-one.md) | A monitor's latest check comes from the same query as the monitor |
| [0013](docs/adr/0013-authentication.md) | Email accounts, a signed token per request, and no Django admin; amended: the token names a session |
| [0014](docs/adr/0014-ownership.md) | A monitor is looked up together with its owner; amended: with the caller's membership, inside its organization; amended: the assignee renamed `contact`, and a monitor in at most one team; amended: every member reads every monitor, and the check moves into each write service (ADR 0036) |
| [0015](docs/adr/0015-ssrf-guard.md) | Checks resolve the host themselves and connect only to an address they judged; amended: a request waits 2 seconds at most for a name |
| [0016](docs/adr/0016-rate-limiting.md) | A fixed-window rate limit, counted in Redis, applied by DRF throttles; amended: wrong passwords counted per email at `/login` and per session at `/reauth`; amended: a counter expiring mid-count, and why a flood on an email still keeps its owner out; amended: an operator-issued recovery proof lets one login skip the per-email count; built 2026-12-10: API keys counted per key and per organization, failed keys per address with `peek` (ADR 0039) |
| [0017](docs/adr/0017-json-logs-and-request-ids.md) | JSON logs on stdout, and one id that follows a request into the worker; amended: lines name their organization by public id and slug; the database's log and httpcore's hold no values |
| [0018](docs/adr/0018-health-and-readiness.md) | `/health` asks nothing of the dependencies, `/ready` asks them |
| [0019](docs/adr/0019-image-stages-and-requirements.md) | One Dockerfile with a dev and a runtime target, and requirements split the same way |
| [0020](docs/adr/0020-ci-and-releases.md) | Every pull request passes CI; a version tag publishes the image; amended: the `compat` job, and rolling back is running the previous tag (ADR 0041); amended: the release after a bad one takes the number _Which number_ gives |
| [0021](docs/adr/0021-early-ack-and-grace-period.md) | Tasks are acknowledged when taken; stopping waits for them instead |
| [0022](docs/adr/0022-uptime-covering-index.md) | The uptime aggregate is answered from a covering index; amended: the index carries the outcome and the maintenance mark, swapped concurrently (ADR 0037) |
| [0023](docs/adr/0023-json-assertions.md) | A deep health check is judged by the keys asked for, not by its status code; amended: a body over 1 MiB fails (ADR 0010) |
| [0024](docs/adr/0024-check-retention.md) | Raw checks are kept a week; older ones survive as hourly sums with latency buckets; amended: an hour counts outcomes and checks run during maintenance (ADR 0037); amended: each deletion is one statement; amended: an hour keeps status codes, causes and the latencies of correct answers (ADR 0038); amended: a percentile is the nearest rank, from checks and from buckets; amended: the prune leaves the few checks an open incident still needs |
| [0025](docs/adr/0025-live-status-page.md) | The status page updates by polling, and `/status` answers 304 when nothing changed; amended: `degraded` amber and `maintenance` blue, and a first line that counts each state (ADR 0038) |
| [0026](docs/adr/0026-schema-per-tenant.md) | One Postgres schema per organization, with django-tenants; amended: schemas named after ids; amended: teams, a second tenant app with a second reference across schemas (ADR 0034); amended: a template up to one release ahead of the code, and fully migrated, is cloned with its migration records (ADR 0041) |
| [0027](docs/adr/0027-cors-for-the-status-api.md) | CORS for the status API: every website may read it |
| [0028](docs/adr/0028-api-documentation.md) | API documentation generated from the code, committed, checked by CI, public, with no CDN |
| [0029](docs/adr/0029-backups.md) | A daily `pg_dump` of the whole database, kept a week, restored by make targets that can each be undone; amended 2026-12-03: an organization restored alone comes back without its invites; amended 2026-12-14: off-site copies are ADR 0052's; amended 2026-12-15: an account restored with its organization brings its second factor and recovery codes |
| [0030](docs/adr/0030-sessions.md) | Sessions of 30 days, fixed; access tokens of 15 minutes; refresh tokens that work once, and a reuse ends the session; amended: logout, at most 10 sessions a person, ended ones deleted after 30 days; amended: a recent password for sensitive actions, `/reauth`; amended: the limit spares sessions in use, account events kept 90 days, used refresh tokens kept with their session, the session list and activity kept by no cache |
| [0032](docs/adr/0032-settings-checks-at-start.md) | The settings checks run when the API, the worker and beat start, through Django's system checks |
| [0033](docs/adr/0033-organization-identity-and-slug-lifecycle.md) | An organization is its integer id inside the database (schema `org_<id>`) and a random public id outside; the slug is only its name in URLs |
| [0034](docs/adr/0034-teams.md) | Accepted, built in part (amended 2026-12-02: the tables, a monitor's team and contact, reading teams; amended 2026-12-03: creating, renaming and deleting teams, moving monitors; then a team's people, adding by email, leaving, the lock order and the caller's teams): teams in each organization's schema; a monitor in at most one, none meaning the organization's, changed by the owner and admins; no default team, no backfill; the assignee renamed `contact`, the person to ask |
| [0035](docs/adr/0035-roles-in-two-scopes.md) | Accepted, built (amended 2026-12-02: the three organization roles, one owner, the role table with its Actor; then the table applied to every monitor change, publishing and the public page's incidents, and the seed; then the maintenance limits; amended 2026-12-03: the owner's own actions on people, inviting an admin, promoting and demoting; then the team actions of creating, renaming and deleting teams and moving monitors, checked in their services; then the actions each route of a team's people needs, leaving needing none; amended 2026-12-10: setting a monitor's contact, stepping down needing none, and transferring ownership, the owner's): roles in two scopes, the organization (owner, admin, member) and the team (lead, member), in one table in `orgs/policy.py`; a member in no team reads only; a team member changes the team's monitors, maintenance up to 24 hours, 92 days at most for anyone; deleting, publishing, team defaults, destinations and team membership for leads and above; takes the place of the parked 0031 |
| [0036](docs/adr/0036-visibility-inside-an-organization.md) | Accepted, built (amended 2026-12-02: no user name or password in monitor URLs, and `migrate_all`'s preflight; then every member reading every monitor, and every change held to its action; amended 2026-12-03: changes to teams and moving a monitor answer 404 and 400 before the 403; then putting someone in a team answers the 403 before the 400 of an email that is no member's): every member reads everything in the organization, through one read function; a client that logs in gets its own organization; no user name or password in monitor URLs, later credential fields write-only; every write service checks its own action |
| [0037](docs/adr/0037-check-outcomes-and-expected-status.md) | Accepted, built (amended 2026-12-02: the outcome, the verdict, checks during maintenance and the incidents around a window; amended 2026-12-03: the expected status as classes and codes; amended 2026-12-14: a TLS failure is `tls`, and the outcome `invalid` read): a check is judged up, degraded or down and stored so; degraded counts as up; the expected status as classes and codes, 200 to 599, no `1xx`; codes from 600 to 999 recorded and `down`; a failed TLS handshake or refused certificate is `down` with its own cause, `tls`; checks during maintenance recorded and left out of uptime; what makes a check `degraded` is ADR 0038's |
| [0038](docs/adr/0038-slow-responses-and-status-codes.md) | Accepted, built: status codes, causes and outcomes kept per hour for 91 days (measured); the breakdown endpoint, which reads them with `other` and names from `http.HTTPStatus` (measured); a slow-response threshold, monitor else team; slow answers open a `latency` incident by the rule of failed ones, and the public page shows `degraded` with its cause, and `maintenance` |
| [0039](docs/adr/0039-limits-as-data-and-api-keys.md) | Accepted; API keys and `limits_of()` with defaults built 2026-12-10, values per organization and people per person not yet: every limit that can differ per organization read through `limits_of(organization)`, operator limits apart from an organization's settings, two counting points (a key's at its authentication, before permissions; everyone else's at the throttle); API keys of the organization or a team, `pulse_key_` with a checksum, counted per key and per organization |
| [0040](docs/adr/0040-invites-without-email.md) | Accepted, built: invites without email: a one-time token for one email and a role, shown once to the inviter, stored as its sha256, working 7 days; the same answer for every email; joining by sign-up or by accept, in no team; the member list for the owner and admins, promotion and demotion for the owner (amended 2026-12-10: the transfer of ownership to another admin, revoking the former owner's pending admin invites in its transaction) |
| [0041](docs/adr/0041-releases-that-stay-compatible.md) | Accepted, built: (A) releases migrate first and roll the code after; every migration works with the previous release (expand, then contract; destructive steps one release later), a rollback is the previous image, checked by a release drill in CI; a planned stop for one that cannot; `schema_releases` records each schema's release, signups clone a template at most one release ahead. (B) the serializers are the API contract, additive within a version line; a deprecation is at least 90 days and one release, carries `Deprecation`, and `Sunset` once removal is decided from logged use; oasdiff and a removal check against the last release; no `/v1/`; amended: a commit marked breaking (`type!: `, `BREAKING CHANGE:`) since the last release lets a break through while the version is still that release's, as a new version line does |
| [0042](docs/adr/0042-production-defaults-on-one-compose-host.md) | Accepted, built: one Compose host as the production path until where Pulse runs is decided: `restart: unless-stopped`, health checks that gate `up --wait` and restart nothing, Redis kept with an append-only file in a named volume, HTTPS ended at a proxy with one switch (`PULSE_HTTPS`), HSTS without includeSubDomains or preload, the api on loopback, no email backend, the alert receiver required, catcher and flaky in the `demo` profile, a production env template and `make deploy-check` |
| [0043](docs/adr/0043-supply-chain-checks.md) | Accepted, built: supply-chain checks: Dependabot for pip, Dockerfiles, compose images and actions; pip-audit and a Grype scan of the runtime and backup images in CI, weekly too; actions pinned by commit, base images by digest; SBOM and provenance on released images; rotating DJANGO_SECRET_KEY |
| [0044](docs/adr/0044-audit-log.md) | Accepted, built: one audit entry per change in the organization's schema, written by the service in the change's transaction, with who acted (email or key prefix, organization and team role then), the target, the fields that changed with before and after, and the request id; cascades as one entry plus one `system` entry per row; operator acts (organizations created, recovery proofs, ending every session, restoring an organization and its undo) in `public.operator_events`, read with `make operator-log`; a guard test maps every public service function; amended 2026-12-25: a monitor's URL is recorded as its origin and whether it changed, a destination's change of URL as `credentials_changed`, and `audit.0002` rewrote the entries written before |
| [0045](docs/adr/0045-outgoing-email.md) | Accepted, built: outgoing email through one SMTP relay the operator configures (`MAILERS`, Pulse's backend keeping the relay's answer); TLS with a verified certificate outside development; plain text, one connection a message, headers made safe in one place; limits for the installation a minute and each organization an hour, exact under an advisory lock with a reserved row; each outcome in `public.outgoing_mail` without address or content, 30 days; never in a request or the caller's transaction; Mailpit in development; `make send-test-email` |
| [0046](docs/adr/0046-destinations.md) | Accepted, built (sending in ticket 33): destinations in a generic tenant app, `notifications`, which never imports `monitors`; webhook, Slack and email as strategies; `scope` for the later layers; every credential (webhook URL and secret, Slack URL) sealed with Fernet under `PULSE_SECRETS_KEY` with its key id, `reencrypt_secrets` and `check_secrets`, and the restore check opening them in the api image; one outbound path shared with checks (ADR 0015); the endpoints for the owner and admins, never API keys, a recent password to create, restore or delete one and for a new URL or address (create and restore: the owner's decision, 2026-12-14), soft delete for `PULSE_GRACE_DAYS` |
| [0047](docs/adr/0047-truthful-status.md) | Accepted, built: every monitor is `up`, `degraded`, `down`, `maintenance` or `unknown`, by one rule in `monitors/state.py` shared by the status API, the live page and the monitor API; a result is fresh for the larger of 3 × `interval_s` and 180 s; an open incident no longer checked is `stale`, never resolved; a check is dated when its probe starts on the database clock and `last_checked_at` never moves back; a changed interval is due one new interval after the last result; uptime comes with `coverage_percent` and `hours_without_checks`, an hour covered when it or an hour before it within the freshness limit holds a check |
| [0048](docs/adr/0048-soft-deleted-monitors.md) | Accepted, parts 1 to 3 built: a deleted monitor is hidden by the default manager, never due again (`NEVER_DUE`, for the previous release too), and kept with its history until `purge_after` (`PULSE_GRACE_DAYS`, 30 by default, stored at deletion); its name is free (partial unique index); its open incidents close as `monitor_deleted`, a pending `opened` alert with no attempt is `skipped`, and an `opened` with an attempt gets one `incident.closed`; a team's deleted monitors move to organization level when it is deleted; `POST /monitors/<id>/restore/` (whoever may delete it, before `purge_after`, 409 if its name was taken) and `GET /monitors/deleted/`, the incidents it closed staying closed. How an incident ended, `incidents.closed_reason` (`recovered`, `monitor_deleted`), added then backfilled in batches outside a transaction; read through `Incident.ending`, which takes an ended row without a reason as recovered until the next release's contract step; an incident ends once (conditional UPDATEs); `closed_reason` in the incident API, the status page and the webhook body |
| [0049](docs/adr/0049-closed-signup-and-operator-created-organizations.md) | Accepted, built: the operator creates each customer organization with no member and an owner invitation in `invites` (role `owner`, one pending per organization), its audit entries by `system`; resends it, or drops an organization nobody ever joined with its schema, its slug free at once; `make create-organization`, `resend-owner-invite`, `drop-unclaimed-organization`; sign-up without an invitation closed by default (`PULSE_SIGNUP`, `open` the operator's choice), 403 `signup_closed` |
| [0050](docs/adr/0050-mail-that-carries-a-token.md) | Accepted, built for password reset and, amended, invites by email with a resend route (the create answer's `token` null with mail on: a breaking change, shipped on the 0.3 line by the owner's decision): a token made by the mail task, stored as its sha256 and sent in the same attempt, never queued; links on `PULSE_PUBLIC_URL` with the token in the fragment; the reset request answers the same for every address and counts per address and per email in Redis, 503 when it cannot; one live link per account for 30 minutes, spent once under the person's lock, ending every session; a login racing it re-reads the hash under that lock |
| [0052](docs/adr/0052-offsite-backups.md) | Accepted, built: each dump copied off-site with restic to any remote repository the operator chooses (Pulse picks no provider), encrypted before it leaves; secrets in `.env.backup`, read by `backup` alone; `restic check` after each upload, 35 days kept from the newest; `health` fails on a failed or late copy (interval + 2 h), and 39 publishes `.offsite`'s fields; RPO 1 h and RTO 4 h proposed; restore from the copy on a fresh host |
| [0053](docs/adr/0053-deployment-artefact.md) | Accepted, built: each release image built once, pushed by digest, tested by CI on those bytes, then tagged (`promote`); a tag on a commit `main` lacks refused by the release's own check (a guard against mistakes, not writers); `pulse-backup` published beside `pulse`; amended: `notes` publishes the release page from `docs/upgrade/` with the digests as the asset `release-images.txt`, attached before publishing; amended: a host runs only those digests, `deploy/release` checking them against the asset (v0.2.0's from `deploy/releases-without-metadata.txt`) and the registry's tags before anything runs, recording them in `.release-images` and passing them to `compose.release.yaml`, which requires them (D4's comparison by hand replaced); what Pulse ships and tests is Compose on one Linux host with the release images, the platform being the operator's; `compose.release.yaml` as the production overlay (memory limits, worker concurrency, api and worker off `pulse-targets`); Caddy as an optional TLS proxy, off by default, on a network of its own with the api, IPv4 only; `.env` mode 600; a weekly scan of what production runs, amended: in `image-scan.yml`, a scan that did not finish never green, one `image-scan` issue for findings and one for a scan that could not complete, commented on each week, never closed by the scan; `docs/DEPLOY.md`. The timed drill is a step at handover |
| [0054](docs/adr/0054-delivery-per-destination.md) | Accepted: alerts are notifications, deliveries per destination and one row per attempt in each organization; a claim in one short transaction (the organization's advisory lock, the destination `FOR SHARE`, the delivery `FOR NO KEY UPDATE`) and a lease of 2T + 10 s; the attempt outside any transaction, recorded only under its lease; a 30-minute retry window with capped backoff and `Retry-After`; order per destination and incident; one attempt at a time per destination, two per organization, 600 an hour; the queue and the container `deliveries`; reasons as codes; 409 `open_incidents` before a destination's address changes or it is deleted |
| [0055](docs/adr/0055-reliability-reporting.md) | Accepted, built: which team a monitor was in and when, in `monitor_team_periods`, written by a trigger on `monitors` after an INSERT and after a change of `team_id`, so every writer is covered, the previous release included; each monitor's complete UTC days summed up once into `check_days` by the hourly job (a row per team, hours given to the team at the hour's start, coverage judged by the uptime endpoint's SQL), never changed, kept `PULSE_DAILY_ROLLUP_DAYS` (400); no foreign keys, so both outlive the purge and a team's deletion; the report, `GET /t/<slug>/reliability/` and its pages of teams and of monitors (0065, part 5), over 7, 30 or 90 UTC days or a UTC month: availability by checks, a team's as the mean of its monitors', time without checks never up, low coverage flagged (`PULSE_LOW_COVERAGE_PERCENT`), incidents per kind to the team of their opening |
| [0056](docs/adr/0056-mfa.md) | Accepted, built in parts (enrolment, the two-step login, enforcement, the operator's reset and the notices, the restore of a factor with its account, replacing a phone): a second factor (TOTP through `pyotp`, ten single-use recovery codes) for every action only owners and admins hold (`orgs.policy.MFA_ACTIONS`), proven per session (`sessions.mfa_at`, read in the query every request makes); a two-step login with a challenge in Redis; a recent password also needs a recent code once enrolled; codes counted per account per hour and per address, 503 without Redis; replays refused by the last step used; the secret sealed with `PULSE_SECRETS_KEY`; the operator's `make mfa-reset` the only reset by someone else; API keys unaffected |
| [0057](docs/adr/0057-pulse-side-network-failures.md) | Accepted, readers built (the references, the probe and the writer in the next release; the `network` signal and the metric with readiness and metrics): references per network scope (`public`, `private`), a target's scope from its address; only connection-level failures judged again, never an answer or `tls`; a check whose connection failed while every reference of its scope failed too is `invalid`, keeps what was observed, and judges nothing: no incident, no `last_checked_at`, left out of uptime and coverage, counted apart in `check_hours.invalid_checks`; a failing reference is evidence, not proof |
| [0058](docs/adr/0058-readiness-and-pipeline-health.md) | Accepted; the tick's container built: `enqueue_due_checks` on the queue `scheduler`, taken only by the `scheduler` container (one process, `default` network only, 80 s to stop, `PULSE_SCHEDULER_MEMORY`), so a stopped scheduler and a stopped worker can be told apart. `GET /ready/pipeline` built with `scheduler`, `checking`, `redis` and `delivering` (overdue work with nothing attempted, or a relay, Slack or receivers in 3 organizations unreachable): `ok` or `degraded` to anyone, the signals to `PULSE_METRICS_TOKEN`, computed in the API at most every 10 s, each within `PULSE_DEPENDENCY_TIMEOUT_S`; thresholds are constants; no outbound heartbeat |
| [0059](docs/adr/0059-purge.md) | Accepted, built in four parts: a daily job (`orgs.tasks.purge_deleted`, 03:30 UTC, `PULSE_PURGE_ENABLED`, `make purge`, `make purge-dry-run`) removes each deleted monitor past `purge_after`, one per transaction on the database clock, `SKIP LOCKED`, with its checks, hours, incidents and alerts, by raw DELETEs children first; it waits while the monitor's last days are not stored or a delivery about it is being sent under its lease, and ends the rest `skipped`; amended 2026-12-16: its notifications, deliveries and attempts stay, stripped to an allowlist (`notifications/history.py`), `content_purged_at` set and never sent again (the claim, the sweep, a check right before the request); a purged monitor leaves `purged_monitors` (ids and times) and one `incident_summaries` row per incident (no cause), read by the reliability report with `name` null, deleted with the daily figures at their horizon; a destination past `purge_after` has its deliveries stripped the same way, never a shared notification, and is deleted when no delivery names it, else emptied (`purged_at`, no secret or configuration) and kept as a name; one `monitor.purged` or `destination.purged` audit entry by the system; first, each deleted organization past `purge_after`: its schema dropped (never while `public` holds a tenant table or `migrate_all` holds its advisory lock), its memberships and invites deleted, its row kept with ids, dates and slug (checks `ck_organization_purged` and others), the slug held `PULSE_SLUG_REUSE_DAYS` then released by one statement, `make hold-slug` holding one for ever, `organization.purged` in the operator log; requests and tasks in a dropped schema fail closed (404, no retry); `pulse.E042` refuses a start while `public` holds a tenant table |
| [0060](docs/adr/0060-availability-targets-and-error-budgets.md) | Accepted, built: an availability target per monitor and per team, `numeric(6,3)` from 90 to 99.999, null by default, held by a check constraint, set by whoever may change the monitor or the team and audited; a monitor never takes its team's; the reliability report judges each against the exact ratio of time not down (0065, part 2) (met at or above it, no verdict below the coverage line or with no judged check) and gives the error budget used and left, in minutes of observed time for a monitor and in percent for a team; each stretch of days with one target has its own verdict, and a team has none while one of its monitors was observed too little (0065, part 3) |
| [0061](docs/adr/0061-deleted-organizations.md) | Accepted, built: a deleted organization keeps its row and schema with `deleted_at`, `purge_after` (from `PULSE_GRACE_DAYS`, on the database clock), who deleted it and why; it is left out of `active()`, so of routing, serving and every loop over organizations; each of its tasks stops where it starts; `migrate_all` migrates it, one organization per call, and skips a deleted one whose grace period is over and whose schema is gone; every request under its slug answers as an unknown slug; the owner deletes it (`DELETE /t/<slug>/`, 202) and restores it before `purge_after` (`POST /me/organizations/<slug>/restore`, everyone else 404), the restore ending every delivery still waiting |
| [0062](docs/adr/0062-unsent-deliveries.md) | Accepted, built: a callback run after a commit that raises is logged with its organization and swallowed, and the ones registered after it still run; a test fails on such a line unless marked `after_commit_may_fail`. Every minute, on the queue `deliveries` (expiring after a minute), the sweep queues in each organization the `pending` deliveries 2 minutes past due that wait for no earlier one, and the `sending` ones whose lease ran out, at most 1000 of each; it writes nothing, and the claim sends, takes over, skips or expires each; a second pass decides fallbacks (ADR 0070) |
| [0063](docs/adr/0063-ping-delivery-log-and-manual-retry.md) | Accepted, built in three parts (the delivery log and a monitor's alerts; ping and health; manual retry): the delivery log is the dead-letter record, read from `deliveries` and `delivery_attempts` with no copy; owners and admins read it (the destinations' action), every member reads a monitor's alerts with destination names only; newest-first keyset pages (`BeforeIdPagination`); `confirmed_by` (`receiver` or `relay`) declared by each strategy; `routed` true, false (not routed) or null (before destinations); `fallback` and `fallback_used` read from the deliveries (ADR 0070); two indexes built concurrently; a failed or expired delivery sent again by an owner or admin (`POST .../retry/`, 60 a clock hour per organization) as a new cycle on the same row, under the destination `FOR SHARE` and its order's rows, an incident's ending re-armed or made after its opening; 404 for a deleted destination, then 409 `in_progress`, `already_sent`, `not_retryable`, `content_purged`, `destination_inactive`, `superseded`; `cycles` read from `delivery.retried` audit entries, a stripped delivery's without error or person |
| [0064](docs/adr/0064-documentation-by-audience.md) | Accepted, built in steps: the README is a front page of at most 15 KB with a map of the docs by reader; every other section has one home by its reader (`docs/guide/`, `docs/API.md`, `docs/CONFIGURATION.md`, `docs/OPERATIONS.md`, `docs/BACKUPS.md`, `docs/HEALTH.md`, `docs/DEPLOY.md`, `docs/DEVELOPMENT.md`, `docs/RELEASES.md`), moved unchanged once its facts are right; the README keeps a _Moved sections_ table for good, for the names released code prints |
| [0065](docs/adr/0065-reports-by-time.md) | Accepted, built in six parts. Part 1: when each monitor was monitored and at which interval, in `monitor_interval_periods`, written by a trigger on `monitors` after an INSERT, a change of `interval_s` or `deleted_at`, and a DELETE, so the previous release is covered; it starts at the migration, with nothing stored about earlier time; restoring an organization ends the open periods at its deletion and opens new ones. Part 2: the time each check stands for (until the next one, at most its interval and a grace), in milliseconds per hour on `check_hours`, written by the roll-up; v0.2.0's hours measured again from their raw checks after a rollback, the others estimated from their counts and marked (`time_estimated`), 31 days a run. Uptime, coverage, the status page and the report are shares of that time (0055 and 0047 counted checks and hours). The interval changes inside one past hour are folded into one row (`folded_hours`), so a read costs what its hours cost, whatever the number of changes; Postgres's JIT is off. Part 3: the UTC day each availability target applies from, in `monitor_target_versions` and `team_target_versions`, written by the services in the transaction that changes the target: the next day, or a monitor's creation day; the last change of a day wins, and the target in force set again cancels it; the report gives each stretch of days with one target its own verdict (`targets`), none on estimated time. Part 4: each stored day keeps the coverage line it was stored with (`check_days.coverage_line`), and a period requires their mean, each day weighing its eligible time. Part 5: the report is three routes, the organization, its teams and its monitors, the last two in pages of 40 at most, every sum made by Postgres, so its memory and its answer are bounded whatever the organization has. Part 6: a report has half a second in any process, and an organization a second in each five; then it needs one of the places "check now" uses, one for each organization, for 20 s at most |
| [0070](docs/adr/0070-alert-routes.md) | Accepted; built: the tables, the matching, the organization's routes through the API, by team too, a monitor's severity and the preview of who would be told: a route sends the alerts all its filters match (monitor, team, contact, tags, kind, lowest severity) to one destination, in three layers, each destination told once; an incident keeps the severity its monitor had when it opened; filters are judged before a destination's state, and the backups take over when every primary is off; a purge never widens a route, and one to a purged destination still matches; the preview, `routed` and `?routed=` ask the function a real opening asks; an opening keeps the backups it matched (`alerts.backups`), and if it reaches none of its shared destinations it goes to those that still stand, decided once (`notifications.fallback_at`): at once when every delivery ended unsent, else 5 minutes after the first attempt; triggers stand in for the previous release, dropped one release later |

0031 is the parked roles branch's (`feat/roles`), which 0035 replaces; it is
not on this branch. 0041 (releases that stay compatible) comes with its own pull
request.

## Known limits

| Limit | Effect | Where it is addressed |
| ----- | ------ | --------------------- |
| Nobody can close an incident by hand | it ends when enough scheduled checks pass in a row (`time_to_resolve_s`: 2 minutes at 60 s, 2 days on a daily monitor; for an intermittent fault or a repeat 10 minutes and 3 days); "check now" closes none | deferred ([ADR 0002](docs/adr/0002-layering.md), amended 2026-12-25): a shorter `interval_s` makes a slow monitor due at once |
| `/ready/pipeline`'s verdicts and their log lines are each API process's own, made only when someone asks | with nobody polling nothing is logged; two processes can answer from verdicts up to 10 s apart, and a change can be logged once per process | accepted ([ADR 0058](docs/adr/0058-readiness-and-pipeline-health.md)) |
| `checking` sees check tasks end, not results recorded | a worker whose database writes fail, or that lets messages expire unrun, stays `ok`; monitors turn `unknown` on the status pages | accepted ([ADR 0058](docs/adr/0058-readiness-and-pipeline-health.md)): a backlog signal from the broker if it happens |
| A slot waits for the next 10 s tick, and the tick for a free worker process | two slots can be queued closer together than `interval_s` (15 s: 20 and 10 in turn), so a check slower than that gap still skips one (ADR 0008) | accepted: a multiple of 10 s, or a `timeout_s` more than 10 s below `interval_s` |
| The check deadline is only looked at between reads | a connect and a first read can add up to twice `timeout_s`, and trickled headers run to the 75 s kill, which records no check; either can skip slots (ADR 0010) | not scheduled: an async client under one deadline |
| A worker that crashes mid-check leaves its lock for up to 90 s | that monitor is not checked until the lock expires | accepted: the price of a TTL that never expires under a live check |
| A crash between claiming a monitor and queueing its check | that interval's check is lost, the next one runs | accepted: at most once per interval |
| Every request that misses the status cache rebuilds the page | a burst right after an invalidation runs the heavy query many times at once | not scheduled: a lock around the rebuild, or rebuild in a worker |
| p95 over 30 and 90 days is read from latency buckets | within 5% of the nearest rank of the checks themselves, which shorter windows give, and the window starts at the top of an hour | accepted: ADR 0024 |
| The previous release does not know deleted organizations | while a release rolls, and after a rollback to a release before ADR 0061, its processes serve, check and alert for a deleted organization | accepted: README, _Releases_ |
| A 401, 405, 429, refused CSRF token or 404 the slash would redirect, under a cached slug, reads its organization's row | one indexed read of `organizations` (by schema) on those failures (two for a wrong API key), to answer the unknown slug's 404 (a member's, a key's and a cached status request read nothing more) | accepted: ADR 0061, Part 2 |
| Redis failing at a deletion's commit | the status page's marker is not set: a page cached before the deletion is served until it expires (`PULSE_STATUS_CACHE_SECONDS`); every other path answers 404 | accepted: ADR 0061, Part 2 |
| Only an organization's owner restores it | an owner who can no longer log in leaves it unrestorable, and the purge removes it after `purge_after` | accepted, open product question: ADR 0061, Part 3 |
| A restore leaves a delivery attempt in flight | a delivery whose lease still holds at the restore (deletion and restore within one attempt's time limit) finishes, and a retry it schedules may be sent after the restore | accepted: ADR 0061, Part 3 |
| A restored organization's incidents count failures from before | failures checked before the deletion still count toward an incident after the restore; an incident open at the deletion stays open until checks resolve it | accepted: ADR 0061, Part 3 |
| A status request racing a restore | one that read the row just before the restore committed keeps the restored page at 404 for up to `PULSE_STATUS_CACHE_SECONDS`; Redis failing at the restore's commit keeps it at 404 for up to 300 s | accepted: ADR 0061, Part 3 |
| Incidents ended by the previous release have no `closed_reason` | during a roll or after a rollback; every answer reads them `recovered`, the only way that release ends one | the next release's contract step: backfill again, then a constraint (ADR 0048) |
| Under the previous release, deleted monitors are listed as live | during a roll or after a rollback: listed, a public one on the status page, a DELETE erases it, no restore; none is claimed (`NEVER_DUE`), but a check now, an incident opened by hand or an interval change still checks one, and an incident opened that way never gets a closing alert; a previous-release worker can send an `opened` the deletion just skipped | accepted: ADR 0048 |
| A check in flight at a deletion can be saved after it | one more check row in the history; no incident opens or ends | accepted: ADR 0048 |
| Deleting a team while its last live monitor is being deleted | can answer 409 for a monitor nobody sees any more; a retry succeeds | accepted: ADR 0048 |
| A deleted monitor can stay past `purge_after` | the purge waits while its last days are not stored or a delivery about it is in flight; a stopped hourly job delays every purge; purged rows stay in dumps until they are removed | accepted: ADR 0059 (DEBUGGING.md, _A deleted monitor is not purged_) |
| A purged monitor's name and URL origin stay in its audit entries | `monitor.created` and `monitor.updated` keep its name and its URL's origin (ADR 0044, amended 2026-12-25) | audit retention, ticket 60 (ADR 0059) |
| A monitor whose team was deleted comes back at organization level | restorable by the owner and admins only | accepted: ADR 0048 |
| A day is stored once and never again | a check saved for a stored day after it was stored (none in normal operation) is not in its figures | accepted: ADR 0055 |
| Checks are given to a team by the hour | a monitor moved at 14:30 counts that hour in the team it left | accepted: ADR 0055 |
| One badly observed monitor takes its team's verdict | in a team of fifty, one below its required coverage leaves the team without a verdict for that stretch; the report names it | accepted: ADR 0065, part 3 |
| A monitor deleted before its first result takes its team's verdict | for the stretch it was created in, for good; `low_coverage_monitors` names it | accepted: ADR 0065, part 3 |
| A reliability report's time follows the monitors and the incidents | 90 days with three not stored yet: 2.4 s for 2,000 monitors, 10 s for 10,000. It follows the incidents too: 7.7 s for 20 monitors with a million in 30 days. Past 20 s, a 503. Memory and answer do not follow it: a page is 1.7 MB at most | accepted: ADR 0065, part 5; a past month and `team=` stay fast |
| Long reports run one at a time | with two processes there is one place for a long report, a "check now" and a slow lookup: while one runs, the others answer 429. A report under half a second needs none. The monitor list's `?routed=` counts as a report | accepted: ADR 0065, part 6 |
| The first daily roll-up after the upgrade | days whose hourly rows were already gone (older than 91 days) are stored as days nobody observed; 400 days take 13 hourly runs, the report computing the days not stored yet meanwhile | accepted: ADR 0055 |
| An incident open for longer than `PULSE_DAILY_ROLLUP_DAYS` | goes to its monitor's oldest remaining team period, as the periods before the horizon are deleted | accepted: ADR 0055 |
| A reliability report with more than three days not stored yet | 503 with `Retry-After: 900`: in the hours after the upgrade for periods near today, or after the hourly job stopped | ADR 0055, "When to revisit": 503s outside an upgrade |
| A team deleted since a period | its part is listed with `name` null and counts in the organization; `team=<its id>` answers 400 | accepted: ADR 0055 |
| The daily roll-up runs in the hourly job's transaction | 31 days of 500 monitors took 5 s on a development laptop | ADR 0055, "When to revisit": more than 10 s a run |
| A monitor's team history starts at the migration that added it | a monitor moved before the upgrade counts its earlier time in its current team | accepted: ADR 0055 |
| The time of hours v0.2.0 summed up before the upgrade is estimated | each counts whole, shared by its checks: a check lost then does not show; `time_estimated` marks the row, and the report names the day such hours end | accepted: ADR 0065 |
| A monitor's interval history starts at the migration that added it | what its interval was before is not known: v0.2.0's hours are shared out as if the oldest known one had always been in force | accepted: ADR 0065 |
| The hourly roll-up and delete scan the raw `checks` table | a week of rows read once an hour | not scheduled: a BRIN index on `checked_at`, or daily partitions |
| Deleted checks do not shrink the table file | the space is reused, not returned to the system | not scheduled: daily partitions, ADR 0024 |
| One Redis for queue, locks, cache and rate limit counters | losing it stops checks, alerts and the status page, and the API answers 500 | separate instances in production |
| A stolen access token of a password login can end its owner's other sessions | for what is left of its 5 minutes it counts as a recent password; after that, or from a refresh, it can end only its own session | accepted: the window of every recent-password check (ADR 0030) |
| Someone failing on a known email delays its owner's login | 10 wrong passwords a minute on it keep its ordinary logins waiting, the owner's too, for as long as they go on; open sessions keep working and can still confirm the password; an owner with none left asks the operator for a recovery proof | accepted: slow down, never lock; the operator's proof is the way in (ADR 0016) |
| A wrong password on an existing account takes a little longer than on an unknown email | the `login_failed` INSERT, about 2 ms next to argon2's tens; signup's 409 already tells who has an account | accepted |
| Account events are kept 90 days, and anyone can add some | `login_failed`, which anyone can cause, up to 10 a minute per email, and `reauth_failed`, up to 10 a minute per held session, grow the person's events and `/me/activity`'s count, up to about 1.3 million rows for an email failed at all day for 90 days | accepted: ADR 0030, amendment "Review follow-ups" |
| A stolen refresh token works until someone acts | until its owner next refreshes (the session then ends for both), the owner ends it (`DELETE /me/sessions/<id>`), or the session's end, 30 days after the login | accepted: ADR 0030 |
| The used refresh tokens of an open session are kept | a session refreshed every 15 minutes holds about 2,880 rows, about 0.85 MB, for at most 60 days, and one refreshed sooner holds more: nothing caps a session's rows but the general limit, 60 refreshes a minute per address; deleting them sooner would let a thief who took over a session keep it when its owner comes back later than that | accepted: ADR 0030, amendment "Review follow-ups" |
| A client that refreshes twice at once, or loses a refresh's answer, logs itself out | strict reuse detection cannot tell it from a theft | accepted: ADR 0030 |
| Checks do not follow redirects | a URL that redirects records the 3xx | not scheduled: judge every hop, ADR 0015 |
| A mistyped expected code inside 200 to 599 is accepted | 209 for 200 is stored, and the monitor fails every answer until it is corrected | accepted: codes are never checked against the registry, which changes and leaves out codes in use (ADR 0037) |
| No code fails inside an expected class | with `4xx` expected, a 429 passes like a 404 | later: a list of codes that fail anyway (ADR 0037) |
| A fault under 3 checks in 10 can open no incident | failures, or slow answers, never N in a row and fewer than 9 of the last 30 show in uptime and in the breakdown's `slow_percent` only | accepted: ADR 0004, amended 2026-12-25, has the signal |
| A daily monitor's repeats are found over 7 checks | a cycle with 3 or more passes between its failures (2 failed, 4 passed) opens an incident each time | accepted: ADR 0004, amended 2026-12-25; more checks a day |
| A team default at or above a monitor's timeout never makes it `degraded` | the monitor's `latency_threshold` shows the default, and no answer can cross it before it is a timeout; nothing warns | accepted: ADR 0038's amendment of 2026-12-03 has the query and the signal |
| Every check comes from Pulse's host | a slow network there makes every monitor with a threshold `degraded` at once, and pages every team | accepted: ADR 0038 has the signal for a self-check |
| A window that ends by itself shows on the status page a little longer | the page can show `maintenance` up to one cache TTL (15 s) after `maintenance_until` | accepted: ADR 0009's amendment of 2026-12-03 |
| The breakdown over 7 days reads every raw check's row | the covering index carries the outcome, the latency and the maintenance mark, not the status code or the cause: 10,079 checks of one monitor among 100, written as checks arrive, were 8,467 table pages, 6.7 ms from memory, more from disk | accepted: ADR 0038, its second amendment of 2026-12-03 (the signal to add both to the index) |
| Checks run before outcomes were stored count their maintenance windows | figures over hours from before the release still count failures during past windows; nothing recorded which | accepted: ADR 0037 |
| After a maintenance window, an outage is found N checks later | a deploy that ends broken opens its incident after N failures made after the window, not at the first | accepted: ADR 0037, the cost of not joining failures across a window |
| The release that brings outcomes holds each organization's `checks` while it fills `outcome` | about 0.6 s per million raw checks in one organization, and 6 s on the way back: its checks wait to be saved and its uptime reads wait, and each waiting check holds a worker process | accepted while there is no production data; two releases otherwise (design, 3.7; ADR 0037's amendment) |
| Every organization has the same limits, and people are counted per address | a per-customer limit waits for stored values; colleagues behind one address share one count, and people's requests do not count against their organization's ceiling | planned: values per organization and people counted per person (ADR 0039) |
| Wrong keys sent at once can pass the per-address limit | the failures are read with `peek` before the lookup and counted after it: those in flight together all get their lookup | accepted: one lookup each, by a unique index (ADR 0016) |
| A restore brings back keys revoked since the dump | a key lives in its organization's schema, so restoring the organization restores its keys as they were: a key revoked after the dump works again | documented: docs/RESTORE.md says how to revoke them again; ADR 0039 has the signal to keep revocations apart |
| The rate limit is a fixed window per client address | twice the limit across a minute boundary; many addresses get many counts | accepted: ADR 0016. A proxy in front is the next layer |
| No web UI for the data | rows are read with `manage.py shell` or `psql` | accepted: ADR 0013 says how to bring the admin back |
| Pulse cannot report its own complete outage | with its host, network, Postgres, Redis or hosting account gone, nothing is checked, recorded or sent; missed checks are never made up, and recorded alert work waits in Postgres up to `PULSE_DELIVERY_MAX_AGE_HOURS` (README, _What Pulse can and cannot detect about itself_) | acksession's decision: an outside monitor polling `/ready/pipeline` (ADRs 0018, 0058) |
| The self-watch reports a relay or channel down and the API gone, not a stopped `scheduler`, `worker` or `deliveries` | it is a monitor: it needs the tick and the worker to be checked, and `deliveries` to alert; those show only in `/ready/pipeline` to whoever polls it | the same outside monitor; in production it also needs `api` in the installation-wide `PULSE_ALLOWED_PRIVATE_HOSTS` until per-organization grants exist |
| `/schema` builds the schema on every call | about 20 ms per answer, and the docs are public | accepted: the per-address rate limit bounds it (ADR 0028) |
| A planned stop's check sees only connected processes | a process between two requests or tasks holds no connection, so `migrate_all` can run a planned stop with it still up; `make down` is the real guard | accepted: ADR 0041 |
| The alert webhook payload is promised stable but not checked | it is not in the OpenAPI schema, so oasdiff does not see a change to it; review alone does | not scheduled: a JSON schema of the payload with a CI diff, ADR 0041 |
| A failed `migrate_all` is seen in its output, its ERROR line and `make releases` only | `/ready` does not change, and nothing pages | not scheduled here: metrics and paging are a separate piece of work, ADR 0041 |
| A deprecated response field cannot be measured | Pulse cannot tell whether a client reads a field; its removal rests on the notice alone | accepted: ADR 0041 |
| The release drill exercises what its smoke calls | a route or task it does not call could still break under the previous release | accepted: ADR 0041; the smoke grows when the floor release moves |
| Postgres has no memory limit; the other containers are killed at theirs | a worker killed at its limit loses its running check and can leave an alert `pending`; Redis loses about a second of queue | accepted: ADR 0053; the defaults are twice a measured peak, `PULSE_*_MEMORY` raises them |
| The shipped proxy serves IPv4 clients only | an IPv6 client would reach it as Docker's gateway, sharing one rate limit with every other; the proxy publishes on IPv4 and the host name gets no AAAA record | until IPv6 clients are needed: `enable_ipv6` on `pulse_edge` (ADR 0053) |
| A release tag outside `main` is refused only by the tagged commit's own workflow | it catches a mistaken tag, not an admin's on an older commit without the check | accepted: ADR 0053; the release procedure and the rulesets hold: only an admin can create a `v*` tag, and only an admin can edit or delete a ruleset |
| Nobody has deployed Pulse from `docs/DEPLOY.md` alone on a fresh host | a gap in the document shows only then | at handover, on acksession's staging host (`docs/DEPLOY.md`, _To do at handover_) |
| Upstream postgres, redis and caddy can carry fixable Highs Pulse cannot fix | the weekly `image-scan.yml` run is red and comments on the open `image-scan` issue until upstream ships a fix | accepted: ADR 0053; a digest pull request then |
| A host trusts GitHub for the digests it runs | `deploy/release` reads them from the release's `release-images.txt` over HTTPS, locked by immutable releases; only an admin can start a release (create its `v*` tag), but once that tag exists, anyone with write access can publish or edit its release until `release.yml` has published it; the first run of a version needs GitHub | accepted: ADR 0053 (amended 2026-12-18); signing is acksession's |
| Untagged candidates of failed releases stay in the registry | they take space until deleted by hand, never one a tag needs ([docs/DEPLOY.md, _The two images_](docs/DEPLOY.md#the-two-images)) | past about 20: a pruning job (ADR 0053) |
| The image is built for linux/amd64 only | on an arm64 machine it runs emulated or not at all | not scheduled: a second platform in the release build |
| Organizations are created one at a time | every clone holds Pulse's clone lock (the clone itself rewrites shared objects in `public`): six or seven signups a second at most, and one that waits more than `PULSE_SIGNUP_LOCK_TIMEOUT_MS` (2 s) answers 503. 25 at once: 17 created, 8 answered 503 | not scheduled: ADR 0026 |
| With `PULSE_SIGNUP=open`, anyone can sign up, and each signup creates a schema that stays | closed by default; when an operator opens it, only 5 signups a minute per address bound it; every organization adds to the catalog, to `migrate_all`, and about 1.35 ms to beat's tick (1 s budget: about 750 idle organizations) | the Limits task |
| An organization's existence can be told without a token | its status API answers 200 by design; a path without its trailing slash is redirected (301) only under an existing slug, and a malformed `csrftoken` cookie is replaced only there | accepted: the status API shows it anyway |
| A non-member's 404 and a request without a valid token are answered before the rate limit | DRF checks permissions before throttles, so these answers are never counted: a 401 costs no statement, a non-member's 404 three (the `SET search_path`, the membership, the user). Counting them before permissions would answer a non-member 429 where an unknown slug gets 404 | "Rate limits per person and limits on new organizations" (the Limits task) |
| A well-formed unknown slug is looked up on every request, before the rate limit | one query per such request: unknown slugs are not remembered, so made-up ones cannot fill memory | later: a rate limit on unknown slugs |
| Beat's tick visits every organization in turn | about 1.35 ms per idle organization: the 10 s tick's 1 s budget is reached near 750 | not scheduled: one claim task per organization, ADR 0026 |
| A monitor's contact and a team's people have no database constraint on their membership | a membership id is only as valid as the services that write it | accepted: `require_active_member` and its tests, `contact_problems()` and `team_member_problems()`, ADR 0026; the Roles and members task adds the lifecycle check |
| No API call deletes or deactivates an account | one deleted from the shell leaves it the contact of its monitors, which are still checked, and in its teams, with a membership with no account | the Roles and members task: removal from an organization clears the leaver as contact and takes them out of their teams, and an operator command deactivates an account. Deleting an account: later |
| Every member reads everything (ADR 0036) | every member, one in no team included, reads every monitor's URL and assertions and every team roster's emails: a token in a URL's query string is seen by the whole organization; a user name or password in the URL is refused | accepted: the `url` help text warns; later, the per-team "members only" switch, and credentials in write-only fields (ADR 0036) |
| A monitor in no team is changed by the owner and admins only | a team member on call cannot adjust the website's monitor at night | accepted: an admin moves it into a team (`PUT /t/<slug>/monitors/<id>/team/`); `?team=none` shows them (ADR 0034) |
| A team member's maintenance is limited to 24 hours from the window's start, and anyone's to 92 days ahead | a longer window needs a lead, an admin or the owner, and renewing one does not get around it; a client move longer than 92 days needs its window renewed | accepted: ADR 0035, with the signal to raise it; pausing is later |
| The maintenance limit stops mistakes, not a member set on silencing a monitor | a team member can end a window and open another, or change a monitor's URL, interval or expected status instead | accepted (ADR 0035); a public monitor's status page shows `maintenance` during a window; every change is in the audit log (ADR 0044), read with SQL until ticket 60 serves it |
| A team may have no lead | its lead-only work (adding members, publishing, deleting monitors) waits for the owner or an admin; `"leads": []` is the only sign | accepted (ADR 0035): a count of teams with no lead in the organization summary, when admins do such work more than once a week |
| A monitor moved to another team brings its past hours | a report per team over 90 days would count them for the new team | later, with per-team targets: the team written into each hourly row (ADR 0034) |
| A deleted team cannot be brought back | its roster goes with it; only a restore of the whole organization returns it | accepted: only the owner and admins delete, and never a team with monitors; ADR 0034 has the signal for a soft delete |
| An invite's token is the only proof that the invitee is who the inviter meant | whoever holds the token and controls an account with its email joins; nothing verifies the email | accepted: Pulse sends no email (ADR 0040, SECURITY.md); an email system is the signal to verify it |
| `run_check` and requests have no `lock_timeout` | a lock held on one organization's table (a migration's `LOCK TABLE`) makes them wait; the tick's claim gives up after 1 s, `migrate_all` after 5 s and the roll-up after 1 s (ADR 0029), but checks of that organization stuck on the lock can fill every worker process, and ticks then expire behind them in the queue (ADR 0026) | the Reliability task: a lock timeout on the worker's connections, or the tick on its own queue |
| Audit entries and operator events can be changed or deleted by anyone with database access, and are kept without end | the log is evidence only as far as the database's access is | Audit reading (ticket 60): an append-only trigger and retention; ADR 0044 |
| Nobody reads audit entries through the API | owners and admins ask an operator, who reads them with `make psql`; operator events with `make operator-log` | Audit reading (ticket 60) |
| An entry's `request_id` may be chosen by the caller (`X-Request-ID`) | grouping entries by it is a hint, not proof | accepted: ADR 0044 |
| A whole-database restore rewinds the operator log to the dump; `restore-tenant` brings an organization's audit entries back as of the dump | the entries after the dump are lost with the rows they describe; the restore itself is an operator event | accepted: ADR 0044 |
| Changes made with SQL or outside the services write no audit entry | a change made in the database shell leaves no trace in the log; `seed_demo` writes its people and team directly (its monitors are recorded) | accepted: ADR 0044, with the signal for triggers |
| Removals, deleting and restoring organizations and monitors, limits, secret rotation and private targets have no actions yet | none of them exists; the guard test makes each ticket that builds one add its actions | tickets 45 to 48, 58, 37 and 54 |
| Backups are `pg_dump`s on the same disk, copied off-site | a restore loses the writes since the newest dump with a checked off-site copy (hourly in production, daily in development); without `.env.backup` a lost disk takes the dumps too | accepted (ADR 0052); WAL archiving is a research note (ADR 0029) |
| A dump holds a lock on every table and sequence | 34 per organization and 232 more (measured 2026-12-17), out of 51,200 slots (`max_locks_per_transaction=512`): about 1,500 organizations | raise `max_locks_per_transaction` as organizations grow (README, _Backups_) |
| Nobody outside Docker is told when dumps or their off-site copies fail | `backup` turns unhealthy from a failed dump until one succeeds, or after two intervals without a dump, from a failed off-site copy until one succeeds, or after the interval and 2 hours without a checked copy, and restarts if it stops; nothing watches either | until ticket 39's metric and alert rule read `.offsite` (ADR 0052), and a monitor of the host exists (ADR 0029, amended 2026-12-01) |
| An unreachable off-site storage is reported 15 to 18 minutes late | restic retries a backend error for up to 15 minutes before it fails; health turns false 3 minutes after | accepted: no supported restic option bounds it (ADR 0052) |
| The off-site copies' immutability is the storage's | Pulse cannot see how the chosen storage is set up (Object Lock on a bucket, `--append-only` on a rest-server; an SSH account can delete); with the login it holds, an intruder can hide S3 objects behind delete markers, recovered by hand with the provider's tools | the operator sets the storage up as README, _The off-site copy_, says; the drill checks it (ADR 0052) |
| The server holds the off-site repository's password | whoever takes the server reads the copies, as they read the database | accepted: the provider and a stolen storage key read nothing (ADR 0052) |
| An upload is stopped at the next dump's slot | a copy that takes longer than the interval never finishes; health turns false once no copy was checked for the interval and 2 hours | when an upload passes a tenth of the interval (ADR 0052, _When to revisit_) |
| A dump is told from another stack's by its name only | its prefix is `POSTGRES_DB`, `pulse` everywhere: a development dump imported on the production host would be restored there | until a second environment's dumps can reach the host (ADR 0029, amended 2026-12-01); `make restore-check` names every organization in the dump first |
| A message's timeout bounds each read from the relay, not the conversation | a relay, or anyone on the path before STARTTLS, that sends reply lines just inside the timeout holds a sending task until its hard time limit (ADR 0045) | accepted: the calling task's hard time limit is the bound; a task that sends sizes it as a whole-attempt deadline |
| A message the relay accepted is sent again if recording that fails and its caller retries | a mailbox can get the same mail twice when Postgres fails at that moment | accepted: at least once (ADR 0045) |
| A worker killed between reserving a message and recording its outcome leaves a `sending` row | it counts like a sent message inside each window (a minute, an hour), and reads as unknown until it is deleted, 30 days on | accepted (ADR 0045); DEBUGGING.md, _Mail is not arriving_, finds them |
| One organization can fill the installation's mail minute | its 100 an hour is above the installation's 60 a minute, so its burst of alert mail holds back every organization's mail for up to a minute | accepted: ADR 0054; `rate_limited` attempts of several organizations in one minute: a share per organization |
| `sent` means the relay accepted the message | bounces and complaints after that stay in the relay's dashboards | until bounces must reach Pulse: a provider's HTTP API (ADR 0045, _When to revisit_) |
| Every message's reservation takes one advisory lock | messages are reserved one at a time across the installation | until volume nears the 10,000 a minute `PULSE_EMAIL_MAX_PER_MINUTE` allows (ADR 0045) |
| The operator's test message is neither limited nor recorded | `make send-test-email` run in a loop is not counted | accepted: it is the operator's tool (ADR 0045) |
| A monitor's state on the public page lags | up to `PULSE_STATUS_CACHE_SECONDS` (15 s) after it turns `unknown` or `stale` | accepted: the page's cache (ADRs 0009, 0047) |
| A monitor checked rarely turns `unknown` only after three of its intervals | one checked hourly is `unknown` 3 hours after its last result, a daily one after 3 days | accepted: the freshness rule (ADR 0047); a per-monitor limit if asked |
| The freshness limit uses the current interval | a lengthened interval can turn an `unknown` monitor `up` without a new check; coverage does not follow it | accepted: `unknown` is about now (ADR 0047) |
| A maintenance window's bounds are those of its checks | a window in which no check ran is time nobody observed; a slow monitor's whole slot is in maintenance or not at all | accepted: windows' history is not kept (ADR 0065) |
| An organization the operator created has no owner until its invitation is accepted | the operator carries the token to the owner (not by email until ticket 56); an expired one is reissued with `make resend-owner-invite` | ADR 0049; ticket 56 sends it |
| Accepting an owner invitation does not check the person's owned-organizations limit | someone can be made the owner of more organizations than the limit allows | ticket 59 adds the check in `orgs.invites.join` |
| After an unclaimed organization is dropped, API processes may route its slug for up to 5 minutes | its status page answers 500, a logged-in person 404, until each process's slug cache expires | accepted: the command says to wait 5 minutes before reusing the slug (ADR 0049) |
| No web page behind a reset link | opening it in a browser shows an API error; the mail names the API call | when a web interface exists (ADR 0050) |
| A password reset ends sessions, not API keys or a live recovery proof | keys the person made keep working; the proof works only with the new password | accepted (ADR 0050) |
| A reset link is retried about 3.5 minutes | a longer relay outage means asking again | accepted; revisit on `password reset not mailed` lines (ADR 0050) |
| A whole-database restore brings back passwords a reset replaced | a stolen password works again | the operator tells those people to reset again (docs/RESTORE.md A7, ADR 0050) |
| Anyone can spend an email's reset requests | the account gets unwanted links, at most 3 an hour by default; its owner's own request that hour mails nothing | accepted: their newest link still arrives (ADR 0050) |
| Reset mail shares the installation's mail minute with alerts | requests for 20 accounts fill one default minute; alerts wait for the next, and the other way round | accepted: one minute for everything (ADR 0054, "Slack and email") |
| Reset mails wait on the default queue | behind a backlog of checks; the `deliveries` queue takes notifications only | not scheduled: account mail on a queue of its own |
| Two concurrent changes can leave an organization with destinations and no default route | the only destination deleted while another is made: the second was not the first when it was counted, so it gets no route | accepted: the warning in `GET /t/<slug>/` says so (ADR 0070) |
| `?routed=` matches every monitor of the organization on each page | measured: 20 to 126 ms at 1,000 monitors, by how many routes there are, and 86 to 559 ms at 5,000 | accepted: ADR 0070 says when to revisit |
| After a rollback the previous release ignores routes | every alert goes to every active organization destination; a team a route names cannot be deleted there (500, nothing changed) | accepted for one release (ADR 0070) |
| Incidents open across the upgrade to destinations get no ending | their opening went to `PULSE_WEBHOOK_URL`, so no destination is owed it; after a rollback alerts go there again and pending deliveries wait | accepted for one upgrade (ADR 0054) |
| A `closed` alert names who deleted the monitor | the email, or the API key's prefix, in Slack and mail, which leave Pulse | accepted: the text approved for ticket 47 (ADR 0054) |
| `alerts.status`, `attempts` and `sent_at` stay unused | the previous release still writes them | dropped by the next release (ADR 0054, ADR 0041) |
| A lost delivery message is sent about 3 minutes late | broker down at the commit, Redis emptied, a worker killed mid-attempt: the sweep queues it 2 minutes after it was due, or once its lease ran out, within a minute, plus its wait in the queue | accepted: ADR 0062 |
| No sweep runs while the `deliveries` queue is more than a minute deep | its message expires unread, so a lost message waits until the backlog drains | a column saying when a row was last swept, if the queue stays deep (ADR 0062) |
| An attempt is bounded per network step, not in total | a receiver trickling bytes holds a `deliveries` process up to the hard limit (2T + 5 s; a mail's 13 reads), which kills it | accepted: ADR 0054, as ADR 0045 for mail |
| A delivery past its age limit with a future `next_attempt_at` expires when due | a `Retry-After` or an hourly slot, up to 60 minutes after the limit | accepted: the claim is the one decider (ADR 0062) |
| An organization sends at most two deliveries at once, one per destination | a burst to many destinations goes out in turn, each refused claim tried again 2 s later | when a customer needs more: `concurrent_deliveries` per organization (ADR 0054) |
| An emptied destination stays while a delivery or a route names it | the purge removes its secret, its configuration and its deliveries' text but keeps its name, type and scope for the delivery log, and its name can say who it reaches. It goes the night after nothing names it | an admin deletes its routes (ADR 0070), and the deliveries' retention, not built (ADR 0063); accepted: ADR 0059 |
| A destination's private host is trusted whatever it resolves to, for every organization | `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS` is one list; empty in production | per-organization grants (ticket 54) |
| A manual retry refused only under its lock has spent a count | its delivery changed between the check before counting and the one under the lock (a claim, a switch-off, another retry) | accepted (ADR 0063) |
| A delivery's `cycles` are as old as the audit log keeps | they are read from the `delivery.retried` entries; with an audit retention shorter than the deliveries', the oldest cycles are no longer told apart | a cycle stored on the delivery, if audit retention is set shorter (ADR 0063) |
| An opening retried in the instant its incident's ending is inserted may get no ending | its opening expired untried, so the ending owed it nothing, and neither transaction sees the other's row; the opening still says the incident ended | accepted (ADR 0063) |
| The delivery log is for the owner and admins only | a member gets 403 on `/deliveries/`, though the alerts view shows them each alert's deliveries by destination name | personal destinations (ADR 0063) |
| No route can be made a fallback yet | an opening that reaches nobody says `no_matching_route` | routes in the API (ADR 0070) |
| A fallback at 5 minutes can be a minute late, later behind a deep queue | the sweep decides it unless a worker's next attempt does first; no sweep runs while the `deliveries` queue is more than a minute deep; at most 20 per organization and sweep, no turn after its first 30 s, the next sweep starting after the last organization that began one; later still, by up to an hour, once failed attempts have used up the organization's hour | accepted: ADR 0070 |
| Both the first destination and the fallback can be told | the first answers after the fallback was decided | accepted: the message says which is the fallback (ADR 0070) |
| A fallback can fail too | one level, and no escalation when nobody reacts | accepted: ADR 0070 |
| A deleted monitor's alerts are not listed | `/monitors/<id>/alerts/` answers 404 until it is restored; its deliveries stay in the log | accepted: as every read of a deleted monitor (ADR 0048) |
| Alerts from before destinations show no deliveries | `routed` is null: they went to `PULSE_WEBHOOK_URL`, which kept no row per receiver | accepted (ADR 0063) |
| A destination's test does not wait for its pacing | a test may reach a receiver beside a delivery | accepted (ADR 0063) |
| A lost publish of a destination's test is not retried | the `202` stands and nothing records the test | accepted: ask for another (ADR 0063) |
| Two tests of one destination can come seconds apart | fixed windows reset at the clock minute (ADR 0016) | accepted (ADR 0063) |
| A failure on Pulse's side shows the destination `failing` | the relay down or the mail hour full, with that reason | accepted: the reason says whose fault (ADR 0063) |
| A destination is tested at creation only | a new URL is not tested by itself | when an admin asks for it (ADR 0063) |
| Deliveries are kept with no retention of their own | the log grows with every alert until its organization is purged; a monitor's purge strips its deliveries and keeps them (ADR 0059) | the deliveries' retention (ADR 0063) |
| A purged monitor's delivery history is stripped, not anonymous | its ids and times stay, joinable to its daily figures and audit entries; a destination's display name stays while deliveries reference it | accepted: ADR 0059, "Delivery history after a purge" |
| A worker can still send once after its last read | between the check right before the request and the request itself, a paused worker can send a delivery whose lease passed or whose monitor was purged meanwhile; Pulse holds no transaction across a network call | accepted: ADRs 0054, 0059 |
| An invite mail lost by a killed worker or a broker outage stays `queued` | the person gets nothing until someone resends | a sweep that requeues old `queued` invites (ADR 0050) |
| An invite's `sent` means the relay took it | bounces are not seen | bounce handling (ADR 0050) |

### Planned: limits the planned design keeps (ADRs 0034 to 0039)

| Limit | Effect | Where it is addressed |
| ----- | ------ | --------------------- |
| Probes measure Pulse's own requests | one request every `interval_s` from Pulse's host: a 503 count is Pulse's requests that got a 503, not a share of the service's users, and an hour's p95 at one check a minute is its 4th-slowest check | accepted: real traffic's error rates and latencies belong to the service's logs or metrics; every endpoint that reports them says so |
| A target that needs credentials cannot be monitored | the URL may not carry a user name or password, and no other credential field exists | later: authenticated checks, with write-only credential fields (ADR 0036) |
| Checks from before the maintenance mark count their windows | figures over those days include planned work | accepted: nothing can tell them apart (ADR 0037) |
| Hours rolled up before the counts per code exist have none | their status codes and causes are `{}` | accepted: only development and load-test databases have such hours (ADR 0038) |
| A failure that spares the references is the service's | with every reference of the scope answering, a connection failure is `down`, so a failure of another path Pulse takes still opens an incident | later: checks from several locations (ADR 0057) |
| A real outage during Pulse's own network failure shows as `unknown` | while a scope's references fail, its failed checks are `invalid`, and the monitor turns `unknown` at the freshness limit, not `down` | accepted: Pulse cannot judge then (ADR 0057) |
| A scope without references is judged as before | with no reference set, every connection failure is `down`, Pulse's own included | accepted: references are the operator's choice (ADR 0057) |
