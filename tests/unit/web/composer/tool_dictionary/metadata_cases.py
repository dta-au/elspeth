"""What each metadata case has to do. The expectations are written here by hand and never read from a result."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.web.composer.state import PipelineMetadata

NAME = "set_metadata"
NOTHING_CHANGED = "No field changed: the supplied values match the saved metadata."


@dataclass(frozen=True, slots=True)
class Edit:
    """The fields that a call supplies. None means that the call does not speak of the field."""

    name: str | None = None
    description: str | None = None

    def applied(self, before: PipelineMetadata) -> PipelineMetadata:
        return PipelineMetadata(
            name=before.name if self.name is None else self.name,
            description=before.description if self.description is None else self.description,
        )

    def receipt(self, before: PipelineMetadata) -> dict[str, object]:
        after = self.applied(before)
        changed = [field for field, old, new in _fields(before, after) if old != new]
        return {"changed_fields": changed} if changed else {"changed_fields": [], "message": NOTHING_CHANGED}

    @property
    def supplied(self) -> tuple[str, ...]:
        return tuple(field for field, value in (("name", self.name), ("description", self.description)) if value is not None)


def _fields(before: PipelineMetadata, after: PipelineMetadata) -> tuple[tuple[str, str, str], ...]:
    return ("name", before.name, after.name), ("description", before.description, after.description)


@dataclass(frozen=True, slots=True)
class Refused:
    """One refusal: where the arguments are wrong, and the code that the caller can act on."""

    loc: tuple[str, ...]
    violation: SchemaViolationCode
    message: str
    code: str = "schema_validation"
    error: str = "Tool 'set_metadata' arguments do not match the declared schema."
    category: ToolArgumentErrorCategory = ToolArgumentErrorCategory.SCHEMA_SHAPE
    repair: str | None = None

    @property
    def schema_violation(self) -> SchemaViolation:
        return SchemaViolation(self.loc, self.violation, remove_root_extras=self.repair is not None)

    def body(self) -> dict[str, object]:
        body: dict[str, object] = {
            "success": False,
            "error_code": self.code,
            "error": self.error,
            "validation_errors": [{"loc": list(self.loc), "msg": self.message, "type": self.violation.value}],
        }
        if self.repair is not None:
            body["repair_instruction"] = self.repair
        return body


_TYPE = (SchemaViolationCode.INVALID_TYPE, "Value has invalid type")
_UNEXPECTED = (SchemaViolationCode.UNEXPECTED, "Unexpected value")

EDITS: Mapping[str, Edit] = MappingProxyType(
    {
        "rename": Edit(name="Dispatch"),
        "repeat": Edit(name="Dispatch"),
        "describe": Edit(description="Late orders"),
        "clear": Edit(description=""),
        "empty": Edit(),
    }
)
# The strict wire asks for every field. A call that leaves one out runs like a call with null, and the record notes it.
UNCONFORMING: Mapping[str, Edit] = MappingProxyType(
    {"field-left-out": Edit(name="Dispatch"), "name-left-out": Edit(description="Late orders")}
)
REFUSALS: Mapping[str, Refused] = MappingProxyType(
    {
        "extra": Refused((), *_UNEXPECTED, repair="Remove unsupported root properties. Allowed properties: patch."),
        "array": Refused((), *_TYPE),
        "no-patch": Refused(("patch",), SchemaViolationCode.MISSING, "Required value is missing"),
        "patch-text": Refused(("patch",), *_TYPE),
        "patch-extra": Refused(("patch",), *_UNEXPECTED),
        "number-name": Refused(("patch", "name"), *_TYPE),
        "number-description": Refused(("patch", "description"), *_TYPE),
        "null-name": Refused(("patch", "name"), *_TYPE),
        "null-description": Refused(("patch", "description"), *_TYPE),
        "blank-name": Refused(
            ("patch", "name"),
            SchemaViolationCode.INVALID_VALUE,
            "Value is invalid",
            code="invalid_metadata_name",
            error="Tool 'set_metadata' requires a nonblank patch.name.",
            category=ToolArgumentErrorCategory.MODEL_VALIDATION,
        ),
    }
)
