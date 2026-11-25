import uuid
from typing import Any

from django.db import transaction
from django.utils.decorators import method_decorator
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.pagination import DefaultPagination
from core.throttling import AuthRateThrottle, RateLimitThrottle, client_address
from core.views import PublicAPIView

from . import openapi, services
from .authentication import KEYWORD, Access, current_access, current_user
from .permissions import sensitive
from .serializers import (
    AccountEventSerializer,
    CredentialsSerializer,
    PasswordSerializer,
    RefreshSerializer,
    SessionSerializer,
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


# Outside a request's transaction, as /token/refresh: a wrong password's
# login_failed is written although the answer is a 401.
@method_decorator(transaction.non_atomic_requests, name="dispatch")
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


# As /login: a wrong password's reauth_failed is written although the answer is a 403.
@method_decorator(transaction.non_atomic_requests, name="dispatch")
class ReauthView(APIView):
    """/reauth : the password again, for an access token that counts as recent. The
    stricter limit, as /login."""

    throttle_classes = [AuthRateThrottle]

    @openapi.reauth
    def post(self, request: Request) -> Response:
        serializer = PasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reissued = services.reauth(
            current_user(request),
            current_access(request).claims,
            serializer.validated_data["password"],
            address=client_address(request),
        )
        return Response(
            {
                "access_token": reissued.access_token,
                "token_type": KEYWORD,
                "expires_in": reissued.expires_in,
            },
            headers={"Cache-Control": "no-store"},
        )


class LogoutView(APIView):
    """/logout : end the session of the access token sent."""

    @openapi.logout
    def post(self, request: Request) -> Response:
        claims = current_access(request).claims
        services.log_out(
            claims.user_id, claims.session_id, address=client_address(request)
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class LogoutAllView(APIView):
    """/logout/all : end every session of the caller, this one included."""

    permission_classes = sensitive()

    @openapi.logout_all
    def post(self, request: Request) -> Response:
        services.log_out_everywhere(
            current_user(request).pk, address=client_address(request)
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class MySessionsView(APIView):
    """/me/sessions : the caller's open sessions."""

    @openapi.me_sessions_list
    def get(self, request: Request) -> Response:
        current = current_access(request).claims.session_id
        sessions = services.open_sessions(current_user(request).pk)
        return Response(
            SessionSerializer(sessions, many=True, context={"current": current}).data
        )


class MySessionView(APIView):
    """/me/sessions/<id> : one of the caller's sessions."""

    def get_permissions(self) -> list[Any]:
        # Ending another session needs a recent password, checked before the lookup;
        # ending one's own does not. Other methods answer 405 as before.
        access = self.request.auth
        if self.request.method == "DELETE" and (
            not isinstance(access, Access)
            or self.kwargs.get("session_id") != access.claims.session_id
        ):
            return [permission() for permission in sensitive()]
        return list(super().get_permissions())

    @openapi.me_sessions_destroy
    def delete(self, request: Request, session_id: uuid.UUID) -> Response:
        services.end_session(
            current_user(request).pk, session_id, address=client_address(request)
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class MyActivityView(APIView):
    """/me/activity : the caller's account events, newest first."""

    @openapi.me_activity_list
    def get(self, request: Request) -> Response:
        paginator = DefaultPagination()
        events = services.activity(current_user(request).pk)
        page = paginator.paginate_queryset(events, request, view=self)
        return paginator.get_paginated_response(
            AccountEventSerializer(page, many=True).data
        )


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
