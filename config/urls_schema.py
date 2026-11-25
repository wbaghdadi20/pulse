"""Only for building the OpenAPI schema (SPECTACULAR_SETTINGS["SERVE_URLCONF"]): the
public routes, and the tenant routes under t/<slug>/ as a client sees them. Requests
are never routed with it: orgs/middleware.py serves the tenant ones per slug."""

from django.urls import include, path

from config import urls_public

urlpatterns = [
    *urls_public.urlpatterns,
    path("t/<str:slug>/", include("config.urls")),
]
