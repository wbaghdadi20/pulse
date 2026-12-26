"""Every organization destination not purged gets a route without filters, so that each
still receives what it did: see 0046.

destinations is locked against writes until the commit, so none slips between the
triggers and the backfill. The triggers stand in for the previous release, which knows no
route: it makes destinations without one, and its purge deletes or empties what a route
names. They go, with destinations.needs_route, one release later. Back, every route
goes."""

import django.db.models.deletion
from django.db import migrations, models

# Before the tables of routes, as the trigger of 0048 takes them.
LOCK = "LOCK TABLE destinations IN SHARE ROW EXCLUSIVE MODE"

# TG_TABLE_SCHEMA names the schema of the row: no function depends on search_path, and
# the copy in each schema writes to its own tables.
ROUTE_OF_NEW_DESTINATION = """
CREATE FUNCTION route_of_new_destination() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format($q$
        INSERT INTO %I.alert_routes (layer, destination_id) VALUES ('organization', $1)
    $q$, TG_TABLE_SCHEMA) USING NEW.id;
    RETURN NULL;
END
$$
"""

# The audit entries are those audit.recording writes for SYSTEM: every field of a
# deleted route.
AUDIT_DELETED = """
        INSERT INTO %1$I.audit_events
            (actor_email, actor_role, action, target_type, target_id, changes)
        SELECT 'system', 'system', 'route.deleted', 'route', r.id, (
            SELECT jsonb_object_agg(key, jsonb_build_object('before', value))
            FROM jsonb_each(to_jsonb(r) - 'id' - 'created_at')
        )
        FROM %1$I.alert_routes r
"""

# With its destination gone, a route can send nothing again.
ROUTES_OF_DELETED_DESTINATION = f"""
CREATE FUNCTION routes_of_deleted_destination() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format($q${AUDIT_DELETED}
        WHERE destination_id = $1 ORDER BY id
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q$
        DELETE FROM %1$I.route_tags WHERE route_id IN (
            SELECT id FROM %1$I.alert_routes WHERE destination_id = $1
        )
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q$
        DELETE FROM %I.alert_routes WHERE destination_id = $1
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q$
        DELETE FROM %I.monitor_destinations WHERE destination_id = $1
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    RETURN OLD;
END
$$
"""

# Emptied: its row stays for the delivery log. The organization's and a monitor's routes
# stay as they are, so that they still match; a person's go.
ROUTES_OF_EMPTIED_DESTINATION = f"""
CREATE FUNCTION routes_of_emptied_destination() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format($q${AUDIT_DELETED}
        WHERE destination_id = $1 AND layer = 'personal' ORDER BY id
    $q$, TG_TABLE_SCHEMA) USING NEW.id;
    EXECUTE format($q$
        DELETE FROM %1$I.route_tags WHERE route_id IN (
            SELECT id FROM %1$I.alert_routes
            WHERE destination_id = $1 AND layer = 'personal'
        )
    $q$, TG_TABLE_SCHEMA) USING NEW.id;
    EXECUTE format($q$
        DELETE FROM %I.alert_routes
        WHERE destination_id = $1 AND layer = 'personal'
    $q$, TG_TABLE_SCHEMA) USING NEW.id;
    RETURN NULL;
END
$$
"""

TRIGGERS = """
CREATE TRIGGER destination_without_route AFTER INSERT ON destinations
FOR EACH ROW WHEN (NEW.needs_route AND NEW.scope = 'organization')
EXECUTE FUNCTION route_of_new_destination();
CREATE TRIGGER destination_leaves_routes BEFORE DELETE ON destinations
FOR EACH ROW EXECUTE FUNCTION routes_of_deleted_destination();
CREATE TRIGGER destination_emptied AFTER UPDATE OF purged_at ON destinations
FOR EACH ROW WHEN (OLD.purged_at IS NULL AND NEW.purged_at IS NOT NULL)
EXECUTE FUNCTION routes_of_emptied_destination();
"""

NO_TRIGGERS = """
DROP TRIGGER destination_emptied ON destinations;
DROP TRIGGER destination_leaves_routes ON destinations;
DROP TRIGGER destination_without_route ON destinations;
"""

BACKFILL = """
INSERT INTO alert_routes (layer, destination_id)
SELECT 'organization', id FROM destinations
WHERE scope = 'organization' AND purged_at IS NULL
ORDER BY id
"""
# Not DELETE: its deferred checks would refuse the ALTER TABLE that follows. The
# backfill's own checks refuse the TRUNCATE while they wait, as when a test applies this
# step and undoes it in one transaction.
NO_ROUTES = """
SET CONSTRAINTS
    alert_routes_destination_id_16eb552c_fk_destinations_id,
    alert_routes_monitor_id_7151a43d_fk_monitors_id,
    alert_routes_team_id_1c0c3a33_fk_teams_id IMMEDIATE;
TRUNCATE alert_routes, route_tags, monitor_destinations
"""


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0048_alert_routes_monitors"),
    ]

    operations = [
        migrations.RunSQL(LOCK, migrations.RunSQL.noop),
        migrations.AlterField(
            model_name="alertroute",
            name="destination",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="notifications.destination",
            ),
        ),
        migrations.AlterField(
            model_name="monitordestination",
            name="destination",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="notifications.destination",
            ),
        ),
        migrations.RunSQL(
            ROUTE_OF_NEW_DESTINATION, "DROP FUNCTION route_of_new_destination()"
        ),
        migrations.RunSQL(
            ROUTES_OF_DELETED_DESTINATION,
            "DROP FUNCTION routes_of_deleted_destination()",
        ),
        migrations.RunSQL(
            ROUTES_OF_EMPTIED_DESTINATION,
            "DROP FUNCTION routes_of_emptied_destination()",
        ),
        migrations.RunSQL(TRIGGERS, NO_TRIGGERS),
        migrations.RunSQL(BACKFILL, NO_ROUTES),
    ]
