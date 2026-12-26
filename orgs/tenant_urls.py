"""The organization's own routes under /t/<slug>/ (config/urls.py)."""

from django.urls import path

from .views import (
    InviteDetailView,
    InviteListView,
    InviteResendView,
    LeaveView,
    MemberDetailView,
    MemberListView,
    OrganizationView,
    OwnershipView,
)

urlpatterns = [
    path("", OrganizationView.as_view(), name="organization"),
    path("invites/", InviteListView.as_view(), name="invite-list"),
    path("invites/<int:pk>/", InviteDetailView.as_view(), name="invite-detail"),
    path("invites/<int:pk>/resend/", InviteResendView.as_view(), name="invite-resend"),
    path("members/", MemberListView.as_view(), name="member-list"),
    path("members/<int:pk>/", MemberDetailView.as_view(), name="member-detail"),
    path("leave", LeaveView.as_view(), name="organization-leave"),
    path("ownership/", OwnershipView.as_view(), name="ownership"),
]
