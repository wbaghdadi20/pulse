"""What a deleted organization keeps on its row until it is restored or purged
(docs/adr/0061). Expand only: the previous release neither reads nor writes these
columns, and its rows leave them null, which both checks accept."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("orgs", "0012_invite_mail"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="organization",
            name="deleted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="organization",
            name="purge_after",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="organization",
            name="deleted_by",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        # The model cannot say ON DELETE SET NULL here (orgs/models.py): an account
        # deleted by Django or in SQL empties the column. Checked at commit, as
        # Django's own: restore-tenant inserts organizations before users. Every
        # value is null now, so the check of existing rows finds nothing.
        migrations.RunSQL(
            sql="ALTER TABLE organizations ADD CONSTRAINT fk_organization_deleted_by"
            " FOREIGN KEY (deleted_by_id) REFERENCES users (id) ON DELETE SET NULL"
            " DEFERRABLE INITIALLY DEFERRED",
            reverse_sql="ALTER TABLE organizations"
            " DROP CONSTRAINT fk_organization_deleted_by",
        ),
        migrations.AddField(
            model_name="organization",
            name="delete_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("deleted", "Deleted"),
                    ("last_member_left", "Last Member Left"),
                ],
                max_length=16,
                null=True,
            ),
        ),
        migrations.AddConstraint(
            model_name="organization",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("deleted_at__isnull", True), ("purge_after__isnull", True)
                    ),
                    models.Q(
                        ("deleted_at__isnull", False), ("purge_after__isnull", False)
                    ),
                    _connector="OR",
                ),
                name="ck_organization_deleted",
            ),
        ),
        migrations.AddConstraint(
            model_name="organization",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("delete_reason__isnull", True),
                    models.Q(
                        ("delete_reason__in", ["deleted", "last_member_left"]),
                        ("deleted_at__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="ck_organization_delete_reason",
            ),
        ),
    ]
