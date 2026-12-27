"""The OpenAPI description of /t/<slug>/tags/."""

from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema,
)

from core import openapi
from orgs.limits import Limits
from orgs.openapi import SAME_404, TENANT_ERRORS, TENANT_PARAMETERS

from .errors import TagInUse, TagNameTaken
from .openapi import LEAD_OR_ABOVE, MONITOR_PARAMETERS
from .tag_serializers import (
    TagInUseSerializer,
    TagPageSerializer,
    TagSerializer,
    TagWriteSerializer,
)

TAGS = ["tags"]
MOST = Limits().max_tags
WHO = "Who may: an admin or the owner, or an organization `admin` key."
ROLE_REFUSED = openapi.role_refused(
    "Only an admin or the owner makes, renames and deletes tags. An unknown tag's "
    "404 and an invalid body's 400 come first."
)
ID = OpenApiParameter(
    "id",
    int,
    OpenApiParameter.PATH,
    description="The tag's `id`, from `GET /t/<slug>/tags/`.",
    examples=[OpenApiExample("4", value=4)],
)
AFTER = OpenApiParameter(
    "after",
    {"type": "integer", "minimum": 0},
    description="The page after this tag id: `0`, or none, for the first.",
)
NOT_FOUND = openapi.error(
    f"{SAME_404} Or no tag of this organization has this id.",
    no_organization="Not found.",
    no_tag="Tag 4 not found.",
)
BAD_NAME = openapi.field_errors(
    "`name` is missing, longer than 50 characters, or has a character a tag's name "
    "may not have.",
    capital_or_space={
        "name": [str(TagWriteSerializer().fields["name"].error_messages["invalid"])]
    },
    too_long={"name": ["Ensure this field has no more than 50 characters."]},
)
TAKEN_TEXT = "`name_taken`: another tag of the organization has this name."
TAKEN = {"detail": str(TagNameTaken("payments")), "code": "name_taken"}

PAYMENTS = {"id": 4, "name": "payments", "created_at": "2027-01-11T09:00:00Z"}

tags_list = extend_schema(
    operation_id="tags_list",
    summary="List the tags",
    description=(
        "The organization's tags, oldest first: labels to put on monitors, which "
        "alert routes filter on. Every member and API key may read them. Pages: "
        "`?after=<last id>&limit=`; follow `next` until it is null."
    ),
    tags=TAGS,
    parameters=[*TENANT_PARAMETERS, AFTER, openapi.limit_parameter("Tags")],
    responses={
        200: TagPageSerializer,
        400: openapi.field_errors(
            "`after` is not a number of 0 or more.",
            bad_after={
                "after": ["Must be the id of the last row seen, or 0 to start."]
            },
        ),
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "Two tags",
            response_only=True,
            value={
                "next": None,
                "results": [
                    PAYMENTS,
                    {**PAYMENTS, "id": 5, "name": "staging"},
                ],
            },
        )
    ],
)

tags_create = extend_schema(
    operation_id="tags_create",
    summary="Add a tag",
    description=(
        "A label to put on monitors. "
        f"An organization has at most {MOST} tags by default. {WHO}"
    ),
    tags=TAGS,
    parameters=TENANT_PARAMETERS,
    request=TagWriteSerializer,
    responses={
        201: TagSerializer,
        400: BAD_NAME,
        403: ROLE_REFUSED,
        409: OpenApiResponse(
            PolymorphicProxySerializer(
                component_name="TagNotAdded",
                serializers=[
                    openapi.CodedErrorSerializer,
                    openapi.LimitReachedSerializer,
                ],
                resource_type_field_name=None,
            ),
            f"{TAKEN_TEXT} `limit_reached`: the organization has as many tags as it "
            "may: delete one first.",
            openapi.examples(
                name_taken=TAKEN,
                limit_reached={
                    "detail": f"This organization has reached its limit of {MOST} "
                    "for max_tags.",
                    "code": "limit_reached",
                    "limit": "max_tags",
                    "value": MOST,
                },
            ),
        ),
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample("payments", request_only=True, value={"name": "payments"}),
        OpenApiExample(
            "payments", response_only=True, status_codes=[201], value=PAYMENTS
        ),
    ],
)

tags_update = extend_schema(
    operation_id="tags_partial_update",
    summary="Rename a tag",
    description=(
        f"Monitors keep the tag and routes keep filtering on it, by its new name. {WHO}"
    ),
    tags=TAGS,
    parameters=[*TENANT_PARAMETERS, ID],
    request=TagWriteSerializer,
    responses={
        200: TagSerializer,
        400: BAD_NAME,
        403: ROLE_REFUSED,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
        409: OpenApiResponse(
            openapi.CodedErrorSerializer,
            TAKEN_TEXT,
            openapi.examples(name_taken=TAKEN),
        ),
    },
    examples=[
        OpenApiExample("pay", request_only=True, value={"name": "pay"}),
        OpenApiExample(
            "pay",
            response_only=True,
            status_codes=[200],
            value={**PAYMENTS, "name": "pay"},
        ),
    ],
)

tags_destroy = extend_schema(
    operation_id="tags_destroy",
    summary="Delete a tag",
    description=(
        "Takes it off every monitor. A tag that an alert route filters on is not "
        "deleted, even if the route is off: without the filter, the route would send "
        f"more alerts than somebody chose. Take it off those routes first. {WHO}"
    ),
    tags=TAGS,
    parameters=[*TENANT_PARAMETERS, ID],
    responses={
        204: None,
        403: ROLE_REFUSED,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND,
        409: OpenApiResponse(
            TagInUseSerializer,
            "`tag_in_use`: alert routes filter on it; `routes` has their ids.",
            openapi.examples(
                tag_in_use={
                    "detail": str(TagInUse([12, 13])),
                    "code": "tag_in_use",
                    "routes": [12, 13],
                }
            ),
        ),
    },
)

MOST_ON_ONE = Limits().tags_per_monitor
ON_A_MONITOR = [
    *MONITOR_PARAMETERS,
    OpenApiParameter(
        "tag_id",
        int,
        OpenApiParameter.PATH,
        description="The tag's `id`, from `GET /t/<slug>/tags/`.",
        examples=[OpenApiExample("4", value=4)],
    ),
]
NOT_FOUND_ON_A_MONITOR = openapi.error(
    f"{SAME_404} Or no such monitor in this organization, or no such tag.",
    no_organization="Not found.",
    no_monitor="Monitor 5 not found.",
    no_tag="Tag 4 not found.",
)
MAY_NOT_TAG = openapi.role_refused(
    "Your role may not change the tags of this monitor. A member's 404 of an unknown "
    "monitor or tag comes first."
)
WHO_TAGS = (
    f"Who may: {LEAD_OR_ABOVE} A tag can decide which alert routes match the "
    "monitor, for the incidents that open from then on; being its contact gives no "
    "right to it."
)

monitors_tags_update = extend_schema(
    operation_id="monitors_tags_update",
    summary="Put a tag on a monitor",
    description=(
        "The same again changes nothing. A monitor has at most "
        f"{MOST_ON_ONE} tags by default. {WHO_TAGS}"
    ),
    tags=["monitors"],
    parameters=ON_A_MONITOR,
    request=None,
    responses={
        204: None,
        403: MAY_NOT_TAG,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND_ON_A_MONITOR,
        409: openapi.limit_reached(
            "The monitor has as many tags as it may: take one off first.",
            "tags_per_monitor",
            MOST_ON_ONE,
        ),
    },
)

monitors_tags_destroy = extend_schema(
    operation_id="monitors_tags_destroy",
    summary="Take a tag off a monitor",
    description=f"A tag that is not on it changes nothing. {WHO_TAGS}",
    tags=["monitors"],
    parameters=ON_A_MONITOR,
    responses={
        204: None,
        403: MAY_NOT_TAG,
        **openapi.TENANT_TOKEN_ERRORS,
        404: NOT_FOUND_ON_A_MONITOR,
    },
)
