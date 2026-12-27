"""File descriptor ownership during checks immediately after open."""

import os
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def close_on_error(descriptor: int) -> Iterator[None]:
    """Transfer ownership to the caller only after its checks succeed."""
    try:
        yield
    except BaseException as failure:
        try:
            os.close(descriptor)
        except OSError as close_error:
            failure.add_note(f"Closing the descriptor also failed: {close_error}")
        raise
