# Upgrading from v0.3.0

## Before upgrading: breaking changes and required actions

**Nothing beyond the usual steps: migrate first, then the new code
([DEPLOY.md → Running one](../DEPLOY.md#running-one)). A rollback gives removed people
their access back.**

### Database and migration

- **Before a rollback to v0.3.0, list who was removed.** v0.3.0 does not know that a
  membership ended: after a rollback, and for the moments both releases run during an
  upgrade, a removed person is a member again. A deactivated account stays closed: its
  password is gone too. Print them, on the host, from Pulse's checkout:

  ```bash
  deploy/release compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB"' <<'SQL'
  SELECT o.slug, u.email, u.is_active, m.id, m.role, m.removed_at, back.role AS back_as
  FROM memberships m
  JOIN users u ON u.id = m.user_id
  JOIN organizations o ON o.id = m.organization_id
  LEFT JOIN memberships back ON back.user_id = m.user_id
    AND back.organization_id = m.organization_id AND back.removed_at IS NULL
  WHERE m.removed_at IS NOT NULL
  ORDER BY o.slug, u.email;
  SQL
  ```

  Each has the access of `role` again, also who came back with another role
  (`back_as`), but for the deactivated (`is_active` is `f`), who cannot log in. v0.3.0 cannot remove them, so keep the time it runs short. **While it
  runs, each organization's owner makes every `admin` on the list a member**:
  `PATCH /t/<slug>/members/<id>/` with `{"role": "member"}`, `<id>` from the list. They
  then read, and change nothing. Never transfer the ownership to one of them.
- **Once this release runs again after a rollback, clear what is left from it.** The
  people removed before are out again, but what they made, and what was given to them,
  stays: an invite or an API key they made works, a monitor may have them as contact and
  a team as a member. Removing them again answers 404 and clears nothing. List it, with
  the time v0.3.0 started, in UTC, in the first line:

  ```bash
  deploy/release compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB"' <<'SQL'
  \set since '<YYYY-MM-DD HH:MM>'
  SELECT format($$
    SELECT %1$L AS organization, u.email, 'is the contact' AS what, 'monitor' AS type, c.id, m.id AS membership_id
      FROM %2$I.monitors c JOIN memberships m ON m.id = c.contact_id JOIN users u ON u.id = m.user_id
      WHERE m.removed_at IS NOT NULL
    UNION ALL
    SELECT %1$L, u.email, 'is in', 'team', t.team_id, m.id
      FROM %2$I.team_members t JOIN memberships m ON m.id = t.membership_id JOIN users u ON u.id = m.user_id
      WHERE m.removed_at IS NOT NULL
    UNION ALL
    SELECT %1$L, a.actor_email, a.action, a.target_type, a.target_id, NULL
      FROM %2$I.audit_events a
      WHERE a.at >= %3$L AND a.action <> 'member.left' AND EXISTS (
        SELECT FROM memberships m
        WHERE m.user_id = a.actor_id AND m.organization_id = %4$s AND m.removed_at < a.at)
    $$, slug, schema_name, :'since' || ' UTC', id)
  FROM organizations WHERE purged_at IS NULL AND schema_name <> 'public' ORDER BY slug \gexec
  SQL
  ```

  It prints one table per organization. The lines with an action (`invite.created`) are
  everything these people changed since then; for one who came back, their own work too.
  The owner or an admin of the organization clears each:

  | Line | What clears it |
  | --- | --- |
  | `is the contact` | `DELETE /t/<slug>/monitors/<id>/contact/`, or `PUT` with the new contact |
  | `is in` | `DELETE /t/<slug>/teams/<id>/members/<membership_id>/` |
  | `invite.created` | `DELETE /t/<slug>/invites/<id>/`. A 404: it was used, revoked or has expired. Look in `GET /t/<slug>/members/` for someone they invited (`invited_by`) who should not be there |
  | `api_key.created` | `DELETE /t/<slug>/api-keys/<id>/` |
  | any other | they judge it: a destination, a monitor or a team that person made or changed |

  Run it again: no `is the contact` and no `is in` is left. The other lines stay, being
  the record.
- **`make restore-tenant` refuses a dump made before the upgrade**: its shared tables
  differ. `make restore` takes it whole.

### Application and API

- The API is backward-compatible with v0.3.0. New: `DELETE /t/<slug>/members/<id>/`
  removes someone, `POST /t/<slug>/leave` leaves
  ([README, _People_](../../README.md#people-invites-the-member-list-roles-and-ownership)).

## Deprecated

None. Nothing in this release's API is deprecated, given a sunset or removed.
