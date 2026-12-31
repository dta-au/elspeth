"""Prove that a refusal test actually reached its injected stage."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from unittest.mock import Mock


@contextmanager
def require_stage_entry(stage: str = "the injected stage") -> Iterator[Callable[[], None]]:
    """Mark the fault site inside the patched callable, even for a conditional fault."""
    entered = False

    def mark() -> None:
        nonlocal entered
        entered = True

    try:
        yield mark
    finally:
        assert entered, f"driver did not reach {stage}"


@contextmanager
def require_mock_calls(*stages: Mock) -> Iterator[None]:
    """Check patched stages even when the driver returned without raising."""
    try:
        yield
    finally:
        for stage in stages:
            stage.assert_called()
