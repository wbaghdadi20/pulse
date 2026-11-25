from django.urls import path

from .views import (
    LoginView,
    LogoutAllView,
    LogoutView,
    MyActivityView,
    MySessionsView,
    MySessionView,
    ReauthView,
    RefreshView,
    SignupView,
)

urlpatterns = [
    path("signup", SignupView.as_view(), name="signup"),
    path("login", LoginView.as_view(), name="login"),
    path("token/refresh", RefreshView.as_view(), name="token-refresh"),
    path("reauth", ReauthView.as_view(), name="reauth"),
    path("logout", LogoutView.as_view(), name="logout"),
    path("logout/all", LogoutAllView.as_view(), name="logout-all"),
    path("me/sessions", MySessionsView.as_view(), name="my-sessions"),
    # Not a UUID: 404, as any URL that does not exist.
    path("me/sessions/<uuid:session_id>", MySessionView.as_view(), name="my-session"),
    path("me/activity", MyActivityView.as_view(), name="my-activity"),
]
