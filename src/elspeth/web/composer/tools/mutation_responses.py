"""Declaration-selected admission of mutation data before disclosure or audit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, ClassVar, Final, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from elspeth.contracts.errors import FrameworkBugError
from elspeth.web.composer._state_json import project_composition_json_object

if TYPE_CHECKING:
    from elspeth.web.composer.tools._common import ToolResultData

PROMPT_UNCHANGED_NOTE: Final = (
    "Each node in prompt_unchanged_node_ids was sent its existing prompt text: its prompt, term definitions and "
    "approvals are unchanged. To replace it, send different text with prompt_template_parts: null."
)


def invalid_receipt(detail: str) -> PydanticCustomError:
    """Reject just this variant. Only the contract can reject all variants as a producer bug."""
    return PydanticCustomError("mutation_receipt", detail)


def _items(value: JsonValue) -> tuple[JsonValue, ...]:
    if type(value) is not list:
        raise invalid_receipt("Expected an array in mutation data")
    return tuple(value)


type FrozenItems[T] = Annotated[tuple[T, ...], BeforeValidator(_items)]


class MutationPayload(BaseModel):
    """Omitted optional fields and required nullable fields are distinct on the wire."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    @model_validator(mode="after")
    def _check_presence(self) -> Self:
        for key, value in self:
            if key in self.model_fields_set and value is None and not type(self).model_fields[key].is_required():
                raise invalid_receipt("Omit absent mutation fields")
        return self


@dataclass(frozen=True, slots=True)
class MutationResponseContract:
    """Select the handler's data shape by outcome, independently of graph validity."""

    success: tuple[type[MutationPayload], ...] = ()
    optional: bool = False
    failure: tuple[type[MutationPayload], ...] = ()

    def admit(self, *, success: bool, data: ToolResultData | None) -> MutationPayload | None:
        variants = self.success if success else self.failure
        if data is None:
            if success and variants and not self.optional:
                raise FrameworkBugError("Missing mutation response data")
            return None
        # Validate the actual wire values. Permissive thawing would turn an
        # unordered set into an array, and a nested model could pass through
        # Pydantic unchanged despite being absent from the JSON vocabulary.
        try:
            payload = project_composition_json_object(data, "Mutation response")
        except ValueError as exc:
            raise FrameworkBugError("Invalid mutation response data") from exc
        for model in variants:
            try:
                return model.model_validate(payload)
            except ValidationError:
                continue
        raise FrameworkBugError("Invalid mutation response data")


type ComponentKind = Literal["source", "node", "output"]


class _Component(MutationPayload):
    component_id: str
    component_type: ComponentKind
    fields: FrozenItems[str] = Field(min_length=1)


class _Placeholder(MutationPayload):
    secret_ref: Literal["<NAME>"]


class _InlineRepair(MutationPayload):
    instruction: str
    example_options: dict[str, _Placeholder]


class _PostHocRepair(MutationPayload):
    instruction: str
    tool_sequence: FrozenItems[str]


class _Repair(MutationPayload):
    inline_form: _InlineRepair
    post_hoc_form: _PostHocRepair


class CredentialRepair(MutationPayload):
    """The shared single-component repair, checked against its attributed fields."""

    expected_kind: ClassVar[ComponentKind | None] = None
    credential_fields: FrozenItems[str]
    components: FrozenItems[_Component] = Field(min_length=1, max_length=1)
    repair: _Repair

    @model_validator(mode="after")
    def _check_component(self) -> Self:
        (component,) = self.components
        if self.expected_kind is not None and component.component_type != self.expected_kind:
            raise invalid_receipt("Repair belongs to another component type")
        if len(set(component.fields)) != len(component.fields):
            raise invalid_receipt("Duplicate repair field")
        if self.credential_fields != tuple(f"{component.component_id}:{field}" for field in component.fields):
            raise invalid_receipt("Repair labels differ from the component fields")
        if set(self.repair.inline_form.example_options) != set(component.fields):
            raise invalid_receipt("Repair options differ from the component fields")
        if self.repair.post_hoc_form.tool_sequence != ("list_secret_refs", "validate_secret_ref", "wire_secret_ref"):
            raise invalid_receipt("Unexpected repair instructions")
        return self


class SourceRepair(CredentialRepair):
    expected_kind = "source"


class NodeRepair(CredentialRepair):
    expected_kind = "node"


class OutputRepair(CredentialRepair):
    expected_kind = "output"
