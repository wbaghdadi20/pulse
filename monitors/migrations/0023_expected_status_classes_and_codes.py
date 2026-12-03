"""A monitor's one expected code becomes classes and codes (docs/adr/0037). It
refuses first while a monitor of this schema expects a code outside 200 to 599:
migrate_all checks every organization for the same before it migrates any
(monitors/preflight.py); this is the refusal in one schema, for a migration run
without it."""

import django.contrib.postgres.fields
from django.db import migrations, models
from django.db.models.lookups import Exact

import monitors.models

CLASSES = [
    ("2xx", "Success"),
    ("3xx", "Redirection"),
    ("4xx", "Client Error"),
    ("5xx", "Server Error"),
]


def one_dimension(field):
    ndims = models.Func(
        models.F(field), function="array_ndims", output_field=models.IntegerField()
    )
    return models.Q(Exact(ndims, 1))


def refuse_codes_outside_the_range(apps, schema_editor):
    Monitor = apps.get_model("monitors", "Monitor")
    refused = (
        Monitor.objects.exclude(expected_status__range=(200, 599))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if refused:
        schema = schema_editor.connection.schema_name
        monitors = ", ".join(f"monitor {pk}" for pk in refused)
        raise RuntimeError(
            f"{schema}: {monitors}: an expected status outside 200 to 599, which"
            " this version refuses: no final answer is 1xx. Change or delete each"
            " with the version that is running, then migrate again (README,"
            " Troubleshooting)."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0022_check_hour_breakdown"),
    ]

    operations = [
        migrations.RunPython(refuse_codes_outside_the_range, migrations.RunPython.noop),
        migrations.AddField(
            model_name="monitor",
            name="expected_status_classes",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(choices=CLASSES, max_length=3),
                db_default=["2xx"],
                default=monitors.models.any_2xx,
            ),
        ),
        migrations.AddField(
            model_name="monitor",
            name="expected_status_codes",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.SmallIntegerField(), db_default=[], default=list
            ),
        ),
        # Exactly the answers that passed still pass. Back: a monitor from before
        # gets its code again; one expecting more, the smallest it expects, a class
        # counting as its x00.
        migrations.RunSQL(
            "UPDATE monitors SET expected_status_classes = '{}',"
            " expected_status_codes = ARRAY[expected_status]",
            "UPDATE monitors SET expected_status = ("
            " SELECT min(code) FROM ("
            "  SELECT unnest(expected_status_codes) AS code"
            "  UNION ALL"
            "  SELECT left(class, 1)::smallint * 100"
            "  FROM unnest(expected_status_classes) AS class"
            " ) AS expected)",
        ),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    expected_status_classes__contained_by=["2xx", "3xx", "4xx", "5xx"]
                )
                & one_dimension("expected_status_classes"),
                name="ck_monitor_status_classes_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    expected_status_codes__contained_by=list(range(200, 600)),
                    expected_status_codes__len__lte=20,
                )
                & one_dimension("expected_status_codes"),
                name="ck_monitor_status_codes_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(expected_status_classes__len__gt=0)
                | models.Q(expected_status_codes__len__gt=0),
                name="ck_monitor_expects_a_status",
            ),
        ),
        migrations.RemoveField(model_name="monitor", name="expected_status"),
    ]
