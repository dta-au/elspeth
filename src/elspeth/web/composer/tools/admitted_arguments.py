"""Private, scope-independent argument meaning from the model the handler consumes.

This is neither the received document nor a command to replay. In particular
an omitted non-nullable field may have a None default inside its model.
Values can contain unredacted user material and must stay off public surfaces.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import cast

from pydantic import BaseModel, JsonValue

from elspeth.contracts.freeze import freeze_fields
from elspeth.web.composer._response_json import FrozenResponseJSON, encode_response_json
from elspeth.web.composer.authority_hashing import project_composer_authority_payload
from elspeth.web.composer.redaction import (
    GetBlobContentArgumentsModel,
    ReadAttachmentArgumentsModel,
    SetPipelineArgumentsModel,
    SetSourceArgumentsModel,
    SetSourceFromBlobArgumentsModel,
    SetSourceFromBlobsArgumentsModel,
    SpliceTransformArgumentsModel,
    UpdateBlobArgumentsModel,
)
from elspeth.web.resource_identity import canonical_resource_uuid

type _Path = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class AdmittedArguments:
    """Detached effective values and only the supplied paths that affect interpretation."""

    values: Mapping[str, FrozenResponseJSON] = field(repr=False)
    supplied_paths: tuple[_Path, ...]

    def __post_init__(self) -> None:
        freeze_fields(self, "values")

    def to_dict(self) -> dict[str, JsonValue]:
        """Return a fresh private document for the scoped operation preimage."""
        return {"values": encode_response_json(self.values), "supplied_paths": encode_response_json(self.supplied_paths)}


def _supplied_paths(model: BaseModel) -> Iterator[_Path]:
    # These planes import the binding factories during registration.
    from elspeth.web.composer.tools.outputs import _SetOutputArgumentsModel
    from elspeth.web.composer.tools.transforms import _SetMetadataArgumentsModel, _UpsertNodeArgumentsModel

    if isinstance(model, _SetMetadataArgumentsModel):
        for key in sorted(model.patch.model_fields_set):
            yield ("patch", key)
    elif isinstance(model, (SetSourceArgumentsModel, SetSourceFromBlobArgumentsModel, SetSourceFromBlobsArgumentsModel)):
        if "on_validation_failure" in model.model_fields_set:
            yield ("on_validation_failure",)
    elif isinstance(model, _SetOutputArgumentsModel):
        if "on_write_failure" in model.model_fields_set:
            yield ("on_write_failure",)
    elif isinstance(model, SpliceTransformArgumentsModel):
        if "on_error" in model.node.model_fields_set:
            yield ("node", "on_error")
    elif isinstance(model, _UpsertNodeArgumentsModel):
        if model.routing_only:
            # Supplying even a default-valued non-routing option rejects this edit.
            keys = model.model_fields_set - {"id", "node_type", "input", "routing_only"}
        else:
            keys = set()
            if model.node_type in ("transform", "aggregation", "collector"):
                keys.update({"plugin", "options"})
            if model.node_type in ("transform", "aggregation", "gate"):
                keys.add("on_error")
            keys.intersection_update(model.model_fields_set)
        for key in sorted(keys):
            yield (key,)
        if model.trigger is not None:
            for key in sorted(model.trigger.model_fields_set):
                yield ("trigger", key)
    elif isinstance(model, SetPipelineArgumentsModel):
        # Pipeline sources and outputs require an explicit route in the model.
        # Nodes conditionally require a route and outputs distinguish omitted
        # options from an explicit empty object for the repair response.
        for index, node in enumerate(model.nodes):
            if node.node_type in ("transform", "aggregation") and "on_error" in node.model_fields_set:
                yield ("nodes", index, "on_error")
        for index, output in enumerate(model.outputs):
            if "options" in output.model_fields_set:
                yield ("outputs", index, "options")


def _selector(value: str) -> str:
    """Keep invalid spellings distinct for the handler's domain refusal."""
    canonical = canonical_resource_uuid(value)
    return value if canonical is None else canonical


def project_admitted_arguments(model: BaseModel) -> AdmittedArguments:
    """Project the admitted model without revalidating, executing or serializing the call."""
    from elspeth.web.composer.tools.blobs import BlobIdArgumentsModel, WireBlobInlineRefArgumentsModel
    from elspeth.web.composer.tools.sources import InspectSourceArgumentsModel
    from elspeth.web.composer.tools.transforms import _UpsertNodeArgumentsModel

    # Keep defaults and open option maps (including merge-patch nulls). Do
    # not encode JSON here, ahead of the dispatcher's policy checks.
    values = model.model_dump(mode="python", by_alias=True)
    if isinstance(model, SetPipelineArgumentsModel):
        if model.source is not None and model.source.blob_id is not None:
            values["source"]["blob_id"] = _selector(model.source.blob_id)
        values = project_composer_authority_payload(values)
    elif isinstance(model, _UpsertNodeArgumentsModel) and type(model.branches) is dict:
        # Apply exactly the pipeline's structural branch ordering to one node.
        projected = project_composer_authority_payload({"nodes": [values]})
        values = cast(list[dict[str, JsonValue]], projected["nodes"])[0]
    elif isinstance(model, SetSourceFromBlobsArgumentsModel):
        values["blob_ids"] = [_selector(item) for item in model.blob_ids]
    elif isinstance(
        model,
        (
            BlobIdArgumentsModel,
            GetBlobContentArgumentsModel,
            ReadAttachmentArgumentsModel,
            UpdateBlobArgumentsModel,
            WireBlobInlineRefArgumentsModel,
            InspectSourceArgumentsModel,
            SetSourceFromBlobArgumentsModel,
        ),
    ):
        values["blob_id"] = _selector(model.blob_id)
    return AdmittedArguments(values, tuple(_supplied_paths(model)))
