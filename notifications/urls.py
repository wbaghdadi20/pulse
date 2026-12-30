"""The organization's destinations and its delivery log, under /t/<slug>/
(config/urls.py)."""

from django.urls import path

from .views import (
    DeletedDestinationListView,
    DeliveryDetailView,
    DeliveryListView,
    DeliveryRetryView,
    DestinationDetailView,
    DestinationListView,
    DestinationPingView,
    DestinationPreviousSecretView,
    DestinationRestoreView,
    DestinationRotateView,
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
        "destinations/<int:pk>/ping/",
        DestinationPingView.as_view(),
        name="destination-ping",
    ),
    path(
        "destinations/<int:pk>/restore/",
        DestinationRestoreView.as_view(),
        name="destination-restore",
    ),
    path(
        "destinations/<int:pk>/rotate/",
        DestinationRotateView.as_view(),
        name="destination-rotate",
    ),
    path(
        "destinations/<int:pk>/previous-secret/",
        DestinationPreviousSecretView.as_view(),
        name="destination-previous-secret",
    ),
    path("deliveries/", DeliveryListView.as_view(), name="delivery-list"),
    path("deliveries/<int:pk>/", DeliveryDetailView.as_view(), name="delivery-detail"),
    path(
        "deliveries/<int:pk>/retry/",
        DeliveryRetryView.as_view(),
        name="delivery-retry",
    ),
]
