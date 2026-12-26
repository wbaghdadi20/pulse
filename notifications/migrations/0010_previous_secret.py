"""A webhook's replaced secret, sealed, which signs too until its end
(docs/adr/0068). The previous release leaves the columns at their defaults, which the
rule allows. The destinations table is small: the rule is checked against it here."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('notifications', '0009_no_url_fingerprint'),
    ]

    operations = [
        migrations.AddField(
            model_name='destination',
            name='previous_key_id',
            field=models.CharField(blank=True, db_default='', max_length=16),
        ),
        migrations.AddField(
            model_name='destination',
            name='previous_secret_ciphertext',
            field=models.BinaryField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='destination',
            name='previous_secret_valid_until',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name='destination',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('previous_key_id', ''), ('previous_secret_ciphertext__isnull', True), ('previous_secret_valid_until__isnull', True)), models.Q(('previous_secret_ciphertext__isnull', False), ('previous_secret_valid_until__isnull', False), ('type', 'webhook'), models.Q(('previous_key_id', ''), _negated=True)), _connector='OR'), name='ck_destination_previous_secret'),
        ),
    ]
