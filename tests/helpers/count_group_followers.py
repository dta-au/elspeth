"""Follower fixtures for the shared batch templates."""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

from elspeth.core.config import TriggerConfig


def at_source_end(template: str) -> str:
    """Make the small fixture's end-of-source flush explicit, including serial buffers."""
    unused_trigger = "    trigger: {{count: 100}}\n"
    assert unused_trigger in template
    return template.replace(unused_trigger, "")


@contextmanager
def allow_count_group_follower() -> Iterator[None]:
    """Keep testing follower work released by a count while input is still arriving.

    Skip only the temporary join restriction. Restore ordinary admission here
    when workers can preserve group order. The real count must still fire.
    """
    with patch.object(TriggerConfig, "groups_by_count", False):
        yield


if __name__ == "__main__":
    from elspeth.cli import app

    with allow_count_group_follower():
        app()
