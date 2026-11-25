from datetime import timedelta

import django.core.validators
from django.db import migrations, models
from django.db.models import F, Value
from django.db.models.functions import Least
from django.utils import timezone

# As it was when this ran; not imported from models, which may change.
MAX_INTERVAL_S = 86_400


def lower_intervals(apps, schema_editor):
    """Lowered, never refused: a monitor checked more often still passes, and
    timeout_s (at most 30) stays below it. The old values are printed and kept
    nowhere."""
    Monitor = apps.get_model("monitors", "Monitor")
    schema = schema_editor.connection.schema_name
    above = Monitor.objects.filter(interval_s__gt=MAX_INTERVAL_S)
    rows = list(above.order_by("pk").values_list("pk", "interval_s"))
    if not rows:
        return
    # Else the next check would still wait for the old interval.
    soonest = timezone.now() + timedelta(seconds=MAX_INTERVAL_S)
    above.update(
        interval_s=MAX_INTERVAL_S, next_check_at=Least(F("next_check_at"), Value(soonest))
    )
    # stdout, not the log: PULSE_LOG_LEVEL must not be able to hide them. The
    # schema first: monitor ids repeat across organizations.
    print()  # migrate has not ended its "Applying ..." line
    for pk, interval_s in rows:
        print(f"{schema}: monitor {pk}: interval_s {interval_s} -> {MAX_INTERVAL_S},"
              f" above the maximum of {MAX_INTERVAL_S}")


class Migration(migrations.Migration):

    dependencies = [
        ("monitors", "0014_monitor_assignee"),
        ("orgs", "0003_organization_status_origins"),
    ]

    operations = [
        # First: no row is written between the two steps below, and they cannot
        # deadlock with a check that is storing its result.
        migrations.RunSQL("LOCK TABLE monitors IN ACCESS EXCLUSIVE MODE", migrations.RunSQL.noop),
        migrations.RunPython(lower_intervals, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="monitor",
            name="interval_s",
            field=models.PositiveIntegerField(
                validators=[
                    django.core.validators.MinValueValidator(10),
                    django.core.validators.MaxValueValidator(MAX_INTERVAL_S),
                ]
            ),
        ),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(("interval_s__lte", MAX_INTERVAL_S)),
                name="ck_monitor_interval_at_most_day",
            ),
        ),
    ]
