from django.urls import path

from .preview_views import MonitorRoutingView
from .route_views import RouteDetailView, RouteListView
from .tag_views import MonitorTagView, TagDetailView, TagListView
from .views import (
    DeletedMonitorListView,
    MonitorAlertListView,
    MonitorBreakdownView,
    MonitorCheckView,
    MonitorContactView,
    MonitorDetailView,
    MonitorIncidentListView,
    MonitorListView,
    MonitorRestoreView,
    MonitorTeamView,
    MonitorUptimeView,
    ReliabilityMonitorListView,
    ReliabilityTeamListView,
    ReliabilityView,
    StatusPageView,
    status_live,
)

urlpatterns = [
    path("status", StatusPageView.as_view(), name="status-page"),
    path("status/live", status_live, name="status-live"),
    path("monitors/", MonitorListView.as_view(), name="monitor-list"),
    path(
        "monitors/deleted/",
        DeletedMonitorListView.as_view(),
        name="monitor-deleted-list",
    ),
    path("monitors/<int:pk>/", MonitorDetailView.as_view(), name="monitor-detail"),
    path(
        "monitors/<int:pk>/restore/",
        MonitorRestoreView.as_view(),
        name="monitor-restore",
    ),
    path("monitors/<int:pk>/team/", MonitorTeamView.as_view(), name="monitor-team"),
    path(
        "monitors/<int:pk>/contact/",
        MonitorContactView.as_view(),
        name="monitor-contact",
    ),
    path(
        "monitors/<int:pk>/tags/<int:tag_id>/",
        MonitorTagView.as_view(),
        name="monitor-tag",
    ),
    path("monitors/<int:pk>/check/", MonitorCheckView.as_view(), name="monitor-check"),
    path(
        "monitors/<int:pk>/uptime/", MonitorUptimeView.as_view(), name="monitor-uptime"
    ),
    path(
        "monitors/<int:pk>/breakdown/",
        MonitorBreakdownView.as_view(),
        name="monitor-breakdown",
    ),
    path(
        "monitors/<int:pk>/incidents/",
        MonitorIncidentListView.as_view(),
        name="monitor-incidents",
    ),
    path(
        "monitors/<int:pk>/alerts/",
        MonitorAlertListView.as_view(),
        name="monitor-alerts",
    ),
    path(
        "monitors/<int:pk>/routing/",
        MonitorRoutingView.as_view(),
        name="monitor-routing",
    ),
    path("routes/", RouteListView.as_view(), name="route-list"),
    path("routes/<int:pk>/", RouteDetailView.as_view(), name="route-detail"),
    path("tags/", TagListView.as_view(), name="tag-list"),
    path("tags/<int:pk>/", TagDetailView.as_view(), name="tag-detail"),
    path("reliability/", ReliabilityView.as_view(), name="reliability"),
    path(
        "reliability/teams/",
        ReliabilityTeamListView.as_view(),
        name="reliability-teams",
    ),
    path(
        "reliability/monitors/",
        ReliabilityMonitorListView.as_view(),
        name="reliability-monitors",
    ),
]
