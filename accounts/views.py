from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response

from core.throttling import AuthRateThrottle, client_address
from core.views import PublicAPIView

from . import openapi, services
from .authentication import KEYWORD
from .serializers import (
    CredentialsSerializer,
    SignedUpSerializer,
    SignupSerializer,
)


class SignupView(PublicAPIView):
    throttle_classes = [AuthRateThrottle]

    @openapi.signup
    def post(self, request: Request) -> Response:
        serializer = SignupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        membership = services.signup(**serializer.validated_data)
        return Response(
            SignedUpSerializer(membership).data, status=status.HTTP_201_CREATED
        )


class LoginView(PublicAPIView):
    throttle_classes = [AuthRateThrottle]

    @openapi.login
    def post(self, request: Request) -> Response:
        serializer = CredentialsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        issued = services.login(
            **serializer.validated_data,
            label=request.headers.get("User-Agent", ""),
            address=client_address(request),
        )
        return tokens_answer(issued)


def tokens_answer(issued: services.Issued) -> Response:
    # no-store: no cache along the way keeps the tokens, as OAuth's token endpoint.
    return Response(
        {
            "access_token": issued.access_token,
            "token_type": KEYWORD,
            "expires_in": issued.expires_in,
            "refresh_token": issued.refresh_token,
            "refresh_expires_in": issued.refresh_expires_in,
        },
        headers={"Cache-Control": "no-store"},
    )
