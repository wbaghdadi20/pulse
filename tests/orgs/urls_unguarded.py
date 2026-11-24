"""The tenant URLs and one route that forgets IsMember, for the tenancy test's own
test (tests/orgs/test_every_route.py)."""

from django.urls import path
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from config.urls import urlpatterns as tenant_urlpatterns
from monitors.models import Monitor


class Unguarded(APIView):
    permission_classes = []  # what the tenancy test must catch

    def get(self, request: Request) -> Response:
        return Response(list(Monitor.objects.values_list("name", flat=True)))


urlpatterns = [
    *tenant_urlpatterns,
    path("unguarded/", Unguarded.as_view(), name="unguarded"),
]
