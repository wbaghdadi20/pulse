# Design: teams, roles in two scopes, and signals beyond up and down

- Status: **accepted**, 2026-12-02. Decided by the owner. Built so far: P2, "Teams and the monitors they own" (ADR 0034, its amendment of 2026-12-02), P0, "No credentials in monitor URLs" (ADR 0036, its amendment of 2026-12-02), C1, "A check's outcome" (ADR 0037, its amendment of 2026-12-02, which also adds `monitors.maintenance_started_at`), P3, "Roles and who may do what" (ADRs 0035 and 0036, their amendments of 2026-12-02), C2, "Status codes and causes kept per hour" (ADRs 0038 and 0024, their amendments of 2026-12-03, with the storage measured), P4, "Invites and role changes" (ADR 0040, and the amendments of ADRs 0029 and 0035 of 2026-12-03), P5, the first part of "Team leads and team members": creating, renaming and deleting teams and moving monitors (ADR 0034, its amendment of 2026-12-03; where 4.4 puts organization actions in the view's `Allows`, those four routes check in their services, so that a 404 and a 400 come before the 403: ADR 0036, its amendment of 2026-12-03), P6, its second part: a team's people, leaving, and the caller's teams in `GET /t/<slug>/` (ADR 0034, its second amendment of 2026-12-03; on adding, the role's 403 comes before the 400 of an email no active member has: ADR 0036, its second amendment of that date), C3, "Expected status classes and codes" (ADR 0037, its amendment of 2026-12-03), C5, "Status codes and outcomes through the API" (ADR 0038, its second amendment of 2026-12-03, with its cost measured), and C4, "Slow responses: a degraded state and its own incident" (ADR 0038, its third amendment of 2026-12-03, and the amendments of ADRs 0004, 0009 and 0025 of the same day); nothing else. The decisions of section 1 are requirements. Every question for the project owner is decided (0.2): Q1 and Q5 on 2026-12-01, Q2 to Q7 on 2026-12-02; a review of the open choices the same day changed Q3 and added Q8 to Q12, all taking its recommendations. The rest are engineering choices, each with its options, for the mentor to confirm or change. The reviewer's review of the same day closed ten gaps without changing any decision of the owner (0.4).
- Recorded as [ADR 0034](../adr/0034-teams.md) (teams), [ADR 0035](../adr/0035-roles-in-two-scopes.md) (roles in two scopes), [ADR 0036](../adr/0036-visibility-inside-an-organization.md) (who sees what), [ADR 0037](../adr/0037-check-outcomes-and-expected-status.md) (a check's outcome, the expected status, and checks during maintenance), [ADR 0038](../adr/0038-slow-responses-and-status-codes.md) (slow responses, status codes kept per hour, and the states of the public page) and [ADR 0039](../adr/0039-limits-as-data-and-api-keys.md) (limits read through one function, and API keys), all accepted; 0035, 0036, 0037 and 0038 built, 0034 built in part, 0039 not built. [ARCHITECTURE.md](../../ARCHITECTURE.md) describes the system as it runs; what is still open is in [docs/HANDOVER.md, _Planned and not built_](../HANDOVER.md#planned-and-not-built).
- Describes the code on `main` (`3283508`): the sessions work (PRs #49 to #51 and their follow-ups, PR #53), the backups (PR #52) and the split of `orgs` by subject (P1, PR #55) are merged. It builds on two pieces of work that are not merged: the parked roles branch `feat/roles` (closed PR #43, its own commits `64c42de^..0060636`) and the invites work, "Invites and role changes" (8.2).
- For: the engineer who will build it (junior to mid) and the mentor who reviews it. Every term is explained at first use and in the glossary (0.3).

---

## 0. Summary

### 0.1 What is decided, in one screen

**Teams.** An organization gets teams (ERP, Payroll). A person keeps **one membership per organization**, with an **organization role** (owner, admin, member), and may join **any number of teams** in it, with a **team role** in each (lead, member). Roles have two scopes instead of one ladder. The project owner's ladder "owner > admin > team lead > member" still holds as an order of power: the owner and admins can do everything a lead can, in every team; a lead's extra powers stop at the edge of their team. The project owner's own sketch (membership = organization + team) is laid out next to this in 3.1, with what each gives and costs.

**Monitors belong to a team, or to the organization.** A monitor is in at most one team. One in no team is the organization's, such as the company website or single sign-on: only the owner and admins change it, every member reads it, and its alerts go to the organization's default destinations. Nobody gets a default team: existing monitors stay at organization level until an admin moves them into a team. The optional assignee is renamed `contact`, the person to ask about the monitor; it gives no rights and no longer decides who may see it.

**Who sees what.** Everyone in an organization can read everything in it. Teams decide who may change what and, later, who is alerted; they are not walls. A separate organization is the wall, as today: a client whose staff must log in gets an organization of its own. Every read goes through one function, so a per-team "members only" switch can be added later; it is not built now. Credentials stay out of what the API answers: a monitor URL with a user name or password (`https://user:password@host/`) is refused, and every credential field added later is write-only.

**Who may change what.** A member in no team reads everything and changes nothing. A team member creates and changes the team's monitors (their thresholds and expected status included), runs a check now, sets maintenance for up to 24 hours and, once built, acknowledges incidents. A lead, an admin or the owner also deletes, publishes, sets the contact and the team's defaults, chooses a monitor's alert destinations, sets longer maintenance and adds or removes the team's members. Nobody sets maintenance more than 92 days ahead. A monitor in no team is changed by the owner and admins only.

**Signals.** Each check gets an **outcome**: `up`, `degraded` (answered as expected but slower than its threshold) or `down`. When Pulse cannot check at all it stores nothing, and the planned `unknown` state shows that silence; a fourth outcome for faults Pulse can name as its own (`invalid`) is defined but deferred until such a cause exists (5.2). The expected answer is a set of **status classes** (`2xx`) and/or **specific codes** (`301`): any code from 200 to 599, registered or not; `1xx` is never expected, since a final answer is never 1xx. Whatever arrives from 100 to 999 is recorded; a code from 600 to 999 is always `down` and counts under a class of its own, `other`. A code's name comes from Python's `http.HTTPStatus`, never from the server's text. A slow-response threshold set on the monitor, or as its team's default, makes slow checks `degraded` and opens an incident of its own kind, `latency`, separate from the `availability` incident; the public status page shows `degraded` and the latency incident's cause. The hourly roll-up keeps counts per status code, per cause and per outcome, so they outlive the 7 days raw checks are kept, and a new endpoint reads them over 7, 30 or 90 days. A check run during maintenance is recorded as such and left out of uptime, with the maintenance share shown next to it, and the public page shows `maintenance`.

**Limits and API keys.** Every limit that can differ per organization (monitors, keys, tags, request rates) is read through one function, `limits_of(organization)`, with defaults in code now and values per organization later; what the operator sets is kept apart from what an organization's admins choose. Scripts get API keys of the organization or of a team, `pulse_key_` with a checksum, stored hashed, counted per key and per organization (ADR 0039).

**Allowed values** (roles, status classes, outcomes, incident kinds) are defined once in code and appear as `enum` in the OpenAPI schema; expected specific codes are integers from 200 to 599.

**Not now**: services, environments and labels under teams (3.4 shows how they are added later without moving data), the per-team "members only" switch, credential fields for authenticated checks, a viewer role, custom roles, the `invalid` outcome, degradation by error rate over a window, per-team reliability targets (3.9 shows the path), scheduled or recurring maintenance windows, scoped or personal API keys, plans and billing.

### 0.2 Decisions of the project owner

Seven questions were put to the project owner. Q1 and Q5 were answered on 2026-12-01; Q2, Q3, Q4, Q6 and Q7 were decided on 2026-12-02, each taking the recommended answer. An independent review of the choices still open was decided the same day, the owner taking all of its recommendations: it changed Q3 (a monitor's team becomes optional; the first answer is kept below as an option, with the reasons it was set aside) and added Q8 to Q12. Decided by the owner; open to the reviewer's comments in this pull request. Each entry gives the decision, the options with what each gives and costs (the chosen one first), why it was chosen, with an example, and when to revisit it; the section under "Where" holds the full comparison. P0 to P6 and C1 to C5 name pull requests (9.1), never questions.

| # | Question | Decision | Where |
|---|---|---|---|
| Q1 | Roles in two scopes, or "membership = (organization, team)" with one ladder? | Two scopes (option A of 3.1), 2026-12-01 | 3.1, ADR 0035 |
| Q2 | Who reads what inside an organization? | Everyone reads everything; one read function, so a per-team switch can come later (not built); a client that logs in gets its own organization; no credentials in monitor URLs; later credential fields write-only | 4.2, ADR 0036 |
| Q3 | Does every monitor belong to exactly one team? | No: at most one; a monitor in no team is the organization's, changed by the owner and admins only; four guardrails. Changed on 2026-12-02 from "yes, with 'General' first" | 3.3, ADR 0034 |
| Q4 | How is the expected status written, and which codes are allowed? | Classes and/or codes; any code from 200 to 599, registered or not; no `1xx`; 600 to 999 recorded, `down`, counted under `other`; names from `http.HTTPStatus` | 5.3, ADR 0037 |
| Q5 | Does a slow but correct answer count as up? | Yes, with slowness as its own share, 2026-12-01 | 5.10, ADR 0037 |
| Q6 | What may a member in no team, a team member and a lead do? | In no team: read only. Team member: the monitor's own settings, check now, maintenance up to 24 hours, acknowledging once built. Lead and above: delete, publish, team defaults, alert destinations, team membership | 4.3, ADR 0035 |
| Q7 | Does the public page show `degraded` and a latency incident's cause? | Yes to both | 5.8, ADR 0038 |
| Q8 | What is the optional person on a monitor called? | `contact`, renamed from `assignee` before it reaches the API; no rights | 3.3, ADR 0034 |
| Q9 | Which development data does `make seed` create? | In `acme`: an owner, an admin, a lead and a member of ERP, a member in no team; `shop` and `shop deep` at organization level, `flaky` in ERP; nobody leads two teams | 8.1 |
| Q10 | How is maintenance limited, shown and counted? | 24 hours from a window's start for team members, longer for leads and above, 92 days at most for everyone; `maintenance` on the public page; checks during it recorded from C1 on and left out of uptime, the maintenance share shown, except during an outage that began before the window (added after the reviewer's review, confirmed by the owner on 2026-12-02) | 4.3, 5.6, 5.10, ADRs 0035, 0037, 0038 |
| Q11 | How do API keys look, how are they kept and counted? | `pulse_key_` + base62 with a checksum, sha256 stored, shown once; counted per key and per organization, never per address except for failed attempts (added after the reviewer's review); one table of key kinds | ADR 0039 |
| Q12 | What to provide now for paid or metered features later? | Every limit that can differ per organization read through `limits_of(organization)`; one counting point; operator limits apart from the organization's settings; no billing | ADR 0039 |

#### Q1. Roles in two scopes (decided 2026-12-01)

**Decision.** A person keeps one membership per organization, with an organization role (owner, admin, member), and joins any number of its teams with a team role in each (lead, member).

| Option | Gives | Costs |
|---|---|---|
| **A. Two scopes** (chosen) | Every rule and query that exists stays: one membership per person per organization, one row from authentication; a team role never contradicts an organization role | Two places to read a person's powers, combined by one function (4.4) |
| B. One membership per (person, organization, team), one ladder (the project owner's sketch) | One table, one role per row | Two rows of one person can carry different organization roles; the one-membership rule goes, and everything that asks for "the caller's membership here" gets several rows |
| C. One ladder on the membership, team rows without a role | The four words are one column | A lead is a lead of every team they are in; it needs A's team role as soon as two teams exist |

**Why.** It keeps what authentication, sessions and invites already rely on, and the ladder "owner > admin > team lead > member" still holds as an order of power. Example: Dan leads Payroll and is a plain member of ERP. Under A that is two rows of the team table and one Acme membership. Under C it cannot be said. Under B Dan has two Acme memberships, and nothing says which one answers "may Dan invite someone?".

**When to revisit.** "Everyone must be in exactly one team" becomes a rule: add it over A ("an organization member is in at least one team"), not a change of shape.

#### Q2. Who reads what (decided 2026-12-02)

**Decision.**

- Everyone in an organization reads everything in it: teams, rosters, every monitor with its checks, uptime, breakdown and incidents (V1 of 4.2). Teams decide who changes what and, later, who is alerted.
- Every read of a monitor goes through one function, `monitors.services._monitors(caller)`, so a per-team "members only" switch is a change to one function later. The switch is not built now.
- A client whose staff must log in gets an organization of its own, not a team in the company's.
- A monitor URL with a user name or password (`https://user:password@host/`) is refused (P0, 9.1). The `url` help text says every member of the organization reads it and it must not carry a token.
- Every credential field added later (a header, a password for an authenticated check) is write-only: never returned (a `"set": true` marker instead), kept when an update sends `null`, never logged or put in an alert, encrypted at rest, and no role can reveal it.

| Option | Gives | Costs |
|---|---|---|
| **V1. Everyone reads everything; one read function; credentials kept out of answers** (chosen) | Dependencies across teams are visible; one read path; refusals are honest 403s; a credential is out of every answer, not only out of other teams' | Every member reads every URL, assertion and roster email; a token in a URL's query string cannot be detected and is read by everyone; a target that needs credentials cannot be monitored until authenticated checks exist |
| V2. Team-scoped, fixed: a person reads their own teams' monitors, the owner and admins everything (the project owner's earlier lean) | Least privilege; URLs stay inside the team | Every read filters (list, detail, uptime, breakdown, incidents, summary, audit, teams); a member in no team sees nothing; a shared team everyone reads cannot be expressed |
| V4. V1 with the per-team switch built now | Either default, per team | V2's filter and tests for both values, for a switch no team would set while organizations have one team |
| V5. Team-scoped reading, anyone may join any team (Sentry's open membership) | Open in practice, closable | In Pulse joining a team grants changes, not only reads |
| A client as a team in the company's organization | One organization, one view across clients | Team names, rosters, the summary, the audit log and every later feature must filter by client; one forgotten filter shows client A to client B, which one schema per organization exists to prevent |
| Credentials accepted in URLs, as today | A password can be put in the URL of a target that needs one | Every reader of the monitor reads the password; team scoping would only narrow who does (the team, admins, backups) |

**Why.** Someone on call needs to see what their service depends on, and comparable tools keep teams open by default; what their users regret is having no way to close a part, which the one read function keeps cheap. The secret in a monitor is a credential, and refusing it removes it from every answer, which hiding monitors from other teams would not. Example: at 2 a.m. Dan, on call for Payroll, sees Payroll's login failing and ERP's `erp-login` failing in the same minute. Both use single sign-on, so he calls its owner instead of debugging Payroll; under V2 he would see Payroll's monitor only. And `https://deploy:s3cret@erp.example.com/health` answers 400 on `url`, so that password is never in an answer, a log line or a screenshot.

**When to revisit.**

- Two groups in one organization must not see each other, and a separate organization is too much: build the switch (`visibility`: `organization`, the default, or `members`) in `_monitors(caller)`.
- A client's staff must log in: its organization, then a `viewer` role for staff who only look (4.6).
- Authenticated checks are built: their credential fields are write-only from the first version.
- Tokens found in URLs' query strings (a count of `token=`, `key=` or `secret=` in `monitors.url`, per organization): credentials in headers, then refusing such parameters.

#### Q3. A monitor's team (decided 2026-12-02, changed the same day after the review)

**Decision.** A monitor belongs to at most one team (`monitors.team_id`, null allowed). A monitor in no team is the organization's, an organization-level monitor: the owner and admins create, change, move, publish and delete it, every member reads it, its alerts use the organization's default destinations, and its slow-response threshold is its own (there is no team default above it, and the organization-wide default stays deferred, 10.3). The owner's wording, "thresholds fall back to organization defaults", is read as: the monitor's own threshold, then the organization's default once that exists; N and M (`PULSE_FAIL_THRESHOLD`, `PULSE_OK_THRESHOLD`) are already the same for every monitor. Building the organization latency default now is the alternative; the review advised against it, and its signal to revisit is in 5.4 and 10.3. Nobody gets a "General" team and nothing is backfilled: the migration leaves every existing monitor at organization level, and admins create teams and move monitors into them. Four guardrails:

1. `team_id` must be sent when a monitor is created; `null` is allowed. A script has to say where its monitor goes.
2. Only the owner and admins change organization-level monitors (4.3).
3. A team that still has monitors cannot be deleted (409, `PROTECT`): its monitors never fall back to organization level silently.
4. The leftovers stay visible: `?team=none` lists the organization-level monitors, and the organization summary counts them.

This replaces the first answer of the same day, "every monitor in exactly one team, 'General' first, led by an admin", which is kept below as an option. Everything that depended on it is gone from this design: "General" in sign-up, the migration, the seeds and the fixtures, the owner as its first lead, and the backfill.

| Option | Gives | Costs |
|---|---|---|
| **Optional; organization level for the owner and admins; the four guardrails** (chosen) | One migration (a nullable column and its index). No backfill, no "General" in sign-up, the seeds or the fixtures, and no team row for the owner to keep in step | A `team: null` row in reports and filters. Monitors can pile up at organization level. A team member on call cannot touch an organization-level monitor |
| Required; "General" first, for shared monitors, led by an admin (the first answer of 2026-12-02) | A team on every monitor, guaranteed by the database | Three migrations (the deferred foreign key blocks `SET NOT NULL` in the transaction of the backfill). "General" made by sign-up, the migration, the seeds and the fixtures, with the owner as its first lead; it can become a catch-all that looks like a real team in every report |
| Required, nothing created for you | Every monitor owned | No monitor can be created before a team exists |
| A monitor in several teams | A shared dependency belongs to every team that uses it | Whose lead decides, whose default applies and whose routes fire become rules of their own; per-team figures no longer add up |

**Why.** The first answer rested on the argument that an optional team gives "every feature keyed by team a second branch". Feature by feature, most of those branches exist anyway, because a new team has no settings either:

| Feature | Team required, with "General" | Team optional |
|---|---|---|
| Permissions | the team table | with no team, `require(...)` already falls back to the organization table (4.4): owner and admins yes, members no. The decided rule, with no new code |
| Alert routing | team routes, else the organization default (needed for every new team anyway) | the same fallback |
| Latency threshold | the monitor's, else the team's | the same, skipping the team when there is none |
| Reports "by team" | one row per team | plus one `team: null` row; totals still add up, since a monitor is in at most one team |
| Per-team targets later | one per team | the same; organization-level monitors count in the organization's figure |
| Filter | `?team=3` | also `?team=none` |

And the two directions are not equally cheap. Optional to required later is "create 'Shared', `UPDATE monitors SET team_id = <id> WHERE team_id IS NULL`, then `SET NOT NULL`", and the null branches become dead code; required to optional breaks every place that assumes `monitor.team` exists. Comparable products agree that what pages people must be routed, while folders, groups and teams are usually optional (Better Stack's monitor group and Datadog's team are optional; UptimeRobot's "ungrouped" is a group with no name; Grafana is the exception, requiring a folder for alert rules); Pulse keeps the routing guarantee through the organization's default destination and its "not routed" warning, not through teams. Example: after the migration Acme has 12 monitors at organization level. Bob, an admin, creates ERP, makes Erin its lead and moves the 9 client monitors in. The website and single sign-on stay at organization level, changed by admins and alerting the organization's default destination; a team that wants to run one of them asks for it to be moved.

**When to revisit.** More than half of an organization's monitors still have no team 30 days after its second team exists, or admins edit organization-level monitors for members more than once a week (from the audit log, once it exists). Then move them into a "Shared" team, or make the team required with the backfill above.

#### Q4. Status codes (decided 2026-12-02)

**Decision.**

- The expected answer is a list of status classes and a list of specific codes; an answer passes when its code or its class is listed. New monitors expect `2xx`; existing ones keep their exact code.
- A person may expect any integer from 200 to 599, never checked against the registry of assigned codes. `1xx`, as a class or as codes 100 to 199, is refused as an expectation.
- Pulse records whatever code arrives, from 100 to 999. A code from 600 to 999 is always `down` with `wrong_status`, whatever the monitor expects, and the breakdown counts it under a sixth class key, `other`. That this holds even when the monitor's assertions hold is an engineering reading of "judged down", confirmed by the project owner on 2026-12-02.
- A code's name (503, "Service Unavailable") comes from Python's `http.HTTPStatus`, `null` for a code it does not name (520); the server's own reason text is never stored or shown.

| Option | Gives | Costs |
|---|---|---|
| **Classes and codes; any code from 200 to 599; 600 to 999 recorded and `down`; names from `http.HTTPStatus`** (chosen) | "Any 2xx", "200 or 301", "2xx or 404"; codes in real use but not registered work; nothing to maintain; the target cannot put text into Pulse's answers | Two lists to explain; a mistyped code inside the range (209 for 200) is not caught; a code with no registered name shows `null` |
| One code, as today | Simple | 204 or 301 fail unless set; no "any 2xx" |
| Registered codes only | Typos caught | Refuses codes in real use (Cloudflare's 520 to 526, nginx's 494 to 497); the registry changes (104 is listed as temporary, past its date), so a code accepted one month is refused the next |
| 100 to 599, `1xx` included, as decision 5 lists the classes | The decision's literal list | A monitor expecting 1xx is `down` forever: a final answer is never 1xx (RFC 9110, section 15) |
| 600 to 999 judged by the expectation, or counted in no class | Nothing special to build | Pulse could report `up` for an answer the standard calls invalid, or the class totals would no longer add up to the codes |
| The server's reason text | What the server said | Free text from the target in Pulse's answers; empty on many servers, and HTTP/2 has none |

**Why.** The standard asks a client to understand any code by its class, and real servers answer codes the registry does not list. Example: a service behind Cloudflare that answers 522 while its origin is down can be alerted on like any code, under `5xx`; a monitor set to expect `102` is refused at once instead of being down forever; a proxy that answers `999` makes the check `down`, and the breakdown shows `{"code": 999, "name": null, "checks": 3}` and 3 under `other`.

**When to revisit.** Someone needs invalid codes told apart from wrong ones in alerts: a cause of their own instead of `wrong_status`. Someone asks to fail on a code inside an expected class (429 among `4xx`): a deny list, one more array (5.3).

#### Q5. Uptime once `degraded` exists (decided 2026-12-01)

**Decision.** A slow but correct answer counts as up; slowness has its own figure, `slow_percent`.

| Option | Gives | Costs |
|---|---|---|
| **Degraded counts as up; slowness has its own figure** (chosen) | Uptime keeps meaning "answered correctly", and its formula does not change | Two numbers to read |
| Degraded counts as down | One number punishes slowness | A slow day looks like an outage; a threshold change rewrites the uptime story |
| Weighted, as Apdex (slow counts half) | One blended score | Hides which half moved |

**Why.** Slowness and outages are different problems, and one number would hide which one happened. Example (SG-6): 100 checks, 4 down, 6 slow: uptime 96.00, slow 6.25. Under "degraded counts as down" uptime would read 90.00, though 96 of the 100 checks were answered correctly.

**When to revisit.** A latency target is asked for: it uses the slow share (3.9).

#### Q6. Members and leads (decided 2026-12-02)

**Decision.** The value of the maintenance limit, 24 hours, is an engineering choice taken from the research's example; the decision is that a team member's maintenance is limited in time. Setting a monitor's contact (named "assigning" when Q6 was asked) is a lead's, as in the research's table of permissions. Q3's optional team and Q10's limits add to it: a monitor in no team is changed by the owner and admins only, and nobody sets maintenance more than 92 days ahead.

- A person who joins an organization is in no team until a lead or an admin adds them. In no team they read everything and change nothing.
- A team member creates and changes the team's monitors (their thresholds and expected status included), runs a check now, opens an incident by hand on a monitor that is not public, sets maintenance for up to 24 hours and, once built, acknowledges incidents.
- A lead, an admin or the owner also deletes a monitor (until soft delete makes it restorable), publishes (makes a monitor public or private, renames a public one, opens an incident by hand on a public one), sets its contact, sets the team's default thresholds, chooses a monitor's alert destinations and tests them, sets maintenance longer than 24 hours, and adds or removes the team's members. Making someone a lead stays with admins and the owner.

| Option | Gives | Costs |
|---|---|---|
| **As above** (chosen) | Everyday work on a monitor stays with the people who run the service; what reaches beyond one monitor, or cannot be undone, is the lead's call | Two steps to onboard (invite, then add to a team); a member asks the lead to delete or publish |
| Every new member joins a default team | One step to onboard | That team becomes a catch-all where everyone may change everything |
| A member in no team sees nothing | Least privilege | Consistent only with team-scoped reading; a newcomer cannot see what to ask for |
| A team member reads only; the lead changes everything | Changes go through one person | The lead makes every change, or every member becomes a lead; nobody on call can adjust a monitor at night |
| Deleting, publishing, team defaults and destinations for every team member | Fewer steps | Anyone in a team can switch off its monitoring, write on the public page, change every monitor's threshold at once, or send incident data to any URL |
| Maintenance without a limit | Fewer steps | A member can set it years ahead, silencing a monitor as surely as deleting it |

**Why.** Each lead-only action reaches beyond one monitor's daily work: deleting removes the team's coverage and cannot be undone yet; publishing writes on the public page; a team default changes every monitor of the team; a destination decides who is woken up and sends incident data to a URL; team membership grants changes. Example: Carol, once added to ERP as a member, deploys at 22:00. She sets maintenance for 30 minutes, checks `erp-login` now after the deploy, and raises `erp-report`'s threshold to 1,500 ms because that report is slow by nature: all 200. Deleting `erp-login`, making it public, or a maintenance of three days answers 403 for her and 200 for Erin, who leads ERP.

**When to revisit.** Soft-deleted monitors can be restored: open deleting to team members. Members ask leads to extend maintenance more than once a week (from the audit log, once it exists): raise the 24 hours or make it a setting. New people are added to a team right after joining, most of the time: invites name a team.

#### Q7. The public status page (decided 2026-12-02)

**Decision.** The public page shows `degraded` while a monitor's latency incident is open and its availability incident is not, and it publishes a latency incident's cause ("3 checks in a row slower than 800 ms (team default)"), as it publishes availability causes today.

| Option | Gives | Costs |
|---|---|---|
| **`degraded` shown, the cause published** (chosen) | Visitors see what they feel: slow, not down; the cause of an automatic incident is written by Pulse, not typed by a person | The threshold and where it comes from become public text; pages that embed the status JSON must handle a third value |
| `degraded` shown as `up` on the public page | Visitors see two states, as today | The page says "up" while visitors wait seconds; the team knows more than the page tells |
| `degraded` shown, a latency incident's cause kept private | No threshold made public | Amber with no explanation |

**Why.** A status page is for the service's users, and slowness is what they feel; "degraded performance" is the usual word on public pages (Statuspage). A cause typed by a person is still guarded: opening an incident by hand on a public monitor needs a lead (Q6). Example: `erp-login`, public, answers in 1.2 s for three checks: the page shows amber with "3 checks in a row slower than 800 ms (team default)", and visitors know the service is slow, not down.

**When to revisit.** A team asks to keep a monitor's slowness off its public page: a per-monitor choice of which kinds the page shows. Pages that embed the status JSON break on the new value: the release notes and the `state` help text, which says from C4 on that values may be added (5.8).

#### Q8. The person to ask: `contact` (decided 2026-12-02, after the review)

**Decision.** The optional `assignee` is renamed `contact`: the person to ask about the monitor, any active member of the organization, granting no right. On `main` it is a model field only, in no serializer and not in `docs/openapi.yaml`, so no client has ever seen it. With teams (P2) it becomes `monitors.contact_id`, `contact: {"id", "email"} | null` in answers (read-only), and `contact_problems()` in the tests. The routes that set and clear it, `PUT` and `DELETE /monitors/<id>/contact/`, with `?contact=none` and `contact` in a create body, are built by the ticket "Assign, release, transfer ownership", which keeps its title and speaks of the contact (7.1); the routes' filter `contact_id` comes with "Organization routes, severity and the default destination". The creator is the default contact; a monitor created with an API key has none, unless its body names one (once "Assign, release, transfer ownership" lets a body name the contact).

| Option | Gives | Costs |
|---|---|---|
| **`contact`** (chosen) | Says what it is; Datadog's catalog keeps the same split, a team that owns apart from contacts | A column rename and the tickets' words. Grafana's "contact points" are destinations: a small risk of confusion |
| Keep `assignee` | Nothing to rename | Suggests work and rights it no longer gives, and takes the word PagerDuty and Jira use for "who is handling this incident", which Pulse will want for acknowledging |
| `owner` | Familiar | Clashes with the `owner` role and with "the team owns the monitor" |
| Drop it | One idea of ownership | Rewrites agreed tickets (personal routes for "my monitors", the routes' filter, clearing on removal) for no gain now |

**Why.** A name that promises nothing it does not give, chosen while renaming is free. Example: Erin is the contact of `erp-login`; when it moves from ERP to organization level she stays its contact, and she can no longer change it, because her role in ERP no longer applies.

**When to revisit.** People ask for one contact per team instead of per monitor: route by team and drop the column.

#### Q9. Development data (decided 2026-12-02, after the review)

**Decision.** `make seed` (development only, idempotent, passwords as today) keeps `globex` with its owner only, so that another organization answers 404, and gives `acme` one account per kind of power:

| Account | Organization role | Team | What to try with it |
|---|---|---|---|
| `owner@acme.test` | owner | none | everything, owner-only actions included |
| `admin@acme.test` | admin | none | teams, moves, organization-level monitors |
| `lead@acme.test` | member | lead of ERP | deleting, publishing, maintenance beyond 24 hours, adding a member |
| `dev@acme.test` | member | member of ERP | changing `flaky`, check now, 24 hours of maintenance; 403 on deleting it and on `shop` |
| `member@acme.test` | member | none | reads everything, 403 on every change: the state of every new invitee |

`shop` and `shop deep` stay at organization level and public, so the phase-1 demo is unchanged. `flaky` (`http://flaky:8000/`) goes in ERP, private, with `dev@acme.test` as its contact; its modes let the lead and the developer cause incidents. Once "Quotas per organization" exists, the seeded organizations get `min_interval_s` 10, since `shop` is checked every 10 s.

| Option | Gives | Costs |
|---|---|---|
| **One account per kind of power, one team** (chosen) | Every row of the role table can be tried by hand | Five accounts to remember (printed by `make seed`) |
| The same in every seeded organization, with a second team "Platform" (the first draft) | Symmetry | More rows for nothing that `acme` does not already show; `globex` is there to answer 404 |
| Someone leading two teams | Shows that powers add up | The per-role tests cover it, and `shop` already gives every team role a monitor that is "not yours" |

**Why.** The seed is for trying the rules by hand, and each account answers one question. **When to revisit.** A rule that needs a second team to be tried by hand (routing by team): add one then.

#### Q10. Maintenance windows (decided 2026-12-02, after the review)

**Decision.**

- Maintenance starts now and ends at `maintenance_until`. A team member may set an end at most 24 hours ahead (`MEMBER_MAINTENANCE_LIMIT`; counted from the window's start, below); a lead, an admin or the owner further (`LONG_MAINTENANCE`); nobody more than 92 days after the request (`MAX_MAINTENANCE`, 400 on `maintenance_until`). Whoever may change the monitor may end it. Every change is audited with its old and new end, once "Audit recording" is built.
- The public status page shows `maintenance` while a window is open, unless an incident is open, which wins: an outage that began before the window is still an outage. Members list the monitors in maintenance with `?in_maintenance=true` (C4).
- A check run during maintenance is recorded as such, `checks.during_maintenance`, from C1 on, and the hourly rows count them (`maintenance_checks`, `maintenance_failures`, `maintenance_degraded`). Uptime leaves them out, and `maintenance_percent` is shown next to every `uptime_percent`, so a long window cannot quietly flatter the figure (5.10).
- The 24-hour limit guards against mistakes only. A team member can silence a monitor in other ways the role allows: end the window and open a new one (two audit entries a minute apart), point `url` at something that always answers, set `interval_s` to a day (an incident then takes three days), or expect `5xx`. The real guards are the audit trail and visibility: the public `maintenance` state and the filter.

Added after the reviewer's review the same day, engineering details that apply the decision above; the second changes what uptime leaves out, so it was put to the owner, who confirmed it on 2026-12-02:

- **The window's start is kept**, `monitors.maintenance_started_at`, set by the write that opens a window. A team member's 24 hours count from it, so moving the end forward every day does not keep a monitor silent; a team member may shorten or end any window, a lead's included (4.3).
- **An outage that began before the window still counts in uptime.** A check made while an availability incident opened before the window is open is not marked as in maintenance: the rule the page already uses, applied to uptime, so maintenance set after an outage began does not take the rest of it out of the figure.
- **Incidents around a window** (5.6). No incident opens during a window, as today. One opened before the window is still judged and resolves when the service recovers, so the page goes from `down` to `maintenance` instead of staying `down` until the window ends; one opened by hand during the window, a planned outage, stays open until the window ends, as the API already documents. After the window, an incident opens only after N failing checks in a row made after it.

What maintenance is for: a client's ERP deploy at 22:00 restarts the application, which answers 502 for about 3 minutes; its monitor is checked every 30 s. Without maintenance, 3 failures open an incident and page the on-call engineer, and 2 passing checks resolve it a minute later: a false page, an incident in the history, a red monitor on the public page. With it, the pipeline sends `maintenance_until: 22:30` before the deploy and `null` after its smoke test.

| Guard | Catches | Cost | Now? |
|---|---|---|---|
| 24 hours from the window's start for team members (Q6) | Long silences by members, renewing a window included; an end set too far by mistake | `maintenance_started_at`, one comparison, `LONG_MAINTENANCE`, tests | yes |
| 24 hours from the request (the first draft) | An end set too far by mistake | A member renews the window every day, without a lead ever being asked, so the signal below could never fire | no |
| 92 days for everyone | A wrong year typed by anyone; still allows a client's monitors 91 days in maintenance while they move (4.2) | One validator | yes |
| `maintenance` on the public page; `?in_maintenance=true` | Silences nobody notices; `up` shown during a deploy | One more state, with C4, which adds `degraded` | yes |
| Audit entry: who, the window's start, the old end, the new end | Review after the fact | Part of "Audit recording" | with it |
| Notify destinations on start or extension | Quiet silencing | Needs delivery events | later |
| A reason, shown on the public page | Context | Free text on the public page needs `PUBLISH_MONITOR` | later |
| Pause (no checks) | The 91-day client move, which today keeps using workers and the monitor quota | A new state | later; then lower the cap to 30 days |

Recording now rather than later: raw checks live 7 days and hourly rows keep only totals, so after a week nothing can say which failures fell in a window, and past figures could never be corrected. A 5-minute deploy every week is about 20 minutes a month (99.95%), nearly half of a 99.9% target's 43-minute budget, spent on planned work. Statuspage and UptimeRobot leave maintenance out of uptime, Better Stack counts it apart, Datadog asks for an SLO correction.

**When to revisit.** Pipelines set maintenance more than an hour before the deploy: scheduled starts. The same monitor in maintenance at the same hour three weeks running: recurring windows. One pipeline setting the same end on more than 3 monitors a minute: windows over several monitors or a team. Members ask leads to extend maintenance more than once a week: raise the 24 hours. A team member ending a window and opening another within 10 minutes, more than once a month (from the audit log): limit a member's maintenance per monitor per day, not per window.

#### Q11. API keys (decided 2026-12-02, after the review)

**Decision** (ADR 0039; built by "API keys for scripts", after P6). A key belongs to the organization or to one team and holds one role of that scope; an organization key with the role `member` is read-only. Format `pulse_key_` + 46 base62 characters (8 shown, 32 random, 6 a CRC32 checksum), the checksum verified before any database read; stored as the sha256 of the whole key, shown once. Requests made with a key are counted per key, under `apikey:<organization id>:<key id>` (120 a minute by default), and per organization (600 a minute, shared with people), never per address; at most 50 keys per organization; all three read through `limits_of()`. After the reviewer's review the same day: only failures count per address; a key that passes its checksum but matches no usable key costs one of 10 attempts a minute for that address, as wrong passwords do at `/login`, and over it key requests from that address answer 429 before any lookup. A key acts as an `Actor` with no membership (4.4). A team that still has keys that are not revoked or expired cannot be deleted (409), as one with monitors. Kinds of keys are rows of `KEY_RULES[kind]`, next to the role table in `orgs/policy.py`; one row today. Rotation is documented (create a new key, deploy it, revoke the old one), with no endpoint; a gitleaks rule matches the prefix. The draft's two faults are fixed: counters under `apikey:<id>` collided across organizations, whose key ids all start at 1, and the per-address limit of 60 made 120 per key unreachable. Deferred: scoped and personal keys, a rotation endpoint, usage tables, plans. Options and reasons: ADR 0039.

#### Q12. Paid or metered features later (decided 2026-12-02, after the review)

**Decision** (ADR 0039). Every limit that can differ per organization is read through one function, `orgs/limits.py`: `limits_of(organization)`, with defaults in code from "API keys for scripts" on and values per organization stored by "Quotas per organization". Usage is counted at one point, the request throttle, which knows the organization and the actor. What the operator sets (quotas, rates, later a plan) lives on `public.organizations`, apart from what an organization's admins choose, which lives in its schema. No billing, plans, usage tables or entitlement flags until a paying customer. Options and reasons: ADR 0039.

Decided the same day, outside this design: a session ends after 7 days without use as well as 30 days after its login, the same for every organization, since a session spans every organization of its person (ticket "Unused sessions expire"; ADR 0030 is amended when it is built).

### 0.3 Words used in this document

| Word | Meaning here |
|---|---|
| Organization | A party that manages its own monitoring and must be invisible to every other. One Postgres schema each. A company that runs its own monitoring is one organization; its teams are inside it |
| Public schema, organization schema | `public` holds the tables every request needs before it knows the organization: users, organizations, memberships (and, with the invites work, invites). Each organization's schema (`org_<id>`) holds its monitors, checks, incidents and, with this design, its teams. The template schema `tenant_template` is copied for each new organization, without rows |
| Cross-schema reference | A column in an organization's schema that holds a `public` row's id with no foreign key (no foreign key crosses schemas, ADR 0026). Services keep it valid; tests check it |
| Membership | A person's place in one organization: (user, organization, organization role). One per person per organization |
| Organization role | `owner` (one per organization), `admin`, `member`. Decides what a person may do across the organization |
| Team | A group of people inside one organization that owns monitors. Not a wall: everyone in the organization can read it |
| Team membership, team role | A membership's place in one team: (team, membership, team role). Team role is `lead` or `member` |
| Lead | A person with the team role `lead` in a team: manages that team's people (not its leads) and its monitors |
| Monitor | One URL Pulse checks every `interval_s` seconds |
| Contact | The optional person to ask about a monitor, renamed from `assignee` (Q8). A membership id, any active member of the organization. Not an access grant |
| Organization-level monitor | A monitor in no team (`team_id` null): the organization's. Changed by the owner and admins only (Q3) |
| Check | One call to a monitor's URL and what came back: one row of `checks`, kept 7 days (`PULSE_RAW_CHECK_DAYS`) |
| Observation | What the probe saw: status code, latency, the transport error if any |
| Outcome (verdict) | What the observation means under the monitor's rules: `up`, `degraded` or `down`. Decided when the check is saved and stored with it |
| Status class, specific code | `2xx` means any code from 200 to 299; `301` means exactly 301 |
| Degraded | Answered as expected, but slower than the monitor's latency threshold |
| Invalid (deferred) | A possible fourth outcome for results Pulse cannot stand behind because the fault is its own. Not built: no cause today is clearly Pulse's (5.2) |
| Incident kind | The rule that opened an incident: `availability` (N failed checks in a row) or, new, `latency` (N slow checks in a row) |
| N, M | `PULSE_FAIL_THRESHOLD` (default 3) checks in a row open an incident; `PULSE_OK_THRESHOLD` (default 2) resolve it. Global settings (ADR 0004) |
| Roll-up, check hour | Every hour the checks of the hour are summed into one `check_hours` row per monitor, kept 91 days (ADR 0024) |
| Effective threshold | The latency threshold that applies to a monitor: its own, or else its team's default |
| 403, 404 | 404: the thing is not there for you (another organization's, or does not exist). 403 `role_not_allowed`: you can see it, your role may not do this |

### 0.4 The reviewer's review (2026-12-02)

The reviewer agreed with every decision and named ten gaps. Each was checked against this text and the code on `main`; none changes a decision of the owner. What changed, and where:

| # | The gap | Verdict | What changed | Where |
|---|---|---|---|---|
| 1 | After a window, checks made during it still count toward opening an incident; an incident open when a window starts cannot resolve in it | Valid: `evaluate_incidents` returns at once in maintenance (`monitors/services.py:175`) and its window reads the last checks whatever they were | No incident opens during a window, as today; one opened before it is still judged and may resolve in it, while one opened by hand during it (a planned outage) waits for its end, as the API documents. When opening, a rule judges only the checks after the newest one marked as in maintenance, so after a window an incident needs N failing checks in a row made after it, with M above N too. Cost: a deploy that ends broken is found N checks after the window instead of at the first (the README's "Maintenance windows" says so) | Q10, SG-2, SG-8, 5.6; C1, C4; ADRs 0004, 0037, 0038 |
| 2 | Maintenance set after an outage began takes the rest of it out of uptime, while the page still shows `down` | Valid | A check made while an availability incident opened before the window is open is not marked as in maintenance: the page's rule, applied to uptime. It narrows what Q10 leaves out of uptime, so it was put to the owner, who confirmed it on 2026-12-02 | Q10, 3.6, 5.10, SG-8; C1; ADR 0037 |
| 3 | Renewing maintenance gets around the 24-hour limit; a member may end a lead's window but not shorten it | Valid | `monitors.maintenance_started_at`; `LONG_MAINTENANCE` only for an end later than both the current end and 24 hours after the window's start: renewing is refused, shortening allowed. Ending a window and opening another still gives a new 24 hours; it is listed with the other ways around the limit, with a signal | Q10, 3.6, 3.7, 4.3, 4.4, 7.2; P3; ADR 0035 |
| 4 | A cause typed by a team member on a private monitor reaches the public page when a lead publishes the monitor | Valid: the page lists each public monitor's latest incidents, however old (`monitors/status_page.py:74-83, 109-121`) | Of the three fixes offered, the first: the page lists only incidents opened while the monitor was public (`monitors.public_since`). One column and one filter; nothing taken from a team member (Q6) and nothing deleted. Requiring a lead for every typed cause takes away a decided power; clearing causes on publishing deletes the team's own notes and needs a "typed by hand" mark that does not exist | 3.6, 3.7, 4.3, 7.2; P3; ADRs 0035, 0038 |
| 5 | The contact routes are promised but in no route list or slice | Partly valid: they were always "Assign, release, transfer ownership"'s, whose ticket specifies both, but Q8 read as P2's, and 7.1 and the route map left them out | Q8 says which ticket builds what; both routes are in 7.1 and the route map; TR-3's contact step and the tenancy test's exception wait for that ticket | Q8, TR-3, TR-5, 4.4, 7.1 |
| 6 | A refusing migration stops `migrate_all` halfway and can name one organization's monitors only | Valid: `migrate_all` stops at the first schema that fails, and the release steps start the new code before it (README, "Running one") | A preflight in `migrate_all` checks every organization before migrating any and names every monitor; `migrate_all --preflight` runs it alone, before the new code starts; the refusal in each migration stays as a backstop. Built by P0, used again by C3 | 3.7, TR-7, SG-1, 8.4, 9.1; P0, C3 |
| 7 | `Actor` assumes a membership, and API keys have none | Valid | `Actor` holds an organization role (none for a team key), team roles, and who acts (a membership or a key); `allows()` decides by the roles, and for a key also by `KEY_RULES`. Settled in P3, so keys add a constructor and their rules, not a new shape | 4.4, 9.1; P3, "API keys for scripts"; ADRs 0035, 0039 |
| 8 | Deleting a team that has API keys; a team left with no lead | Two questions; the tickets already answered both, the design did not | 409 while the team has keys that are not revoked or expired, as for monitors: a pipeline never stops because a team was deleted. A team with no lead is allowed: every new team starts so, the owner and admins hold every lead power, and removing or deactivating a team's last lead cannot be refused | Q11, 4.3, 4.5, 7.1; ADRs 0034, 0035, 0039 |
| 9 | Failed API key attempts are never counted | Valid: DRF authenticates before it throttles, so no 401 is counted today, and a key with a valid checksum costs a lookup | A key that passes its checksum but matches no usable key counts a failure for the client address, 10 a minute as wrong passwords; over it, key requests from that address answer 429 before any lookup | Q11; "API keys for scripts"; ADR 0039; SECURITY.md |
| 10 | `slow_percent` and maintenance; the storage estimate; `SET CONSTRAINTS ALL IMMEDIATE` too wide | Valid, all three | `maintenance_degraded` counted per hour from C1, so a target on the slow share can leave maintenance out later; the estimate corrected to about 150 to 250 bytes more a row, C2's measurement being the gate; the team services set only the monitors' team foreign key immediate, by name. Checked first: a new organization's schema keeps the template's foreign key names (django-tenants' clone adds each under the template's name, and `tests/orgs/test_schemas.py` already compares every constraint of a new schema, foreign keys included, with the template's), so the name also maps SQLSTATE 23503 in every organization | 3.5, 3.6, 3.8, 3.9, 5.9, 5.10, 7.3; C1, C2, P2, P5; ADRs 0024, 0034, 0037, 0038 |

---

## 1. Decisions already made

Decided by the project owner and the mentor on 2026-12-01. They are requirements here, quoted as given:

1. **Teams are added now, not later.** "Teams inside one organization differ in reliability targets and in the kinds of services they run, not just in ownership."
2. **A new role, team lead.** The project owner's wording of the hierarchy: **owner > admin > team lead > member**.
3. **A person can be a member of several teams in one organization, and of several organizations.**
4. **Per-team reliability targets are a future goal the model must make easy** (not built now).
5. **Monitoring signals beyond up/down, now: response time (latency) and HTTP status codes** — by class (1xx, 2xx, 3xx, 4xx, 5xx) AND specific codes (e.g. expect 200 or 301; alert on 503). **The goal is to measure degrading endpoints, not only outages.** Refined by Q4 (0.2): `1xx` is a class Pulse reports, not one a monitor can expect.
6. **API only.** "Users can see which values are allowed" means the allowed values are defined once in code (enums / choices) and appear in the OpenAPI schema (`docs/openapi.yaml`, `/schema`, Swagger at `/docs`), not a UI.

Decisions from earlier that still hold and that this design relies on (from the phase 2 plan and the decision records of 2026-11-22 to 2026-11-26): one Postgres schema per organization; self-serve organizations; one owner per organization, admins equal to each other; only the owner makes or unmakes admins; roles read from the database on every request; 403 for an action the role does not allow and 404 for what the caller may not see; a removed person's monitors become unassigned (with Q8: lose their contact) and keep being checked; removed memberships kept as history; three destination layers for alerts (organization, personal, monitor); no email system.

One earlier decision this design changes, by the project owner's decision of 2026-12-02 (Q2, [ADR 0036](../adr/0036-visibility-inside-an-organization.md)): "Monitors are private to their monitor owner, the admins and the organization owner. No teams for now."

---

## 2. User stories

Each story has criteria written so a test can check them; they follow the decisions of 0.2. The running example: **Acme** has Alice (owner), Bob (admin, in no team), Erin (organization member, lead of ERP), Dan (organization member; member of ERP, lead of Payroll; also a member of the organization **Globex**), Carol (organization member, in no team). The defaults N = 3 and M = 2 apply.

### Teams and roles

**TR-1 Creating teams.**
- Given Frank signs up and creates the organization `frank-co`, then it has no team, and Frank, its owner, creates monitors at organization level (`"team_id": null`).
- Given Bob is an admin of Acme, when he sends `POST /t/acme/teams/` `{"name": "ERP"}`, then he gets 201 with the team, and every member of Acme sees it in `GET /t/acme/teams/`.
- Given "ERP" exists, when anyone creates "erp" or " ERP ", then 409: team names are unique in an organization, ignoring case and surrounding spaces.
- Given Erin leads ERP, when she creates a team, then 403 `role_not_allowed`; when she renames ERP, then 200.
- Given ERP still has monitors (once soft-deleted monitors exist, deleted ones awaiting their purge count too), when Bob deletes it, then 409 saying how many; once it has none, 204, and its team memberships go with it.

**TR-2 A person in two teams and two organizations.**
- Given Dan is a member of Acme and of Globex, when Bob adds `dan@acme.test` to ERP as `member` and to Payroll as `lead`, then Dan still has one Acme membership, now with two team memberships, and `GET /t/acme/` lists both teams with his role in each.
- When Dan is added to ERP a second time, then 409.
- When Dan leaves ERP, then his Payroll lead role, his Acme membership and his Globex membership are unchanged.
- When Dan is removed from Acme ("Remove, leave, rejoin, deactivate"), then both his Acme team memberships end in the same transaction, and his Globex membership is untouched.
- Acme's teams are not reachable under `/t/globex/` (404), and Globex's not under `/t/acme/`.

**TR-3 What a team lead can do.**
- Given Erin leads ERP: adding Carol to ERP as `member` answers 201; as `lead`, 403. Removing a team member answers 204; removing another lead, 403. Leaving ERP herself, 204.
- Creating, changing and deleting an ERP monitor: 201, 200, 204. Making it public: 200. Setting ERP's latency default: 200. Once "Assign, release, transfer ownership" is built, making Dan its contact, or nobody: 200.
- The same on a Payroll monitor: 403 for every change, 200 for every read.
- Moving an ERP monitor to Payroll, or to organization level: 403.
- Changing `shop`, a monitor in no team: 403; reading it: 200.

**TR-4 An organization admin compared with a team lead.**
- Bob, an admin in no team, can do on every team everything Erin can do on ERP, and also: create and delete teams, make someone a lead or a lead a member, move a monitor between teams or to organization level, create, change and delete monitors in no team, see the organization's member list, invite members.
- Bob cannot invite an admin, promote or demote an admin, transfer ownership or delete the organization: 403 (the owner's alone, unchanged).
- `orgs/policy.py` holds the whole table, and one test per cell (organization role × team role × action) proves it.

**TR-5 What a member sees.**
- Given Carol is a member of Acme in no team: `GET /t/acme/monitors/` lists every Acme monitor; a monitor's detail, uptime, breakdown and incidents answer 200; any change, check now, or creating a monitor answers 403. Carol is, in effect, a viewer.
- Given Carol joins ERP as a member: she can create ERP monitors, change them (their latency threshold and expected status included), run a check now, set maintenance for up to 24 hours and open an incident by hand on one that is not public (2xx); deleting one, making it public, renaming a public one, opening an incident by hand on a public one, setting `maintenance_until` more than 24 hours after the window's start or changing ERP's latency default answers 403; changing a Payroll monitor answers 403.
- Given Erin leads ERP: setting an ERP monitor's `maintenance_until` three days ahead answers 200; 100 days ahead answers 400 for her and for Bob alike (92 days at most).
- Given Carol, in no team, sends `PATCH`, `DELETE` or `POST` to any monitor route, then 403; the tenancy test asserts this for every unsafe method of every route under `/t/<slug>/`, except a short written list (leaving a team, stepping down as a monitor's contact, personal destinations), each entry added by the ticket that builds its route.
- Given Gina is a member of Globex only, every Acme route answers 404, the same as for a slug that does not exist (the tenancy test, `tests/orgs/test_every_route.py`).

**TR-6 A monitor's team, or none.**
- `POST /t/acme/monitors/` without `team_id` answers 400 `{"team_id": ["This field is required."]}`; with an id that is not a team of Acme, 400 on `team_id`. With `"team_id": null`, Bob gets 201 and a monitor at organization level; Erin gets 403.
- Every answer about a monitor carries `"team": {"id": 3, "name": "ERP"}` or `"team": null`, and `"contact": {"id": 12, "email": "erin@acme.test"}` or `null`. `GET /t/acme/monitors/?team=3` lists ERP's monitors only, `?team=none` those in no team.
- After the migration, every existing monitor of every organization has no team; its checks, hourly rows, incidents, alerts and contact (the former assignee) are unchanged. No team is created.
- When Bob moves `erp-login` from organization level to ERP (`PUT /t/acme/monitors/41/team/` `{"team_id": 3}`), then the counts of its checks, hourly rows, incidents and alerts are equal before and after, and an open incident stays open; `{"team_id": null}` moves it back.
- Deleting ERP while it has monitors answers 409 (TR-1); its monitors never move to organization level on their own.

**TR-7 No credentials in a monitor's URL.**
- `POST /t/acme/monitors/` with `"url": "https://deploy:s3cret@erp.example.com/health"`, or with a user name and no password, answers 400 `{"url": ["A URL must not hold a user name or password: every member of the organization can read it."]}`; a `PATCH` that sets such a URL answers the same.
- `https://erp.example.com/health?ref=pulse` is accepted; the `url` help text in `/docs` says every member reads the URL and a token must not be put in it.
- The release that adds the rule refuses to migrate while a monitor of any organization has a user name or password in its URL: `migrate_all` checks every organization before migrating any (its preflight, 3.7), names each such monitor (organization slug, monitor id) and migrates nothing, so none is left readable by the whole organization when every member starts reading every monitor (P3).

### Signals

**SG-1 Expected status classes and codes.**
- Given a new monitor created without `expected_status`, then it is stored as `{"classes": ["2xx"], "codes": []}`, and a check answered with 204 is `up`.
- Given `{"classes": [], "codes": [200, 301]}`: an answer of 301 is `up`; 302 is `down` with `error_type` `wrong_status`.
- Given `{"classes": ["2xx", "3xx"], "codes": []}` ("alert on 503"): three checks answered 503 in a row are `down` and open an `availability` incident whose alert is sent.
- Given `{"classes": ["2xx"], "codes": [404]}`: 404 is `up` (a probe of something that must stay deleted).
- `"6xx"`, `"1xx"` or `"200"` as a class, a code of 99, 102 or 600, more than 20 codes, or both lists empty: 400 naming the field and the position. A code the registry does not list, such as 299 or 522, is accepted. Repeated values are removed; the answer shows the stored, sorted lists.
- An existing monitor whose `expected_status` was 301 expects exactly `{"classes": [], "codes": [301]}` after the migration; while a monitor of any organization expects a code from 100 to 199, `migrate_all` refuses before migrating any schema and names every such monitor (3.7).
- With `assertions` set, the status code is ignored as today, and the field's help text says so.
- In `/docs` the classes show as an `enum` of `2xx` to `5xx` and the codes as integers from 200 to 599.

**SG-2 A slow response: degraded, and its own incident.**
- Given ERP's latency default is 800 ms and `erp-login` has none of its own, when three checks in a row answer 200 in 1,200 ms, then each is `degraded`, an incident of kind `latency` opens with the cause "3 checks in a row slower than 800 ms (team default)", its alert is queued with `"incident_kind": "latency"`, no `availability` incident opens, and the status page shows the monitor `degraded`.
- When two checks in a row then answer in 300 ms, the `latency` incident resolves and a resolved alert is queued.
- A check that times out is `down`, never `degraded`, and so is an answer that arrives after `timeout_s` (possible with an empty body). A `down` check counts neither as slow nor as fast; while one is among the last max(N, M) checks, no latency incident opens (with N at least M, as by default; 5.6).
- Given `erp-login` sets 2,000 ms of its own, 1,200 ms is `up`. `latency_threshold` in the monitor's answer says which value applies and where it came from (`monitor` or `team`).
- During maintenance, checks are judged and stored, marked `during_maintenance` unless an availability incident opened before the window is open, and no incident of either kind opens; one opened before the window is still judged, and resolves after M passing (or fast) checks; one opened by hand during it stays open until the window ends. After the window, an incident opens only after N failing (or slow) checks in a row made after it.
- A threshold of 0, or not below `timeout_s` × 1,000, answers 400.

**SG-3 Pulse could not tell.**
- Given `shop`'s host starts resolving to a private address, when it is checked, then the check is `down` with `error_type` `blocked`, as today: Pulse refused the call, and the service's public users cannot reach a private address either.
- Given the worker is stopped for two minutes, then no check of a 30-second monitor is stored in that time, and once "The `unknown` state" is built the status page shows `unknown` for it, not its last state. Pulse never stores a result it did not observe.

**SG-4 Status-code counts outlive the raw checks.**
- Given ten days of checks of `erp-login` answering 200 and sometimes 503, when the roll-up has run and checks older than 7 days have been deleted, then the hourly rows of those days still hold the count of each status code, each cause and each outcome, and the 30-day breakdown gives the same totals as a count over the raw checks taken before they were deleted.
- Hours rolled up before this was built count in `checks` and `outcomes` and have no status codes or causes. Only development and load-test databases have such hours; the README says so.

**SG-5 Reading the counts through the API.**
- `GET /t/acme/monitors/41/breakdown/?days=30` answers 200 with `outcomes`, `status_classes` (all six keys, `1xx` to `5xx` and `other`, zeros included), `status_codes` (each with its name), `errors`, `no_response` and the p95 latency of all checks and of correct answers only; `&per=day` adds one entry per UTC day. `days=10` answers 400. Any member of Acme may read it; a member of Globex gets 404.
- The number of queries is the same for 10 checks and for 100,000.
- The description says these are Pulse's own probes, one every `interval_s`, not the traffic of the service's users.

**SG-6 Uptime once degraded exists.**
- Given 100 checks in a window, 90 `up`, 6 `degraded` and 4 `down`, then `uptime_percent` is 96.00 and `slow_percent` is 6.25 (6 of the 96 correct answers were slow).

**SG-7 Codes outside the standard, and their names.**
- Given `erp-login` expects `2xx` to `5xx`, when its proxy answers 999 three times in a row, then each check is `down` with `error_type` `wrong_status` and keeps `status_code` 999, and an `availability` incident opens. The same with `assertions` set and holding.
- Given a monitor expects `{"classes": [], "codes": [522]}`, a 522 answer is `up`.
- The breakdown lists each code with its name from Python's `http.HTTPStatus`: `{"code": 503, "name": "Service Unavailable", "checks": 310}`; a code it does not name has `"name": null` (520, 999). Codes from 600 to 999 count under `status_classes.other`.
- Given the server answers `HTTP/1.1 503 Back Soon`, no answer of Pulse contains "Back Soon".

**SG-8 Maintenance: recorded, left out of uptime, shown.**
- Given `erp-login` (public, checked every 30 s) is put in maintenance at 22:00 until 22:30, when it answers 502 from 22:00 to 22:03, then its 6 checks are stored `down` with `during_maintenance` true, no incident opens, and the status page shows `maintenance`.
- Over that day, 2,880 checks with those 6 failures in the window and no other: `uptime_percent` is 100.00 and `maintenance_percent` is 2.08 (the 60 checks between 22:00 and 22:30, of 2,880).
- Given an availability incident opened at 21:58, before the window, the page shows `down` until it resolves, and the window's checks up to then are not marked, so they count in uptime. When the service recovers at 22:10, two passing checks resolve the incident at 22:10:30; the page shows `maintenance` until 22:30, and the checks from 22:11 on are marked.
- Given someone opens an incident by hand at 22:05, during the window, to announce the deploy on the public page, the page shows `down` and the window's checks stay marked, whatever they answer; the incident resolves only once the window has ended and checks pass, as today.
- Given the window's last two checks fail and the window ends at 22:30, a failure at 22:30 opens nothing; an incident opens after the third failure in a row from 22:30 on, at 22:31.
- Given Dan, a member of ERP, sets `maintenance_until` 30 hours ahead: 403; Erin, its lead: 200; anyone 100 days ahead: 400.
- Given Dan opened a window at 08:00 ending at 09:00, moving its end to 07:00 the next day (23 hours after its start) answers 200, and to 09:00 the next day (25 hours after its start) 403, at any time before the window ends. Given Erin set a 3-day window, Dan shortening it to 30 hours, or ending it, answers 200.

---

## 3. Data model

### 3.1 The shape of membership: one ladder or two scopes

The project owner sketched the database as "membership = (org, team) instead of just org". The design keeps the organization membership and adds a separate team membership with its own role (decided, Q1). A third shape sits between them. All three keep `users` and `organizations` as they are.

```mermaid
flowchart LR
    subgraph A["A. Two scopes (decided)"]
        A1["membership<br/>(person, organization,<br/>role: owner, admin or member)"] --> A2["team membership<br/>(team, membership,<br/>role: lead or member)"]
    end
    subgraph B["B. The project owner's sketch"]
        B1["membership<br/>(person, organization, team or none,<br/>role: owner, admin, lead or member)"]
    end
    subgraph C["C. One ladder, team rows without role"]
        C1["membership<br/>(person, organization,<br/>role: owner, admin, lead or member)"] --> C2["team membership<br/>(team, membership)"]
    end
```

| Option | Gives | Costs |
|---|---|---|
| **A. Organization membership (person, organization, owner/admin/member) plus team membership (team, membership, lead/member)** | Every existing rule and query stays: one membership per person per organization, one owner, authentication returns one row. A person joins any number of teams with a role in each. Owners and admins need no team. "Lead of ERP, member of Payroll" is two rows of the new table. A team role can never contradict an organization role: they answer different questions | Two places to read a person's powers, so one function must combine them (4.4). The ladder becomes "owner > admin > (lead > member, inside a team)", which needs one sentence of explanation |
| **B. One membership per (person, organization, team)**, one role ladder owner > admin > lead > member, `team` empty for owners and admins | One table, one role per row; reads the project owner's ladder literally | Dan in ERP and Payroll holds two Acme memberships, and nothing stops them from carrying different organization-level roles (admin in one row, member in the other): which one applies to "invite a member"? Owners and admins sit in rows with an empty team. `uq_membership_user_organization` (one membership per person per organization) has to go; its replacement on (person, organization, team) needs `NULLS NOT DISTINCT` or two indexes to stop duplicate team-less rows. Every place that asks "the caller's membership here" gets several rows back: the authentication query (`orgs.members.active_membership`, which also checks the session), `IsMember`, `current_membership`, `GET /me/organizations`, the invite flow, removal (now N rows), and the monitor's contact, which would point at one of a person's rows for no reason. The `team` column of a `public` table would reference a team in the organization's schema (or force teams into `public`, 3.2) |
| **C. One ladder on the membership (owner/admin/lead/member) and team rows without a role** | The project owner's four words are one column | A lead is a lead of every team they are in: Dan cannot lead Payroll and be a plain member of ERP. Making a lead of one team means changing an organization-wide role. Ends up needing A's team role anyway once two teams exist |

**Decided on 2026-12-01: A** (Q1). It keeps every rule the authentication, sessions and invites work already depend on, and the project owner's ladder still holds as an order of power: the owner and admins can do everything a lead can, in every team; a lead can do more than a member, inside the lead's team; a member of the organization in no team can read and nothing else. If the project owner and the mentor had wanted B for a reason not written here (for example "everyone must be in exactly one team"), A can express that as a rule ("an organization member must be in at least one team") without changing shape.

### 3.2 Where the team tables live

Memberships are in `public` because a request needs them before it knows which schema to enter (ADR 0026). Teams are needed only after that.

| Option | Gives | Costs |
|---|---|---|
| **Teams and team memberships in `public`** (app `orgs`), with `organization_id` | Real foreign keys from team memberships to memberships; removing a person cleans their team rows without entering a schema | Back to shared tables with an organization filter: one forgotten filter shows Globex the names of Acme's teams, which is exactly what one schema per organization exists to prevent. `monitors.team_id` would be a cross-schema reference without a foreign key on the most-used relation. Team settings (latency defaults, later reliability targets) would be monitoring policy in `public`, away from the monitors it governs. PR #52's per-organization restore copies `public` tables one by one by hand (`backup/backup.py`), so each new `public` table is a new special case there |
| **Teams and team memberships in each organization's schema** (new tenant app `teams`) (chosen) | A forgotten filter cannot leak a team. `monitors.team_id` is a real foreign key, so Postgres refuses a monitor in a team that does not exist, or a team deleted under its monitors. Teams travel with the organization in backups and restores. Team policy lives next to the monitors it governs | `team_members.membership_id` is a cross-schema reference, the same kind as `monitors.assignee_id` today: no foreign key, kept by the services and checked by a test (3.8). Removing a person must delete their team rows in the organization's schema, inside the same transaction (it already runs there: a request to `/t/<slug>/` is in that schema, and deactivation visits each organization in turn) |

**Chosen: the organization's schema**, in a new tenant app `teams` (`TENANT_APPS = ["monitors", "teams"]`). The pattern exists: `monitors.assignee` already references `public.memberships` this way and `select_related` joins across, because the schema's `search_path` includes `public`.

### 3.3 A monitor's team, and its contact

| Option | Gives | Costs |
|---|---|---|
| **Team optional** (`team_id` may be null: "the organization's"; changed by the owner and admins only; four guardrails) (chosen) | One migration and nothing to backfill; no default team to create in sign-up, the seeds and the fixtures; shared monitors are honestly the organization's | A `team: null` row in reports and `?team=none` in filters; monitors can pile up at organization level, where only admins change them |
| **Team required, nothing created for you** | Every monitor owned | A new organization cannot create its first monitor until it has created a team; existing monitors still need a team in the migration |
| **Team required; every organization starts with "General", the home of shared monitors, led by an admin** (the first answer of 2026-12-02) | A team on every monitor, guaranteed by the database; the owner and admins of a one-team organization work as before | Three migrations and a backfill; "General" made by sign-up, the migration, the seeds and the fixtures, with the owner as its first lead; it can become a catch-all (Sentry names a team after the organization at sign-up and meets the same) |
| **A monitor in several teams** (a link table) | A shared dependency, such as single sign-on, belongs to every team that relies on it | Whose lead decides, whose latency default applies and whose alert routes fire become rules of their own; a per-team target counts the monitor once per team, so teams' figures no longer add up |

`team_id` is **required on create, `null` allowed** (no default chosen for the caller): a script that works when an organization has one team keeps working when it has five, and says on purpose when a monitor is the organization's.

The person to ask (Q8):

| Option | Gives | Costs |
|---|---|---|
| **Drop `assignee`**: the team is the only owner | One ownership concept | Rewrites tickets the mentor already agreed: "Assign, release, transfer ownership", the clearing in "Remove, leave, rejoin, deactivate", the filter of routes ("Organization routes, severity and the default destination"), "my monitors" personal routes ("Personal and monitor destinations"), the end-to-end demo |
| **Keep it, renamed `contact`, any active member of the organization, as the person to ask** (chosen) | Every agreed ticket about the person to ask, releasing and personal routes stays valid, with the new word. Personal alerting keeps its natural key ("my monitors"). The name promises nothing it does not give | Two ideas to explain: a team owns a monitor, a person is its contact. A monitor of ERP may have a contact outside ERP |
| **Keep it, but only a member of the monitor's team** | Tidier | New rules to keep: leaving a team clears that person from the team's monitors; moving a monitor clears or refuses; more locks and tests for little gain |

**Decided on 2026-12-02 (Q3, changed after the review, and Q8; why, with an example, in 0.2):** team optional, with no default team; `assignee` renamed `contact`, any active member, no longer used to decide who may see or change a monitor (dropping it later is one column).

A monitor in no team is checked, read and alerted on like any other. Every action on it is checked with no team, so the organization table decides: the owner and admins may, members may not (4.3, 4.4). Its alerts go to the organization's routes and default destination; its slow-response threshold is its own (5.4). The rename of the column comes with teams (P2): `assignee_id` becomes `contact_id` in place, with no data change, and answers carry `contact` next to `team`.

### 3.4 Services, environments and labels: now or later

A fuller model was considered: team + service + environment + labels. A **service** is one running system as people talk about it ("the ordering service of client X, in production"), owned by one team, checked by several monitors.

| Option | Gives | Costs |
|---|---|---|
| **Teams now; services, environments and labels later** (chosen) | Scope matches the decision; nothing built that nobody has asked for yet | A team with many monitors has no grouping below it until services come |
| Teams and services now | The unit a reliability target and a non-technical report would attach to | A second CRUD with its own permissions, tests and a service state rolled up from monitors; no one has asked for it yet |
| Teams, services, environments, labels now (the fuller model) | The whole model at once | About twice the work of this design before any of it is used |

**Chosen: teams now; the rest later.** The test of "cheap now, expensive later" is whether the later change has to rewrite history. It does not:

- **Service**: a `services` table (id, team_id, name) and a nullable `monitors.service_id`. A composite foreign key `(service_id, team_id) → services (id, team_id)` (with `UNIQUE (id, team_id)` on services) makes Postgres refuse a monitor whose service belongs to another team, so `monitors.team_id` stays and nothing moves: a monitor without a service is directly under its team. Checks and hourly rows are per monitor, so a report per service is a sum over its monitors, past hours included.
- **Environment**: a column with a fixed list (`production`, `staging`, ...) on the service, or on the monitor until services exist; existing rows get `production`. Note for that day: `uq_monitor_name` is unique in the organization, so "api" in production and "api" in staging collide until it becomes unique per (service, environment) or per team.
- **Labels**: a `monitor_labels` table (monitor, key, value). The tag ticket of the Deliveries task ("Tags") already plans labels that admins define and routes filter on; that is where they start.

### 3.5 The model, drawn

Solid lines are foreign keys Postgres enforces. Dotted lines are cross-schema references: an id with no foreign key, kept by the services (3.8).

```mermaid
erDiagram
    USER ||--o{ MEMBERSHIP : "is in organizations through"
    ORGANIZATION ||--o{ MEMBERSHIP : has
    ORGANIZATION ||--o{ INVITE : "has (Invites and role changes)"
    TEAM ||--o{ TEAM_MEMBER : has
    MEMBERSHIP ||..o{ TEAM_MEMBER : "membership_id, no FK"
    TEAM |o--o{ MONITOR : owns
    MEMBERSHIP |o..o{ MONITOR : "contact_id, no FK"
    MONITOR ||--o{ CHECK : "is checked by"
    MONITOR ||--o{ CHECK_HOUR : "is summed into"
    MONITOR ||--o{ INCIDENT : opens
    INCIDENT ||--o{ ALERT : sends

    USER {
        bigint id PK
        varchar email "unique, lowercase"
    }
    ORGANIZATION {
        bigint id PK "schema named org_ and the id"
        uuid public_id "unique"
        varchar slug "unique"
    }
    MEMBERSHIP {
        bigint id PK
        bigint user_id FK "null once the account is purged"
        bigint organization_id FK
        varchar role "owner, admin or member"
    }
    TEAM {
        bigint id PK
        varchar name "unique ignoring case"
        int degraded_latency_ms "null: no default"
    }
    TEAM_MEMBER {
        bigint id PK
        bigint team_id FK
        bigint membership_id "public.memberships"
        varchar role "lead or member"
    }
    MONITOR {
        bigint id PK
        bigint team_id FK "null: the organization's"
        bigint contact_id "public.memberships, optional"
        varchar_array expected_status_classes "2xx ..."
        smallint_array expected_status_codes "200 to 599"
        int degraded_latency_ms "null: the team's"
        timestamptz maintenance_started_at "start of the last window"
        timestamptz public_since "null while private"
    }
    CHECK {
        bigint monitor_id FK
        varchar outcome "up, degraded or down"
        smallint status_code "100 to 999; null: no answer"
        int latency_ms
        varchar error_type
        boolean during_maintenance
    }
    CHECK_HOUR {
        bigint monitor_id FK
        timestamptz hour
        int checks
        int failures "down"
        int degraded
        int maintenance_checks
        int maintenance_failures
        int maintenance_degraded
        jsonb status_counts
        jsonb error_counts
    }
    INCIDENT {
        bigint monitor_id FK
        varchar kind "availability or latency"
    }
```

`USER`, `ORGANIZATION`, `MEMBERSHIP` (and `INVITE`) are in `public`; everything else is in each organization's schema.

### 3.6 Tables, columns, constraints and indexes

Names follow ADR 0003: every constraint is named, `uq_` for unique, `ck_` for checks, so a violation maps to a domain error by name.

**`public.memberships`** (app `orgs`), changed by "Roles and who may do what":

| Column or rule | Definition | Why |
|---|---|---|
| `role` | `varchar(20)`, `owner`, `admin` or `member`; `ck_membership_role` | The three organization roles; existing rows are `owner` |
| `uq_membership_one_owner` | partial unique index on `(organization_id)` where `role = 'owner'` | At most one owner; services keep at least one (ADR 0031 of the parked branch) |
| `uq_membership_user_organization` | unchanged | One membership per person per organization; "Remove, leave, rejoin, deactivate" later narrows it to active rows |

**`teams`** (new, app `teams`, each organization's schema):

| Column or rule | Definition | Why |
|---|---|---|
| `id` | `bigint`, primary key | Used in URLs, like monitors |
| `name` | `varchar(100)`, not null; `ck_team_name_trimmed` (`name = btrim(name) AND name <> ''`) | The serializer trims; the database refuses an untrimmed or empty name from any writer, so `uq_team_name` cannot be dodged with a space |
| `uq_team_name` | unique on `lower(name)` | "ERP" and "erp" are one team; 409 on a clash. Being on an expression, it is a unique index, like the partial `uq_one_open_incident_per_kind`: cloning keeps index names, while plain UNIQUE constraints are renamed by the clone (django-tenants before 4.1) and put back by `restore_constraint_names`. A test asserts the 409 in a cloned organization |
| `degraded_latency_ms` | `integer`, null; `ck_team_degraded_latency_range` (null or 1 to 29,999) | The team's default slow-response threshold (5.4). Added by "Slow responses: a degraded state and its own incident" |
| `created_at` | `timestamptz` | |

**`team_members`** (new, app `teams`):

| Column or rule | Definition | Why |
|---|---|---|
| `id` | `bigint`, primary key | |
| `team_id` | `bigint`, not null, foreign key to `teams`, `on_delete=DB_CASCADE` (Django 6.1's database-level cascade, as `accounts.models` already uses) | Deleting a team ends its memberships, in Postgres |
| `membership_id` | `bigint`, not null, a `public.memberships` id, no foreign key (`ForeignKey(..., db_constraint=False, on_delete=DO_NOTHING)`) | Same pattern as the monitor's contact (`monitors.assignee_id` today, ADR 0026); joins work, Postgres enforces nothing |
| `role` | `varchar(16)`, `lead` or `member`; `ck_team_member_role` | The team role |
| `created_at` | `timestamptz` | "Added on", in the roster |
| `uq_team_member` | unique `(team_id, membership_id)` | One role per person per team. A plain UNIQUE constraint: `restore_constraint_names` gives it its name back in each clone (django-tenants before 4.1), as it does for `uq_monitor_name` |
| `team_members_membership_idx` | index on `(membership_id)`, the field declared with `db_index=False` so there is one index, as `Check.monitor` is | The caller's team roles, read on writes (4.4), and removal of a person |

**`monitors`** (changed):

| Column or rule | Definition | Added by |
|---|---|---|
| `team_id` | `bigint`, null (no team: the organization's), foreign key to `teams` with Django's `on_delete=PROTECT`; index `monitors_team_id_idx` (the field with `db_index=False`, so the named index is the only one; Postgres indexes nulls, so `?team=none` uses it too) | "Teams and the monitors they own" |
| `contact_id` | `assignee_id` renamed in place, no data change; still a `public.memberships` id with no foreign key | same |
| `maintenance_until` | unchanged column. A new value later than both the current end and 24 hours after the window's start needs `LONG_MAINTENANCE`; one more than 92 days after the request is refused for everyone (`MAX_MAINTENANCE`). Validators and checks in the service, not constraints: both limits depend on the time of the request | "Roles and who may do what" (P3) |
| `maintenance_started_at` | `timestamptz`, null; set to the request's time by a write that gives a future end when no window is open (`maintenance_until` null or past), kept by writes that change the end of an open window; read-only in answers | The 24-hour limit counts from the window's start, so renewing a window every day does not keep a monitor silent (P3); the incidents opened before the window are told from those opened during it (C1). Added by whichever of P3 and C1 merges first; the other uses it |
| `public_since` | `timestamptz`, null; set when the monitor becomes public, null while it is private | The status page lists only incidents opened while the monitor was public, so a cause typed while it was private never reaches the page (P3, 4.3) |
| `url` | unchanged column; `validate_http_url` also refuses a user name or password. A validator, not a constraint: nothing races (ADR 0003) | "No credentials in monitor URLs" (P0) |
| `expected_status` | removed, replaced by the two below | "Expected status classes and codes" |
| `expected_status_classes` | `varchar(3)[]`, not null, default `{2xx}`; `ck_monitor_status_classes_valid` (contained in `{2xx,3xx,4xx,5xx}`) | same |
| `expected_status_codes` | `smallint[]`, not null, default `{}`; `ck_monitor_status_codes_valid` (`expected_status_codes <@ ARRAY[200, ..., 599]`, written with Django's `contained_by` lookup on `list(range(200, 600))`, and `cardinality(...) <= 20`; Django has no lookup for "every element between") | same |
| `ck_monitor_expects_a_status` | `cardinality(classes) + cardinality(codes) >= 1` | A monitor that expects nothing would always be down |
| `degraded_latency_ms` | `integer`, null; `ck_monitor_degraded_below_timeout` (null, or at least 1 and below `timeout_s * 1000`) | "Slow responses ..." |

**`checks`** (changed by "A check's outcome"):

| Column or rule | Definition | Why |
|---|---|---|
| `outcome` | `varchar(16)`, not null; `ck_check_outcome` (`up`, `degraded`, `down`) | The verdict, stored once (5.2) |
| `status_code` | unchanged type; `ck_check_status_code` (null, or 100 to 999) | Whatever code arrived, as httpx lets through (Q4); 600 to 999 are judged `down` |
| `ok` | removed | The API keeps an `ok` field, computed as `outcome in (up, degraded)` |
| `during_maintenance` | `boolean`, not null, default false; true when the monitor's `maintenance_until` is after the check's `checked_at`, unless an availability incident opened before the window's start (`opened_at` before `maintenance_started_at`) is open when the check is saved (read in the same query `evaluate_incidents` then uses, and only for a monitor in a window) | A check run during maintenance is recorded as such and left out of uptime (Q10, 5.10); an outage that began before the window is still counted, as the page still shows it. An incident opened by hand during the window, a planned outage, leaves its checks marked |
| `checks_monitor_checked_outcome` | index on `(monitor_id, checked_at)` `INCLUDE (outcome, latency_ms, during_maintenance)`, created concurrently, replacing `checks_monitor_checked_cover` (which includes `ok`) | The uptime query stays index-only (ADR 0022); the incident window keeps using the index to find the last checks and reads their rows, as today |

**`check_hours`** (changed by "A check's outcome" and "Status codes and causes kept per hour"):

| Column | Definition | Meaning |
|---|---|---|
| `checks`, `failures`, `latency_buckets` | unchanged | `failures` counts `down` checks, which is what "not ok" meant |
| `degraded` | `integer`, not null, default 0 | `degraded` checks |
| `maintenance_checks`, `maintenance_failures`, `maintenance_degraded` | `integer`, not null, default 0 | Checks run during maintenance, and the `down` and the `degraded` ones among them (from C1). The last is read by nothing yet: it lets a target on the slow share leave maintenance out later (3.9), and cannot be rebuilt once the raw checks are gone |
| `passing_latency_buckets` | `jsonb`, not null, default `{}` | Buckets of `up` and `degraded` checks only: the latency of correct answers, without timeouts |
| `status_counts` | `jsonb`, not null, default `{}` | `{"200": 57, "503": 3}`: checks per status code received |
| `error_counts` | `jsonb`, not null, default `{}` | `{"timeout": 2, "wrong_status": 3}`: checks per `error_type` |

Hours rolled up before these columns existed get `{}`. Pulse has no production data, so only development and load-test databases have such hours; their README entry says so, and no field of the API describes this transition.

**`incidents`**: `Incident.Kind` gains `latency`. No column changes. A check constraint `ck_incident_kind` is added with it, as for the other choice columns.

### 3.7 How existing rows migrate

The rule agreed on 2026-11-24: on real production data a data-changing migration goes out in two releases (refuse or warn first, then change and constrain); in development one release is accepted. Pulse has no production data yet, so each step below is one release; the "two releases" column says how it would be split if that changes before it ships.

Migration numbers are not fixed here: the two lanes (section 9) both add `monitors` migrations, and whichever pull request merges second renumbers its files and points their dependency at the other's last one, so the graph stays a line.

| Step | Pull request | What happens to existing rows | Two releases, if needed |
|---|---|---|---|
| 0 | P0 (no credentials in URLs) | No schema change. `migrate_all`'s preflight (below) refuses, before migrating any schema, while a monitor of any organization has a user name or password in its URL, and names each one; the operator removes the credentials, or the monitor, and runs it again. A data migration in `monitors` keeps the same refusal for its own schema, as a backstop. The validator ships in the same release | On real data this is already the "refuse first" release; nothing is changed for the operator |
| 1 | P2 (teams) | `teams` and `team_members` created in every schema and the template. `monitors.team_id` added as nullable, with its index; `monitors.assignee_id` renamed `contact_id` in place. No data step: every existing monitor stays with no team, at organization level, and keeps its contact (its former assignee). One migration. Organizations created later are clones of the template, which has the same tables and no rows; `create_organization`, sign-up and the seeds create no team | None needed: nothing is backfilled and nothing becomes not null |
| 2 | P3 (roles) | `memberships.role` keeps `owner` for every row (valid). `uq_membership_one_owner` is created; it fails where an organization has two owners. Only the load-test seed makes those (50 owners in one organization), and that database is seeded again (LOADTEST.md), as the parked ADR 0031 already says | Release 1: a start-up check that names every organization with two owners; release 2: the index |
| 3 | P3 | `monitors.maintenance_started_at` added, unless C1 merged first and added it: the migration's time for a monitor whose window is open, else null, so an open window counts its 24 hours from the release. `monitors.public_since` added: the monitor's `created_at` when it is public, else null, so today's page lists the same incidents. An existing `maintenance_until` more than 92 days ahead is kept; the cap applies to values set from then on | — |
| 4 | C1 (outcome) | `checks.outcome` added as nullable, filled from the raw checks still kept (at most 7 days): `ok` → `up`, otherwise `down`. Then not null and `ck_check_outcome`. `ck_check_status_code` (null, or 100 to 999) added: no row is outside it, since httpx refuses any other status line. `checks.during_maintenance` added with false for every existing check: past windows were never recorded. `monitors.maintenance_started_at` added as in step 3, unless P3 merged first. New covering index created concurrently (a non-atomic migration, as `0011`), old one dropped, then `ok` dropped. `check_hours.degraded`, `maintenance_checks`, `maintenance_failures` and `maintenance_degraded` added with 0 | Release 1: `outcome` written next to `ok` by the code, backfilled in batches; release 2: the index swap and dropping `ok` |
| 5 | C2 (hourly breakdown) | The three `jsonb` columns added with `{}` for every existing hour | On real data: a field saying from which hour the breakdown is complete, and a one-off re-roll of the hours still covered by raw checks. Not built now, since no such data exists |
| 6 | C3 (expected status) | First, `migrate_all`'s preflight refuses, naming every monitor of every organization, any `expected_status` outside 200 to 599 (the migration keeps the same refusal as a backstop): validators kept it within 100 to 599, but no constraint did, and a monitor expecting a code from 100 to 199 could never pass (Q4). Each monitor's `expected_status` X becomes `codes = {X}`, `classes = {}`: exactly the same answers pass. New monitors default to `classes = {2xx}`. Then `expected_status` is dropped | Release 1: new columns written alongside; release 2: drop |
| 7 | C4 (latency) | `monitors.degraded_latency_ms` and `teams.degraded_latency_ms` added as null: no monitor becomes degraded until someone sets a threshold | — |

Every step runs through `make migrate` (`migrate_all`: `public`, the template, then each organization). Organizations are created by cloning the template, which `check_template` refuses until the template has every tenant migration of the code, the new `teams` app included; nothing else is needed for new organizations.

**A migration that refuses checks every organization first.** `migrate_all` migrates the schemas one by one and stops at the first that fails (`orgs/management/commands/migrate_all.py`), and a release starts the new code before running it (README, "Running one"). A refusal inside one organization's migration would leave the organizations before it migrated and the rest not, under the new code, and could name only that organization's monitors, though TR-7 and SG-1 promise every one.

| Option | Gives | Costs |
|---|---|---|
| The refusal inside each migration only | Nothing to build | Organizations half migrated while the new code runs; one organization's monitors named per attempt, so an operator may run it once per organization |
| **A preflight in `migrate_all`, the refusal kept in the migration as a backstop** (chosen) | Every organization checked before any schema is migrated; every offending monitor named at once; nothing migrated when one is found; `migrate_all --preflight` runs the checks alone, with the new image, before the new code starts | A list of checks next to `migrate_all`, each written twice (the preflight and the migration) |
| A separate command | The same checks | One more command for the operator to remember before every release; `migrate_all` itself would still stop halfway |

P0 builds it, with the credentials check; C3 adds the expected-status check. Each check names the migration it guards and runs only in schemas where that migration is not applied yet, and is plain SQL over the columns as they are before it, not over the models, which already describe the new ones. The README's "Running one" gains `migrate_all --preflight` before the new code starts.

### 3.8 Rules across schemas, and who keeps them

| Rule | Kept by | Proven by |
|---|---|---|
| `monitors.contact_id` (today `assignee_id`) is null or an active membership of the organization | `require_active_member` in every service that stores it; "Remove, leave, rejoin, deactivate" clears the contact on removal (unchanged, in the new words) | `contact_problems()` in `tests/conftest.py` (today `assignee_problems()`, renamed in P2), after every lifecycle test |
| `team_members.membership_id` is an active membership of the organization | `teams.services.add_team_member` checks it after taking the organization's row lock; removing, leaving and deactivating delete the person's `team_members` rows in the same transaction | New `team_member_problems()`, next to `contact_problems()`, called after the same tests |
| Exactly one owner per organization | The index (at most one) and the services (at least one) | `owner_problems()` (from the parked roles work) |
| A monitor's team, when it has one, exists | Django creates every foreign key `DEFERRABLE INITIALLY DEFERRED` (checked at commit, outside any `try` in the service) and has no database-level restrict. So `delete_team`, `create_monitor` and `move_monitor` start their transaction with `SET CONSTRAINTS <that foreign key> IMMEDIATE`, naming the one constraint: `ALL` (as `tests/monitors/test_timeout_below_interval.py` uses it) would also make every other deferred foreign key written later in the transaction immediate. Its name is Django's (`monitors_team_id_<hash>_fk_teams_id`), kept as a constant in `monitors`, with a test that it names the constraint in the template. A new organization's schema keeps it: django-tenants' clone adds each foreign key under the template's name (`restore_constraint_names` renames only the UNIQUE, check, primary key and exclusion constraints the clone renames), and `tests/orgs/test_schemas.py` already compares every constraint of a new schema, foreign keys included, with the template's. The check, and its lock on the team row, then happen at the statement, and a violation (SQLSTATE 23503, matched by that name) maps to 409 on a delete and to 400 on `team_id` on a create or move. Before deleting, Django's `PROTECT` reads the monitors and raises `ProtectedError` (409) in the common case | The foreign key; a test on two connections deletes a team while a monitor is created in it |

Lock order, extending the one of "Invites and role changes": the organization's row (`FOR UPDATE`) first, in every service that changes people, team memberships included; then invite rows; then membership rows by ascending id; then, in the organization's schema, the team row; then team membership rows. Because adding someone to a team and removing them from the organization both take the organization's row first, they never interleave: the second waits, re-reads, and either refuses (400, no longer an active member) or deletes the new row. More precisely:

- `delete_team` takes the organization's row too, so it never runs beside a change to the team's people.
- `add_team_member` locks the team row (`FOR SHARE`) after the organization's: `team_members.team_id` is also a deferred foreign key, and without the lock a team deleted meanwhile would fail at commit as a 500.
- After the locks, the services re-read the caller's roles and the target's: removing a member who was made a lead meanwhile is then refused, not done.
- Creating an API key for a team ("API keys for scripts") locks the team row `FOR SHARE` after the organization's, as `add_team_member` does: `api_keys.team_id` is a deferred foreign key too, and a team deleted meanwhile would otherwise fail at commit as a 500 instead of a 400 on `team_id`.
- Deactivating an account visits its organizations by ascending id, so two deactivations never wait on each other in a circle.

### 3.9 Per-team reliability targets later: what this makes easy

Not built now (decision 4). What the model provides, and what is still missing:

- **The measures add up.** Every hourly row holds integers that sum across hours and monitors: `checks`, `failures`, `degraded`, `maintenance_checks`, `maintenance_failures`, `maintenance_degraded`. A team's availability over 30 days is one `SUM` over the hourly rows of the team's monitors, maintenance left out as in uptime (5.10): `1 − Σ (failures − maintenance_failures) / Σ (checks − maintenance_checks)`; its share of fast answers is `1 − Σ (degraded − maintenance_degraded) / Σ (checks − failures − (maintenance_checks − maintenance_failures))`, which is why `maintenance_degraded` is counted from C1 although nothing reads it yet. Monitors in no team count in the organization's figure. Both weigh monitors by their number of checks: a monitor checked every 10 seconds counts 30 times as much as one checked every 5 minutes. If a target should weigh monitors equally, it averages each monitor's own figure instead; that is the target's design, not the data's.
- **Where a target goes.** A tenant table `team_objectives (team_id, indicator: availability | latency, target_percent, window_days, valid_from)`. `valid_from` versions it, so editing a target does not restate last quarter (the practice of PagerDuty and Datadog).
- **What is still missing, and the signal to build it.** (1) Hourly rows live 91 days, so a calendar quarter (92 days) or a year needs a coarser grain kept longer, such as daily rows for 13 months. (2) A monitor moved between teams counts its past hours for its new team. If that matters when targets are built, the roll-up writes `team_id` into each hourly row from then on; moves are rare, so it is not worth a column before targets exist. (3) A target per service waits for services (3.4).

---

## 4. Roles and permissions

### 4.1 Two scopes, one order of power

| Scope | Roles | Answers |
|---|---|---|
| Organization (`memberships.role`) | `owner` (exactly one), `admin`, `member` | What may this person do across the organization: people, teams, every monitor, the organization itself |
| Team (`team_members.role`) | `lead`, `member` | What may this person do inside this team: its monitors, its people, its settings |

How the project owner's ladder "owner > admin > team lead > member" holds:

- The **owner** may do everything, everywhere. **Admins** may do everything except the owner's own actions (making or unmaking admins, transferring ownership, deleting the organization), in every team, without being in it. They alone change monitors in no team.
- A **lead** may do, in their team, what a team member may, plus manage the team's people (not its leads), its settings, publishing and deleting its monitors and setting their contact, choosing their alert destinations, and maintenance longer than 24 hours.
- A **team member** may create and change the team's monitors, run a check now, set maintenance for up to 24 hours from the window's start, shorten or end any window and, once built, acknowledge incidents.
- An **organization member in no team** may read everything and change nothing: in effect a viewer (4.6).
- Nobody sets maintenance more than 92 days ahead (Q10).

Powers add up. Dan, lead of Payroll and member of ERP, has lead powers in Payroll and member powers in ERP. An admin who is also in a team gains nothing from it, except being part of that team for alert routing later.

### 4.2 Who sees what

| Option | Gives | Costs |
|---|---|---|
| **V1. Everyone in the organization reads everything in it** (teams, rosters, every monitor and its results); changes depend on roles (chosen) | Matches every comparable tool: teams are for ownership and routing, not secrecy (Sentry "Team membership is open by default", Grafana "Teams are not isolated in silos", PagerDuty private teams are opt-in). Someone on call for ERP can look at the Payroll monitor their service depends on. Refusals are honest 403s on things the caller can see. One filter less in `_monitors()` | Reverses the mentor's earlier "private to the monitor owner" (Q2). Every member, including one in no team, reads every monitor's URL and assertions: a token in a URL's query string is seen by the whole organization (a user name or password in the URL is refused, P0). Team rosters show colleagues' emails to every member. If two groups really must not see each other, they need two organizations. A change whose check is forgotten would be allowed, since reads no longer filter: guarded in 4.4 |
| **V2. Team-scoped: a person reads the monitors of their teams; a team member reads them, a lead reads and changes them; the owner and admins read and change everything** (the project owner's earlier lean) | Closest to the earlier decision, extended to teams. What a person sees is what they are responsible for; URLs and assertions stay inside the team. The filter in the query, as ADR 0014 chose, keeps a forgotten check from becoming a leak | Every list and every read filters by the caller's teams, and a monitor of another team answers 404, as another member's does today. A person in no team sees nothing. Cross-team dependencies are invisible: someone on call for ERP cannot look at the Payroll monitor their service depends on. Vendors that offer this keep it as an opt-in for special teams (PagerDuty "private teams"). A team member who only reads cannot fix a monitor of their own team |
| V3. As today: a member reads only the monitors assigned to them | No change to visibility | Teams would own monitors their own members cannot see |
| V4. V1 with a per-team switch built now: `visibility` `organization` (default) or `members` | PagerDuty's and GitHub's shape: open by default, closable per team | V2's filter in the read function and tests for both values, for a switch no team would set while organizations have one team |
| V5. Team-scoped reading, but anyone may join any team (Sentry's open membership) | Open in practice, closable | In Pulse joining a team grants changes, not only reads |

**Decided on 2026-12-02 (Q2): V1**, why and with an example in 0.2. The project owner had leaned toward V2; the decision takes V1 with its three companions:

- **One read function.** Every read of a monitor goes through `monitors.services._monitors(caller)`, and every read of a team through `teams.services.get_team` and `list_teams`, so V4's switch is a filter in one place later. It is not built now (10.2).
- **Credentials out of answers.** A monitor URL with a user name or password is refused (P0, TR-7). A token in a query string cannot be told from an ordinary parameter, so the `url` help text says every member reads the URL. Credential fields added later (authenticated checks) are write-only: never returned (a `"set": true` marker instead), kept when an update sends `null`, never logged or sent in alerts, encrypted at rest, and no role reveals them. A header that can carry a token is secret as a whole: Better Stack returns custom header values, which is the trap.
- **A client that logs in gets its own organization.** The wall Pulse already has; a team boundary inside the company's organization would need every list (teams, rosters, the summary, the audit log, every later feature) to filter by client. The company's developers who serve that client get a membership there. A client's monitors made in the company's organization are recreated in the client's, and the old ones put in maintenance, then deleted after 91 days, when their history has aged out anyway.

### 4.3 The role table

"This team" is the monitor's team, or the team acted on. A dash means the case does not arise. As decided for Q2 (V1, 4.2), Q3, Q6 and Q10 (0.2) on 2026-12-02. A monitor in no team has no "this team": every change to it is checked with no team, so only the owner and admin columns can say yes (the row "A monitor in no team").

| Action | Owner | Admin | Lead of this team | Member of this team | Organization member, not in this team |
|---|---|---|---|---|---|
| Read the organization, its teams and rosters, every monitor with its checks, uptime, breakdown and incidents | yes | yes | yes | yes | yes |
| Read the status page (public) | yes | yes | yes | yes | yes |
| Create a team | yes | yes | no | no | no |
| Rename this team, set its defaults (latency threshold) | yes | yes | yes | no | no |
| Delete this team (only when it has no monitors and, once keys exist, no usable key) | yes | yes | no | no | no |
| Add an organization member to this team as `member` | yes | yes | yes | no | no |
| Make someone lead of this team, make a lead a member, remove a lead | yes | yes | no | no | no |
| Remove a `member` from this team | yes | yes | yes | no | no |
| Leave this team | yes | yes | yes | yes | — |
| Create a monitor in this team | yes | yes | yes | yes | no |
| Change a monitor of this team (every field except `is_public`, and except `name` while it is public; its latency threshold and expected status included), check now, open an incident by hand on a monitor that is not public | yes | yes | yes | yes | no |
| Set maintenance on a monitor of this team, ending at most 24 hours after the window's start; shorten or end any window | yes | yes | yes | yes | no |
| Set or extend maintenance to end more than 24 hours after the window's start | yes | yes | yes | no | no |
| Set maintenance more than 92 days ahead | no | no | no | no | no |
| Acknowledge an incident of a monitor of this team (when acknowledging is built) | yes | yes | yes | yes | no |
| Make a monitor of this team public or private; rename a public one; open an incident by hand on a public one (the status page shows its name and the incident's cause) | yes | yes | yes | no | no |
| Delete a monitor of this team | yes | yes | yes | no | no |
| Set the contact of a monitor of this team to any active member, or to nobody | yes | yes | yes | no | no |
| Choose a monitor's alert destinations, and test them ("Personal and monitor destinations") | yes | yes | yes | no | no |
| Step down as a monitor's contact | yes | yes | yes | yes | yes |
| Move a monitor of this team to another team, or to organization level | yes | yes | no | no | no |
| A monitor in no team: create, change, publish, delete, check now, set its contact or maintenance, move it into a team | yes | yes | no | no | no |
| See the organization's member list | yes | yes | no | no | no |
| Invite a member, revoke a member's invite, remove a member from the organization | yes | yes | no | no | no |
| Invite an admin, promote, demote or remove an admin, transfer ownership, delete or restore the organization | yes | no | no | no | no |
| Manage organization destinations and routes ("Destinations of an organization" onwards) | yes | yes | no | no | no |
| Personal destinations ("Personal and monitor destinations") | yes | yes | yes | yes | yes |
| Read the whole audit log ("Audit reading") | yes | yes | no | no | no |
| Read one's own audit entries | yes | yes | yes | yes | yes |
| Read the organization summary ("Organization summary") | yes | yes | yes | yes | yes |

Five rows close gaps the parked roles work left open or that teams create:

- **What the public page shows is a lead's decision.** The parked ADR 0031 noted that a member could make a monitor public and so write on the organization's public status page (its name, an incident's cause); it was left for the project owner. Here every change to the text the page shows needs `PUBLISH_MONITOR`: making a monitor public or private, renaming a public monitor, opening an incident by hand on a public monitor (its cause). A lead's or above. A team member can still change what a public monitor's state will be (its URL, expected status, threshold, maintenance), as they can for any monitor of the team; none of that is free text on the page. A team member may also open an incident by hand, with a cause of their choosing, on a monitor that is not public (Q6), so the page lists only the incidents opened while a monitor was public (`monitors.public_since`, set when it becomes public): a cause typed while it was private never appears when a lead later publishes it, and the lead publishing it has nothing hidden to review. An incident opened before publishing and still open still sets the monitor's `state`, a value Pulse computes; it is only not listed. `open_incident_by_hand` locks the monitor row (`FOR SHARE`) and reads `is_public` again before it inserts, so an incident a team member opens while a lead publishes the monitor is either refused (the monitor is public by then, 403) or opened before `public_since`, never listed. Of the fixes considered, requiring a lead for every cause typed by hand would take from team members a power Q6 gave them, and clearing typed causes on publishing would delete the team's own record and needs a "typed by hand" mark incidents do not have.
- **Deleting is a lead's decision.** A monitor is the team's, not its creator's; removing the team's coverage is the lead's call. Deleting is soft and restorable once "Soft-deleted monitors" is built; that is the signal to reconsider opening it to team members (0.2, Q6).
- **Maintenance has a limit for team members, and a cap for everyone.** A `maintenance_until` years ahead silences a monitor as surely as deleting it. A team member may set it up to 24 hours after the window's start, enough for a deploy or a night; the start is stored (`maintenance_started_at`), so moving the end forward every day does not keep a monitor silent, which a limit counted from the request would allow. A new end later than both the current end and that limit needs `LONG_MAINTENANCE`, a lead's or above, so a team member may still shorten a lead's longer window as well as end it; a value more than 92 days ahead is refused for everyone (400), which catches a mistyped year and still allows a client's monitors 91 days in maintenance while they move (4.2). Sending back the stored value unchanged needs nothing more, and ending maintenance (`null`) is always a team member's. The constants `MEMBER_MAINTENANCE_LIMIT` and `MAX_MAINTENANCE` are in `orgs/policy.py`. The limit stops mistakes, not a member set on silencing a monitor, who could end the window and open another, or change its URL, interval or expected status instead; the audit trail and the public `maintenance` state are what make a silence visible (Q10).
- **A monitor in no team is the organization's** (Q3). Its changes are the owner's and admins'; a team that wants to run it asks for it to be moved, which keeps monitors from piling up at organization level.
- **The organization summary opens to everyone**, since under V1 everyone already reads every monitor it covers (that ticket is amended to match).

| Who may delete a team's monitors | Gives | Costs |
|---|---|---|
| Any member of the team (as members delete their own monitors today) | Fewer steps for engineers | Anyone in a team can switch off the team's monitoring |
| **The lead, admins and the owner** (chosen, Q6) | The team's coverage is the lead's call; matches "who pays if the value is wrong" | A member asks the lead, until soft delete makes deleting restorable |

### 4.4 How the code decides

The parked roles work built the right skeleton: one module, `orgs/policy.py`, holds the whole table; nothing else compares roles; `policy.require(...)` raises `RoleNotAllowed`, a `ForbiddenError` with code `role_not_allowed` that `core/exception_handler.py` turns into 403; `orgs.permissions.Allows(action)` is the DRF permission class for an action. Teams add a scope to each action and a second, smaller table.

```mermaid
flowchart TD
    Q["May this actor do this action (on team T)?"] --> O{"Does the organization role allow it?<br/>owner: everything; admin: all but the owner's own;<br/>member: reading, releasing, personal things"}
    O -- yes --> Y["allowed"]
    O -- no --> S{"Is the action about a team,<br/>and is T known?"}
    S -- no --> N["403 role_not_allowed"]
    S -- yes --> R{"The actor's role in T"}
    R -- "none" --> N
    R -- "lead or member" --> T{"Does the team table allow it for that role?"}
    T -- yes --> Y
    T -- no --> N
```

A sketch of the module, for the implementer (names are suggestions):

```python
class Scope(Enum):
    ORGANIZATION = "organization"
    TEAM = "team"


class Action(StrEnum):
    CREATE_TEAM = "create_team"  # organization
    CHANGE_TEAM = "change_team"  # team: rename, defaults
    ADD_TEAM_MEMBER = "add_team_member"  # team
    SET_TEAM_LEAD = "set_team_lead"  # organization
    CREATE_MONITOR = "create_monitor"  # team
    PUBLISH_MONITOR = "publish_monitor"  # team
    LONG_MAINTENANCE = "long_maintenance"  # team: beyond MEMBER_MAINTENANCE_LIMIT
    MOVE_MONITOR = "move_monitor"  # organization
    # ... the full list is the table below


# Every action; a test checks that none is missing.
SCOPE: dict[Action, Scope] = {...}
# owner: all; admin: all but the owner's own; member: few.
ORGANIZATION_TABLE: dict[MembershipRole, frozenset[Action]]
# lead and member: team actions only.
TEAM_TABLE: dict[TeamRole, frozenset[Action]]


@dataclass(frozen=True)
class Actor:
    # None for a team key, which holds a team role only.
    organization_role: MembershipRole | None
    # Team id to role: a person's, read once per request when needed;
    # a team key's one team.
    team_roles: Mapping[int, TeamRole]
    # Who acts: exactly one of the two.
    membership_id: int | None
    key_id: int | None


def allows(actor: Actor, action: Action, team_id: int | None = None) -> bool: ...


# Raises RoleNotAllowed.
def require(actor: Actor, action: Action, team_id: int | None = None) -> None: ...
```

`allows()` decides by the two roles; for a key it then applies `KEY_RULES[kind]`, which refuses what no key may do (`KEY_NEVER`: people, keys, ownership) and anything that asks for a recent password. So a key is allowed at most what a person with the same roles is, and a team key, with no organization role, only what its team role allows in its team. Who acts is otherwise for what concerns oneself (leaving a team, stepping down as a contact) and for the audit. P3 builds the person's `Actor` from `request.auth.membership`; "API keys for scripts" adds the key's and the `KEY_RULES` step, without changing the shape.

The actions of this design, with their scope and who holds them (the later tickets add theirs: invites, assignment, audit, and two decided here: `MANAGE_MONITOR_DESTINATIONS`, team, lead, with "Personal and monitor destinations"; `ACKNOWLEDGE_INCIDENT`, team, lead and member, when acknowledging is built):

| Action | Scope | Organization roles | Team roles |
|---|---|---|---|
| `CREATE_TEAM`, `DELETE_TEAM` | organization | owner, admin | — |
| `SET_TEAM_LEAD` (make or unmake a lead, add one, remove one) | organization | owner, admin | — |
| `MOVE_MONITOR` | organization | owner, admin | — |
| `CHANGE_TEAM` (rename, latency default) | team | owner, admin | lead |
| `ADD_TEAM_MEMBER`, `REMOVE_TEAM_MEMBER` (as `member`) | team | owner, admin | lead |
| `CREATE_MONITOR`, `CHANGE_MONITOR` (every field but `is_public`, and `name` while public; maintenance up to 24 hours from the window's start, and shortening or ending any window) | team | owner, admin | lead, member |
| `CHECK_MONITOR` (check now), `OPEN_INCIDENT` (by hand) | team | owner, admin | lead, member |
| `PUBLISH_MONITOR`, `DELETE_MONITOR`, `SET_CONTACT`, `LONG_MAINTENANCE` (a new `maintenance_until` later than both the current end and 24 hours after the window's start) | team | owner, admin | lead |

No action is checked for reading (V1), leaving a team, stepping down as a monitor's contact, or one's personal destinations. Every team action on a monitor in no team is checked with no team, so the organization table decides (owner, admin). A `maintenance_until` more than 92 days ahead is refused by a validator for everyone, before any action is checked.

Which route needs which action, the map the per-role test is built from:

| Route | Action, and the team it is checked on |
|---|---|
| `POST /teams/` · `DELETE /teams/<id>/` | `CREATE_TEAM` · `DELETE_TEAM` |
| `PATCH /teams/<id>/` | `CHANGE_TEAM`, that team |
| `POST /teams/<id>/members/` | `ADD_TEAM_MEMBER` for `role: member`, `SET_TEAM_LEAD` for `lead` |
| `PATCH /teams/<id>/members/<membership id>/` | `SET_TEAM_LEAD` |
| `DELETE /teams/<id>/members/<membership id>/` | none for oneself; `REMOVE_TEAM_MEMBER` for a member; `SET_TEAM_LEAD` for a lead |
| `POST /monitors/` | `CREATE_MONITOR` on the body's team (with `team_id` null, on no team: owner and admins), `PUBLISH_MONITOR` there when `is_public` is true, and `LONG_MAINTENANCE` when `maintenance_until` is more than 24 hours ahead (the window starts with the request) |
| `PATCH /monitors/<id>/` | `CHANGE_MONITOR`, `PUBLISH_MONITOR` when `is_public` changes or a public monitor is renamed, and `LONG_MAINTENANCE` when `maintenance_until` changes to a time later than both the current end and 24 hours after the window's start (the request's time when no window is open) |
| `DELETE /monitors/<id>/` | `DELETE_MONITOR` |
| `POST /monitors/<id>/check/` | `CHECK_MONITOR` |
| `POST /monitors/<id>/incidents/` | `OPEN_INCIDENT`, and `PUBLISH_MONITOR` when the monitor is public |
| `PUT /monitors/<id>/team/` | `MOVE_MONITOR` (a team id or `null`) |
| `PUT /monitors/<id>/contact/` ("Assign, release, transfer ownership") | `SET_CONTACT` |
| `DELETE /monitors/<id>/contact/` (the same) | none when the caller is the contact (stepping down); `SET_CONTACT` otherwise |

How a request uses it:

- **Organization-scoped actions** (create a team, invite, move a monitor): the view's permission class `Allows(action)`, as in the parked work.
- **Every write service checks its own action.** Under V1 a read no longer filters by person, so "forgot the check" would mean "allowed": the failure ADR 0014 chose the query over per-view checks to avoid. A view gets the monitor with `get_monitor(pk, caller)`, as for a read, and every service that changes it takes the actor first and calls `policy.require` for its own action on the monitor's team before writing: `update_monitor(actor, monitor, changes)` (with `PUBLISH_MONITOR` and `LONG_MAINTENANCE` as in the map), `delete_monitor(actor, monitor)`, `check_monitor_now(actor, monitor)`, `open_incident_by_hand(actor, monitor, kind, cause)`, `move_monitor(actor, monitor, team)`; `create_monitor(actor, data)` checks on the body's team, after the body is validated (so an invalid body is a 400 before any 403). The action is bound to the operation inside the service, so a view can neither skip it nor name the wrong one. The system paths take no actor: the scheduled `check_monitor` and `evaluate_incidents`, which opens incidents through `open_incident_for` as today; `open_incident_by_hand` checks, then calls it. Teams follow the same pattern (`get_team` for reads; `rename_team(actor, team, ...)`, `delete_team(actor, team)`, `add_team_member(actor, team, ...)`).
- **Two tests that fail for a missing or wrong check.** (1) `tests/orgs/test_every_route.py` already calls every route as a member of another organization and as nobody. It gains a fourth caller, a member of the organization in no team: every unsafe method (`POST`, `PUT`, `PATCH`, `DELETE`) of every route under `/t/<slug>/` answers 403, except a written list (leaving a team, stepping down as a monitor's contact, personal destinations), each sent with a valid body. A route added without any check fails it. (2) A per-role test built from the route map above and the policy table calls each route as an admin, a lead and a member of the monitor's team, and a lead of another team, on a monitor of that team and on one in no team, and expects 2xx where the table allows the route's action and 403 elsewhere: a `DELETE` checked as `CHANGE_MONITOR` would let a team member delete, and fails it.
- **The caller's team roles** are read with one indexed query (`team_members` by `membership_id`) the first time a request needs them, and kept on the request. Owners and admins never need them; reads never need them. A plain read costs no more queries than today.
- **Inside transactions**, services that change people (invites, roles, team memberships, removal) read the caller's membership and team role again after taking the organization's row lock (`members.require_again` of the invites work), so a role changed between the request's check and the write is caught. Monitor writes read the role once, as in the parked ADR 0031.
- **403 or 404.** Under V1 every team and monitor of the organization is visible, so refusing a change to one is 403 `role_not_allowed` (if the per-team switch is built later, a monitor of a team closed to the caller is a 404, as unseen ones are today). 404 stays for what does not exist in this organization: another organization's ids (they are in another schema, so they are simply not there), an unknown team, a membership id that is not an active member here.

A write, end to end:

```mermaid
sequenceDiagram
    autonumber
    participant C as Client (Erin, lead of ERP)
    participant MW as Tenant middleware
    participant A as JWTAuthentication + IsMember
    participant V as MonitorDetailView.patch
    participant S as monitors.services
    participant P as orgs.policy
    participant DB as Postgres
    C->>MW: PATCH /t/acme/monitors/41/ {"is_public": true}
    MW->>DB: slug acme -> schema org_17 (cached)
    MW->>A: request in org_17
    A->>DB: user + active membership + open session (one query, sessions PRs 49 to 51)
    A-->>V: request.auth.membership (organization role: member)
    V->>S: get_monitor(41, caller)
    S->>DB: monitor 41 with team, contact, latest check (one query)
    V->>S: update_monitor(actor, monitor, {"is_public": true})
    S->>P: require(actor, CHANGE_MONITOR, team_id=3)
    P->>DB: team roles of membership 12 (one query, first time only)
    P-->>S: lead of team 3: allowed
    S->>P: require(actor, PUBLISH_MONITOR, team_id=3): allowed (roles already read)
    S->>DB: UPDATE, then drop the cached status page on commit
    V-->>C: 200 with the monitor
```

### 4.5 Making leads and adding people

| Who makes someone a lead | Gives | Costs |
|---|---|---|
| A lead, for their own team (co-leads) | Teams run themselves | Any lead can make more leads, who can make more: the set of leads is no longer chosen by anyone above. The parked ADR 0031 refused the same shape for admins ("an admin who could would make a new admin in two steps") |
| **Admins and the owner** (chosen) | The people with power over a team are chosen one level up, as for admins | An admin is needed to add a second lead |

| How a lead names the person to add | Gives | Costs |
|---|---|---|
| By membership id, after reading the organization's member list | Same id style as the rest of the API | Leads would need the member list, which "Invites and role changes" gives to the owner and admins only: widening it is a change to an agreed ticket |
| **By email** (`{"email": "dan@acme.test", "role": "member"}`) (chosen) | No member list needed; the lead knows their colleague's email; the answer says plainly when no active member has that email | A lead can learn whether an email belongs to a member of the organization. They are inside the organization and can read every team roster anyway |

Removing and changing a team member use the membership id shown in the team's roster, which everyone can read. Setting a monitor's contact ("Assign, release, transfer ownership") accepts an email too, for the same reason.

| A team left with no lead | Gives | Costs |
|---|---|---|
| **Allowed; the owner and admins act for it** (chosen; "Team leads and team members" already says so) | Every new team starts with no lead until an admin names one, so nothing new; the owner and admins hold every lead power in every team; removing or deactivating a person who is a team's last lead is never refused, and neither is a lead leaving | A team's lead-only work (deleting, publishing, adding members) waits for an admin until a new lead is named; `"leads": []` in `GET /teams/` is the only sign |
| The last lead cannot leave or be demoted (409), as the one owner | Every team keeps someone in charge | Removal from the organization and deactivation cannot be refused (a person leaving the company), so they need an exception; a new team would need its first lead in the request that creates it |
| Allowed, with a warning: a count of teams with no lead in the organization summary | Admins see it | A field nobody has asked for yet |

Signal to revisit: admins doing lead-only work in a team with no lead more than once a week (from the audit log): the summary counts teams with no lead.

### 4.6 A read-only viewer

| Option | Gives | Costs |
|---|---|---|
| A fourth organization role, `viewer`, now | The role vendors give to client staff and stakeholders | A fourth value in every rule, for people nobody has asked to invite yet |
| **None now: an organization member in no team is read-only** (chosen) | The same effect with nothing new | If organization members later gain organization-wide powers (the only ones today are stepping down as a monitor's contact and personal destinations), a real viewer becomes the way to withhold them |

Signal to add `viewer`: a client's staff log in, to the client's own organization (Q2), and some of them should only look; or a member must be prevented from creating personal destinations.

---

## 5. Signals: status codes and response time

### 5.1 What a probe can and cannot tell

> **Pulse measures its own requests.** One request every `interval_s` seconds, from the machine Pulse runs on, to one URL. A 503 in Pulse's counts means Pulse's request got a 503, not that 3% of the service's users did; a 1,200 ms response is the time Pulse waited, network from Pulse's host included. At one check a minute an hour holds 60 samples, so a p95 over an hour is the 4th-slowest of them. These numbers show a degrading endpoint and its trend; they are not an error rate or a latency percentile of real traffic, which belong to the service's own logs or a metrics system. The API descriptions of every endpoint below say so in one sentence.

### 5.2 Observe, then judge: the outcome

Today `probe()` both makes the call and decides `ok` (`monitors/checks.py:48-56`); the row stores one boolean, and the roll-up and uptime count `NOT ok` as failures. That boolean cannot say "answered correctly but slowly".

The probe is split: `checks.probe()` returns an **observation** (status code, latency, the transport error if any, and whether the assertions held when there are some); a pure function `monitors/verdict.judge(observation, monitor, threshold_ms)` returns the **outcome** and the `error_type`. The outcome is decided when the check is saved and stored with it: history keeps the rule that was in force, and reading it costs nothing.

| Outcome | When | Counts for uptime | Moves incidents |
|---|---|---|---|
| `up` | Answered as expected, not slower than the effective threshold | up | availability: passing; latency: fast |
| `degraded` | Answered as expected, slower than the effective threshold | up (5.10) | availability: passing; latency: slow |
| `down` | No answer in time (timeout, DNS, refused, TLS or other error, or an answer that arrived after `timeout_s`), an unexpected status, a status from 600 to 999, assertions not holding, or `blocked` (the address guard refused the call) | down | availability: failing; latency: left out |

**When Pulse could not tell.** A fourth outcome, `invalid`, was considered for results Pulse cannot stand behind, starting with `blocked`.

| Option | Gives | Costs |
|---|---|---|
| `blocked` becomes `invalid`, left out of uptime and incidents | Pulse's own refusal is not counted against the target | The serializer already refuses a private host when a monitor is created (`monitors/serializers.py:135-151`), so a later `blocked` means the target's name now points at a private address, which its public users cannot reach either. `invalid` would silence that outage: no incident, and the page stays `up` |
| DNS failures as `invalid` too | — | Pulse cannot tell its own resolver failing from the target's DNS failing, and the users would likely fail too |
| **Keep `blocked` as `down`; add `invalid` when Pulse can name a fault of its own** (chosen) | No outage silenced; nothing stored or published that nothing produces | A Pulse-side failure that still produces a row counts against the target, as today |

Today, when Pulse cannot check at all (worker or scheduler stopped, a probe killed), it stores nothing, and "The `unknown` state" turns that silence into a visible state. That is this design's treatment of "Pulse could not tell". `invalid` is the extension point: when a self-check against a known target, or a second probe location, can say a failure is Pulse's, it joins `Check.Outcome`, leaves the uptime figure and the incident windows, and gets a count on hourly rows. Every one of those is additive (a new value, a new column that is 0 for old hours), so nothing is lost by waiting.

How to store the outcome:

| Option | Gives | Costs |
|---|---|---|
| Keep `ok`, add nothing | No change | No `degraded` |
| Add `outcome` next to `ok`, with a check constraint `ok = (outcome in (up, degraded))` | Code that reads `ok` keeps working | Two columns saying one thing; every writer writes both; the roll-up and the incident windows must read `outcome` anyway to tell `degraded` apart, so the covering index changes regardless |
| **Replace `ok` with `outcome`** (chosen); the API keeps `ok` as a computed field | One stored truth; the covering index carries `outcome` instead of `ok` | Every writer changes once, and so do the tests that create checks (about 70 lines set `ok` today) |

### 5.3 The expected answer: status classes and codes

| Option | Gives | Costs |
|---|---|---|
| One code (today: `expected_status`, default 200) | Simple | 204 or 301 fail unless configured; no "any 2xx" |
| **A list of classes and a list of codes; an answer passes when its code is listed or its class is** (chosen) | Expresses "any 2xx", "200 or 301", "2xx or 404". Classes are an enum, codes an integer range, both visible in OpenAPI (decision 6) | Two lists to explain |
| The lists above, plus a list of codes that fail even inside an expected class (`2xx and 4xx, but 429 fails`) | Expresses exceptions | A precedence rule (the deny list wins) for a case nobody has asked for yet. Additive later: one more array |
| Ranges (`[{"from": 200, "to": 299}]`) | Anything | Classes become a convention rather than values; harder to validate and to read in `/docs` |

**Decided on 2026-12-02: classes and codes** (Q4; why, with an example, in 0.2). "Expect 200 or 301" is `{"classes": [], "codes": [200, 301]}`. "Alert on 503" needs nothing more: any answer that is not expected is `down`, so with `{"classes": ["2xx", "3xx"]}` three 503s in a row open an `availability` incident and its alert goes out. If "alert on 503" meant "503 should fail even though its class is expected" or "503 should alert differently from other failures", that is the deferred deny list or a routing rule on the cause, respectively.

The rule, in the order `judge()` applies it, after the steps of 5.2 and 5.4 that come first (no answer read, or an answer after `timeout_s`: `down`):

1. A code from 600 to 999: `down` with `wrong_status`, whatever is expected, assertions included. RFC 9110 calls such codes invalid and asks a client to treat them as a 5xx; Pulse does not report `up` for an answer it calls invalid.
2. `assertions` set: the status code is ignored, as today (`monitors/checks.py:48-53`); `down` with `assertion_failed` unless every key holds.
3. Otherwise: the code passes if it is in `codes` or `f"{code // 100}xx"` is in `classes`; else `down` with `wrong_status`.

Validation (serializer, and the database for writers that skip it, ADR 0003):

- `classes`: each one of `2xx`, `3xx`, `4xx`, `5xx`. `1xx` is refused: a final answer is never 1xx (RFC 9110, section 15; httpx handles `100 Continue` and `103 Early Hints` itself), so a monitor expecting it would be `down` forever.
- `codes`: integers from 200 to 599, at most 20, for the same reason. Never checked against the registry of assigned codes: unassigned codes are legal and in use (Cloudflare's 520 to 526, nginx's 494 to 497), and the registry changes.
- At least one class or code in total.
- Both keys are required inside the object, and a write (create or `PATCH`) replaces the stored pair: there is no partial update of one list.
- Repeats are removed and both lists are stored sorted; the answer shows what was stored.
- A code inside a listed class is accepted (harmless).
- Default for a new monitor: `{"classes": ["2xx"], "codes": []}`. Existing monitors keep exactly their code (3.7, step 6).

One quirk to state in the API description: redirects are not followed, so a monitor of a URL that redirects should expect `3xx` or the specific code (already in the `url` help text).

**What Pulse records, whatever is expected** (Q4):

| Option | Gives | Costs |
|---|---|---|
| **Store the code that arrived, 100 to 999 (`ck_check_status_code`); 600 to 999 always `down`, counted under a class key of their own, `other`; names from `http.HTTPStatus`** (chosen) | The evidence of a misbehaving server or proxy is kept and distinguishable; class totals add up to the codes; no copy of the registry to maintain; the target cannot put text into Pulse's answers | A sixth class key that is almost always 0; a code `http.HTTPStatus` does not name (520, 999) shows `null` |
| Store nothing for a code outside 100 to 599 | No odd values | The evidence is lost: "what did the proxy answer?" has no answer |
| Count 600 to 999 in no class | Five keys | They appear in `status_codes` and vanish from the class totals |
| Store the server's reason text | What the server said | Arbitrary text from the target in every answer about the check; RFC 9110 lets servers leave it out, and HTTP/2 has none |

Pulse can receive any code from 100 to 999 (h11, under httpx, refuses any other status line, and skips interim 1xx answers to return the final one), so a stored 1xx is possible only in theory; `1xx` stays a key of the breakdown, normally 0. A code's name is `http.HTTPStatus(code).phrase` (`OK`, `Service Unavailable`), `null` where Python has none: unassigned codes, 104 (temporary) and 306 (unused). Names are looked up when an answer is built, never stored. Today the breakdown (5.11) is the one answer that shows them; the rule applies to any later one.

### 5.4 The slow-response threshold

**What latency is.** `latency_ms` is the whole check, from before the DNS lookup to the end of the body (`monitors/checks.py:32`, `60`), as seen from Pulse's host. A check slower than `timeout_s` is a timeout, so `down`, never `degraded`. Today that is not always true: the probe's own deadline is checked only between body chunks (`monitors/checks.py:91-95`), so an empty body or a `HEAD` request can come back after `timeout_s` and pass. `judge()` makes it true: `latency_ms` above `timeout_s` × 1,000 is `down` with `error_type` `timeout`.

**Where the threshold comes from.** The test for where a setting lives is "who pays if the value is wrong": here, the team that owns the service.

| Layers | Gives | Costs |
|---|---|---|
| Per monitor only | One place to look | Forty ERP monitors means forty edits, and decision 1 says teams differ in exactly this |
| **Monitor, else the team's default** (chosen) | The team sets its norm once; a monitor overrides it; two levels, and no inheritance deeper than that | No organization-wide default |
| Monitor, else team, else organization | A default for teams that set none | A third place to look; an organization with few teams gains little |

**Chosen: monitor, else team.** `monitors.degraded_latency_ms` (null: use the team's) and `teams.degraded_latency_ms` (null: no default). Neither set: the monitor is never `degraded`. A monitor in no team (Q3) has only its own threshold: there is no team default above it, and no organization default yet (the owner's "thresholds fall back to organization defaults" is read as "once that default exists"; Q3). Signal to add the organization layer: several organizations set the same value in every team, or on most of their monitors in no team.

Per-monitor thresholds alone would meet decision 5, and the team default is what makes "Slow responses" wait for team management (P5). It is kept because decision 1 says teams differ in exactly this. If the signals lane would otherwise wait, C4 can ship the monitor's threshold first and the team default in a second pull request once `PATCH /teams/<id>/` exists.

One function resolves it, `monitors/thresholds.degraded_latency(monitor) -> Threshold(ms, source)`, with `source` `monitor`, `team` or null. The monitor's answer shows the result read-only as `"latency_threshold": {"ms": 800, "source": "team"}`, so nobody has to work out which value applies; `null` when neither is set. The help text of both fields says that setting a threshold turns on latency incidents, whose alerts go where the monitor's availability alerts go. The scheduled check loads the monitor with its team (`select_related("team")` in `monitors/tasks.py`, a left join, since the team may be null), so resolving costs no query.

Validation:

- On the monitor: an integer of at least 1 and below `timeout_s` × 1,000 (`ck_monitor_degraded_below_timeout`, mapped to a 400 on `degraded_latency_ms` like `ck_monitor_timeout_below_interval`). A `PATCH` that lowers `timeout_s` under an existing threshold gets the same 400.
- On the team: 1 to 29,999 (the longest timeout is 30 s). A team default at or above some monitor's timeout means that monitor is never `degraded`; the monitor's `latency_threshold` still shows the team's value, and the help text explains it.
- Known limit: a monitor cannot switch the team's default off for itself, only set a higher value of its own. If that is needed, an explicit "off" is one more column.

### 5.5 The verdict, drawn

```mermaid
flowchart TD
    A["Observation: status code, latency, transport error, assertions held?"] --> C{"An answer read, within timeout_s?"}
    C -- "no: timeout, dns, refused, blocked, error" --> DOWN["down"]
    C -- yes --> X{"code from 600 to 999?"}
    X -- yes --> DOWN
    X -- no --> D{"assertions set?"}
    D -- yes --> E{"every key holds?"}
    E -- no --> DOWN
    D -- no --> F{"code listed, or its class listed?"}
    F -- no --> DOWN
    E -- yes --> G{"threshold set, and latency_ms above it?"}
    F -- yes --> G
    G -- yes --> DEG["degraded"]
    G -- no --> UP["up"]
```

### 5.6 Incidents: availability and latency

The incident machinery already allows one open incident per monitor and kind (`uq_one_open_incident_per_kind`) and a pure `decide()` over a list of booleans (ADR 0004); the alert payload already carries `incident_kind`. A tripwire test (`tests/monitors/test_incident_kinds.py`) asks exactly for this change to be made deliberately.

`services.evaluate_incidents(monitor)` becomes a short loop over two rules that read the same window, each reusing `decide()` unchanged (its mutation-tested logic does not move):

| Kind | Checks it reads | "Failing" means | Opens | Resolves | Cause written |
|---|---|---|---|---|---|
| `availability` | the last max(N, M) checks | `down` | N failing in a row | M passing in a row | "3 failed checks in a row" (as today) |
| `latency` | the same checks, `down` ones left out | `degraded` | N in a row, only while an effective threshold is set | M `up` in a row | "3 checks in a row slower than 800 ms (team default)" |

- **`down` checks are left out by the latency rule.** A failed check carries its timeout as latency; the availability rule owns it. Because both rules read the same last max(N, M) checks, a `down` check in that window leaves fewer answers to judge: with N at least M (the defaults, 3 and 2), fewer than N, so the latency rule cannot open an incident until the `down` check has left the window. That keeps the window short (no scan back through an outage) and, with the defaults, never opens an incident from slow answers on both sides of an outage. With M above N (allowed: each threshold is bounded on its own) the window is M checks, so slow answers on both sides of a short outage can open one; an availability incident is then open too, and the page shows the worse. Resolving reads the same filtered list: "up, down, up" counts as two fast answers in a row and resolves an open latency incident.
- **Both kinds can be open at once.** The status page shows the worse (5.8).
- **Maintenance** (after the reviewer's review). While a window is open no incident of either kind opens, as today. One opened before the window (`opened_at` before `maintenance_started_at`) is still judged, on every check of the window, and resolves after M passing (or fast) checks: an outage fixed during the window ends then, and the page goes from `down` to `maintenance` instead of staying `down` until the window ends (today `evaluate_incidents` returns before reading anything, `monitors/services.py:175`). One opened by hand during the window, a planned outage, waits for the window to end, as the API documents today. A rule with no incident of its kind open judges only the checks made after the newest one marked `during_maintenance` among the last max(N, M), as the latency rule leaves out `down` ones: after a window, an incident opens only after N failing (or slow) checks in a row made after it, not at the first failure after a window whose last checks failed. Taking only what follows the newest marked check, rather than every unmarked one, keeps failures from both sides of a window from joining when M is above N. The window query does not change, so with fewer than N left nothing opens, and nothing reads further back. Checks are still judged and stored, marked `during_maintenance` unless an availability incident opened before the window is open (Q10). The cost: a deploy that ends broken is found N checks after its window, like any outage, rather than at the first check after it, as today's README describes.
- **A threshold that changes** applies to checks from then on; stored outcomes are not judged again. An open latency incident whose threshold is removed resolves after M new checks, which are all `up`. With no threshold, a latency incident is never opened, even if old `degraded` checks are still in the window.
- **Queries.** One for the window (both rules read it) and one for the open incidents of both kinds: the same two queries as today. During a window, the open incidents are read first (one query, which also decides the check's mark) and the window only when one opened before the window is open.
- **By hand.** `POST .../incidents/` may name `kind: latency`; it resolves by the latency rule like any other.
- **Alerts and payload.** A latency incident queues "opened" and "resolved" alerts like an availability one; `incident_kind` says `latency`. The payload's `downtime_seconds` is the incident's duration for either kind; its description says so, and a rename (to `duration_seconds`) waits for the payload's version ("Signed time and payload version"). `IncidentSerializer`'s description ("a time the monitor was down") becomes "a time the monitor was down or slow, by `kind`". `time_to_detect_s` and `time_to_resolve_s` keep their meaning (N and M × `interval_s`) for both kinds; their help text says so.

How strict the latency rule is:

| Rule | Gives | Costs |
|---|---|---|
| **N slow in a row** (chosen now) | The same rule as availability, the same `decide()`, the same N and M; nothing new to explain | Intermittent slowness (slow, fast, slow, fast) never opens an incident; it shows in the breakdown only |
| K of the last N (CloudWatch "3 of 5") | Catches intermittent problems; "N in a row" is K = N | One more number per rule; `decide()` changes and its property and mutation tests with it |
| Share or p95 over a time window | What SRE teams use on real traffic | Few samples per window at probe rates; a rule engine |

The same holds for intermittent 5xx answers. Signal to build "K of N" (the later ticket "Time-based confirmation with quick re-checks" changes the same function, so the two should be designed together): in the breakdown, monitors with more than 5% `down` or `degraded` checks over 7 days and no incident in that time.

### 5.7 A check that ends in a latency incident

```mermaid
sequenceDiagram
    autonumber
    participant Q as Redis db 0 (broker)
    participant W as worker
    participant T as target
    participant DB as Postgres (org_17)
    participant R1 as Redis db 1 (cache)
    Note over Q,W: the tick's enqueue_due_checks has claimed monitor 41 and queued it, as today
    Q->>W: run_check(41), schema org_17 in the header
    W->>DB: monitor 41 with its team (one query)
    W->>T: GET https://erp.example.com/login (pinned address)
    T-->>W: 200 after 1,200 ms
    W->>W: judge: 200 is 2xx (expected), threshold 800 ms from the team, 1,200 > 800, so degraded
    W->>DB: INSERT checks (outcome degraded, status 200, 1200 ms), then last_checked_at
    W->>DB: last 3 checks: degraded, degraded, degraded (one query)
    W->>W: availability: none is down, decide() says nothing
    W->>DB: open incidents of monitor 41: none
    W->>W: latency: no down to leave out, three slow in a row, decide() says OPEN
    W->>DB: one transaction: INSERT incidents (kind latency, cause ...), INSERT alerts (opened)
    DB-->>W: commit
    W->>R1: after commit: drop the cached status page
    W->>Q: after commit: send_alert(alert id)
```

### 5.8 The state people see

| Where | Today | With this design |
|---|---|---|
| Status page `state` (`GET /t/<slug>/status`) | `down` while any incident is open, else `up` (`status_page.py:68-72`, `90`) | `down` while an `availability` incident is open; else `degraded` while a `latency` incident is open (Q7, decided 2026-12-02: shown on the public page, with the latency incident's cause); else `maintenance` while the monitor's `maintenance_until` is ahead (Q10: an open incident wins, since an outage that began before the window is still an outage); else `up`. "The `unknown` state" adds `unknown` between `maintenance` and `up` |
| Live page (`/t/<slug>/status/live`) | green, red | green, amber, blue for maintenance, red (grey with `unknown`) |
| Monitor list (`GET /t/<slug>/monitors/`) | no filter on maintenance | `?in_maintenance=true` (Q10) |
| Uptime (`GET .../uptime/`, the status page) | `uptime_percent` counts every check | checks run during maintenance left out, `maintenance_percent` next to it (5.10) |
| Monitor answers | `latest_check.ok` | `latest_check.outcome` and `ok` |
| Check now (`POST .../check/`) | `ok`, `status_code`, `latency_ms`, `error_type` | the same, plus `outcome` |

The status page keeps its fixed number of queries: the open-incidents query returns the kind with the monitor id. `state` gaining two values changes an answer that pages embed. Today nothing says the list may grow: the status description and the `state` help text say `up` and `down` only, and the schema's `StateEnum` lists those two. So C4 adds to both that values may be added and that unknown ones should be shown as unknown, the README already warns, and the release notes name the new values (10.1).

### 5.9 What the hourly roll-up keeps

Raw checks live 7 days; after that only `check_hours` remains, for 91 days (ADR 0024). Today it keeps how many checks, how many failed, and latency buckets. Status codes and causes are lost after 7 days, and they are among the few things that cannot be rebuilt later.

From C2 on, each hourly row also keeps (3.6): the `degraded`, `maintenance_checks`, `maintenance_failures` and `maintenance_degraded` counts (from "A check's outcome", C1), `status_counts` per code, `error_counts` per cause, and `passing_latency_buckets` for correct answers only. Classes are not stored: they are sums of codes (`2xx` = every key from 200 to 299), computed when read, so the stored data stays the finest level and nothing has two sources.

Why a second set of latency buckets: once timeouts are more than about 5% of a window, the p95 of every check is a timeout's length, which says nothing about how fast the endpoint answers when it does. The p95 of correct answers is the measure of an endpoint getting slower. It cannot be rebuilt once the raw checks are gone, and it costs one small JSON column.

A sketch of the one statement (the real one keeps today's properties: one statement, one snapshot, `ON CONFLICT DO UPDATE` so running it twice gives the same rows):

```sql
WITH hour_checks AS (
    SELECT monitor_id, date_trunc('hour', checked_at, 'UTC') AS hour,
           outcome, during_maintenance, status_code, error_type, <BUCKET_SQL> AS bucket
    FROM checks WHERE checked_at >= %s AND checked_at < %s
),
totals AS (
    SELECT monitor_id, hour, count(*) AS checks,
           count(*) FILTER (WHERE outcome = 'down') AS failures,
           count(*) FILTER (WHERE outcome = 'degraded') AS degraded,
           count(*) FILTER (WHERE during_maintenance) AS maintenance_checks,
           count(*) FILTER (WHERE during_maintenance AND outcome = 'down') AS maintenance_failures,
           count(*) FILTER (WHERE during_maintenance AND outcome = 'degraded') AS maintenance_degraded
    FROM hour_checks GROUP BY 1, 2
),
buckets AS (
    SELECT monitor_id, hour,
           jsonb_object_agg(bucket, total) AS all_buckets,
           jsonb_object_agg(bucket, passing) FILTER (WHERE passing > 0) AS passing_buckets
    FROM (SELECT monitor_id, hour, bucket, count(*) AS total,
                 count(*) FILTER (WHERE outcome IN ('up', 'degraded')) AS passing
          FROM hour_checks GROUP BY 1, 2, 3) AS b
    GROUP BY 1, 2
),
statuses AS (
    SELECT monitor_id, hour, jsonb_object_agg(status_code, n) AS counts
    FROM (SELECT monitor_id, hour, status_code, count(*) AS n FROM hour_checks
          WHERE status_code IS NOT NULL GROUP BY 1, 2, 3) AS s
    GROUP BY 1, 2
),
errors AS ( /* the same over error_type */ )
INSERT INTO check_hours (monitor_id, hour, checks, failures, degraded,
                         maintenance_checks, maintenance_failures, maintenance_degraded,
                         latency_buckets, passing_latency_buckets, status_counts, error_counts)
SELECT t.monitor_id, t.hour, t.checks, t.failures, t.degraded,
       t.maintenance_checks, t.maintenance_failures, t.maintenance_degraded,
       b.all_buckets, coalesce(b.passing_buckets, '{}'),
       coalesce(s.counts, '{}'), coalesce(e.counts, '{}')
FROM totals t
LEFT JOIN buckets b USING (monitor_id, hour)
LEFT JOIN statuses s USING (monitor_id, hour)
LEFT JOIN errors e USING (monitor_id, hour)
ON CONFLICT (monitor_id, hour) DO UPDATE SET checks = EXCLUDED.checks, ...
```

Cost (an estimate; the measurement decides): today's hourly row is about 300 bytes with its indexes (ADR 0024). This design adds four integers (`degraded` and the three maintenance counts, 16 bytes) and three `jsonb` columns: `passing_latency_buckets`, about as large as today's `latency_buckets`, since most of an hour's checks are correct answers; `status_counts`, one or two codes; `error_counts`, usually empty. About 150 to 250 bytes more a row, half as much again to nearly double. At 500 monitors that is 500 × 24 × 91 ≈ 1.1 million rows, so roughly 165 to 275 MB more in all. C2 measures the row on the load-test copy (`pg_column_size`, as ADR 0024's numbers were measured) and records it in ADR 0024; ADR 0038 names the size above which the counts move elsewhere. The roll-up still scans one hour of raw checks; it now groups them four ways.

### 5.10 What uptime means once degraded exists

| Option | Gives | Costs |
|---|---|---|
| **Degraded counts as up; slowness has its own figure** (decided) | Uptime keeps meaning "answered correctly", and its formula does not change; matches Datadog (WARN counts as OK in monitor SLOs) and Statuspage ("degraded performance" is not downtime). A latency target later uses the slow share | Two numbers to read instead of one |
| Degraded counts as down | One number punishes slowness | A slow day looks like an outage; a threshold change rewrites the uptime story |
| Weighted (Apdex: slow counts half) | One blended score | Hides which half moved; a formula to explain to every reader |

**Decided on 2026-12-01 (Q5): the first.**

- `uptime_percent` = 100 × (checks − maintenance checks − (down − maintenance failures)) / (checks − maintenance checks): as today ("not ok" was "down"), over the checks run outside maintenance (Q10). null when there is none. A check made while an availability incident opened before the window is open is never marked as in maintenance (3.6), so maintenance set after an outage began does not take the rest of that outage out of the figure, as it does not take it off the page (added after the reviewer's review, confirmed by the owner on 2026-12-02).
- `maintenance_percent` = 100 × maintenance checks / checks, shown next to every `uptime_percent` (the uptime endpoint, the status page, the breakdown), so a long window cannot quietly flatter the figure. Built in C1, with the column it reads.
- `slow_percent` (breakdown endpoint) = 100 × degraded / (up + degraded): of the answers that were correct, how many were slow. It counts correct answers during maintenance too: slowness during a deploy is still slowness users feel, and no target reads it yet. The hourly rows count the slow checks in maintenance (`maintenance_degraded`, from C1), since that count, like the rest of maintenance, cannot be rebuilt once the raw checks are gone, so a target on the slow share can leave them out later (3.9). null when there was no correct answer. It is 0.00 both for a fast monitor and for one with no threshold; the monitor's `latency_threshold` tells them apart.
- Example of SG-6: 100 checks, 4 down, 6 degraded, 90 up, none in maintenance: uptime 96.00, maintenance 0.00, slow 6.25. SG-8 gives one with maintenance.
- Not changed here, recorded as deferred (section 10): the figure is still per check rather than per minute, and two decimals still round 99.995% up to 100.0%. Checks from before C1 have no maintenance mark, so earlier figures still count their windows.

### 5.11 Reading the distributions

`GET /t/<slug>/monitors/<id>/breakdown/?days=7|30|90` (default 7), with `&per=day` for one entry per UTC day. Any member of the organization (V1). Read like `uptime.totals`: a window inside the raw checks' 7 days is counted from them, exactly; a longer one is the hourly rows from the top of its first hour plus the raw checks newer than the last hour summed up. A fixed number of queries (about ten at most), whatever the number of checks. The example is in 6.3.

---

## 6. Where the allowed values live

### 6.1 One definition each, in code

Every closed set of values is a Django `TextChoices` class. The model field, its check constraint (built from `X.values`, as the parked `ck_membership_role` is), the serializer (`ChoiceField(choices=X.choices)`) and the OpenAPI schema all come from it. drf-spectacular turns each into an `enum`, and its `postprocess_schema_enums` hook, already enabled in `config/settings.py`, makes each a named component.

| Values | Defined in | Used by | OpenAPI component |
|---|---|---|---|
| `owner`, `admin`, `member` | `orgs.models.MembershipRole` (from the parked branch) | `memberships.role`, `ck_membership_role`, organization answers | `RoleEnum`, as today (its one value, `owner`, grows to three) |
| `lead`, `member` | `teams.models.TeamRole` | `team_members.role`, `ck_team_member_role`, rosters, `GET /t/<slug>/` | `TeamRoleEnum` |
| `2xx`, `3xx`, `4xx`, `5xx` | `monitors.models.StatusClass` | `expected_status.classes`, `ck_monitor_status_classes_valid` | `StatusClassEnum` |
| `1xx` to `5xx`, `other` | the breakdown's serializer (C5) | the keys of `status_classes` in the breakdown: six integer properties, not an enum, since they are object keys | none: properties of the breakdown's schema |
| `up`, `degraded`, `down` | `monitors.models.Check.Outcome` | `checks.outcome`, `ck_check_outcome`, `latest_check.outcome`, check now, keys of `outcomes` | `CheckOutcomeEnum` |
| `timeout`, `connection_refused`, `dns`, `wrong_status`, `assertion_failed`, `blocked`, `error` | `monitors.models.Check.ErrorType` (exists) | as today, and keys of `errors` | `ErrorTypeEnum` |
| `availability`, `latency` | `monitors.models.Incident.Kind` | `incidents.kind`, `ck_incident_kind`, incident answers, the payload | `KindEnum`, as today |
| `up`, `degraded`, `maintenance`, `down`, and later `unknown` | `monitors.status_page.State` (new; today a literal list in `StatusMonitorSerializer`) | status page `state`; "The `unknown` state" adds its value when it is built | `StateEnum`, as today |
| `monitor`, `team` | `monitors.thresholds.ThresholdSource` | `latency_threshold.source` | `ThresholdSourceEnum` |
| 7, 30, 90 | `monitors.serializers.UPTIME_WINDOWS_DAYS` (exists) | `days` of uptime and breakdown | `DaysEnum`, as today |

**Specific codes are not an enum**: 400 values would hide the handful that matter. They are `ListField(child=IntegerField(min_value=200, max_value=599), max_length=20)`, which OpenAPI shows as an array of integers with `minimum: 200` and `maximum: 599`; the field's help text says why `1xx` is refused.

drf-spectacular names an enum component after the field that uses it, and gives one set of values one component. Three things follow, each of which would otherwise fail `make openapi` and CI, which run with `--fail-on-warn`:

- **Existing names stay.** `RoleEnum`, `KindEnum` and `StateEnum` are in `docs/openapi.yaml` today and clients may have generated code from them, so they keep their names as their values grow. Only new value sets get new names.
- **Two fields named `role` collide from P2 on**: the roster's (`lead`, `member`) and the membership's. P2 adds both to `SPECTACULAR_SETTINGS["ENUM_NAME_OVERRIDES"]` (`RoleEnum` and `TeamRoleEnum`), each entry naming its choices class by import path, so the values can grow without touching the setting.
- **Two names for one value set are refused** ("ENUM_NAME_OVERRIDES has duplication issues"). A check's outcome is `up`, `degraded`, `down`; the page's state adds `maintenance` from C4 on, so the two stay different sets, each with its own name. `unknown` joins the state when its ticket is built; the `state` help text says from C4 on that values may be added.

New overrides by pull request: P2 `RoleEnum`, `TeamRoleEnum`; C1 `CheckOutcomeEnum`; C3 `StatusClassEnum`; C4 `StateEnum` (its new set), `ThresholdSourceEnum`. The CI check that `docs/openapi.yaml` matches the code (ADR 0028) catches a value added in code without regenerating it.

What it looks like in the schema:

```yaml
ExpectedStatus:
  type: object
  description: An answer passes when its code is in `codes` or its class is in `classes`.
    Ignored when `assertions` is set. An answer from 600 to 999 never passes.
  properties:
    classes:
      type: array
      items:
        $ref: '#/components/schemas/StatusClassEnum'
      maxItems: 4
    codes:
      type: array
      items:
        type: integer
        minimum: 200
        maximum: 599
      maxItems: 20
StatusClassEnum:
  enum: [2xx, 3xx, 4xx, 5xx]
  type: string
```

### 6.2 Creating a monitor

`POST /t/acme/monitors/`, by Erin (lead of ERP):

```json
{
  "name": "erp-login",
  "url": "https://erp.example.com/login",
  "team_id": 3,
  "method": "GET",
  "timeout_s": 10,
  "interval_s": 60,
  "expected_status": {"classes": ["2xx"], "codes": [301]},
  "degraded_latency_ms": null
}
```

201:

```json
{
  "id": 41,
  "name": "erp-login",
  "url": "https://erp.example.com/login",
  "team": {"id": 3, "name": "ERP"},
  "contact": {"id": 12, "email": "erin@acme.test"},
  "method": "GET",
  "expected_status": {"classes": ["2xx"], "codes": [301]},
  "degraded_latency_ms": null,
  "latency_threshold": {"ms": 800, "source": "team"},
  "timeout_s": 10,
  "interval_s": 60,
  "time_to_detect_s": 180,
  "time_to_resolve_s": 120,
  "assertions": null,
  "is_public": false,
  "created_at": "2026-12-01T10:15:02Z",
  "last_checked_at": null,
  "next_check_at": "2026-12-01T10:15:02Z",
  "maintenance_until": null,
  "latest_check": null
}
```

The same request with values outside the allowed ones, 400:

```json
{
  "expected_status": {
    "classes": {"0": ["\"6xx\" is not a valid choice."]},
    "codes": {"1": ["Ensure this value is less than or equal to 599."]}
  }
}
```

### 6.3 Reading the breakdown

`GET /t/acme/monitors/7/breakdown/?days=30`, 200, for an ERP monitor checked every minute since October:

```json
{
  "days": 30,
  "from": "2026-11-01T10:00:00Z",
  "to": "2026-12-01T10:20:31Z",
  "checks": 43212,
  "outcomes": {"up": 41990, "degraded": 820, "down": 402},
  "uptime_percent": 99.07,
  "maintenance_percent": 0.0,
  "slow_percent": 1.92,
  "status_classes": {"1xx": 0, "2xx": 41010, "3xx": 1800, "4xx": 12, "5xx": 330, "other": 0},
  "status_codes": [
    {"code": 200, "name": "OK", "checks": 41010},
    {"code": 301, "name": "Moved Permanently", "checks": 1800},
    {"code": 404, "name": "Not Found", "checks": 12},
    {"code": 502, "name": "Bad Gateway", "checks": 20},
    {"code": 503, "name": "Service Unavailable", "checks": 310}
  ],
  "no_response": 60,
  "errors": {"wrong_status": 342, "timeout": 50, "dns": 8, "blocked": 2},
  "p95_latency_ms": {"all": 640, "passing": 410}
}
```

- `uptime_percent`, `maintenance_percent` and `slow_percent` follow 5.10; this monitor had no maintenance in the window.
- `status_classes` has all six keys; `status_codes` lists only the codes seen, by code. A code from 600 to 999 (a misbehaving server or proxy) counts under `other`.
- `name` is `http.HTTPStatus(code).phrase`, `null` for a code Python does not name (520, 999); the server's own reason text is never stored or shown (Q4).
- `status_codes` and `status_classes` count the codes received, whatever the outcome: an answer that came after `timeout_s` is `down` with `timeout` and still counts its code.
- `no_response` counts checks with no status code (timeouts with no answer, DNS, refused, blocked, TLS).
- `p95_latency_ms.passing` is over correct answers (`up` and `degraded`) only, read from `passing_latency_buckets`: the latency of the service without timeouts.
- With `&per=day`, `"per_day": [{"date": "2026-11-30", "checks": 1440, "outcomes": {...}, "status_classes": {...}, "p95_latency_ms": {"passing": 380}}, ...]`, oldest first, in UTC days.

---

## 7. API changes

All under `/t/<slug>/`, behind the same authentication, `IsMember` and response contract as today: no token 401; not a member of that organization (or no such slug) 404; a role that may not 403 `{"detail": "Your role does not allow this.", "code": "role_not_allowed"}`. Every endpoint gets its summary, description, request and response bodies, errors and an example, and `docs/openapi.yaml` is regenerated with `make openapi` in the same pull request.

### 7.1 New routes

| Method and path | Who (4.3) | Answers | Pull request |
|---|---|---|---|
| `GET /teams/` | every member | 200, a page (limit/offset, as monitors): `{"id", "name", "members": <count>, "leads": [{"id", "email"}], "created_at"}`, by name; `degraded_latency_ms` from C4 | P2 |
| `GET /teams/<id>/` | every member | 200: the same plus `"roster": [{"id": <membership id>, "email", "role", "added_at"}]`; 404 | P2 |
| `POST /teams/` `{"name"}` | owner, admin | 201; 400 (blank, over 100); 409 name taken | P5 |
| `PATCH /teams/<id>/` `{"name"?, "degraded_latency_ms"?}` | owner, admin, lead of the team | 200; 400; 404; 409 name taken | P5 (`name`), C4 (`degraded_latency_ms`) |
| `DELETE /teams/<id>/` | owner, admin | 204; 404; 409 `{"detail": "This team has 4 monitors. Move them to another team or to organization level first."}` (once soft-deleted monitors exist, they count until purged, and the message says so). Its monitors never move to organization level on their own. From "API keys for scripts" on, also 409 while the team has keys that are neither revoked nor expired; its ended keys are deleted with it | P5 |
| `PUT /monitors/<id>/team/` `{"team_id": <id> \| null}` | owner, admin | 200 with the monitor; `null` moves it to organization level; 400 on `team_id`; 404; the same team again: 200, nothing changes | P5 |
| `POST /teams/<id>/members/` `{"email", "role"}` | owner, admin; a lead of the team for `role: member` | 201 with the roster entry; 400 on `email` ("No active member of this organization has this email.") or `role`; 403; 404 team; 409 already in the team | P6 |
| `PATCH /teams/<id>/members/<membership id>/` `{"role"}` | owner, admin | 200; the same role again: 200, nothing changes; 400; 404 | P6 |
| `DELETE /teams/<id>/members/<membership id>/` | owner, admin; a lead for a `member`; anyone for themselves (leaving) | 204; 403; 404 | P6 |
| `GET /monitors/<id>/breakdown/?days=7\|30\|90&per=day` | every member | 200 (6.3); 400 on `days` or `per`; 404 | C5 |
| `PUT /monitors/<id>/contact/` `{"contact": <membership id> \| null}` or `{"email"}` | owner, admin, lead of the monitor's team | 200 with the monitor; 400 on `contact` or `email`; 403; 404 | "Assign, release, transfer ownership" |
| `DELETE /monitors/<id>/contact/` | the contact themselves (stepping down); owner, admin, lead of the monitor's team | 204; 403; 404 | "Assign, release, transfer ownership" |

### 7.2 Changed routes and fields

| Where | Change | Pull request |
|---|---|---|
| `GET /monitors/` | Every monitor of the organization for every member (V1); new filters `?team=<id>` and `?team=none` (no team), 400 on `team` for an id that is no team of the organization; `?in_maintenance=true` | P2 (`team`), P3 (visibility), C4 (`in_maintenance`) |
| `POST /monitors/` | `team_id` required, `null` allowed (organization level); the contact is the creator, as the assignee is today (`contact` in the body is ignored until "Assign, release, transfer ownership"); the body is validated first (400), then 403 without `CREATE_MONITOR` on that team (with no team: owner and admins only), and without `PUBLISH_MONITOR` when `is_public` is true | P2 (field), P3 (rule) |
| `PATCH`, `DELETE /monitors/<id>/`, `POST .../check/`, `POST .../incidents/` | Allowed by the caller's role in the monitor's team (4.3); otherwise 403, no longer 404 | P3 |
| Monitor field `url` (create and `PATCH`) | A user name or password is refused, 400 on `url`; the help text says every member of the organization reads the URL | P0 |
| Monitor field `maintenance_until` (create and `PATCH`) | A new value later than both the current end and 24 hours after the window's start needs `LONG_MAINTENANCE`, a lead's or above: 403 for a team member, who may still shorten or end any window. More than 92 days after the request: 400 for everyone | P3 |
| Monitor answers | `maintenance_started_at`, read-only: the start of the last window, from which a team member's 24 hours count | P3 |
| `GET /monitors/<id>/`, `.../uptime/` | Readable by every member | P3 |
| `GET .../uptime/`, `GET /t/<slug>/status` | `uptime_percent` leaves out checks run during maintenance; `maintenance_percent` next to it | C1 |
| Monitor answers | `team` `{"id", "name"}` or null; `team_id` write-only, on create only (ignored on `PATCH`, like any field not listed; moving is `PUT .../team/`) | P2 |
| Monitor answers | `contact` `{"id", "email"}` or null, read-only: the assignee of today, renamed (the parked roles work had it as `assignee`) | P2 |
| Monitor answers | `latest_check.outcome`; `ok` kept, computed | C1 |
| Monitor fields | `expected_status` becomes `{"classes", "codes"}` (was an integer): classes `2xx` to `5xx`, codes 200 to 599 | C3 |
| Monitor fields | `degraded_latency_ms` (writable, null); `latency_threshold` `{"ms", "source"}` (read-only) | C4 |
| `POST /monitors/<id>/check/` | answer gains `outcome` | C1 |
| `POST /monitors/<id>/incidents/` | `kind` may be `latency` | C4 |
| `GET /t/<slug>/status` | A monitor's `incidents` are those opened since it was last made public (`public_since`); `state` still counts every open incident | P3 |
| `GET /t/<slug>/status` | `state` may be `degraded` or `maintenance` | C4 |
| `GET /t/<slug>/` | `role` may be `admin` or `member`; new `teams`: the caller's `[{"id", "name", "role"}]` | P3 (role), P6 (teams) |
| `GET /me/organizations` | `role` may be `admin` or `member` | P3 |
| Alert payload | `incident_kind` may be `latency` | C4 |

### 7.3 Errors added

| Error | Status | Body |
|---|---|---|
| `RoleNotAllowed` (from the parked work; a `ForbiddenError`, which arrives with PR #51) | 403 | `{"detail": "Your role does not allow this.", "code": "role_not_allowed"}` |
| `TeamNotFound` | 404 | `{"detail": "Not found."}`, as for monitors |
| `TeamNameTaken` (`uq_team_name`) | 409 | `{"detail": "A team named \"ERP\" exists."}` |
| `TeamHasMonitors` (Django's `ProtectedError`, or SQLSTATE 23503 on the monitors' team foreign key, set `IMMEDIATE` by name, 3.8) | 409 | as in 7.1 |
| `UnknownTeam` on `team_id` (an id that is no team here, or the same 23503 on a create or a move) | 400 | `{"team_id": ["No team of this organization has this id."]}` |
| `AlreadyInTeam` (`uq_team_member`) | 409 | `{"detail": "dan@acme.test is already in this team."}` |
| `NotAnActiveMember` (exists), now also on `email` of a team member | 400 | `{"email": ["No active member of this organization has this email."]}` |
| `DegradedNotBelowTimeout` (`ck_monitor_degraded_below_timeout`) | 400 | `{"degraded_latency_ms": ["Must be below timeout_s × 1000 (10000)."]}` |
| A URL with a user name or password (the validator) | 400 | `{"url": ["A URL must not hold a user name or password: every member of the organization can read it."]}` |
| A maintenance end more than 92 days ahead (the validator) | 400 | `{"maintenance_until": ["Maintenance can end at most 92 days from now."]}` |

---

## 8. Effect on existing work

### 8.1 The parked roles branch (`feat/roles`, closed PR #43)

It sits on the old sessions stack, before organizations got public ids and schemas named by id, and before the status-page origin list was removed (2026-11-25). Commit by commit:

| Commit | What it does | Fate |
|---|---|---|
| `64c42de` refactor(orgs): `services.py` split into `schemas.py`, `members.py`, `services.py` | Pure move | **Done again by P1** (`refactor/orgs-by-subject`, merged as #55): `orgs/members.py` (`active_membership`, `memberships_of`, `add_member`, `require_active_member`), `orgs/template.py` (the template, `lock_for_clone()`, `clone_into()`, `restore_constraint_names`), organizations staying in `orgs/services.py`; `orgs/schemas.py` keeps the schema-name helpers of ADR 0033 |
| `ad7c544` refactor(monitors): `caller` names the person asking | Pure rename | **Done again by P1** |
| `5b7dcff` feat(orgs): three roles, one owner, the role table | `MembershipRole`, `ck_membership_role`, `uq_membership_one_owner`, `orgs/policy.py`, `RoleNotAllowed`, `Allows(action)`, `tests/orgs/test_policy.py` | **Reuse the model, constraints and error; rewrite `policy.py`** for two scopes (4.4) and its test for organization role × team role × action. The migration becomes `orgs.0007` (its parent `0003_organization_status_origins` no longer exists; `main` ends at `0006_schema_name_is_id`). P3 |
| `9cf03db` feat(monitors): every monitor for owners and admins, and its assignee | Visibility by role; `assignee` `{"id", "email"}` in answers, loaded with `select_related` | **Keep the one-query loading, under the name `contact` (Q8), moved to P2; rewrite the visibility in P3**: every member reads every monitor (V1), and changes are checked against the monitor's team, or the organization table for a monitor in no team. `tests/monitors/test_roles.py` is rewritten around teams |
| `517c650` feat(orgs): owner and admins change `status_origins` | The origin list | **Drop**: the list was removed by the project owner's decision of 2026-11-25 (`Access-Control-Allow-Origin: *`) |
| `43820e1` feat(orgs): `make seed` gives each organization an admin and a member | Seed accounts | **Rewrite** for the seed of Q9: in `acme`, an admin, a lead and a member of team ERP, and a member in no team; `flaky` in ERP; `globex` keeps its owner only. P3 |
| `0060636` docs | ADR 0031, README, ARCHITECTURE, SECURITY | **Not merged as it is**: [ADR 0035](../adr/0035-roles-in-two-scopes.md) takes the place of ADR 0031 and keeps three of its choices with their reasons (who makes admins, where the rule lives, where the role comes from); its fourth, 403 against 404, is in [ADR 0036](../adr/0036-visibility-inside-an-organization.md); README, ARCHITECTURE.md and SECURITY.md are written again from this branch's |

### 8.2 The invites work (branch `feat/invites`, not pushed yet)

It is built on the parked roles branch and not committed yet. Before anyone rebases it, it should be committed as it is on its own branch, so the rebase can be undone.

- **Reused as it is**: the `Invite` model and its constraints, token hashing (`orgs/invites.py`), create, list, revoke, accept, joining by sign-up, the member list, promotion and demotion (`members.change_role`), `lock_organization`, `require_again`, `log_change`, and their tests (`tests/orgs/test_invites.py`, `test_joining.py`, `conftest.py`).
- **Changed**: the migration becomes `orgs.0008` after the roles migration; `require_again` calls the two-scope `policy.require(actor, action)`; the ADR number it cites (`0032`) is taken on `main` by "Settings checks at start", so it takes the next free one, after 0039; route additions to `tests/orgs/test_every_route.py` are merged with those of P2 and P5.
- **Not changed**: invites give an organization role only. Adding the new person to a team is a second step (4.5). Inviting straight into a team is deferred (section 10).
- The ticket "Invites and role changes" keeps its text: nothing in it depends on teams.
- Built as P4 on 2026-12-03 (branch `feat/invites-two-scopes`), from the uncommitted work and adapted to `main`: the migration is `orgs.0008_invites`; the role table gains four actions, `SEE_MEMBERS`, `INVITE_MEMBER`, `INVITE_ADMIN` and `SET_ADMIN`, the last two the owner's; the ADR is 0040. An organization restored on its own comes back without its invites (ADR 0029, amended 2026-12-03).

### 8.3 The pull requests this design follows

- **PRs #49 to #51 (sessions) and PR #53 (their follow-ups)**, merged. Nothing was planned inside them; P1 (#55) came after them and is merged too. P3 needs them: `request.auth.membership` (the `Access` object) and `orgs.permissions.current_membership` come from #49, `ForbiddenError` from #51.
- **PR #52 (backups).** Team tables are in each organization's schema, so per-organization dumps and restores carry them with no change to `backup/backup.py`, which lists `public` tables by hand. Its restore test should be run again after P2.
- **The signals lane** works in `monitors` and can start at once; only C4 also touches `teams` (`teams.degraded_latency_ms`), and waits for P5.
- **P0** (no credentials in monitor URLs) touches `monitors/validators.py`, the `url` help text, one data migration (`monitors.0017`) and `migrate_all`'s preflight (`orgs/preflight.py`, `monitors/preflight.py`), so it can start at once too; it must merge before P3 opens every monitor to every member, and before C3, which adds its check to `migrate_all.PREFLIGHT_CHECKS`.

### 8.4 Tests that change

**`tests/orgs/`**

| File | Change |
|---|---|
| `test_policy.py` (new, from the parked branch) | One test per cell: organization role (owner, admin, member) × relation to the team (lead, member, none) × action, `LONG_MAINTENANCE` included |
| `test_every_route.py` | The new routes of 7.1: 401 without a token, 404 for a member of another organization and for no organization, on every method |
| `test_assignee.py` | Becomes `test_contact.py` (P2): the same rules under the new name; monitors created in a team and in none |
| `test_every_route.py`, again | A fourth caller, a member of the organization in no team: 403 on every unsafe method of every route under `/t/<slug>/` except the written list (4.4) |
| New `test_route_actions.py` | Each route of the map in 4.4, called as an admin, a lead and a member of the monitor's team and a lead of another team, on a monitor of that team and on one in no team, against the role table; `maintenance_until` 2 hours, 3 days and 100 days ahead, for a team member, a lead and an admin; a team member renewing a window past 24 hours from its start (403), shortening a lead's window (200) and ending it (200) |
| `test_organization_details.py`, `test_my_organizations.py` | Role values; `teams` in `GET /t/<slug>/` |
| `test_response_contract.py` | The 403 `role_not_allowed` body |
| `test_schemas.py`, `test_migrate_all.py` | The template has the `teams` tables and no rows; `check_template` counts the `teams` migrations; after the migration, every existing monitor has no team and keeps its contact |
| `test_seed.py` | The five `acme` accounts of Q9 with their roles, team ERP with its lead and member, `flaky` in ERP with `dev@acme.test` as contact, `shop` and `shop deep` in no team; `globex` with its owner only; running it twice adds nothing |
| `test_tenancy.py` | A request in Globex cannot reach an Acme team or roster |
| New `test_team_members_across_schemas.py` | `team_member_problems()` empty after every team and lifecycle operation |

**`tests/teams/`** (new): teams CRUD, rosters, leads, moving monitors, the name rule, 409s, one query per list whatever the number of teams.

**`tests/monitors/`**

| File | Change |
|---|---|
| `test_assigned_to_another_member.py` | Becomes `test_monitors_of_another_team.py`: reads 200 for every member, changes 403 outside the team; another organization stays the tenancy test's |
| `test_mass_assignment.py` | `team_id` on `PATCH` does not move a monitor; `team` (an object in answers) cannot be written; `contact` ignored on create |
| `test_api.py`, `tests/conftest.py` | `MONITOR_PAYLOAD` gains `"team_id": null`; a `team` fixture that creates ERP (the `committed` fixture's `empty_tenant_tables()` truncates `teams`); `create_monitor(team=...)`, no team by default; `assignee_problems()` renamed `contact_problems()`; `fake_check` returns an `outcome` |
| `test_checks.py`, new `test_verdict.py` | `judge()` as a table: every class and code case, a code from 600 to 999 as `down` even with assertions holding, assertions, `blocked` as `down`, an answer after `timeout_s` as a timeout, thresholds from the monitor and from the team |
| New `test_url_credentials.py` | A URL with a user name, a password or both: 400 on create and on `PATCH`; with such a monitor in two organizations, `migrate_all` names both and migrates no schema, and `migrate_all --preflight` names both and changes nothing; the migration alone, run in one schema, still refuses |
| `test_incident_kinds.py` | The tripwire lists `availability` and `latency`, with a new reason; `test_open_incidents_of_different_kinds_coexist` inserts `"not-a-real-kind"`, which `ck_incident_kind` refuses, so it uses `latency`; `test_unknown_kind_is_rejected_by_the_api` posts `latency` and expects 400, so it posts a value that is still unknown |
| `test_incidents.py`, `test_incident_flow.py`, new `test_latency_incidents.py` | One window for both rules, `down` left out for latency; both kinds open together; a removed threshold; maintenance: nothing opens during a window, an incident opened before it resolves during it, one opened by hand during it waits for its end, and after it an incident needs N failing checks in a row made after it, also with M above N |
| `test_uptime_query.py` | Still an index-only scan, on the new index; checks during maintenance left out of uptime and counted in `maintenance_percent` |
| `test_retention.py`, `test_thresholds_and_retention.py` | New columns; `failures` from `down`; `maintenance_checks`, `maintenance_failures` and `maintenance_degraded`; the roll-up gives the same rows twice |
| `test_status_page.py`, `test_status_live.py` | `degraded` and `maintenance`, an open incident winning over maintenance; the ETag changes with the state; an incident opened while the monitor was private is not listed once it is published, and one still open still sets `state` |
| `test_latest_check.py` | `outcome` in `latest_check` |
| New `test_expected_status.py`, `test_breakdown.py` | Validation and migration of expected statuses (`1xx` and codes 100 to 199 refused, unregistered codes such as 299 and 522 accepted; `migrate_all`'s preflight names a monitor expecting 102 in each of two organizations and migrates nothing); the breakdown against a hand-computed data set, raw and rolled-up, `per=day`, query count, a 999 counted under `other` with `name` null, and a server's reason text never in the answer |

**`tests/core/test_openapi.py`**: the new enum components and their names; every new answer matches its documented shape.

---

## 9. Implementation slices

### 9.1 Pull requests, in order

Two lanes run side by side: P0 to P6 for teams and roles, C1 to C5 for the signals (checks). Each pull request is reviewable in one sitting, carries its own tests and docs, regenerates `docs/openapi.yaml` when it touches an endpoint, and never stacks more than three deep. Branch names follow the project's rule (`feat/`, `fix/`, `refactor/`, no ticket ids).

**Teams and roles lane** (P0 can start now; P1 starts after PRs #49 to #51 and the session follow-ups merge):

| # | Branch | Contents | Depends on | Tests | ADRs and docs |
|---|---|---|---|---|---|
| P0 | `fix/no-credentials-in-monitor-urls` | `validate_http_url` refuses a user name or password; the `url` help text says every member of the organization reads the URL and a token must not be put in it; `migrate_all`'s preflight, with this first check, and `migrate_all --preflight`; a data migration that refuses while a monitor of its schema has one, naming each, as a backstop (3.7 step 0) | — (merges before P3) | `test_url_credentials.py`; the preflight on a database with such a monitor in two organizations | ADR 0036 (what was built); SECURITY.md (what a monitor URL may hold); README (the URL rule, and `migrate_all --preflight` in "Running one"); openapi |
| P1 | `refactor/orgs-by-subject` (merged as #55) | `orgs/services.py` split into `template.py` (the template, `lock_for_clone()`, `clone_into()`), `members.py` (memberships), `services.py` (organizations); `caller` for the person asking in `monitors/services.py`; `Organization.objects.active()` and `any_state()`. No behaviour change. This design describes the code as it is on `main` since P1 | sessions merged | The suite, unchanged except imports and patched names | ARCHITECTURE.md components |
| P2 | `feat/teams` | Tenant app `teams` (`teams`, `team_members`); `monitors.team_id`, nullable, no backfill (3.7 step 1); `assignee` renamed `contact` (column, code, `contact_problems()`), `contact` in answers; `team_id` on create, `null` allowed, `create_monitor` setting the monitors' team foreign key immediate by its name (3.8); `team` in answers; `?team=<id>` and `?team=none`; `GET /teams/`, `GET /teams/<id>/`; `team_member_problems()` | P1 | 3.7 step 1 on a database with monitors (no team, contact kept); reads; the template stays empty; the foreign key's name constant names a constraint of the template; tenancy test for the new routes | ADR 0034: what was built and measured; ADRs 0014 and 0026 amended; ARCHITECTURE.md data model; README "Teams" |
| P3 | `feat/roles-in-two-scopes` | Organization roles and the one-owner index (`orgs.0007`); two-scope `orgs/policy.py`, `Actor` in the shape of 4.4 (organization role, team roles, a membership or a key), `Allows`, `require`; V1 visibility, every read through `_monitors(caller)`; changes checked against the monitor's team, or the organization table for a monitor in no team; publishing and deleting for leads and above, and the status page listing only incidents opened while a monitor was public (`monitors.public_since`); maintenance more than 24 hours after the window's start for leads and above (`LONG_MAINTENANCE`; `monitors.maintenance_started_at`, unless C1 added it), more than 92 days for nobody; the seed of Q9 (`acme`: admin, lead and member of ERP, member in no team; `flaky` in ERP) | P0, P2; #51 | `test_policy.py` (every cell); every monitor route per role, on a team's monitor and on one in no team; the maintenance limits, renewing and shortening included; an incident opened while private not listed after publishing; queries per list constant; `owner_problems()` | ADRs 0035 and 0036: what was built; ADR 0014 amended (who sees what); SECURITY.md; README roles |
| P4 | `feat/invites` | The invites work, rebased (8.2) | P3 | As in the invites work | Invites ADR (next free number); README; SECURITY.md |
| P5 | `feat/team-admin` | `POST`, `PATCH`, `DELETE /teams/`; `PUT /monitors/<id>/team/`, a team or `null`; `delete_team` and `move_monitor` setting the monitors' team foreign key immediate by its name (3.8) | P3 | Per role; 409s; moving keeps every count, to a team and to organization level; a team deleted while a monitor is created in it, on two connections (one 409 or one 400, never a monitor in a deleted team) | README; openapi |
| P6 | `feat/team-members` | Roster: add by email, change role, remove, leave; `teams` in `GET /t/<slug>/`; lock order of 3.8; a team may be left with no lead (4.5) | P5 (P4 for realistic flows, not for code) | Per role; adding twice (409, also on two connections at once); the last lead leaving or demoted: 204 or 200, `"leads": []`; `team_member_problems()` | ADR 0034 amended (people); README |

P3 is the largest; if it does not fit one sitting, it splits into the roles and `orgs/policy.py` first, then visibility and the monitor rules.

Not built by any of these, by decision (Q2): the per-team "members only" switch. P3 keeps every read in `_monitors(caller)` and the team reads in `get_team` and `list_teams`, so the switch stays one filter when its signal comes (10.3). Then the existing order continues: "Assign, release, transfer ownership" (amended), "Delete and restore an organization", "Remove, leave, rejoin, deactivate" (amended), and so on.

**Signals lane** (can start now; works in `monitors`, and C4 also adds `teams.degraded_latency_ms`):

| # | Branch | Contents | Depends on | Tests | ADRs and docs |
|---|---|---|---|---|---|
| C1 | `feat/check-outcome` | `checks.outcome` replacing `ok`; `probe()` observes, `verdict.judge()` decides; an answer after `timeout_s` is a timeout; a code from 600 to 999 is `down` with `wrong_status`, assertions included; `ck_check_status_code` (100 to 999); roll-up `failures` from `down`, new `degraded` count; `checks.during_maintenance`, not set while an availability incident opened before the window is open, and the hourly `maintenance_checks`, `maintenance_failures` and `maintenance_degraded` (Q10); uptime without the checks run during maintenance, `maintenance_percent` next to it (uptime endpoint and status page); `evaluate_incidents` in maintenance as 5.6 (nothing opens in a window, an incident opened before it may resolve in it, opening judges only the checks after the newest marked one); `monitors.maintenance_started_at` unless P3 added it; covering index swapped concurrently; `outcome` in answers | — | `test_verdict.py`; migration backfill on a copy with checks; index-only plan; uptime unchanged outside maintenance, maintenance left out and its share shown; an outage that began before a window still counted; SG-8's incident cases | ADR 0037: what was built for the outcome and maintenance; ADRs 0010, 0022 and 0024 amended; README; ARCHITECTURE.md flows |
| C2 | `feat/hourly-breakdown` | `status_counts`, `error_counts`, `passing_latency_buckets`; the roll-up statement | C1 | Hand-computed hours; idempotence; prune never loses an un-rolled hour; size measured on the load-test copy | ADR 0038: what was built and measured for the hourly breakdown; ADR 0024 amended (what an hour keeps, measured cost) |
| C3 | `feat/expected-status` | `expected_status` → classes (`2xx` to `5xx`) and codes (200 to 599, never checked against the registry); `1xx` refused; validation; enums with `ENUM_NAME_OVERRIDES`; migration of existing monitors; a second check in `migrate_all`'s preflight, refusing every monitor of every organization that expects a code from 100 to 199, the migration keeping the refusal as a backstop | C1, P0 | `test_expected_status.py`; the migration keeps every monitor's verdict; the preflight across two organizations | ADR 0037: what was built for the expected status; README; openapi |
| C4 | `feat/latency-incidents` | `degraded_latency_ms` on monitors and teams; `thresholds.degraded_latency()`; `degraded` outcome; `latency` incidents, with the maintenance rule of 5.6; status page and live page `degraded` and `maintenance` (Q10), an open incident winning; `?in_maintenance=true` | C3, P5 | `test_latency_incidents.py`; the public status page shows `degraded` and the latency cause, and `maintenance`; alerts carry the kind | ADR 0038: what was built for slow responses and the page's states; ADR 0004 amended (two kinds); ADR 0025 amended (states); README |
| C5 | `feat/breakdown-api` | `GET /monitors/<id>/breakdown/`: six class keys, `other` for 600 to 999; each code with its name from `http.HTTPStatus`; `maintenance_percent` next to `uptime_percent` | C2 (C4 for `degraded` to appear) | `test_breakdown.py`; query count; `other`; names | README; openapi |

Afterwards: "The `unknown` state" (amended) after C4; "Organization summary" (amended, with the count of monitors in no team) after C2, C4 and P3; "Route alerts by team" after "Tags".

Outside both lanes, later in the build order (ADR 0039): "API keys for scripts", after P6, creates `orgs/limits.py` (`limits_of(organization)` with defaults in code), `KEY_RULES` in `orgs/policy.py`, the key format with its checksum, counting per key and per organization, failed key attempts counted per address, the key's `Actor`, and a team with keys refused deletion (409); "Quotas per organization" stores limits per organization behind the same function; "Rate limits per person" counts people against the same organization ceiling. The order does not change.

```mermaid
flowchart LR
    S["Session PRs 49 to 51 and follow-ups"] --> P1
    P1["P1 refactor"] --> P2["P2 teams"] --> P3["P3 roles in two scopes"]
    P0["P0 no credentials in URLs"] --> P3
    P0 --> C3
    P3 --> P4["P4 invites"]
    P3 --> P5["P5 team admin"] --> P6["P6 team members"]
    P4 -.-> P6
    C1["C1 outcome"] --> C2["C2 hourly breakdown"] --> C5["C5 breakdown API"]
    C1 --> C3["C3 expected status"] --> C4["C4 latency incidents"]
    P5 --> C4
    C4 --> U["The unknown state (amended)"]
    C2 --> G["Organization summary (amended)"]
    C4 --> G
    P3 --> G
```

### 9.2 Where the lanes cross

The same code: P2 and P3 on one side, C1 and C3 on the other, all change `monitors/services.py` (`_monitors` and its `latest_check`, which holds `ok` today), the monitor serializers, `tests/conftest.py` (`MONITOR_PAYLOAD`, `fake_check`) and `tests/orgs/test_every_route.py`. Whichever merges second rebases and adapts; P2 before C1 is the easier order, since C1's `latest_check` change is the smaller one to redo.

The migrations: P0, P2 and C1 all add `monitors` migrations (P2's is `0016`, P0's `0017`). The second to merge renumbers its files and sets its first dependency to the other's last migration; `make migrate` and the template check then pass on both orders. A test already fails when the template lacks a migration (`check_template`), so a forgotten rebase cannot reach a clone.

### 9.3 The ADRs, and when to revisit each

Each is accepted on 2026-12-02 and not built; 0039 records two choices of the review that sit outside the teams and signals lanes. The pull request that builds a part records what was built and measured there, and a dated amendment wherever it had to differ.

| ADR | Decision | When to revisit (signal, and how to see it) |
|---|---|---|
| [ADR 0034](../adr/0034-teams.md), teams and the contact (P2, amended by P6) | Teams and team memberships in each organization's schema; a monitor in at most one team, none meaning the organization's, changed by the owner and admins only, with four guardrails (Q3, changed after the review); no default team, no backfill; `assignee` renamed `contact`, the person to ask (Q8) | More than half of an organization's monitors with no team 30 days after its second team exists, or admins editing organization-level monitors for members weekly: a "Shared" team, or the team made required. A team's monitors need a grouping below the team (more than about 20 monitors in a team, or a report asked for "per system"): services (3.4). Two teams must not see each other: the per-team switch or separate organizations. One contact asked for per team rather than per monitor: route by team, drop `contact` |
| [ADR 0035](../adr/0035-roles-in-two-scopes.md), roles in two scopes (P3; takes the place of the parked 0031) | Organization roles and team roles (Q1); one table with a scope per action; admins make leads; a member in no team reads only; a team member changes the team's monitors, checks now, sets maintenance up to 24 hours from the window's start, acknowledges once built; deleting, publishing, the contact, team defaults, destinations and team membership for leads and above (Q6); a monitor in no team for the owner and admins (Q3); maintenance at most 92 days ahead for everyone, the 24-hour limit a guard against mistakes only (Q10) | Client staff who only look log in to their organization: a `viewer` role. Leads ask to appoint co-leads often: a team action for it. Soft delete is restorable: deleting for team members. Members ask leads to extend maintenance weekly: a longer limit or a setting. Members silencing monitors by other means (URL, interval, expected status changed and changed back, or a window ended and reopened within minutes): those fields for leads, or a member's maintenance limited per day |
| [ADR 0036](../adr/0036-visibility-inside-an-organization.md), who sees what (P0, P3) | Every member reads everything (Q2), through one read function; the per-team switch not built; a client that logs in gets its own organization; no user name or password in monitor URLs; later credential fields write-only. Every write service checks its own action, and a per-role test is built from the route map | Two groups in one organization must not see each other: the per-team switch. Authenticated checks are built: write-only credential fields. Tokens found in URLs' query strings: credentials in headers |
| [ADR 0037](../adr/0037-check-outcomes-and-expected-status.md), a check's outcome and the expected status (C1, C3) | Observe, then judge; three outcomes stored with the check; `blocked` stays `down`; `invalid` defined and deferred; `degraded` counts as up (Q5); expectations as classes and codes, 200 to 599, no `1xx`; 600 to 999 recorded and `down` (Q4); checks during maintenance recorded and left out of uptime, the maintenance share shown (Q10) | Maintenance above 5% of a monitor's checks over 30 days: pausing, or scheduled windows. A cause Pulse can show to be its own (a self-check, a second location): add `invalid`. Many monitors of different teams failing in the same minute (from `checks`, grouped by minute): a self-check first. A request for "fail on this code even though its class is expected": the deny list. Invalid codes to be told apart in alerts: a cause of their own |
| [ADR 0038](../adr/0038-slow-responses-and-status-codes.md), slow responses and status codes per hour (C2, C4, C5) | A per-check threshold, monitor else team; its own `latency` incident with N and M; the public page shows `degraded` and the latency cause (Q7), and `maintenance` unless an incident is open (Q10); status codes, causes and outcomes kept per hour for 91 days; the breakdown endpoint, with `other` and names from `http.HTTPStatus` (Q4) | Visitors asking why a monitor is in maintenance: a reason, published like any text of the page. Monitors with more than 5% slow or failed checks over 7 days and no incident: "K of N". The same latency value set in every team of an organization: an organization default. Latency incidents reopened within 2 × M × `interval_s` of resolving on more than a fifth of them: a windowed rule |
| [ADR 0039](../adr/0039-limits-as-data-and-api-keys.md), limits as data and API keys ("API keys for scripts", "Quotas per organization", "Rate limits per person") | Every limit that can differ per organization read through `limits_of(organization)`, defaults in code first, values per organization later; one counting point; operator limits on `public.organizations`, an organization's own settings in its schema; no billing (Q12). Service keys of the organization or a team, `pulse_key_` with a checksum, sha256 stored, counted per key and per organization, `KEY_RULES` per kind, rotation documented (Q11) | Keys asked for per person: personal tokens. Per-key permissions asked for: scoped keys. A pipeline reaching 120 a minute weekly: that organization's value. The first paying customer, or a limit the operator will not raise by hand: plans behind `limits_of()` |

---

## 10. Risks, what this design does not do, and what is deferred

### 10.1 Risks

| Risk | Why it matters | What limits it |
|---|---|---|
| Someone must not see another team's monitors before the per-team switch exists | A group with a real need for privacy inside one organization has no way to get it | Every read goes through `monitors.services._monitors(caller)`, so the switch is one filter there, plus its tests; until then a separate organization is the wall |
| Two ideas of ownership, team and contact | People may expect the contact to have special rights | Named `contact`, not `assignee` (Q8); the API descriptions and README say it gives no right; dropping it later is one column and the tickets listed in 3.3 |
| Monitors pile up at organization level | Only the owner and admins change them; a team on call waits for an admin | `?team=none` and the summary's count show them; the signal to revisit is in Q3 |
| More cross-schema references (`team_members.membership_id` next to `contact_id`) | Nothing in Postgres stops a dangling id | One guard per writer, the organization-row lock shared with removal, and `team_member_problems()` after every lifecycle test |
| A change that forgets its check, or checks the wrong action | Under V1 every monitor is readable, so a write that skips `require` would be allowed; a `DELETE` checked as a change would let team members delete | Every write service takes the actor and checks its own action (4.4); the tenancy test's fourth caller, a member in no team, gets 403 on every unsafe method of every tenant route but a written list; the per-role test built from the route map catches a wrong action |
| A team-scoped action checked without its team | A member would be refused something they may do; an admin unaffected | `require` without a team falls back to the organization table, so the mistake fails closed (403), never open. A test asserts every action has a scope |
| Large `checks` tables at migration time | Backfilling `outcome` and building the new index run in every schema; time grows with organizations × raw checks | The index is built concurrently; the backfill touches at most 7 days; on real data each becomes two releases (3.7). C1 measures both on the load-test copy |
| The two lanes collide on `monitors` migrations | A forgotten rebase breaks `make migrate` | 9.2; `check_template` fails a clone from a template that lacks one |
| The status page `state` gains `degraded` (and later `unknown`) | A page that embeds the status JSON and handles only `up` and `down` shows nothing or the wrong colour | Not documented as open today: C4 says so in the status description and the `state` help text, the README already warns, release notes name the new values, and the live page shows how to handle them |
| One vantage point | A slow network at Pulse's host makes every monitor `degraded` at once, and pages every team | Visible in the breakdown as many monitors degrading together; a self-check against a known target before a latency incident opens is the cheap fix, deferred |
| Write-time verdicts | Raising a threshold does not restate last week | By design (history keeps the rule in force); the cause of each incident names the threshold |
| Intermittent problems | A monitor failing or slow one check in three never opens an incident | Visible in the breakdown; the signal to build "K of N" is in 9.3 |
| Rosters show emails to every member | A privacy expectation inside the company | Stated in SECURITY.md; the per-team switch if it matters |
| Old hourly rows have no breakdown | Hours rolled up before C2 have `{}` for codes and causes | Only development and load-test databases have them (no production data yet), and the README says so. If production data appears before C2 ships, add a "complete from" field and a one-off re-roll (3.7, step 5) |
| Enum names in the OpenAPI schema | drf-spectacular invents names for colliding value sets, and refuses two names for one set; a rename breaks clients generated from the schema | Existing names kept, overrides for the new and colliding ones, `unknown` listed with the state (6.1); the CI check on `docs/openapi.yaml` |
| Every member reads every monitor's URL and assertions (V1) | A token in a URL's query string is seen by the whole organization | A user name or password in the URL is refused (P0); the `url` help text warns about tokens; credential fields added later are write-only (ADR 0036, SECURITY.md) |
| A target that needs credentials cannot be monitored | Refusing `user:password@` removes the one way a password could reach a check today | Authenticated checks, with write-only credential fields, when someone needs them (10.3) |
| The maintenance limit blocks a long window | A team member cannot set a weekend migration's maintenance | A lead, an admin or the owner sets it; the signal to raise the limit is in 0.2 (Q6) |
| Maintenance as a way to silence a monitor | Anyone who may change a monitor can stop its incidents; the 24-hour limit only stops mistakes, since a team member can also end a window and open another, or change the URL, the interval or the expected status | The 24 hours count from the window's start, so renewing does not extend it; the 92-day cap; the public `maintenance` state and `?in_maintenance=true`; the audit entry with the window's start and its old and new end (Q10) |
| Uptime leaves maintenance out | A long window, or one kept open by habit, would flatter the figure; a window set during an outage would hide the rest of it | `maintenance_percent` next to every `uptime_percent`; with every check in maintenance, uptime is null, not 100; a check made while an availability incident opened before the window is open is never marked (5.10) |

What clients of the API notice, for the release notes of the version that ships each part (Pulse is at 0.x, where a minor version may break):

- A monitor URL with a user name or password is refused (P0).
- `team_id` must be sent to create a monitor, `null` for one at organization level, which only the owner and admins may create and change (P2, P3).
- Monitor answers carry `team` and `contact` (P2).
- Another member's monitor answers 200 to a read and 403 to a refused change, instead of 404 (P3, under V1).
- `role` takes `admin` and `member` besides `owner` (P3).
- A team member's `maintenance_until` more than 24 hours after the window's start answers 403, shortening or ending any window stays allowed, and answers carry `maintenance_started_at`; anyone's more than 92 days ahead answers 400 (P3).
- The status page lists a monitor's incidents opened since it was made public, no longer older ones (P3).
- An incident opened before a maintenance window can resolve during it; after a window, an incident opens after N failing checks made after it, no longer at the first failure after it; checks made during an outage that began before a window count in uptime (C1).
- `uptime_percent` leaves out checks run during maintenance, and `maintenance_percent` sits next to it (C1).
- `expected_status` is an object `{"classes", "codes"}` instead of an integer, and a code from 100 to 199 is no longer accepted (C3).
- A check answered with a code from 600 to 999 is `down` even with assertions that hold (C1).
- `latest_check` and check now carry `outcome`; `ok` stays (C1).
- `state` may be `degraded`, on the public page too, with a latency incident's cause, or `maintenance` (C4), and later `unknown`; incident `kind` and the alert payload's `incident_kind` may be `latency` (C4).
- Receivers get latency alerts for monitors with a threshold, at the same URL as availability alerts (C4).

### 10.2 What this design deliberately does not do

- Services, environments and labels under teams (3.4); teams across organizations; nested teams.
- The per-team "members only" switch (decided not now: every read goes through one function so it stays cheap to add); a viewer role, custom roles, per-permission grants.
- Credential fields for authenticated checks (decided: write-only when they come); refusing tokens in query strings.
- Leads appointing leads; inviting a new person straight into a team; destinations and routes of a whole team managed by its lead (a monitor's destinations are a lead's, with "Personal and monitor destinations").
- An organization-wide latency default; switching a team's default off for one monitor.
- The `invalid` outcome (5.2); codes that fail inside an expected class, and codes that make a check degraded instead of down; a cause of its own for codes from 600 to 999; a code's name in `latest_check` and check now.
- "K of N", windows, error rates, or percentiles as incident rules.
- Per-team reliability targets and error budgets (3.9 shows the path); reports beyond 91 days.
- A second probe location or a self-check; any measurement of real user traffic.
- Per-team status pages; status pages grouped by team.
- A default team for monitors; scheduled, recurring or multi-monitor maintenance windows, a reason, a notification on start, pausing.
- Scoped or personal API keys, a rotation endpoint, plans, billing and usage tables (ADR 0039).

### 10.3 Deferred, with the signal to revisit

Each becomes a "later" ticket at handover, so none is lost.

| Item | Signal to revisit | Where it starts |
|---|---|---|
| Services under teams, then environments and labels | A team with more than about 20 monitors, or a report asked for "per system" or "per client" | 3.4 (composite foreign key; `uq_monitor_name` per service and environment) |
| The per-team "members only" switch (`visibility`: `organization` by default, or `members`) | Someone must not see another team's monitors and a separate organization is too much | `_monitors(caller)`, `get_team`, `list_teams` |
| `viewer` organization role | A client's staff log in to the client's organization, and some should only look | 4.6 |
| Authenticated checks, with write-only credential fields | A service that can only be checked with credentials | ADR 0036: never returned (`"set": true`), kept on `null`, never logged or alerted, encrypted at rest |
| Deleting for team members | Soft-deleted monitors can be restored | One row of `TEAM_TABLE` |
| A longer maintenance limit, or a setting | Members ask leads to extend maintenance more than once a week | `MEMBER_MAINTENANCE_LIMIT` in `orgs/policy.py` |
| A member's maintenance limited per monitor per day, not per window | A team member ending a window and opening another within 10 minutes, more than once a month (audit log) | `update_monitor`, from the audit entries of the day |
| A count of teams with no lead | Admins doing lead-only work in a team with no lead more than once a week (audit log) | "Organization summary" |
| A cause of its own for codes from 600 to 999 | Someone needs them told apart from wrong statuses in alerts | `judge()`, `Check.ErrorType` |
| Leads appointing co-leads | Admins asked to add leads more than weekly | One row of `TEAM_TABLE` |
| Inviting into a team | New people are added to a team right after joining, most of the time | "Invites and role changes": `teams` on the invite |
| Team layer of destinations and routes, managed by leads | Leads ask admins for routes often | Next to "Route alerts by team" |
| Cap on teams per organization | An organization with more than 50 teams | "Quotas per organization", through `limits_of()` (ADR 0039) |
| A team required on every monitor, or a "Shared" team | More than half of an organization's monitors with no team 30 days after its second team exists; admins editing organization-level monitors for members weekly | Q3: a "Shared" team, `UPDATE monitors SET team_id = ... WHERE team_id IS NULL`, then `SET NOT NULL` |
| Scheduled maintenance starts | Pipelines setting maintenance more than an hour before the deploy | a start next to `maintenance_until` |
| Recurring maintenance windows | The same monitor in maintenance at the same hour three weeks running | a recurrence rule on the window |
| Windows over several monitors or a team | One pipeline setting the same end on more than 3 monitors a minute | a window table, monitors or a team attached |
| A notification on start or extension, a reason on the public page | Silences that nobody notices, or visitors asking why | delivery events; `PUBLISH_MONITOR` for the reason |
| Pausing a monitor (no checks) | A client move's monitors kept in maintenance for months, using workers and the quota | a state of its own; then the 92-day cap becomes 30 days |
| Leads reading their team's audit entries | A lead asks "who changed my team's monitor" | "Audit reading" |
| Organization latency default | The same value in every team of an organization, or on most of its monitors in no team | `thresholds.degraded_latency()`, as a setting the organization's admins choose, in its schema (ADR 0039) |
| A monitor switching the team default off | A monitor of a slow team is wrongly degraded | One more column ("off") |
| `invalid` outcome | Pulse can show a failure to be its own (a self-check against a known target, a second location) | `verdict.judge()`, `Check.Outcome`, an `invalid` count on hourly rows (5.2) |
| Deny list of codes; degraded codes (429 as degraded) | Such a request | `judge()` |
| "K of N" for both kinds, designed with "Time-based confirmation with quick re-checks" | Monitors with more than 5% failed or slow checks over 7 days and no incident | `decide()` |
| Per-team objectives | Teams are asked for targets | 3.9: `team_objectives`, `team_id` on hourly rows, a longer grain |
| Self-check before opening a latency incident | Many monitors of different teams degraded at the same minute | `evaluate_incidents` |
| Honest rounding of uptime (never 100.0 with failures), uptime by time instead of by check | A published figure is questioned | `monitors/uptime.py` |
| `team` in the alert payload | Added by "Route alerts by team" | — |
