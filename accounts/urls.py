from django.urls import path

from .views import (
    LoginCodeView,
    LoginView,
    LogoutAllView,
    LogoutView,
    MyActivityView,
    MyMfaConfirmView,
    MyMfaView,
    MyRecoveryCodesView,
    MySessionsView,
    MySessionView,
    PasswordResetConfirmView,
    PasswordResetView,
    ReauthView,
    RefreshView,
    SignupView,
)

urlpatterns = [
    path("signup", SignupView.as_view(), name="signup"),
    path("login", LoginView.as_view(), name="login"),
    path("login/mfa", LoginCodeView.as_view(), name="login-mfa"),
    path("token/refresh", RefreshView.as_view(), name="token-refresh"),
    path("reauth", ReauthView.as_view(), name="reauth"),
    path("password-reset", PasswordResetView.as_view(), name="password-reset"),
    path(
        "password-reset/confirm",
        PasswordResetConfirmView.as_view(),
        name="password-reset-confirm",
    ),
    path("logout", LogoutView.as_view(), name="logout"),
    path("logout/all", LogoutAllView.as_view(), name="logout-all"),
    path("me/sessions", MySessionsView.as_view(), name="my-sessions"),
    # Not a UUID: 404, as any URL that does not exist.
    path("me/sessions/<uuid:session_id>", MySessionView.as_view(), name="my-session"),
    path("me/activity", MyActivityView.as_view(), name="my-activity"),
    path("me/mfa", MyMfaView.as_view(), name="my-mfa"),
    path("me/mfa/confirm", MyMfaConfirmView.as_view(), name="my-mfa-confirm"),
    path(
        "me/mfa/recovery-codes",
        MyRecoveryCodesView.as_view(),
        name="my-mfa-recovery-codes",
    ),
]
