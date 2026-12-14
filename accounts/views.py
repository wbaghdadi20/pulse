import uuid
from typing import Any

from django.db import transaction
from django.utils.decorators import method_decorator
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.pagination import DefaultPagination
from core.throttling import (
    AuthRateThrottle,
    PasswordResetThrottle,
    RateLimitThrottle,
    client_address,
)
from core.views import PublicAPIView

from . import openapi, password_reset, services
from .authentication import KEYWORD, Access, current_access, current_user
from .permissions import sensitive
from .serializers import (
    AccountEventSerializer,
    InviteSignupSerializer,
    LoginSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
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
        if isinstance(request.data, dict) and "invite_token" in request.data:
            by_invite = InviteSignupSerializer(data=request.data)
            by_invite.is_valid(raise_exception=True)
            membership = services.signup_by_invite(**by_invite.validated_data)
        else:
            services.require_open_signup()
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
        serializer = LoginSerializer(data=request.data)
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
    """/reauth : the password again, for an access token that counts as recent."""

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


class WhileMailIsOn(PublicAPIView):
    """A route whose POST exists only while Pulse sends mail: 404 before anything
    else, its throttle included."""

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if request.method == "POST":
            password_reset.require_on()
        super().initial(request, *args, **kwargs)


# Outside a request's transaction: its counts are in Redis and it writes nothing.
@method_decorator(transaction.non_atomic_requests, name="dispatch")
class PasswordResetView(WhileMailIsOn):
    """/password-reset : mail a reset link to an account's address."""

    @openapi.password_reset
    def post(self, request: Request) -> Response:
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        password_reset.ask(serializer.validated_data["email"], client_address(request))
        return Response(
            {"detail": "If an account exists, a mail was sent."},
            status=status.HTTP_202_ACCEPTED,
        )


class PasswordResetConfirmView(WhileMailIsOn):
    """/password-reset/confirm : a new password with a reset link's token."""

    throttle_classes = [PasswordResetThrottle]

    @openapi.password_reset_confirm
    def post(self, request: Request) -> Response:
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data["token"]
        password = serializer.validated_data["password"]
        password_reset.confirm(token, password, client_address(request))
        return Response(status=status.HTTP_204_NO_CONTENT)


class LogoutView(APIView):
    """/logout : end the session of the access token sent."""

    @openapi.logout
    def post(self, request: Request) -> Response:
        services.log_out(
            current_user(request).pk,
            current_access(request).claims.session_id,
            address=client_address(request),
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
            SessionSerializer(sessions, many=True, context={"current": current}).data,
            headers={"Cache-Control": "no-store"},
        )


class MySessionView(APIView):
    """/me/sessions/<id> : one of the caller's sessions."""

    def get_permissions(self) -> list[Any]:
        # Other methods answer 405 as before.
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
        response = paginator.get_paginated_response(
            AccountEventSerializer(page, many=True).data
        )
        response["Cache-Control"] = "no-store"
        return response


def tokens_answer(issued: services.Issued) -> Response:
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
