from django.urls import path

from .views import (
    TeamDetailView,
    TeamListView,
    TeamMemberDetailView,
    TeamMemberListView,
)

urlpatterns = [
    path("teams/", TeamListView.as_view(), name="team-list"),
    path("teams/<int:pk>/", TeamDetailView.as_view(), name="team-detail"),
    path(
        "teams/<int:pk>/members/",
        TeamMemberListView.as_view(),
        name="team-member-list",
    ),
    path(
        "teams/<int:pk>/members/<int:membership_id>/",
        TeamMemberDetailView.as_view(),
        name="team-member-detail",
    ),
]
