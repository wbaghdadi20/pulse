"""Which team each monitor was in, and when (docs/adr/0055).

One transaction per schema: CREATE TRIGGER locks monitors against writes (SHARE ROW
EXCLUSIVE) until the commit, so no write slips between the trigger and the
backfill. Back, the triggers, the function and the table go, with the history."""

from django.db import migrations, models

# TG_TABLE_SCHEMA names the schema of the monitors row: the function never
# depends on search_path, and the copy in each schema writes to its own table.
FUNCTION = """
CREATE FUNCTION monitor_team_history() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    moment timestamptz := clock_timestamp();
BEGIN
    EXECUTE format(
        'UPDATE %I.monitor_team_periods SET until = $1'
        ' WHERE monitor_id = $2 AND until IS NULL',
        TG_TABLE_SCHEMA
    ) USING moment, NEW.id;
    EXECUTE format(
        'INSERT INTO %I.monitor_team_periods (monitor_id, team_id, since)'
        ' VALUES ($1, $2, $3)',
        TG_TABLE_SCHEMA
    ) USING NEW.id, NEW.team_id, moment;
    RETURN NULL;
END
$$
"""

# Two triggers: a WHEN clause cannot read OLD on an INSERT.
TRIGGERS = """
CREATE TRIGGER monitor_team_created AFTER INSERT ON monitors
FOR EACH ROW EXECUTE FUNCTION monitor_team_history();
CREATE TRIGGER monitor_team_changed AFTER UPDATE OF team_id ON monitors
FOR EACH ROW WHEN (OLD.team_id IS DISTINCT FROM NEW.team_id)
EXECUTE FUNCTION monitor_team_history();
"""

BACKFILL = """
INSERT INTO monitor_team_periods (monitor_id, team_id, since)
SELECT m.id, m.team_id, m.created_at FROM monitors m
WHERE NOT EXISTS (
    SELECT FROM monitor_team_periods p WHERE p.monitor_id = m.id AND p.until IS NULL
)
"""


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0029_check_error_type_tls"),
    ]

    operations = [
        migrations.CreateModel(
            name="MonitorTeamPeriod",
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
                ("team_id", models.BigIntegerField(null=True)),
                ("since", models.DateTimeField()),
                ("until", models.DateTimeField(null=True)),
            ],
            options={
                "db_table": "monitor_team_periods",
                "indexes": [
                    models.Index(
                        fields=["monitor_id", "since"],
                        name="team_periods_monitor_since_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("until__isnull", True)),
                        fields=("monitor_id",),
                        name="uq_monitor_team_open",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("until__isnull", True),
                            ("until__gte", models.F("since")),
                            _connector="OR",
                        ),
                        name="ck_monitor_team_period",
                    ),
                ],
            },
        ),
        migrations.RunSQL(FUNCTION, "DROP FUNCTION monitor_team_history()"),
        migrations.RunSQL(
            TRIGGERS,
            "DROP TRIGGER monitor_team_changed ON monitors;"
            " DROP TRIGGER monitor_team_created ON monitors",
        ),
        # Back: nothing to undo, the table goes with the model.
        migrations.RunSQL(BACKFILL, migrations.RunSQL.noop),
    ]
