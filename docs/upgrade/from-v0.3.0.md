# Upgrading from v0.3.0

## Before upgrading: breaking changes and required actions

**Nothing beyond the usual steps: migrate first, then the new code
([DEPLOY.md → Running one](../DEPLOY.md#running-one)). A rollback gives removed people
their access back.**

### Database and migration

- **Before a rollback to v0.3.0, list who was removed.** v0.3.0 does not know that a
  membership ended or that an account was deactivated: after a rollback, and for the
  moments both releases run during an upgrade, a removed person is a member again and a
  deactivated account can log in. Print them, on the host, from Pulse's checkout:

  ```bash
  deploy/release compose exec postgres sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB" -c "SELECT m.id, u.email, u.is_active, o.slug, m.removed_at FROM memberships m JOIN users u ON u.id = m.user_id JOIN organizations o ON o.id = m.organization_id WHERE m.removed_at IS NOT NULL ORDER BY m.removed_at"'
  ```

  v0.3.0 has no way to remove them: keep the time it runs short. Once this release runs
  again they are out again, and nothing has to be repeated.
- **`make restore-tenant` refuses a dump made before the upgrade**: its shared tables
  differ. `make restore` takes it whole.

### Application and API

- The API is backward-compatible with v0.3.0. New: `DELETE /t/<slug>/members/<id>/`
  removes someone, `POST /t/<slug>/leave` leaves
  ([README, _People_](../../README.md#people-invites-the-member-list-roles-and-ownership)).

## Deprecated

None. Nothing in this release's API is deprecated, given a sunset or removed.
