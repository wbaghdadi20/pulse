from collections.abc import Callable
from functools import wraps
from typing import Any

from django.http import HttpRequest, HttpResponse
from rest_framework import status
from rest_framework.authentication import BaseAuthentication
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from orgs import lookup

from . import backup_status, metrics, openapi, pipeline, readiness


class PublicAPIView(APIView):
    """An endpoint that needs no login. Everything else requires a token by default.

    No authentication classes either: a stale token sent along is not read, so it
    cannot turn a public page into a 401. Not rate limited unless the view asks:
    /health is polled by machines, and a 429 there would read as "Pulse is down".
    """

    authentication_classes: list[type[BaseAuthentication]] = []
    permission_classes = [AllowAny]
    throttle_classes: list[type[BaseThrottle]] = []


class HealthView(PublicAPIView):
    """Liveness: the process answers. It asks nothing of Postgres or Redis, so a
    database blip does not make a healthy process look dead."""

    @openapi.health
    def get(self, request: Request) -> Response:
        return Response({"status": "ok"})


class ReadyView(PublicAPIView):
    """Readiness: the process answers and its dependencies do too. 503 names the
    ones that failed."""

    @openapi.ready
    def get(self, request: Request) -> Response:
        answers = readiness.answers()
        ready = all(answers.values())
        return Response(
            {
                "status": "ok" if ready else "unavailable",
                "checks": {
                    name: "ok" if answered else "failed"
                    for name, answered in answers.items()
                },
            },
            status=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class PipelineView(PublicAPIView):
    """Pulse doing its work: due checks claimed, results arriving, Redis answering
    (docs/adr/0058). Only the metrics token's holder learns which part failed."""

    @openapi.ready_pipeline
    def get(self, request: Request) -> Response:
        signals = pipeline.verdicts()
        healthy = all(signals.values())
        body: dict[str, Any] = {"status": "ok" if healthy else "degraded"}
        if pipeline.holds_metrics_token(request.headers.get("Authorization", "")):
            body["signals"] = {
                name: "ok" if ok else "failed" for name, ok in signals.items()
            }
        return Response(
            body,
            status=status.HTTP_200_OK
            if healthy
            else status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Cache-Control": "no-store"},
        )


class BackupsView(PublicAPIView):
    """What was lost could be restored: a dump and its off-site copy, made in time
    (docs/adr/0066). Apart from the pipeline's answer, so that neither hides the
    other. Only the metrics token's holder learns which copy failed."""

    @openapi.ready_backups
    def get(self, request: Request) -> Response:
        verdict = backup_status.verdict()
        body: dict[str, Any] = {"status": "ok" if verdict.ok else "degraded"}
        if pipeline.holds_metrics_token(request.headers.get("Authorization", "")):
            body["copies"] = {"dumps": verdict.dumps, "offsite": verdict.offsite}
        return Response(
            body,
            status=status.HTTP_200_OK
            if verdict.ok
            else status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Cache-Control": "no-store"},
        )


class MetricsView(PublicAPIView):
    """Pulse in numbers, for whatever draws and alerts on them (docs/adr/0066). The
    metrics token's holder only."""

    def get_authenticate_header(self, request: Request) -> str:
        return "Bearer"

    @openapi.metrics
    def get(self, request: Request) -> HttpResponse:
        metrics.require_token(request.headers.get("Authorization", ""))
        return HttpResponse(
            metrics.exposition(),
            content_type=metrics.CONTENT_TYPE,
            headers={"Cache-Control": "no-store"},
        )


# Django's error handlers (named in both URLconfs), rendered as DRF renders: a 404
# here and DRF's NotFound are the same bytes.


def error_answer(status_code: int, detail: str) -> HttpResponse:
    return HttpResponse(
        JSONRenderer().render({"detail": detail}),
        status=status_code,
        content_type="application/json",
    )


def bad_request(request: HttpRequest, exception: Exception) -> HttpResponse:
    return error_answer(status.HTTP_400_BAD_REQUEST, "Bad request.")


def permission_denied(request: HttpRequest, exception: Exception) -> HttpResponse:
    return error_answer(status.HTTP_403_FORBIDDEN, "Permission denied.")


def not_found(request: HttpRequest, exception: Exception | None = None) -> HttpResponse:
    """Also the middleware's answer for an unknown slug, whatever DEBUG says."""
    return error_answer(status.HTTP_404_NOT_FOUND, "Not found.")


def server_error(request: HttpRequest) -> HttpResponse:
    # Django has logged the traceback; the caller gets only the request id.
    return error_answer(status.HTTP_500_INTERNAL_SERVER_ERROR, "Server error.")


def csrf_failure(request: HttpRequest, reason: str = "", **kwargs: Any) -> HttpResponse:
    """settings.CSRF_FAILURE_VIEW. Only views outside DRF check CSRF tokens. Under a
    deleted organization's slug, the unknown slug's 404 (docs/adr/0061)."""
    if lookup.no_longer_served(request):
        return not_found(request)
    return error_answer(status.HTTP_403_FORBIDDEN, "CSRF verification failed.")


def get_only(
    view: Callable[..., HttpResponse],
) -> Callable[..., HttpResponse]:
    """Django's require_GET for a view outside DRF, with DRF's JSON 405."""

    @wraps(view)
    def only_get(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if request.method != "GET":
            refused = error_answer(
                status.HTTP_405_METHOD_NOT_ALLOWED,
                f'Method "{request.method}" not allowed.',
            )
            refused["Allow"] = "GET"
            return refused
        return view(request, *args, **kwargs)

    return only_get
