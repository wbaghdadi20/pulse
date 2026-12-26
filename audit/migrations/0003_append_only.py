"""Entries are written once (docs/adr/0044): UPDATE is refused, and so are DELETE and
TRUNCATE outside a transaction that set pulse.audit_retention, as core.retention does.

CREATE TRIGGER locks audit_events against writes (SHARE ROW EXCLUSIVE) until the
commit and reads no row. Back, the triggers and the function go; no entry changes."""

from django.db import migrations

# restrict_violation: Django raises an IntegrityError, whose constraint is the trigger.
# Not named as public's (orgs 0015): undone where it is missing, DROP FUNCTION would
# find that one through the search path.
FUNCTION = """
CREATE FUNCTION audit_event_append_only() RETURNS trigger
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
CREATE TRIGGER audit_events_append_only BEFORE UPDATE OR DELETE ON audit_events
FOR EACH ROW EXECUTE FUNCTION audit_event_append_only();
CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events
FOR EACH STATEMENT EXECUTE FUNCTION audit_event_append_only();
"""

DROP_TRIGGERS = """
DROP TRIGGER audit_events_no_truncate ON audit_events;
DROP TRIGGER audit_events_append_only ON audit_events;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0002_monitor_urls_shown"),
    ]

    operations = [
        migrations.RunSQL(FUNCTION, "DROP FUNCTION audit_event_append_only()"),
        migrations.RunSQL(TRIGGERS, DROP_TRIGGERS),
    ]
