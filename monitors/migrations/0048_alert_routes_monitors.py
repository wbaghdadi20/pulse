"""A monitor's severity and alert mode, the foreign keys of alert routes to monitors, and
what the previous release's purge of a monitor does to them: see 0046.

The trigger stands in for that release, which knows no route and deletes the monitor a
route names. This release's purge treats the routes first and leaves the trigger only a
monitor's own destinations, which nothing makes yet. It goes one release later."""

import django.db.models.deletion
from django.db import migrations, models

# The audit entries are those audit.recording writes for SYSTEM: every field of a
# deleted route, the changed fields of another.
AUDIT_DELETED = """
        INSERT INTO %1$I.audit_events
            (actor_email, actor_role, action, target_type, target_id, changes)
        SELECT 'system', 'system', 'route.deleted', 'route', r.id, (
            SELECT jsonb_object_agg(key, jsonb_build_object('before', value))
            FROM jsonb_each(to_jsonb(r) - 'id' - 'created_at')
        )
        FROM %1$I.alert_routes r
"""

AUDIT_DISABLED = """
        INSERT INTO %1$I.audit_events
            (actor_email, actor_role, action, target_type, target_id, changes)
        SELECT 'system', 'system', 'route.updated', 'route', id, (
            SELECT jsonb_object_agg(field, jsonb_build_object('before', b, 'after', a))
            FROM (VALUES
                ('monitor_id', to_jsonb(monitor_id), NULL),
                ('enabled', to_jsonb(enabled), to_jsonb(false)),
                ('disabled_reason', to_jsonb(disabled_reason), '"target_purged"')
            ) AS changed (field, b, a)
            WHERE b IS DISTINCT FROM a
        )
        FROM %1$I.alert_routes
"""

# A route that lost its monitor would match every monitor: it is disabled with it. The
# monitor's own routes and links go; its own destinations are due, and the destination
# step of the same purge, which comes next, empties or deletes them.
ROUTES_OF_DELETED_MONITOR = f"""
CREATE FUNCTION routes_of_deleted_monitor() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format($q$
        UPDATE %1$I.destinations
        SET deleted_at = coalesce(deleted_at, clock_timestamp()),
            purge_after = least(purge_after, clock_timestamp())
        WHERE id IN (
            SELECT destination_id FROM %1$I.monitor_destinations WHERE monitor_id = $1
        )
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q$
        DELETE FROM %I.monitor_destinations WHERE monitor_id = $1
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q$
        DELETE FROM %I.monitor_tags WHERE monitor_id = $1
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q${AUDIT_DELETED}
        WHERE monitor_id = $1 AND layer = 'monitor' ORDER BY id
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q$
        DELETE FROM %1$I.route_tags WHERE route_id IN (
            SELECT id FROM %1$I.alert_routes
            WHERE monitor_id = $1 AND layer = 'monitor'
        )
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q$
        DELETE FROM %I.alert_routes WHERE monitor_id = $1 AND layer = 'monitor'
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q${AUDIT_DISABLED}
        WHERE monitor_id = $1 ORDER BY id
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    EXECUTE format($q$
        UPDATE %I.alert_routes
        SET monitor_id = NULL, enabled = false, disabled_reason = 'target_purged'
        WHERE monitor_id = $1
    $q$, TG_TABLE_SCHEMA) USING OLD.id;
    RETURN OLD;
END
$$
"""

TRIGGER = """
CREATE TRIGGER monitor_leaves_routes BEFORE DELETE ON monitors
FOR EACH ROW EXECUTE FUNCTION routes_of_deleted_monitor()
"""


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0047_alert_routes_teams"),
    ]

    operations = [
        migrations.AddField(
            model_name="monitor",
            name="alert_mode",
            field=models.CharField(
                choices=[("additive", "Additive"), ("override", "Override")],
                db_default="additive",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="monitor",
            name="severity",
            field=models.SmallIntegerField(
                choices=[(10, "info"), (20, "warning"), (30, "critical")], db_default=30
            ),
        ),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(("severity__in", [10, 20, 30])),
                name="ck_monitor_severity",
            ),
        ),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(("alert_mode__in", ["additive", "override"])),
                name="ck_monitor_alert_mode",
            ),
        ),
        migrations.AlterField(
            model_name="alertroute",
            name="monitor",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="monitors.monitor",
            ),
        ),
        migrations.AlterField(
            model_name="monitordestination",
            name="monitor",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="destination_links",
                to="monitors.monitor",
            ),
        ),
        migrations.AlterField(
            model_name="monitortag",
            name="monitor",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="tag_links",
                to="monitors.monitor",
            ),
        ),
        migrations.RunSQL(
            ROUTES_OF_DELETED_MONITOR, "DROP FUNCTION routes_of_deleted_monitor()"
        ),
        migrations.RunSQL(TRIGGER, "DROP TRIGGER monitor_leaves_routes ON monitors"),
    ]
