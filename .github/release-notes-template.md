<!--
Release notes for vX.Y.Z (README, Releases, "Cutting one", step 4).
Every statement is checked against the code at the tag. Links go to README sections at the tag:
https://github.com/wbaghdadi20/pulse/blob/vX.Y.Z/README.md#<section>
Factual tone: what happens and what to do, no adjectives that sell.
Delete these comments, and any heading the comment says may go, before publishing.
-->

## Before upgrading: breaking changes and required actions

<!--
One line in bold first: what an upgrade costs (a planned stop, lost data, clients that must change), or
"Nothing beyond the usual steps: migrate first, then the new code
([DEPLOY.md → Running one](https://github.com/wbaghdadi20/pulse/blob/vX.Y.Z/docs/DEPLOY.md#running-one))." Then a bullet per action, bold
lead sentence first, in the four groups below, the worst consequence first. Drop a group with nothing in it;
keep the section and its line even when the release needs nothing.
-->

### Database and migration

<!--
Data loss first, then a planned stop (which migration, how long nothing runs), then a release that must be
installed before this one. Each with the exact message Pulse prints and a link to the steps.
-->

### Configuration

<!--
Each new required variable with what it does and what happens without it; new optional ones with their
default; a changed default or bound; a value an old .env keeps that is now wrong.
-->

### Application and API

<!--
First a line that answers "is the API backward-compatible with vPREVIOUS?" with yes or no. If no: every
removed or changed path, field, status or payload key (a table of old and new paths where they move),
whether old paths are removed or redirected, and what each kind of client changes (people, scripts,
API keys, alert receivers). Then changes people notice: signing in again, a new answer to an old request.
-->

### Deployment

<!--
Ports, volumes, services, profiles, images: what changes on the host and the command for anything the
operator does once, with where it is typed.
-->

## Images

<!--
Always present: the table of the release run's summary, copied as it is (README, Releases, "Cutting one",
step 4). A host compares each digest with what `make deployed` prints
([DEPLOY.md → Running one](https://github.com/wbaghdadi20/pulse/blob/vX.Y.Z/docs/DEPLOY.md#running-one), step 6). Notes
without both digests are not published.
-->

| Image | Tags | Digest |
|---|---|---|
| `ghcr.io/wbaghdadi20/pulse` | vX.Y.Z latest | `sha256:<64 hex>` |
| `ghcr.io/wbaghdadi20/pulse-backup` | vX.Y.Z latest | `sha256:<64 hex>` |

## Highlights

<!--
Optional: only when the release is large enough that a reader needs the overview. Up to six lines, one
capability each, the same words as "What is new". No marketing.
-->

## What is new since vPREVIOUS

<!--
Grouped by feature (### per group), each paragraph opening with a bold sentence that says the behaviour, not
the feature's name: "A key acts inside one organization and can never manage people or other keys", not
"Added API keys". Split a group that covers several distinct capabilities. Guarantees in precise words:
say what is automated and what is not, what was tested and when, what can be undone and how. Endpoints,
settings and make targets by their exact names, with a README link where the reader needs the steps.
-->

## Deprecated

<!--
Always present. Each operation, field or request parameter deprecated in this release, with what replaces
it; each given a sunset, with its date; each removed. When empty: "None." and one line saying why (for
example, nothing in this release's API is deprecated, given a sunset or removed).
-->
