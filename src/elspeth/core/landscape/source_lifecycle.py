"""One definition of which sources of a run have not been read to their end.

A run can be continued only when every source reached a complete lifecycle
state, because a resume never opens a source again. Three places ask this
and must give one answer: the resume gate, the sweep that abandons the
tokens of a run nobody can continue, and a leader deciding whether its run
may be left for a successor. All three call :func:`incomplete_sources`.
"""

from __future__ import annotations

from collections.abc import Mapping

from elspeth.core.landscape.schema import SOURCE_COMPLETE_LIFECYCLE_STATES


def incomplete_sources[SourceKey](lifecycle_by_source: Mapping[SourceKey, str]) -> dict[SourceKey, str]:
    """The sources whose lifecycle state does not say that all of their rows were read, with that state.

    Pure: the caller supplies the states, read from the audit record or kept
    in memory. A run with no source at all has no incomplete source here;
    each caller decides for itself what a run without sources means.
    """
    return {source: state for source, state in lifecycle_by_source.items() if state not in SOURCE_COMPLETE_LIFECYCLE_STATES}
