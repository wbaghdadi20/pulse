"""Destinations and their deliveries are the owner's and the admins': the role's 403 comes before any lookup or
body, and every answer is no-store."""

from functools import cached_property

from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response

from accounts import services as accounts
from accounts.authentication import current_access
from core.pagination import AfterIdPagination, BeforeIdPagination
from orgs.permissions import current_actor
from orgs.policy import Action, Use
from orgs.views import ActionsByMethod

from . import log, openapi, ping, resend, services
from .models import DeliveryStatus
from .places import ORGANIZATION, Place
from .serializers import (
    ConfirmSerializer,
    DeletedDestinationSerializer,
    DeliveryDetailSerializer,
    DeliveryFilterSerializer,
    DeliveryRetriedSerializer,
    DeliverySerializer,
    DestinationChangeSerializer,
    DestinationCreateSerializer,
    DestinationSerializer,
    NewDestinationSerializer,
    RotatedSerializer,
    RotateSerializer,
)

NO_STORE = {"Cache-Control": "no-store"}
MANAGE = Action.MANAGE_DESTINATIONS


class DestinationsView(ActionsByMethod):
    """A route about destinations. One for a person's or a monitor's own names its
    place, and in `actions` what that place asks for."""

    @cached_property
    def place(self) -> Place:
        return ORGANIZATION


class DestinationListView(DestinationsView):
    """/t/<slug>/destinations/ : the organization's destinations, and making one,
    which needs a recent password before the body is read."""

    actions = {"GET": MANAGE, "HEAD": MANAGE, "POST": MANAGE}
    uses = {"POST": Use.CREATE}

    @openapi.destinations_list
    def get(self, request: Request) -> Response:
        paginator = AfterIdPagination()
        page = paginator.paginate_queryset(
            services.list_destinations(place=self.place), request, view=self
        )
        response = paginator.get_paginated_response(
            DestinationSerializer(page, many=True).data
        )
        response["Cache-Control"] = "no-store"
        return response

    @openapi.destinations_create
    def post(self, request: Request) -> Response:
        serializer = DestinationCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        made = services.create_destination(
            current_actor(request), serializer.validated_data, place=self.place
        )
        return Response(
            NewDestinationSerializer(
                made.destination, context={"secret": made.secret}
            ).data,
            status=status.HTTP_201_CREATED,
            headers=NO_STORE,
        )


class DeletedDestinationListView(DestinationsView):
    """/t/<slug>/destinations/deleted/ : the deleted ones that can be restored."""

    actions = {"GET": MANAGE, "HEAD": MANAGE}

    @openapi.destinations_deleted
    def get(self, request: Request) -> Response:
        paginator = AfterIdPagination()
        page = paginator.paginate_queryset(
            services.list_deleted(place=self.place), request, view=self
        )
        response = paginator.get_paginated_response(
            DeletedDestinationSerializer(page, many=True).data
        )
        response["Cache-Control"] = "no-store"
        return response


class DestinationDetailView(DestinationsView):
    """/t/<slug>/destinations/<pk>/ : one destination. Deleting it needs a recent
    password, asked before the lookup as other sensitive deletes do."""

    actions = {"GET": MANAGE, "HEAD": MANAGE, "PATCH": MANAGE, "DELETE": MANAGE}
    uses = {"DELETE": Use.DELETE}

    @openapi.destinations_retrieve
    def get(self, request: Request, pk: int) -> Response:
        destination = services.destination_by_id(pk, place=self.place)
        return Response(DestinationSerializer(destination).data, headers=NO_STORE)

    @openapi.destinations_update
    def patch(self, request: Request, pk: int) -> Response:
        destination = services.destination_by_id(pk, place=self.place)
        serializer = DestinationChangeSerializer(
            data=request.data, context={"type": destination.type}
        )
        serializer.is_valid(raise_exception=True)
        services.change_destination(
            current_actor(request),
            pk,
            serializer.validated_data,
            recent_password=accounts.password_is_recent(current_access(request)),
            confirm=_confirmed(request),
            place=self.place,
        )
        return Response(
            DestinationSerializer(
                services.destination_by_id(pk, place=self.place)
            ).data,
            headers=NO_STORE,
        )

    @openapi.destinations_destroy
    def delete(self, request: Request, pk: int) -> Response:
        services.destination_by_id(pk, place=self.place)
        services.delete_destination(
            current_actor(request), pk, confirm=_confirmed(request), place=self.place
        )
        return Response(status=status.HTTP_204_NO_CONTENT, headers=NO_STORE)


def _confirmed(request: Request) -> bool:
    query = ConfirmSerializer(data=request.query_params)
    query.is_valid(raise_exception=True)
    confirm: bool = query.validated_data["confirm"]
    return confirm


class DestinationPingView(DestinationsView):
    """/t/<slug>/destinations/<pk>/ping/ : send it a test now, in the worker."""

    actions = {"POST": MANAGE}

    @openapi.destinations_ping
    def post(self, request: Request, pk: int) -> Response:
        destination = services.destination_by_id(pk, place=self.place)
        ping.request_ping(current_actor(request), destination, place=self.place)
        return Response(status=status.HTTP_202_ACCEPTED, headers=NO_STORE)


class DestinationRotateView(DestinationsView):
    """/t/<slug>/destinations/<pk>/rotate/ : a webhook's new signing secret. Needs a
    recent password, asked before the lookup."""

    actions = {"POST": MANAGE}
    uses = {"POST": Use.ROTATE}

    @openapi.destinations_rotate
    def post(self, request: Request, pk: int) -> Response:
        services.destination_by_id(pk, place=self.place)
        serializer = RotateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        rotated = services.rotate_secret(
            current_actor(request),
            pk,
            services.RotationMode(serializer.validated_data["mode"]),
            place=self.place,
        )
        return Response(RotatedSerializer(rotated).data, headers=NO_STORE)


class DestinationRestoreView(DestinationsView):
    """/t/<slug>/destinations/<pk>/restore/ : back, as it was when deleted. Needs a
    recent password, asked before the lookup."""

    actions = {"POST": MANAGE}
    uses = {"POST": Use.RESTORE}

    @openapi.destinations_restore
    def post(self, request: Request, pk: int) -> Response:
        restored = services.restore_destination(
            current_actor(request), pk, place=self.place
        )
        return Response(DestinationSerializer(restored).data, headers=NO_STORE)


class DeliveryListView(ActionsByMethod):
    """/t/<slug>/deliveries/ : every delivery, newest first; the role's 403 comes
    before the query string is read."""

    actions = {"GET": MANAGE, "HEAD": MANAGE}

    @openapi.deliveries_list
    def get(self, request: Request) -> Response:
        # From a QueryDict, DRF reads an empty value as none.
        query = DeliveryFilterSerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        paginator = BeforeIdPagination()
        page = paginator.paginate_queryset(
            log.list_deliveries(query.validated_data), request, view=self
        )
        response = paginator.get_paginated_response(
            DeliverySerializer(page, many=True).data
        )
        response["Cache-Control"] = "no-store"
        return response


class DeliveryDetailView(ActionsByMethod):
    """/t/<slug>/deliveries/<pk>/ : one delivery, its attempts and its cycles."""

    actions = {"GET": MANAGE, "HEAD": MANAGE}

    @openapi.deliveries_retrieve
    def get(self, request: Request, pk: int) -> Response:
        delivery = log.delivery_by_id(pk)
        return Response(DeliveryDetailSerializer(delivery).data, headers=NO_STORE)


class DeliveryRetryView(ActionsByMethod):
    """/t/<slug>/deliveries/<pk>/retry/ : send a failed or expired delivery again, in
    the worker."""

    actions = {"POST": MANAGE}

    @openapi.deliveries_retry
    def post(self, request: Request, pk: int) -> Response:
        resend.retry_delivery(current_actor(request), pk)
        return Response(
            DeliveryRetriedSerializer(
                {"id": pk, "status": DeliveryStatus.PENDING}
            ).data,
            status=status.HTTP_202_ACCEPTED,
            headers=NO_STORE,
        )
