"""The organization's own routes under /t/<slug>/ (config/urls.py)."""

from django.urls import path

from .views import OrganizationView

urlpatterns = [
    path("", OrganizationView.as_view(), name="organization"),
]
