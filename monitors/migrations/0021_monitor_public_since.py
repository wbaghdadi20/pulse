"""A public monitor's public_since is its created_at, or its oldest incident's
opened_at if one is older (seeded data): the status page then lists the same
incidents as before."""

from django.db import migrations, models
from django.db.models import F, Min, OuterRef, Subquery
from django.db.models.functions import Coalesce, Least


def public_since_creation(apps, schema_editor):
    Monitor = apps.get_model("monitors", "Monitor")
    Incident = apps.get_model("monitors", "Incident")
    oldest = (
        Incident.objects.filter(monitor=OuterRef("pk"))
        .values("monitor")
        .annotate(first=Min("opened_at"))
        .values("first")
    )
    Monitor.objects.filter(is_public=True).update(
        public_since=Least(F("created_at"), Coalesce(Subquery(oldest), F("created_at")))
    )


class Migration(migrations.Migration):

    dependencies = [
        ("monitors", "0020_remove_check_ok"),
    ]

    operations = [
        migrations.AddField(
            model_name="monitor",
            name="public_since",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(public_since_creation, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("is_public", True), ("public_since__isnull", False)),
                    models.Q(("is_public", False), ("public_since__isnull", True)),
                    _connector="OR",
                ),
                name="ck_monitor_public_since",
            ),
        ),
    ]
