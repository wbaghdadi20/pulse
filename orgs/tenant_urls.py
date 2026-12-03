"""The organization's own routes under /t/<slug>/ (config/urls.py)."""

from django.urls import path

from .views import InviteDetailView, InviteListView, OrganizationView

urlpatterns = [
    path("", OrganizationView.as_view(), name="organization"),
    path("invites/", InviteListView.as_view(), name="invite-list"),
    path("invites/<int:pk>/", InviteDetailView.as_view(), name="invite-detail"),
]
