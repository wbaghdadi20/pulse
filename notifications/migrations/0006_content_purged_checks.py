from django.db import migrations, models

# Each check is added NOT VALID, then validated: a plain ADD CONSTRAINT would scan
# the table under ACCESS EXCLUSIVE, holding up the previous release's producers and
# workers; VALIDATE scans under SHARE UPDATE EXCLUSIVE, which lets them through.
# Hence atomic = False, as in monitors 0032. Each statement can run again after a
# stop on any of them. Every stored row passes: content_purged_at is new (0005), and
# every reason written since 0002 is one of these codes (0002's choices).
PAYLOAD_CHECK = """
    ALTER TABLE notifications
        DROP CONSTRAINT IF EXISTS ck_notification_content_purged,
        ADD CONSTRAINT ck_notification_content_purged
            CHECK (content_purged_at IS NULL OR payload = '{}'::jsonb) NOT VALID
"""
REASON_CHECK = """
    ALTER TABLE deliveries
        DROP CONSTRAINT IF EXISTS ck_delivery_reason_code,
        ADD CONSTRAINT ck_delivery_reason_code
            CHECK (reason = '' OR reason IN (
                'receiver_refused', 'receiver_auth_refused', 'redirect_refused',
                'slack_rejected', 'email_rejected', 'blocked_address',
                'cannot_decrypt', 'send_failed', 'retry_window_ended', 'rate_limited',
                'not_sent_in_time', 'destination_deleted', 'destination_inactive',
                'monitor_deleted', 'organization_was_deleted'
            )) NOT VALID
"""
CODES = [
    "receiver_refused",
    "receiver_auth_refused",
    "redirect_refused",
    "slack_rejected",
    "email_rejected",
    "blocked_address",
    "cannot_decrypt",
    "send_failed",
    "retry_window_ended",
    "rate_limited",
    "not_sent_in_time",
    "destination_deleted",
    "destination_inactive",
    "monitor_deleted",
    "organization_was_deleted",
]


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("notifications", "0005_notification_content_purged_at"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddConstraint(
                    model_name="delivery",
                    constraint=models.CheckConstraint(
                        condition=models.Q(
                            ("reason", ""), ("reason__in", CODES), _connector="OR"
                        ),
                        name="ck_delivery_reason_code",
                    ),
                ),
                migrations.AddConstraint(
                    model_name="notification",
                    constraint=models.CheckConstraint(
                        condition=models.Q(
                            ("content_purged_at__isnull", True),
                            ("payload", {}),
                            _connector="OR",
                        ),
                        name="ck_notification_content_purged",
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    PAYLOAD_CHECK,
                    "ALTER TABLE notifications"
                    " DROP CONSTRAINT IF EXISTS ck_notification_content_purged",
                ),
                migrations.RunSQL(
                    "ALTER TABLE notifications"
                    " VALIDATE CONSTRAINT ck_notification_content_purged",
                    migrations.RunSQL.noop,
                ),
                migrations.RunSQL(
                    REASON_CHECK,
                    "ALTER TABLE deliveries"
                    " DROP CONSTRAINT IF EXISTS ck_delivery_reason_code",
                ),
                migrations.RunSQL(
                    "ALTER TABLE deliveries VALIDATE CONSTRAINT ck_delivery_reason_code",
                    migrations.RunSQL.noop,
                ),
            ],
        ),
    ]
