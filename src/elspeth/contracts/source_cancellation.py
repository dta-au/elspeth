"""Cooperative cancellation reported by a source during an admitted advance."""


class SourceShutdownRequested(Exception):
    """A source stopped its current read in response to cooperative shutdown."""
