"""The organization's API keys, under /t/<slug>/ (config/urls.py)."""

from django.urls import path

from .views import ApiKeyDetailView, ApiKeyListView

urlpatterns = [
    path("api-keys/", ApiKeyListView.as_view(), name="api-key-list"),
    path("api-keys/<int:pk>/", ApiKeyDetailView.as_view(), name="api-key-detail"),
]
