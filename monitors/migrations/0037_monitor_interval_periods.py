"""When each monitor was monitored, and at which interval (docs/adr/0065).

One transaction per schema: CREATE TRIGGER locks monitors against writes (SHARE ROW
EXCLUSIVE) until the commit, so no write slips between the triggers and the
backfill. Back, the triggers, the function and the table go, with the history."""

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import BigIntegerRangeField, DateTimeRangeField
from django.db import migrations, models

# TG_TABLE_SCHEMA names the schema of the monitors row: the function never
# depends on search_path, and the copy in each schema writes to its own table.
# A period closes at deleted_at when the monitor is deleted, and never before it began.
# The next one never opens before the last one ended: with a clock that stepped back
# nothing overlaps, so ex_monitor_interval_overlap never refuses a monitor's write.
FUNCTION = """
CREATE FUNCTION monitor_interval_history() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    moment timestamptz := clock_timestamp();
BEGIN
    IF TG_OP = 'UPDATE' THEN
        moment := coalesce(NEW.deleted_at, moment);
    END IF;
    IF TG_OP <> 'INSERT' THEN
        EXECUTE format(
            'UPDATE %I.monitor_interval_periods SET until = greatest(since, $1)'
            ' WHERE monitor_id = $2 AND until IS NULL',
            TG_TABLE_SCHEMA
        ) USING moment, OLD.id;
    END IF;
    IF TG_OP <> 'DELETE' AND NEW.deleted_at IS NULL THEN
        EXECUTE format(
            'INSERT INTO %1$I.monitor_interval_periods (monitor_id, interval_s, since)'
            ' SELECT $1, $2, greatest($3, max(until))'
            ' FROM %1$I.monitor_interval_periods WHERE monitor_id = $1',
            TG_TABLE_SCHEMA
        ) USING NEW.id, NEW.interval_s, moment;
    END IF;
    RETURN NULL;
END
$$
"""

# Three triggers: a WHEN clause cannot read OLD on an INSERT, nor NEW on a DELETE.
TRIGGERS = """
CREATE TRIGGER monitor_interval_created AFTER INSERT ON monitors
FOR EACH ROW EXECUTE FUNCTION monitor_interval_history();
CREATE TRIGGER monitor_interval_changed AFTER UPDATE OF interval_s, deleted_at ON monitors
FOR EACH ROW WHEN (
    OLD.interval_s IS DISTINCT FROM NEW.interval_s
    OR OLD.deleted_at IS DISTINCT FROM NEW.deleted_at
) EXECUTE FUNCTION monitor_interval_history();
CREATE TRIGGER monitor_interval_removed AFTER DELETE ON monitors
FOR EACH ROW EXECUTE FUNCTION monitor_interval_history();
"""

# A live monitor's history starts now: what its interval was before is not known. A
# deleted one's period has no length and keeps its interval.
BACKFILL = """
INSERT INTO monitor_interval_periods (monitor_id, interval_s, since, until)
SELECT id, interval_s, coalesce(deleted_at, (SELECT clock_timestamp())), deleted_at
FROM monitors
"""


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0036_alert_notification"),
    ]

    operations = [
        migrations.CreateModel(
            name="MonitorIntervalPeriod",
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
                ("monitor_id", models.BigIntegerField()),
                ("interval_s", models.PositiveIntegerField()),
                ("since", models.DateTimeField()),
                ("until", models.DateTimeField(null=True)),
            ],
            options={
                "db_table": "monitor_interval_periods",
                "indexes": [
                    models.Index(
                        fields=["monitor_id", "since"],
                        name="interval_periods_since_idx",
                    )
                ],
                "constraints": [
                    ExclusionConstraint(
                        expressions=[
                            (
                                models.Func(
                                    models.F("monitor_id"),
                                    models.F("monitor_id"),
                                    models.Value("[]"),
                                    function="int8range",
                                    output_field=BigIntegerRangeField(),
                                ),
                                "&&",
                            ),
                            (
                                models.Func(
                                    models.F("since"),
                                    models.F("until"),
                                    function="tstzrange",
                                    output_field=DateTimeRangeField(),
                                ),
                                "&&",
                            ),
                        ],
                        name="ex_monitor_interval_overlap",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("until__isnull", True),
                            ("until__gte", models.F("since")),
                            _connector="OR",
                        ),
                        name="ck_monitor_interval_period",
                    ),
                ],
            },
        ),
        migrations.RunSQL(FUNCTION, "DROP FUNCTION monitor_interval_history()"),
        migrations.RunSQL(
            TRIGGERS,
            "DROP TRIGGER monitor_interval_removed ON monitors;"
            " DROP TRIGGER monitor_interval_changed ON monitors;"
            " DROP TRIGGER monitor_interval_created ON monitors",
        ),
        migrations.RunSQL(BACKFILL, migrations.RunSQL.noop),
    ]
