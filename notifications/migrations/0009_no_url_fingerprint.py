"""A destination's configuration no longer holds a fingerprint of its URL
(docs/adr/0046). The reverse leaves it out: the code before this recomputes one only
when the URL is set again."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0008_destination_health"),
    ]

    operations = [
        migrations.RunSQL(
            "UPDATE destinations SET config = config - 'url_fingerprint'"
            " WHERE config ? 'url_fingerprint'",
            migrations.RunSQL.noop,
            elidable=True,
        ),
    ]
