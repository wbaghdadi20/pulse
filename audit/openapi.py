"""The OpenAPI description of /t/<slug>/audit/."""

from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema

from core import openapi
from orgs.openapi import TENANT_ERRORS, TENANT_PARAMETERS

from .serializers import AuditFilterSerializer, AuditPageSerializer

BEFORE = OpenApiParameter(
    "before",
    {"type": "integer", "minimum": 1},
    description="The page after this entry id, from `next`; none for the newest.",
)

audit_list = extend_schema(
    operation_id="audit_list",
    summary="Read the audit log",
    description=(
        "Who changed what in the organization, newest first. The owner and admins "
        "see every entry, Pulse's own (`system`) included; a member sees what they "
        "did themselves. A filter only narrows that: one that matches nothing the "
        "caller may see answers an empty page. Entries are never changed, and are "
        "deleted once older than the installation keeps them (400 days unless "
        "configured). Pages: `?before=<last id>&limit=`; follow `next` until it is "
        f"null. {openapi.KEY_REFUSED_TEXT}"
    ),
    tags=["audit log"],
    parameters=[
        openapi.response_header(
            "Cache-Control", "`no-store`: no cache keeps the emails.", 200
        ),
        *TENANT_PARAMETERS,
        AuditFilterSerializer,
        BEFORE,
        openapi.limit_parameter("Entries"),
    ],
    responses={
        200: AuditPageSerializer,
        400: openapi.field_errors(
            "A filter is not of its type, `action` is not one Pulse records, `to` is "
            "not later than `from`, or `before` is not an id.",
            unknown_action={"action": ['"monitor.lost" is not a valid choice.']},
            no_offset={"from": ["A time as 2026-12-14T10:00:00Z, with its offset."]},
            empty_window={"to": ["Must be later than `from`."]},
            bad_before={
                "before": ["Must be the id of the last row seen, from `next`."]
            },
        ),
        403: openapi.coded_error(
            "`key_not_allowed`: an API key never does this."
            + openapi.FACTOR_REFUSED_TEXT,
            key_not_allowed=openapi.KEY_NOT_ALLOWED,
            mfa_required=openapi.MFA_REQUIRED,
            mfa_enrollment_required=openapi.MFA_ENROLLMENT_REQUIRED,
        ),
        **TENANT_ERRORS,
    },
    examples=[
        OpenApiExample(
            "A monitor renamed, and a member promoted",
            response_only=True,
            value={
                "next": "https://pulse.example/t/acme/audit/?before=311&limit=2",
                "results": [
                    {
                        "id": 312,
                        "at": "2026-12-14T10:02:11.480213Z",
                        "actor": {"email": "alice@acme.test", "role": "owner"},
                        "action": "member.promoted",
                        "target_type": "member",
                        "target_id": 9,
                        "subject_email": "carol@acme.test",
                        "changes": {"role": {"before": "member", "after": "admin"}},
                        "request_id": "5f0c1d7e9a3b4c62",
                    },
                    {
                        "id": 311,
                        "at": "2026-12-14T09:58:40.102934Z",
                        "actor": {"email": "key:Zk3v9QxT", "role": "admin"},
                        "action": "monitor.updated",
                        "target_type": "monitor",
                        "target_id": 12,
                        "subject_email": "",
                        "changes": {
                            "name": {"before": "Payroll", "after": "Payroll API"}
                        },
                        "request_id": "e1b7a2c94d0f4e38",
                    },
                ],
            },
        )
    ],
)
