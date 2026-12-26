"""How a source says that it stopped before the end of its input."""

from dataclasses import dataclass


class SourceNotReadToEndError(Exception):
    """A source gave up before the end of its input; the rows it gave are good.

    A source raises this after its last row, in place of ending its iteration.
    First it records the refusal with ``ctx.record_validation_error``: that
    record, the last one of the source, is where the reason is stored. The
    engine ends the source there, writes the rows it has, and does not call the
    run completed.

    ``reason`` names the place and the cause, and no value from the input.
    """

    def __init__(self, reason: str) -> None:
        if not reason.strip():
            raise ValueError("SourceNotReadToEndError requires a reason")
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SourceCutShort:
    """One source of a run that was not read to its end, and why."""

    source_name: str
    reason: str

    def __post_init__(self) -> None:
        if not self.source_name or not self.reason:
            raise ValueError("SourceCutShort requires a source name and a reason")

    @property
    def sentence(self) -> str:
        """The one sentence for the closing line, the run page and the stored error."""
        return (
            f"source '{self.source_name}' was not read to its end: {self.reason.rstrip('.')}. Reading stopped there; the rest was not read."
        )
