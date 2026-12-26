"""Entries written before this hold a monitor's URL as it was typed, a token in it
included, and a fingerprint of a destination's URL. Each keeps only the URL's origin,
and `url_changed` or `credentials_changed` where it changed, as the code records it
since (docs/adr/0044). In batches, each its own transaction. An entry already in that
form comes out the same and is not written, so a rerun carries on where a failed run
stopped. The reverse keeps the new form: the full URLs are gone."""

import httpx
from django.db import migrations, transaction
from django.db.models import Q

BATCH = 1000
MONITORS = ("monitor.created", "monitor.updated", "monitor.deleted")
DESTINATIONS = (
    "destination.created",
    "destination.updated",
    "destination.deleted",
    "destination.restored",
)


# As core.shown_urls was when this ran.
def shown_url(url):
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return "…"
    host = parsed.raw_host.decode("ascii")
    if not host:
        return "…"
    if ":" in host:
        host = f"[{host}]"
    port = "" if parsed.port is None else f":{parsed.port}"
    return f"{parsed.scheme}://{host}{port}/…"


def kept_of(changes, field, shown, marker):
    """`changes` with each side of `field` as shown: dropped when both sides then read
    the same, as audit.recording keeps a change, and `marker` added when it had two."""
    sides = {side: shown(value) for side, value in changes[field].items()}
    kept = {name: change for name, change in changes.items() if name != field}
    if sides.get("before") != sides.get("after"):
        kept[field] = sides
    if len(sides) == 2:
        kept[marker] = {"after": True}
    return kept


def without_fingerprint(config):
    return {name: value for name, value in config.items() if name != "url_fingerprint"}


def as_recorded_since(action, changes):
    if action in MONITORS:
        return kept_of(changes, "url", shown_url, "url_changed")
    if any("url_fingerprint" in config for config in changes["config"].values()):
        return kept_of(changes, "config", without_fingerprint, "credentials_changed")
    return changes


def show_origins_only(apps, schema_editor):
    connection = schema_editor.connection
    entries = apps.get_model("audit", "AuditEvent").objects.using(connection.alias)
    with_a_url = (
        entries.filter(
            Q(action__in=MONITORS, changes__has_key="url")
            | Q(action__in=DESTINATIONS, changes__has_key="config")
        )
        .only("pk", "action", "changes")
        .order_by("pk")
    )
    total, after = 0, 0
    while True:
        with transaction.atomic(using=connection.alias):
            batch = list(with_a_url.filter(pk__gt=after)[:BATCH])
            rewritten = []
            for entry in batch:
                changes = as_recorded_since(entry.action, entry.changes)
                if changes != entry.changes:
                    entry.changes = changes
                    rewritten.append(entry)
            entries.bulk_update(rewritten, ["changes"])
        if not batch:
            break
        total += len(rewritten)
        after = batch[-1].pk
    if total:
        print()  # migrate has not ended its "Applying ..." line
        print(
            f"{connection.schema_name}: {total} audit entries keep only the origin"
            " of a URL"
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
