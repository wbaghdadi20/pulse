"""Interval periods that began and ended inside one finished hour can be folded into a
row of that hour (docs/adr/0065, part 2). For that each period says from when its
unbroken run of monitoring counts, which until now was read from the periods before it.

The lock on monitors comes first, as 0037's: no write of a monitor is then between the
old body of the trigger's function and the new column. The way back drops the folded
hours: the time monitored in them is lost to the figures of days not stored yet."""

from django.db import migrations, models
from django.db.models import Q

FUNCTION = """
CREATE OR REPLACE FUNCTION monitor_interval_history() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    moment timestamptz := clock_timestamp();
    created timestamptz;
    counting timestamptz;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        moment := coalesce(NEW.deleted_at, moment);
    END IF;
    IF TG_OP <> 'INSERT' THEN
        EXECUTE format(
            'UPDATE %I.monitor_interval_periods SET until = greatest(since, $1)'
            ' WHERE monitor_id = $2 AND until IS NULL RETURNING counts_from',
            TG_TABLE_SCHEMA
        ) INTO counting USING moment, OLD.id;
    ELSE
        created := NEW.created_at;
    END IF;
    IF TG_OP <> 'DELETE' AND NEW.deleted_at IS NULL THEN
        EXECUTE format(
            'INSERT INTO %1$I.monitor_interval_periods'
            ' (monitor_id, interval_s, since, counts_from)'
            ' SELECT $1, $2, since, coalesce($4, least(since, $5)'
            '     + least(interval ''10 seconds'', make_interval(secs => $2 / 2.0)))'
            ' FROM ('
            '     SELECT greatest($3, max(until)) AS since'
            '     FROM %1$I.monitor_interval_periods WHERE monitor_id = $1'
            ' ) AS opens',
            TG_TABLE_SCHEMA
        ) USING NEW.id, NEW.interval_s, moment, counting, created;
    END IF;
    RETURN NULL;
END
$$
"""

# As 0037 made it.
FUNCTION_BEFORE = """
CREATE OR REPLACE FUNCTION monitor_interval_history() RETURNS trigger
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

# Periods that touch are one run; a gap starts another. A monitor's first period starts
# at its creation, which the history can have missed. A run counts from one grace after
# its start (timeline.grace, by its first interval).
COUNTS_FROM = """
UPDATE monitor_interval_periods AS periods
SET counts_from = runs.counts_from
FROM (
    SELECT id, first_value(
               starts + least(interval '10 seconds',
                              make_interval(secs => interval_s / 2.0))
           ) OVER (PARTITION BY monitor_id, run ORDER BY since, id) AS counts_from
    FROM (
        SELECT marked.*, count(*) FILTER (WHERE opens_a_run) OVER (
                   PARTITION BY monitor_id ORDER BY since, id
               ) AS run
        FROM (
            SELECT history.*,
                   CASE WHEN row_number() OVER by_since = 1
                        THEN least(since, monitors.created_at) ELSE since END AS starts,
                   lag(until) OVER by_since IS DISTINCT FROM since AS opens_a_run
            FROM monitor_interval_periods AS history
            LEFT JOIN monitors ON monitors.id = history.monitor_id
            WINDOW by_since AS (PARTITION BY history.monitor_id ORDER BY since, history.id)
        ) AS marked
    ) AS numbered
) AS runs
WHERE runs.id = periods.id
"""


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0042_check_day_time"),
    ]

    operations = [
        migrations.RunSQL(
            "LOCK TABLE monitors IN SHARE ROW EXCLUSIVE MODE",
            "LOCK TABLE monitors IN SHARE ROW EXCLUSIVE MODE",
        ),
        migrations.CreateModel(
            name="FoldedHour",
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
                ("hour", models.DateTimeField()),
                ("monitored_ms", models.PositiveIntegerField()),
                ("checks_due", models.PositiveIntegerField()),
                ("shortest_interval_s", models.PositiveIntegerField()),
            ],
            options={
                "db_table": "folded_hours",
                "constraints": [
                    models.UniqueConstraint(
                        fields=["monitor_id", "hour"], name="uq_folded_hour"
                    ),
                    models.CheckConstraint(
                        condition=Q(monitored_ms__lte=3_600_000),
                        name="ck_folded_hour_time",
                    ),
                ],
            },
        ),
        migrations.AddField(
            "monitorintervalperiod", "counts_from", models.DateTimeField(null=True)
        ),
        migrations.RunSQL(COUNTS_FROM, migrations.RunSQL.noop),
        migrations.AlterField(
            "monitorintervalperiod", "counts_from", models.DateTimeField()
        ),
        migrations.RunSQL(FUNCTION, FUNCTION_BEFORE),
    ]
