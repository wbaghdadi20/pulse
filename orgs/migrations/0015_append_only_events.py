"""Account events and operator events are written once, as audit entries are (audit
0003, docs/adr/0044). Both tables are in public, so one migration holds both.

CREATE TRIGGER locks each table against writes (SHARE ROW EXCLUSIVE) until the commit
and reads no row. Back, the triggers and the function go; no event changes."""

from django.db import migrations

FUNCTION = """
CREATE FUNCTION public_event_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'UPDATE'
        AND current_setting('pulse.audit_retention', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation', CONSTRAINT = TG_NAME;
END
$$
"""

TRIGGERS = """
CREATE TRIGGER account_events_append_only BEFORE UPDATE OR DELETE ON account_events
FOR EACH ROW EXECUTE FUNCTION public_event_append_only();
CREATE TRIGGER account_events_no_truncate BEFORE TRUNCATE ON account_events
FOR EACH STATEMENT EXECUTE FUNCTION public_event_append_only();
CREATE TRIGGER operator_events_append_only BEFORE UPDATE OR DELETE ON operator_events
FOR EACH ROW EXECUTE FUNCTION public_event_append_only();
CREATE TRIGGER operator_events_no_truncate BEFORE TRUNCATE ON operator_events
FOR EACH STATEMENT EXECUTE FUNCTION public_event_append_only();
"""

DROP_TRIGGERS = """
DROP TRIGGER operator_events_no_truncate ON operator_events;
DROP TRIGGER operator_events_append_only ON operator_events;
DROP TRIGGER account_events_no_truncate ON account_events;
DROP TRIGGER account_events_append_only ON account_events;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("orgs", "0014_organization_purge"),
        ("accounts", "0009_mfa_replaced"),
    ]

    operations = [
        migrations.RunSQL(FUNCTION, "DROP FUNCTION public_event_append_only()"),
        migrations.RunSQL(TRIGGERS, DROP_TRIGGERS),
    ]
