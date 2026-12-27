"""JSON in and out, for requests DRF's own parser and renderer, or Django, answer with
a 500 or spend long on (docs/adr/0028)."""

from collections.abc import Mapping
from typing import IO, Any

from django.core.handlers.wsgi import WSGIRequest
from django.utils.http import parse_header_parameters
from rest_framework import exceptions, parsers, renderers


class Request(WSGIRequest):
    def _set_content_type_params(self, meta: dict[str, Any]) -> None:
        """Nothing. Django would read the query string with the charset of the body,
        and a header it cannot use raises before any error handler is there. DRF reads
        Content-Type itself."""


# Pulse's deepest body has 3 levels. A text field makes text of any value it is given, in
# a time that grows with the square of the depth (docs/adr/0028).
MAX_DEPTH = 100


class JSONParser(parsers.JSONParser):
    def parse(
        self,
        stream: IO[Any],
        media_type: str | None = None,
        parser_context: Mapping[str, Any] | None = None,
    ) -> Any:
        if not _is_utf_8(media_type or ""):
            raise exceptions.ParseError("The request body must be in UTF-8.")
        body = super().parse(stream, media_type, parser_context)
        if _deeper_than(MAX_DEPTH, body):
            raise exceptions.ParseError(
                f"JSON parse error - Nested more than {MAX_DEPTH} levels deep"
            )
        return body


def _is_utf_8(content_type: str) -> bool:
    try:
        _, parameters = parse_header_parameters(content_type)
    except ValueError:
        return False
    return parameters.get("charset", "utf-8").lower() in ("utf-8", "utf8")


CONTAINERS = (dict, list)


def _deeper_than(levels: int, body: Any) -> bool:
    """Level by level: walking down each value would recurse as deep as it goes."""
    level = [body] if isinstance(body, CONTAINERS) else []
    for _ in range(levels):
        level = [
            inner
            for each in level
            for inner in (each.values() if isinstance(each, dict) else each)
            if isinstance(inner, CONTAINERS)
        ]
        if not level:
            return False
    return True


class JSONRenderer(renderers.JSONRenderer):
    def render(
        self,
        data: Any,
        accepted_media_type: str | None = None,
        renderer_context: Mapping[str, Any] | None = None,
    ) -> bytes:
        try:
            return super().render(data, accepted_media_type, renderer_context)
        except UnicodeEncodeError:
            # Half of a surrogate pair, which JSON can spell and UTF-8 cannot hold,
            # repeated from the request: spelled again, as it came.
            return _ASCIIRenderer().render(data, accepted_media_type, renderer_context)


class _ASCIIRenderer(renderers.JSONRenderer):
    ensure_ascii = True
