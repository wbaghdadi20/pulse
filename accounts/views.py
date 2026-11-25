from django.db import transaction
from django.utils.decorators import method_decorator
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response

from core.throttling import AuthRateThrottle, RateLimitThrottle, client_address
from core.views import PublicAPIView

from . import openapi, services
from .authentication import KEYWORD
from .serializers import (
    CredentialsSerializer,
    RefreshSerializer,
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


# Never inside a request's transaction: a reuse's revocation commits although the
# answer is a 401, which ATOMIC_REQUESTS would roll back.
@method_decorator(transaction.non_atomic_requests, name="dispatch")
class RefreshView(PublicAPIView):
    """No access token: the refresh token is the credential. The general limit."""

    throttle_classes = [RateLimitThrottle]

    @openapi.token_refresh
    def post(self, request: Request) -> Response:
        serializer = RefreshSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        issued = services.refresh(
            **serializer.validated_data, address=client_address(request)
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
