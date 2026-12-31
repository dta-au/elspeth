"""Data contracts for incremental graph writes."""

from __future__ import annotations

from typing import Annotated, Final, Literal, Self

from pydantic import Field, field_validator, model_validator

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.web.composer.redaction import NodeOptionSubstringTarget, PromptPartSubstringTarget
from elspeth.web.composer.tools.mutation_responses import (
    PROMPT_UNCHANGED_NOTE,
    FrozenItems,
    MutationPayload,
    MutationResponseContract,
    NodeRepair,
    OutputRepair,
    SourceRepair,
    invalid_receipt,
)

REOPENED_REVIEWS_LISTED_MAX: Final = 32
METADATA_UNCHANGED_MESSAGE: Final = "No field changed: the supplied values match the saved metadata."


class SourceNote(MutationPayload):
    server_owned_metadata_note: str = Field(min_length=1)


class NodeNotes(MutationPayload):
    server_owned_metadata_note: str | None = Field(default=None, min_length=1)
    superseded_review_ids: FrozenItems[str] | None = Field(default=None, min_length=1)
    prompt_unchanged_node_ids: FrozenItems[str] | None = Field(default=None, min_length=1, max_length=1)
    prompt_unchanged_note: str | None = None

    @model_validator(mode="after")
    def _check_notes(self) -> Self:
        if not self.model_fields_set:
            raise invalid_receipt("Omit data when there are no node notes")
        if self.prompt_unchanged_node_ids is None:
            if self.prompt_unchanged_note is not None:
                raise invalid_receipt("The unchanged prompt needs a node ID")
        elif self.prompt_unchanged_note != PROMPT_UNCHANGED_NOTE or self.superseded_review_ids is not None:
            raise invalid_receipt("A preserved prompt requires its advisory and retains its reviews")
        return self


class _RoutingUpdate(MutationPayload):
    id: str
    input: str
    on_success: str | None
    on_error: str | None


class _ReopenedReview(MutationPayload):
    component_id: str
    kind: str
    user_term: str

    @field_validator("kind")
    @classmethod
    def _review_kind(cls, value: str) -> str:
        return InterpretationKind(value).value


class RoutingReceipt(MutationPayload):
    routing_update: _RoutingUpdate
    options_preserved: bool
    reopened_reviews: FrozenItems[_ReopenedReview]
    reopened_review_count: int = Field(ge=0)

    @model_validator(mode="after")
    def _check_routing(self) -> Self:
        if not self.options_preserved:
            raise invalid_receipt("Routing-only writes must preserve options")
        if len(self.reopened_reviews) != min(self.reopened_review_count, REOPENED_REVIEWS_LISTED_MAX):
            raise invalid_receipt("Reopened review list does not match the total")
        return self


class SpliceReceipt(MutationPayload):
    already_applied: bool
    predecessor_id: str
    successor_id: str
    inserted_node_id: str
    derived_connection: str
    replaced_edge_id: str | None = None
    new_edge_id: str | None = None

    @model_validator(mode="after")
    def _check_edges(self) -> Self:
        if (self.replaced_edge_id is None) != (self.new_edge_id is None):
            raise invalid_receipt("Spliced visual edges must be reported together")
        if self.already_applied and self.new_edge_id is not None:
            raise invalid_receipt("A repeated splice creates no edges")
        return self


class MetadataReceipt(MutationPayload):
    changed_fields: FrozenItems[Literal["name", "description"]]
    message: str | None = None

    @model_validator(mode="after")
    def _check_changes(self) -> Self:
        if self.changed_fields not in ((), ("name",), ("description",), ("name", "description")):
            raise invalid_receipt("Changed metadata fields must be unique and in declaration order")
        expected = None if self.changed_fields else METADATA_UNCHANGED_MESSAGE
        if self.message != expected:
            raise invalid_receipt("Metadata message does not match the changes")
        return self


class EditReceipt(MutationPayload):
    target: Annotated[NodeOptionSubstringTarget | PromptPartSubstringTarget, Field(discriminator="kind")]
    changed: bool
    replacement_count: int = Field(gt=0)
    length_chars: int = Field(ge=0)
    size_bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


_NO_DATA = MutationResponseContract()
CLEAR_SOURCE_RESPONSE = _NO_DATA
REMOVE_OUTPUT_RESPONSE = _NO_DATA
UPSERT_EDGE_RESPONSE = _NO_DATA
REMOVE_NODE_RESPONSE = _NO_DATA
REMOVE_EDGE_RESPONSE = _NO_DATA
SET_OUTPUT_RESPONSE = MutationResponseContract(failure=(OutputRepair,))
PATCH_OUTPUT_OPTIONS_RESPONSE = SET_OUTPUT_RESPONSE
SET_SOURCE_RESPONSE = MutationResponseContract(success=(SourceNote,), optional=True, failure=(SourceRepair,))
PATCH_SOURCE_OPTIONS_RESPONSE = SET_SOURCE_RESPONSE
UPSERT_NODE_RESPONSE = MutationResponseContract(success=(NodeNotes, RoutingReceipt), optional=True, failure=(NodeRepair,))
PATCH_NODE_OPTIONS_RESPONSE = MutationResponseContract(success=(NodeNotes,), optional=True, failure=(NodeRepair,))
SPLICE_TRANSFORM_RESPONSE = MutationResponseContract(success=(SpliceReceipt,), failure=(NodeRepair,))
SET_METADATA_RESPONSE = MutationResponseContract(success=(MetadataReceipt,))
CHANGE_SUBSTRING_RESPONSE = MutationResponseContract(success=(EditReceipt,))
