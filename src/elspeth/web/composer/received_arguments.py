"""Hold the arguments that a caller hands to a tool dispatcher.

The dispatcher admits them: it checks the closed schema and builds the tool's
argument model. Until then only the type can say where they come from.

- :class:`ReceivedToolArguments`: nothing about them has been checked yet.
- :class:`ReviewedPipelineArguments`: a ``set_pipeline`` draft whose review
  rows this server wrote or accepted before.

Both are dispatched through the same schema and model. This module is a leaf,
so that the tool declarations can name these types.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, cast, final

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw, freeze_fields

if TYPE_CHECKING:
    from elspeth.web.composer.state import CompositionState
    from elspeth.web.composer.tools.sessions import SetPipelineCandidate
    from elspeth.web.sessions.protocol import AuthoritativePipelineProposal

_SEAL: Final = object()


@final
@dataclass(frozen=True, slots=True)
class ReceivedToolArguments:
    """Arguments handed to a dispatcher and not admitted yet, held frozen."""

    value: Mapping[str, Any] = field(repr=False)

    def __post_init__(self) -> None:
        freeze_fields(self, "value")

    def to_wire(self) -> dict[str, Any]:
        """Return a fresh plain copy in the authored key order."""
        return cast(dict[str, Any], deep_thaw(self.value))


@final
@dataclass(frozen=True, slots=True, init=False)
class ReviewedPipelineArguments:
    """A ``set_pipeline`` draft that holds this server's own review rows.

    The review rows of a received draft are checked as authored input. The
    rows of this type passed that check when the draft was accepted, so the
    dispatcher reads them as the server's own. Only the two named
    constructors make it, and each one takes the evidence of that acceptance.
    """

    value: Mapping[str, Any] = field(repr=False)

    def __init__(self, seal: object, value: Mapping[str, Any]) -> None:
        if seal is not _SEAL:
            raise AuditIntegrityError("Reviewed pipeline arguments are made by the named constructors of their type")
        object.__setattr__(self, "value", value)
        self.__post_init__()

    def __post_init__(self) -> None:
        freeze_fields(self, "value")

    @classmethod
    def of_accepted_candidate(cls, arguments: Mapping[str, Any], candidate: SetPipelineCandidate) -> ReviewedPipelineArguments:
        """Take a draft with its canonical review rows, after ``candidate`` was built from the authored rows."""
        if not candidate.acceptable:
            raise AuditIntegrityError("Reviewed pipeline arguments require an accepted candidate")
        return cls(_SEAL, arguments)

    @classmethod
    def of_stored_proposal(
        cls, authority: AuthoritativePipelineProposal, *, restored: CompositionState | None
    ) -> ReviewedPipelineArguments:
        """Take the pipeline of a stored ``set_pipeline`` proposal.

        ``restored`` is the state that the caller restored from this same
        proposal. It is given exactly when the proposal stores a whole state.
        """
        from elspeth.web.composer.pipeline_proposal import (
            is_owned_composition_state_authority,
            owned_composition_state_execution_arguments_from_restored,
        )

        if authority.row.tool_name != "set_pipeline":
            raise AuditIntegrityError("Reviewed pipeline arguments require a stored set_pipeline proposal")
        pipeline = authority.proposal.pipeline
        if is_owned_composition_state_authority(pipeline) is not (restored is not None):
            raise AuditIntegrityError("Reviewed pipeline arguments and the restored state are not of one proposal")
        if restored is None:
            return cls(_SEAL, pipeline)
        return cls(_SEAL, owned_composition_state_execution_arguments_from_restored(restored))

    def to_wire(self) -> dict[str, Any]:
        """Return a fresh plain copy in the authored key order."""
        return cast(dict[str, Any], deep_thaw(self.value))


type DispatchableArguments = ReceivedToolArguments | ReviewedPipelineArguments
