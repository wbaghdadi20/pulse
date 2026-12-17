"""A destination the purge empties: `purged_at`, and its credentials allowed to be
gone once it is set (docs/adr/0059). The previous release writes only rows that
meet both rules. The destinations table is small: the new constraints are
checked against it in this transaction. Going back re-adds the stricter rule,
which fails while an emptied row exists: unapply only before a purge has run,
or after its deliveries and the row are gone."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('notifications', '0006_content_purged_checks'),
    ]

    operations = [
        # contract: replaced by a looser rule of the same name below, in this
        # transaction; every row the previous release writes meets both.
        migrations.RemoveConstraint(
            model_name='destination',
            name='ck_destination_credentials',
        ),
        migrations.AddField(
            model_name='destination',
            name='purged_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name='destination',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('credentials_ciphertext__isnull', True), ('key_id', ''), ('type', 'email')), models.Q(models.Q(('type', 'email'), _negated=True), ('credentials_ciphertext__isnull', False), models.Q(('key_id', ''), _negated=True)), models.Q(('credentials_ciphertext__isnull', True), ('key_id', ''), ('purged_at__isnull', False)), _connector='OR'), name='ck_destination_credentials'),
        ),
        migrations.AddConstraint(
            model_name='destination',
            constraint=models.CheckConstraint(condition=models.Q(('purged_at__isnull', True), ('deleted_at__isnull', False), _connector='OR'), name='ck_destination_purged'),
        ),
    ]
