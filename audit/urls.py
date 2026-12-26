"""An organization's audit log, under /t/<slug>/ (config/urls.py)."""

from django.urls import path

from .views import AuditListView

urlpatterns = [path("audit/", AuditListView.as_view(), name="audit-list")]
