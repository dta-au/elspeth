"""The draft a running turn stands on.

Layer: L3 (application). In a session that asks for no reviews the server
decides a review while the turn runs, and writes that decision as a new session
head. The turn goes on from the head it caused itself, as the writer returned
it. It never reads the newest head: a head that somebody else wrote is not the
turn's own, and the turn then ends as stale.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from uuid import UUID

from elspeth.contracts.composer_state import CompositionNodePayload, CompositionSourcePayload
from elspeth.contracts.hashing import declared_json
from elspeth.web.composer.state import CompositionState, _serialize_composition_node, _serialize_composition_source
from elspeth.web.sessions.converters import state_from_committed_record
from elspeth.web.sessions.protocol import CompositionStateRecord, PendingInterpretationCreationResult, StaleComposeStateError


@dataclass(frozen=True, slots=True)
class HeldDraft:
    """The state a turn works with and the session head that state comes from.

    ``written`` is that head's record where a decision of this turn wrote it.
    """

    state: CompositionState
    state_id: str
    written: CompositionStateRecord | None = None

    def after(self, result: PendingInterpretationCreationResult) -> HeldDraft:
        """Return the draft to go on from after one request for a review.

        A card changes no draft. A decision counts only on the head this turn
        holds. A step or source the turn has changed since that head keeps the
        turn's own version, still undecided: the decision was about the
        version that was saved.
        """
        if result.produced_state is None or result.decided_on is None:
            return self
        if result.decided_on.id != UUID(self.state_id):
            raise StaleComposeStateError("Another writer changed the session head while the turn was running")
        before = state_from_committed_record(result.decided_on)
        decided = state_from_committed_record(result.produced_state)
        # The turn's state in the form it is stored in, so that both compare.
        mine = CompositionState.from_dict(self.state.to_dict())
        return HeldDraft(
            state=replace(
                self.state,
                sources=_with_decisions(mine.sources, before.sources, decided.sources, _serialize_composition_source),
                nodes=tuple(
                    _with_decisions(
                        {node.id: node for node in mine.nodes},
                        {node.id: node for node in before.nodes},
                        {node.id: node for node in decided.nodes},
                        _serialize_composition_node,
                    ).values()
                ),
                version=self.state.version + 1,
            ),
            state_id=str(result.produced_state.id),
            written=result.produced_state,
        )


def _with_decisions[Part](
    mine: Mapping[str, Part],
    before: Mapping[str, Part],
    decided: Mapping[str, Part],
    document: Callable[[Part], CompositionNodePayload | CompositionSourcePayload],
) -> dict[str, Part]:
    """Take the decided form only when the stored document still matches, including declaration order."""
    return {
        name: decided[name]
        if name in decided and name in before and declared_json(document(before[name])) == declared_json(document(part))
        else part
        for name, part in mine.items()
    }
