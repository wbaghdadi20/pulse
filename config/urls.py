"""Tenant URLs: the middleware serves these under /t/<slug>/, in that organization's
schema. The rest, about the person or the process, are in config/urls_public.py."""

from django.urls import include, path

urlpatterns = [
    path("", include("orgs.tenant_urls")),
    path("", include("monitors.urls")),
    path("", include("teams.urls")),
    path("", include("apikeys.urls")),
    path("", include("notifications.urls")),
    path("", include("audit.urls")),
]

# JSON, not Django's HTML pages, for errors outside DRF's views (core/views.py).
handler400 = "core.views.bad_request"
handler403 = "core.views.permission_denied"
handler404 = "core.views.not_found"
handler500 = "core.views.server_error"
