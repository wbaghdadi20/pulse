"""Who hears of an incident: severity, tags and routes (docs/adr/0070), in four steps.

Each step is one transaction per schema that locks one table the previous release uses:
here incidents, then teams (0047), monitors (0048), destinations (0049). With two, a
transaction of that release could hold one and wait for the other. So the foreign keys
to those tables come with their table's step, not here."""

import core.db
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0002_monitor_urls_shown"),
        ("monitors", "0045_coverage_line"),
        ("notifications", "0010_destination_needs_route"),
        ("orgs", "0014_organization_purge"),
        ("teams", "0004_team_target_versions"),
    ]

    operations = [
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
            model_name="alertroute",
            name="destination",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="notifications.destination",
            ),
        ),
        migrations.AddField(
            model_name="alertroute",
            name="monitor",
            field=models.ForeignKey(
                db_constraint=False,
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
                db_constraint=False,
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
                db_constraint=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="notifications.destination",
            ),
        ),
        migrations.AddField(
            model_name="monitordestination",
            name="monitor",
            field=models.ForeignKey(
                db_constraint=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="destination_links",
                to="monitors.monitor",
            ),
        ),
        migrations.AddField(
            model_name="monitortag",
            name="monitor",
            field=models.ForeignKey(
                db_constraint=False,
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
        # Last: incidents stays locked from here to the commit.
        migrations.AddField(
            model_name="incident",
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
    ]
