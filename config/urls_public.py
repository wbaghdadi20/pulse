"""URLs outside /t/<slug>/: about the person or the process, not an organization."""

from django.urls import include, path

from core.docs import SchemaView, SwaggerView
from core.views import (
    BackupsView,
    HealthView,
    MetricsView,
    PipelineView,
    ReadyView,
)

urlpatterns = [
    path("health", HealthView.as_view(), name="health"),
    path("ready", ReadyView.as_view(), name="ready"),
    path("ready/pipeline", PipelineView.as_view(), name="ready_pipeline"),
    path("ready/backups", BackupsView.as_view(), name="ready_backups"),
    path("metrics", MetricsView.as_view(), name="metrics"),
    # The API's documentation, public (docs/adr/0028).
    path("schema", SchemaView.as_view(), name="schema"),
    path("docs", SwaggerView.as_view(url_name="schema"), name="docs"),
    path("", include("accounts.urls")),
    path("", include("orgs.urls")),
]

# JSON, not Django's HTML pages, for errors outside DRF's views (core/views.py).
handler400 = "core.views.bad_request"
handler403 = "core.views.permission_denied"
handler404 = "core.views.not_found"
handler500 = "core.views.server_error"
