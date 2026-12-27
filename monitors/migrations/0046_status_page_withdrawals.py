"""How often something left the public status page for good (docs/adr/0072): a trigger
on monitors counts it, whoever writes the row, the previous release and a psql prompt
included. A page kept from before is compared with the count, so nothing has to be
filled in for the time before."""

from django.db import migrations, models

# TG_TABLE_SCHEMA as in 0037: the copy in each schema writes to its own table.
FUNCTION = """
CREATE FUNCTION status_page_withdrawal() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format(
        'INSERT INTO %I.status_page_withdrawals AS counted (id, total) VALUES (1, 1)'
        ' ON CONFLICT (id) DO UPDATE SET total = counted.total + 1',
        TG_TABLE_SCHEMA
    );
    RETURN NULL;
END
$$
"""

# A name is on the page too: the old one must not come back.
TRIGGERS = """
CREATE TRIGGER monitor_withdrawn
AFTER UPDATE OF is_public, name, deleted_at ON monitors
FOR EACH ROW WHEN (
    OLD.is_public AND OLD.deleted_at IS NULL AND (
        NOT NEW.is_public
        OR NEW.deleted_at IS NOT NULL
        OR NEW.name IS DISTINCT FROM OLD.name
    )
) EXECUTE FUNCTION status_page_withdrawal();
CREATE TRIGGER public_monitor_removed AFTER DELETE ON monitors
FOR EACH ROW WHEN (OLD.is_public AND OLD.deleted_at IS NULL)
EXECUTE FUNCTION status_page_withdrawal();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0045_coverage_line"),
    ]

    operations = [
        migrations.CreateModel(
            name="StatusPageWithdrawals",
            fields=[
                (
                    "id",
                    models.PositiveSmallIntegerField(
                        default=1, primary_key=True, serialize=False
                    ),
                ),
                ("total", models.BigIntegerField()),
            ],
            options={
                "db_table": "status_page_withdrawals",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("id", 1)),
                        name="ck_status_page_withdrawals_one_row",
                    )
                ],
            },
        ),
        migrations.RunSQL(FUNCTION, "DROP FUNCTION status_page_withdrawal()"),
        migrations.RunSQL(
            TRIGGERS,
            "DROP TRIGGER public_monitor_removed ON monitors;"
            " DROP TRIGGER monitor_withdrawn ON monitors",
        ),
    ]
