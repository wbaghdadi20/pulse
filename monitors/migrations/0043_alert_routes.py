"""Who hears of an incident: severity, tags and routes (docs/adr/0070).

Every organization destination not purged gets a route without filters, so that each
still receives what it did. One transaction per schema: destinations is locked against
writes until the commit, so none slips between the triggers and the backfill. Back, the triggers, their functions and the tables go, with every route,
tag and severity.

The triggers stand in for the previous release, which knows no route: it makes
destinations without one, and its purge deletes or empties what a route names. This
release's purge treats the routes first and leaves them only a monitor's own
destinations, which nothing makes yet. They go, with destinations.needs_route, one
release later."""

import core.db
import django.db.models.deletion
from django.db import migrations, models

# In the order an opening takes them. The operations below meet incidents before
# monitors: a deadlock with the release that is serving.
LOCKS = """
LOCK TABLE teams IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE monitors, incidents IN ACCESS EXCLUSIVE MODE;
LOCK TABLE destinations IN SHARE ROW EXCLUSIVE MODE
"""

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


def disabled_entries(monitor_after: str) -> str:
    return f"""
        INSERT INTO %1$I.audit_events
            (actor_email, actor_role, action, target_type, target_id, changes)
        SELECT 'system', 'system', 'route.updated', 'route', id, (
            SELECT jsonb_object_agg(field, jsonb_build_object('before', b, 'after', a))
            FROM (VALUES
                ('monitor_id', to_jsonb(monitor_id), {monitor_after}),
                ('enabled', to_jsonb(enabled), to_jsonb(false)),
                ('disabled_reason', to_jsonb(disabled_reason), '"target_purged"')
            ) AS changed (field, b, a)
            WHERE b IS DISTINCT FROM a
        )
        FROM %1$I.alert_routes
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

# Emptied: its row stays for the delivery log. The organization's routes stay too,
# disabled and saying why; one of another layer goes.
ROUTES_OF_EMPTIED_DESTINATION = f"""
CREATE FUNCTION routes_of_emptied_destination() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format($q${AUDIT_DELETED}
        WHERE destination_id = $1 AND layer <> 'organization' ORDER BY id
    $q$, TG_TABLE_SCHEMA) USING NEW.id;
    EXECUTE format($q$
        DELETE FROM %1$I.route_tags WHERE route_id IN (
            SELECT id FROM %1$I.alert_routes
            WHERE destination_id = $1 AND layer <> 'organization'
        )
    $q$, TG_TABLE_SCHEMA) USING NEW.id;
    EXECUTE format($q$
        DELETE FROM %I.alert_routes
        WHERE destination_id = $1 AND layer <> 'organization'
    $q$, TG_TABLE_SCHEMA) USING NEW.id;
    EXECUTE format($q${disabled_entries("to_jsonb(monitor_id)")}
        WHERE destination_id = $1 AND disabled_reason <> 'target_purged' ORDER BY id
    $q$, TG_TABLE_SCHEMA) USING NEW.id;
    EXECUTE format($q$
        UPDATE %I.alert_routes
        SET enabled = false, disabled_reason = 'target_purged'
        WHERE destination_id = $1 AND disabled_reason <> 'target_purged'
    $q$, TG_TABLE_SCHEMA) USING NEW.id;
    RETURN NULL;
END
$$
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
    EXECUTE format($q${disabled_entries("NULL")}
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

TRIGGERS = """
CREATE TRIGGER destination_without_route AFTER INSERT ON destinations
FOR EACH ROW WHEN (NEW.needs_route AND NEW.scope = 'organization')
EXECUTE FUNCTION route_of_new_destination();
CREATE TRIGGER destination_leaves_routes BEFORE DELETE ON destinations
FOR EACH ROW EXECUTE FUNCTION routes_of_deleted_destination();
CREATE TRIGGER destination_emptied AFTER UPDATE OF purged_at ON destinations
FOR EACH ROW WHEN (OLD.purged_at IS NULL AND NEW.purged_at IS NOT NULL)
EXECUTE FUNCTION routes_of_emptied_destination();
CREATE TRIGGER monitor_leaves_routes BEFORE DELETE ON monitors
FOR EACH ROW EXECUTE FUNCTION routes_of_deleted_monitor();
"""

NO_TRIGGERS = """
DROP TRIGGER monitor_leaves_routes ON monitors;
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


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0002_monitor_urls_shown"),
        ("monitors", "0041_check_hour_time"),
        ("notifications", "0011_destination_needs_route"),
        ("orgs", "0014_organization_purge"),
        ("teams", "0004_team_target_versions"),
    ]

    operations = [
        migrations.RunSQL(LOCKS, migrations.RunSQL.noop),
        migrations.CreateModel(
            name="AlertRoute",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "layer",
                    models.CharField(
                        choices=[
                            ("organization", "Organization"),
                            ("personal", "Personal"),
                            ("monitor", "Monitor"),
                        ],
                        max_length=16,
                    ),
                ),
                ("is_fallback", models.BooleanField(db_default=False)),
                ("contact_id", models.BigIntegerField(blank=True, null=True)),
                (
                    "incident_kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("availability", "Availability"),
                            ("latency", "Latency"),
                        ],
                        db_default="",
                        max_length=32,
                    ),
                ),
                (
                    "min_severity",
                    models.SmallIntegerField(
                        choices=[(10, "info"), (20, "warning"), (30, "critical")],
                        db_default=10,
                    ),
                ),
                ("enabled", models.BooleanField(db_default=True)),
                (
                    "disabled_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("target_purged", "Target Purged"),
                            ("contact_removed", "Contact Removed"),
                        ],
                        db_default="",
                        max_length=32,
                    ),
                ),
                (
                    "created_at",
                    models.DateTimeField(db_default=core.db.ClockTimestamp()),
                ),
            ],
            options={
                "db_table": "alert_routes",
            },
        ),
        migrations.CreateModel(
            name="MonitorDestination",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
            ],
            options={
                "db_table": "monitor_destinations",
            },
        ),
        migrations.CreateModel(
            name="MonitorTag",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
            ],
            options={
                "db_table": "monitor_tags",
            },
        ),
        migrations.CreateModel(
            name="RouteTag",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
            ],
            options={
                "db_table": "route_tags",
            },
        ),
        migrations.CreateModel(
            name="Tag",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("name", models.CharField(max_length=50)),
                (
                    "created_at",
                    models.DateTimeField(db_default=core.db.ClockTimestamp()),
                ),
            ],
            options={
                "db_table": "tags",
            },
        ),
        migrations.AddField(
            model_name="incident",
            name="severity",
            field=models.SmallIntegerField(
                choices=[(10, "info"), (20, "warning"), (30, "critical")], db_default=30
            ),
        ),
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
            model_name="incident",
            constraint=models.CheckConstraint(
                condition=models.Q(("severity__in", [10, 20, 30])),
                name="ck_incident_severity",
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
        migrations.AddField(
            model_name="alertroute",
            name="destination",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="notifications.destination",
            ),
        ),
        migrations.AddField(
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
        migrations.AddField(
            model_name="alertroute",
            name="team",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="teams.team",
            ),
        ),
        migrations.AddField(
            model_name="monitordestination",
            name="destination",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="notifications.destination",
            ),
        ),
        migrations.AddField(
            model_name="monitordestination",
            name="monitor",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="destination_links",
                to="monitors.monitor",
            ),
        ),
        migrations.AddField(
            model_name="monitortag",
            name="monitor",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="tag_links",
                to="monitors.monitor",
            ),
        ),
        migrations.AddField(
            model_name="routetag",
            name="route",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="tag_links",
                to="monitors.alertroute",
            ),
        ),
        migrations.AddConstraint(
            model_name="tag",
            constraint=models.UniqueConstraint(fields=("name",), name="uq_tag_name"),
        ),
        migrations.AddConstraint(
            model_name="tag",
            constraint=models.CheckConstraint(
                condition=models.Q(("name__regex", "^[a-z0-9][a-z0-9_-]*$")),
                name="ck_tag_name",
            ),
        ),
        migrations.AddField(
            model_name="routetag",
            name="tag",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="monitors.tag",
            ),
        ),
        migrations.AddField(
            model_name="monitortag",
            name="tag",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="monitor_links",
                to="monitors.tag",
            ),
        ),
        migrations.AddIndex(
            model_name="alertroute",
            index=models.Index(
                condition=models.Q(("contact_id__isnull", False)),
                fields=["contact_id"],
                name="ix_route_contact",
            ),
        ),
        migrations.AddConstraint(
            model_name="alertroute",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("layer__in", ["organization", "personal", "monitor"])
                ),
                name="ck_route_layer",
            ),
        ),
        migrations.AddConstraint(
            model_name="alertroute",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("layer", "organization"),
                    models.Q(
                        ("contact_id__isnull", True),
                        ("is_fallback", False),
                        ("team__isnull", True),
                        models.Q(
                            ("layer", "personal"),
                            models.Q(("layer", "monitor"), ("monitor__isnull", False)),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="ck_route_filters",
            ),
        ),
        migrations.AddConstraint(
            model_name="alertroute",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("incident_kind", ""),
                    ("incident_kind__in", ["availability", "latency"]),
                    _connector="OR",
                ),
                name="ck_route_incident_kind",
            ),
        ),
        migrations.AddConstraint(
            model_name="alertroute",
            constraint=models.CheckConstraint(
                condition=models.Q(("min_severity__in", [10, 20, 30])),
                name="ck_route_severity",
            ),
        ),
        migrations.AddConstraint(
            model_name="alertroute",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("disabled_reason", ""),
                    models.Q(
                        ("disabled_reason__in", ["target_purged", "contact_removed"]),
                        ("enabled", False),
                    ),
                    _connector="OR",
                ),
                name="ck_route_disabled",
            ),
        ),
        migrations.AddConstraint(
            model_name="routetag",
            constraint=models.UniqueConstraint(
                fields=("route", "tag"), name="uq_route_tag"
            ),
        ),
        migrations.AddConstraint(
            model_name="monitortag",
            constraint=models.UniqueConstraint(
                fields=("monitor", "tag"), name="uq_monitor_tag"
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
        migrations.RunSQL(
            ROUTES_OF_DELETED_MONITOR, "DROP FUNCTION routes_of_deleted_monitor()"
        ),
        migrations.RunSQL(TRIGGERS, NO_TRIGGERS),
        # Back: nothing to undo, the routes go with their table.
        migrations.RunSQL(BACKFILL, migrations.RunSQL.noop),
    ]
