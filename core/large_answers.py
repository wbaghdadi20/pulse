"""An answer larger than the proxy takes at once keeps its API process until its client
has read the rest. Why, and the numbers: docs/adr/0053-deployment-artefact.md, "Slow
clients"."""

from collections.abc import Callable
from contextlib import ExitStack

from django.http import HttpRequest, HttpResponse
from django.http.response import HttpResponseBase
from gunicorn.util import close_graceful
from rest_framework.renderers import JSONRenderer

from . import places
from .errors import TooManyAttemptsError
from .exception_handler import exception_handler

# Below response_buffers in deploy/Caddyfile, by more than an answer's headers.
LARGE_ANSWER_BYTES = 2_000_000
LARGE = places.Waits(limit="large_answers_at_once", refused="large_answer_refused")


class LargeAnswerMiddleware:
    """Such an answer takes one of the places for requests that wait, until gunicorn has
    sent it or given up; with none free, 429. A streamed one counts as large: nobody
    knows its length."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponseBase]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        answer = self.get_response(request)
        if (
            isinstance(answer, HttpResponse)
            and len(answer.content) <= LARGE_ANSWER_BYTES
        ):
            return answer
        until_sent = ExitStack()
        try:
            until_sent.enter_context(places.process_place(LARGE))
        except TooManyAttemptsError as refused:
            return _refusal(refused, instead_of=answer)
        # Before the place is given back. gunicorn would close the socket after it, and
        # waits up to 2 s there for the proxy to read the rest.
        if (socket := request.META.get("gunicorn.socket")) is not None:
            until_sent.callback(close_graceful, socket)
        # Run by close(), before the signal that closes the database connection.
        answer._resource_closers.append(until_sent.close)  # type: ignore[attr-defined]
        return answer


def _refusal(
    refused: TooManyAttemptsError, *, instead_of: HttpResponseBase
) -> HttpResponse:
    mapped = exception_handler(refused, {})
    assert mapped is not None
    answer = HttpResponse(
        JSONRenderer().render(mapped.data),
        status=mapped.status_code,
        content_type="application/json",
        headers={"Retry-After": mapped["Retry-After"], "Cache-Control": "no-store"},
    )
    # What any website may read, it may also read the refusal of.
    if origin := instead_of.get("Access-Control-Allow-Origin"):
        answer["Access-Control-Allow-Origin"] = origin
        answer["Access-Control-Expose-Headers"] = "Retry-After"
    return answer
