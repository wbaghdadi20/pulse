"""The organization's destinations, under /t/<slug>/ (config/urls.py)."""

from django.urls import path

from .views import (
    DeletedDestinationListView,
    DestinationDetailView,
    DestinationListView,
    DestinationRestoreView,
)

urlpatterns = [
    path("destinations/", DestinationListView.as_view(), name="destination-list"),
    path(
        "destinations/deleted/",
        DeletedDestinationListView.as_view(),
        name="destination-deleted-list",
    ),
    path(
        "destinations/<int:pk>/",
        DestinationDetailView.as_view(),
        name="destination-detail",
    ),
    path(
        "destinations/<int:pk>/restore/",
        DestinationRestoreView.as_view(),
        name="destination-restore",
    ),
]
