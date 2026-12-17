from django.urls import path

from .views import AcceptInviteView, MyOrganizationsView, RestoreOrganizationView

urlpatterns = [
    path("me/organizations", MyOrganizationsView.as_view(), name="my-organizations"),
    path(
        "me/organizations/<str:slug>/restore",
        RestoreOrganizationView.as_view(),
        name="organization-restore",
    ),
    # Not under /t/<slug>/: the person is not a member there yet.
    path("invites/accept", AcceptInviteView.as_view(), name="invite-accept"),
]
