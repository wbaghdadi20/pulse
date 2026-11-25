"""A URLconf with two routes the schema cannot describe, for tests/core/test_openapi.py:
a view outside DRF, and a DRF view without extend_schema."""

from django.http import HttpRequest, HttpResponse
from django.urls import path
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView


def plain(request: HttpRequest) -> HttpResponse:
    return HttpResponse("plain")


class BareView(APIView):
    def get(self, request: Request) -> Response:
        return Response({})


urlpatterns = [
    path("plain", plain, name="plain"),
    path("bare", BareView.as_view(), name="bare"),
]
