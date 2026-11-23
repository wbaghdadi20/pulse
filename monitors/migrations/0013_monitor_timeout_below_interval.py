from django.db import migrations, models
from django.db.models import F


def raise_intervals(apps, schema_editor):
    """interval_s is raised, not timeout_s lowered: a check that passes goes on passing.
    The old values are printed and kept nowhere."""
    Monitor = apps.get_model("monitors", "Monitor")
    broken = Monitor.objects.filter(timeout_s__gte=F("interval_s")).order_by("pk")
    rows = broken.values_list("pk", "timeout_s", "interval_s")
    for n, (pk, timeout_s, interval_s) in enumerate(rows):
        Monitor.objects.filter(pk=pk).update(interval_s=timeout_s + 1)
        # stdout, not the log: PULSE_LOG_LEVEL must not be able to hide them.
        if n == 0:
            print()  # migrate has not ended its "Applying ..." line
        print(f"monitor {pk}: interval_s {interval_s} -> {timeout_s + 1},"
              f" as timeout_s {timeout_s} was not below it")


class Migration(migrations.Migration):

    dependencies = [
        ("monitors", "0012_check_hours"),
    ]

    operations = [
        # First: no row is written between the two steps below, and they cannot
        # deadlock with a check that is storing its result.
        migrations.RunSQL("LOCK TABLE monitors IN ACCESS EXCLUSIVE MODE", migrations.RunSQL.noop),
        migrations.RunPython(raise_intervals, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(("timeout_s__lt", F("interval_s"))),
                name="ck_monitor_timeout_below_interval",
            ),
        ),
    ]
