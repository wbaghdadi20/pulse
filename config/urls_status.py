"""The status page at the address that never changes, by the organization's public id:
the only URLs under /s/ (docs/adr/0033). One URLconf for every organization, unlike
/t/<slug>/'s; the uuid converter takes the lowercase form with hyphens only."""

from django.urls import path

from monitors.views import StatusPageByIdView, status_live

urlpatterns = [
    path(
        "s/<uuid:organization_id>/status",
        StatusPageByIdView.as_view(),
        name="status-page",
    ),
    path("s/<uuid:organization_id>/status/live", status_live, name="status-live"),
]

# JSON, not Django's HTML pages, for errors outside DRF's views (core/views.py).
handler400 = "core.views.bad_request"
handler403 = "core.views.permission_denied"
handler404 = "core.views.not_found"
handler500 = "core.views.server_error"
