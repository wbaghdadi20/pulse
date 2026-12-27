"""The organization's tags, as the API shows and takes them."""

from typing import Any

from rest_framework import serializers

from core.serializers import WholeOnPatch

from .models import TAG_NAME_MAX_LENGTH, Tag

NAME_HELP = (
    "Lowercase letters a to z, digits, `-` and `_`, starting with a letter or a "
    "digit. Unique in the organization."
)


class TagSerializer(serializers.ModelSerializer[Tag]):
    """A label on monitors that alert routes filter on."""

    class Meta:
        model = Tag
        fields = ["id", "name", "created_at"]
        read_only_fields: list[Any] = fields
        extra_kwargs = {"name": {"help_text": NAME_HELP}}


class TagWriteSerializer(WholeOnPatch, serializers.Serializer[Any]):
    """A tag's name."""

    # CharField drops the spaces around it first, a last newline included, which
    # `$` alone would let through.
    name = serializers.RegexField(
        r"^[a-z0-9][a-z0-9_-]*$",
        max_length=TAG_NAME_MAX_LENGTH,
        help_text=f"{NAME_HELP} Spaces before and after it are dropped.",
        error_messages={
            "invalid": "Lowercase letters a to z, digits, - and _ only, starting with "
            "a letter or a digit."
        },
    )


class TagInUseSerializer(serializers.Serializer[Any]):
    """The tag is not deleted: alert routes filter on it."""

    detail = serializers.CharField()
    code = serializers.CharField(help_text="`tag_in_use`.")
    routes = serializers.ListField(
        child=serializers.IntegerField(), help_text="The ids of those routes."
    )


# The keyset page of core.pagination.AfterIdPagination.
class TagPageSerializer(serializers.Serializer[Any]):
    """A page of tags, by id."""

    next = serializers.URLField(allow_null=True)
    results = TagSerializer(many=True)
