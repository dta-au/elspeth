"""Response data from set_pipeline candidate construction and inline settlement."""

from __future__ import annotations

from typing import Self

from pydantic import Field, model_validator

from elspeth.web.composer.tools.blob_mutation_responses import CreatedBlob, ReadyBlob
from elspeth.web.composer.tools.mutation_responses import (
    PROMPT_UNCHANGED_NOTE,
    CredentialRepair,
    FrozenItems,
    MutationPayload,
    MutationResponseContract,
    invalid_receipt,
)


class SetPipelineReceipt(MutationPayload):
    """A plain replacement can omit data. Prompt custody can return an empty object."""

    source_blob: ReadyBlob | None = None
    server_owned_metadata_note: str | None = None
    superseded_review_ids: FrozenItems[str] | None = Field(default=None, min_length=1)
    prompt_unchanged_node_ids: FrozenItems[str] | None = Field(default=None, min_length=1)
    prompt_unchanged_note: str | None = None
    inline_blob: CreatedBlob | None = None

    @model_validator(mode="after")
    def _validate_receipt(self) -> Self:
        if self.source_blob is not None and self.inline_blob is not None:
            raise invalid_receipt("A pipeline cannot report both an existing and a newly created source blob")
        expected_note = PROMPT_UNCHANGED_NOTE if self.prompt_unchanged_node_ids is not None else None
        if self.prompt_unchanged_note != expected_note:
            raise invalid_receipt("Retained prompt IDs and their explanatory note must appear together")
        return self


class SetPipelineRefusal(MutationPayload):
    """The reporting cap omitted further rejected components."""

    components_withheld: int = Field(gt=0)


class SetPipelineCredentialRepair(CredentialRepair):
    """The first component's repair is retained even when later rejections are omitted."""

    components_withheld: int | None = Field(default=None, gt=0)


SET_PIPELINE_RESPONSE = MutationResponseContract(
    success=(SetPipelineReceipt,),
    optional=True,
    failure=(SetPipelineRefusal, SetPipelineCredentialRepair),
)
