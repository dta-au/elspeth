"""Private, scope-independent argument meaning from the model the handler consumes.

This is neither the received document nor a command to replay. In particular
an omitted non-nullable field may have a None default inside its model.
Values can contain unredacted user material and must stay off public surfaces.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TypedDict, cast

from pydantic import BaseModel, JsonValue

from elspeth.contracts.freeze import freeze_fields
from elspeth.web.composer._response_json import FrozenResponseJSON, encode_response_json
from elspeth.web.composer.authority_hashing import project_composer_authority_payload
from elspeth.web.composer.redaction import (
    GetBlobContentArgumentsModel,
    ReadAttachmentArgumentsModel,
    SetPipelineArgumentsModel,
    SetSourceFromBlobArgumentsModel,
    SetSourceFromBlobsArgumentsModel,
    UpdateBlobArgumentsModel,
)
from elspeth.web.resource_identity import canonical_resource_uuid

type _Path = tuple[str | int, ...]
type _Supplied = JsonValue | BaseModel | Sequence[BaseModel] | Mapping[str, BaseModel]


class AdmittedArgumentsWire(TypedDict):
    values: dict[str, JsonValue]
    supplied_paths: list[list[str | int]]


@dataclass(frozen=True, slots=True)
class AdmittedArguments:
    """Detached effective values and the path of every model field the call supplied."""

    values: Mapping[str, FrozenResponseJSON] = field(repr=False)
    supplied_paths: tuple[_Path, ...]

    def __post_init__(self) -> None:
        freeze_fields(self, "values")

    def to_dict(self) -> AdmittedArgumentsWire:
        """Return a fresh private document for the scoped operation preimage."""
        return {
            "values": {key: encode_response_json(value) for key, value in self.values.items()},
            "supplied_paths": [list(path) for path in self.supplied_paths],
        }


def _supplied_paths(value: _Supplied, prefix: _Path = ()) -> Iterator[_Path]:
    """Name every supplied model field, however deep. A default that was sent differs from one that was not."""
    if isinstance(value, BaseModel):
        for name, item in value:
            if name in value.model_fields_set:
                yield (*prefix, name)
                yield from _supplied_paths(item, (*prefix, name))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _supplied_paths(item, (*prefix, index))
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _supplied_paths(item, (*prefix, key))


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
        if model.sources is not None:
            for name, source in model.sources.items():
                if source.blob_id is not None:
                    values["sources"][name]["blob_id"] = _selector(source.blob_id)
                elif "blob_id" not in source.model_fields_set:
                    del values["sources"][name]["blob_id"]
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
