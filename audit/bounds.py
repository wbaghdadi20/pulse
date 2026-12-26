"""How large one entry may be, so that a page of a hundred stays small whatever a
field accepts (docs/adr/0044)."""

import json
from typing import Any

from django.core.serializers.json import DjangoJSONEncoder

MAX_CHANGES_BYTES = 16 * 1024
KEPT_CHARACTERS = 200


def shorten(changes: dict[str, Any]) -> dict[str, Any]:
    """`changes`, its largest values cut to their beginning until all of it fits, or
    left out if that is not enough. A change that was cut says so:
    `"shortened": true`."""
    fitting = dict(changes)
    for cut in (_to_beginnings, _to_nothing):
        for name in sorted(
            fitting, key=lambda name: _size(fitting[name]), reverse=True
        ):
            if _size(fitting) <= MAX_CHANGES_BYTES:
                return fitting
            fitting[name] = cut(fitting[name])
    return fitting


def _to_beginnings(change: dict[str, Any]) -> dict[str, Any]:
    return {side: _beginning(value) for side, value in change.items()} | {
        "shortened": True
    }


def _to_nothing(change: dict[str, Any]) -> dict[str, Any]:
    return {"shortened": True}


def _beginning(value: Any) -> Any:
    text = value if isinstance(value, str) else _json(value)
    return value if len(text) <= KEPT_CHARACTERS else text[:KEPT_CHARACTERS] + "…"


def _size(value: Any) -> int:
    """As octet_length(changes::text) counts it."""
    return len(_json(value).encode())


def _json(value: Any) -> str:
    return json.dumps(value, cls=DjangoJSONEncoder, ensure_ascii=False)
