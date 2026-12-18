# Upgrading from vPREVIOUS

<!--
A release's upgrade notes, written by the pull requests that create the need: copy this file to
docs/upgrade/from-v<the last release>.md (from-v0.3.0.md after v0.3.0) when the first one does, then each adds
to it. The release workflow publishes it, after the images are tagged, between the images promote tagged and the
generated changelog (README, Releases, "Cutting one"); `python .github/release_notes.py check <file>` says what
stops it, and CI runs that check on the file of the release in the making.
Every statement is checked against the code. Links are relative to the file (../DEPLOY.md#running-one,
../../README.md#<section>): the release page points them at the files at the tag.
Factual tone: what happens and what to do, no adjectives that sell.
Delete these comments, and any heading the comment says may go. The title line stays in the repository only.
-->

## Before upgrading: breaking changes and required actions

<!--
One line in bold first: what an upgrade costs (a planned stop, lost data, clients that must change), or
"**Nothing beyond the usual steps: migrate first, then the new code
([DEPLOY.md → Running one](../DEPLOY.md#running-one)).**" Then a bullet per action, bold lead sentence first,
in the four groups below, the worst consequence first. Drop a group with nothing in it; keep the section and
its line even when the release needs nothing.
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

## Highlights

<!--
Optional: only when the release is large enough that a reader needs the overview. Up to six lines, one
capability each. No marketing. The changelog below it is generated from the commits.
-->

## Deprecated

<!--
Always present. Each operation, field or request parameter deprecated in this release, with what replaces
it; each given a sunset, with its date; each removed. When empty: "None." and one line saying why (for
example, nothing in this release's API is deprecated, given a sunset or removed).
-->
