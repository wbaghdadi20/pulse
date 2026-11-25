"""The API's documentation, served by Pulse: the schema and Swagger UI. Public, and
every file the page loads is Pulse's own (docs/adr/0028)."""

from typing import Any

from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerSplitView
from rest_framework.negotiation import DefaultContentNegotiation
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response

# Scripts, styles, fonts and images from Pulse only; the page calls Pulse only.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
    "worker-src 'none'; base-uri 'none'; form-action 'none'; "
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

    def finalize_response(
        self, request: Request, response: Response, *args: Any, **kwargs: Any
    ) -> Response:
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        return response


class SwaggerView(PageView, SpectacularSwaggerSplitView):
    """/docs : Swagger UI. The split view loads its start-up script from
    /docs?script, so the page runs no inline script; ours sets no cookie."""

    template_name = "core/swagger_ui.html"
    template_name_js = "core/swagger_ui.js"
