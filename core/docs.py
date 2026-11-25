"""The API's documentation, served by Pulse: the schema, Swagger UI and ReDoc. Public,
and every file they load is Pulse's own (docs/adr/0028)."""

from typing import Any

from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerSplitView,
)
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response

# The style elements ReDoc 2.5.4 adds as it loads: the empty ones styled-components
# fills through the CSSOM, and perfect-scrollbar's stylesheet. Taken from Chrome's
# console; a new drf-spectacular-sidecar needs them taken again (tests/core).
REDOC_STYLE_HASHES = (
    "'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU='",
    "'sha256-QMIg+bpjm3JdElJ388KYke01izlUW0UoNOeKjpMxdgc='",
)


def content_security_policy(*style_sources: str, workers: str = "'none'") -> str:
    """Scripts, styles, fonts and images from Pulse only; the page calls Pulse only."""
    styles = " ".join(["'self'", *style_sources])
    return (
        f"default-src 'none'; script-src 'self'; style-src {styles}; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        f"worker-src {workers}; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    )


class DocsView:
    """Errors and OPTIONS in JSON, as everywhere else, not as the page or YAML."""

    def finalize_response(
        self, request: Request, response: Response, *args: Any, **kwargs: Any
    ) -> Response:
        if getattr(response, "exception", False) or request.method == "OPTIONS":
            request.accepted_renderer = JSONRenderer()
            request.accepted_media_type = JSONRenderer.media_type
        # A mixin: the view class it is mixed into has finalize_response.
        finalized: Response = super().finalize_response(  # type: ignore[misc]
            request, response, *args, **kwargs
        )
        return finalized


class SchemaView(DocsView, SpectacularAPIView):
    """/schema : YAML, or JSON with ?format=json. DRF's own negotiation: Pulse's
    AlwaysJSON would always pick the first renderer and ignore ?format."""

    content_negotiation_class = DefaultContentNegotiation


class PageView(DocsView):
    """A docs page: every answer, errors too, under the page's CSP."""

    content_security_policy = content_security_policy()

    def finalize_response(
        self, request: Request, response: Response, *args: Any, **kwargs: Any
    ) -> Response:
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Content-Security-Policy"] = self.content_security_policy
        return response


class SwaggerView(PageView, SpectacularSwaggerSplitView):
    """/docs : Swagger UI. The split view loads its start-up script from
    /docs?script, so the page runs no inline script; ours sets no cookie."""

    template_name = "core/swagger_ui.html"
    template_name_js = "core/swagger_ui.js"


class RedocView(PageView, SpectacularRedocView):
    """/redoc : ReDoc. It adds style elements as it loads, and searches in a worker
    it starts from a blob: URL."""

    template_name = "core/redoc.html"
    content_security_policy = content_security_policy(
        *REDOC_STYLE_HASHES, workers="blob:"
    )
