# Upgrading from v0.3.0

## Before upgrading: breaking changes and required actions

**Nothing beyond the usual steps: migrate first, then the new code
([DEPLOY.md → Running one](../DEPLOY.md#running-one)).**

### Application and API

The API and the webhook body are backward-compatible with v0.3.0.

- **A late mail or Slack message about an outage that is over has another wording, and a mail another subject.** Check
  mail rules and searches that look for `is up again` or `is back to normal`:

  | Message | v0.3.0 | Now |
  |---|---|---|
  | The opening, first sent after the outage ended | `shop is up again` | `shop was down from 10:00 to 10:05 UTC` |
  | The ending, sent more than 2 minutes late | `shop is up again` | `shop recovered at 10:05 UTC` |

  For slow responses: `was slow from 10:00 to 10:05 UTC` and `was back to normal at 10:05 UTC`. Messages sent in time are
  as they were, and as many are sent as before.

## Highlights

- A late alert says when the outage was, not how things are now.

## Deprecated

None. Nothing in this release's API is deprecated, given a sunset or removed.
