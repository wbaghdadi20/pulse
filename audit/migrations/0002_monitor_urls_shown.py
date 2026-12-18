"""Entries of monitor.created, .updated and .deleted written before this hold a
monitor's URL as it was typed, a token in it included: each keeps only the URL's
origin and a fingerprint of the whole, as the code records it since (docs/adr/0044).
In batches, each its own transaction. An entry that already has its fingerprint is
left alone, so a rerun carries on where a failed run stopped. The reverse keeps the
new form: the full URLs are gone."""

import hashlib

import httpx
from django.db import migrations, transaction

BATCH = 1000
ACTIONS = ("monitor.created", "monitor.updated", "monitor.deleted")


# As core.shown_urls was when this ran.
def shown_url(url):
    fingerprint = hashlib.sha256(url.encode()).hexdigest()[:8]
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return "…", fingerprint
    host = parsed.raw_host.decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    port = "" if parsed.port is None else f":{parsed.port}"
    return f"{parsed.scheme}://{host}{port}/…", fingerprint


def without_full_url(changes):
    """`url` is kept only when the origin changed, as audit.recording keeps a change."""
    shown = {side: shown_url(url) for side, url in changes["url"].items()}
    rewritten = {name: change for name, change in changes.items() if name != "url"}
    origins = {side: origin for side, (origin, _) in shown.items()}
    if origins.get("before") != origins.get("after"):
        rewritten["url"] = origins
    rewritten["url_fingerprint"] = {side: kept for side, (_, kept) in shown.items()}
    return rewritten


def show_origins_only(apps, schema_editor):
    connection = schema_editor.connection
    entries = apps.get_model("audit", "AuditEvent").objects.using(connection.alias)
    pending = (
        entries.filter(action__in=ACTIONS, changes__has_key="url")
        .exclude(changes__has_key="url_fingerprint")
        .only("pk", "changes")
        .order_by("pk")
    )
    total, after = 0, 0
    while True:
        with transaction.atomic(using=connection.alias):
            batch = list(pending.filter(pk__gt=after)[:BATCH])
            for entry in batch:
                entry.changes = without_full_url(entry.changes)
            entries.bulk_update(batch, ["changes"])
        if not batch:
            break
        total += len(batch)
        after = batch[-1].pk
    if total:
        print()  # migrate has not ended its "Applying ..." line
        print(
            f"{connection.schema_name}: {total} audit entries keep only the origin"
            " of a monitor's URL"
        )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("audit", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(
            show_origins_only, migrations.RunPython.noop, elidable=True
        ),
    ]
