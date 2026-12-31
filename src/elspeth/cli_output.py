"""Reserve a parsed machine command's stdout for its documents and events."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TextIO

import typer


@dataclass(frozen=True, slots=True)
class MachineDocument:
    stream: TextIO

    def write(self, text: str) -> None:
        typer.echo(text, file=self.stream)


_document: ContextVar[MachineDocument | None] = ContextVar("cli_document", default=None)


def machine_document() -> MachineDocument:
    """Direct calls outside Click use the caller's current stdout."""
    return _document.get() or MachineDocument(sys.stdout)


@contextmanager
def reserve_stdout() -> Iterator[None]:
    """Own stdout for this invocation, including dotenv and exporter setup.

    The CLI owns the process while running. Redirect Python writers before
    they capture a stream and restore both bindings even on Click exits.
    """
    with _document.set(MachineDocument(sys.stdout)), redirect_stdout(sys.stderr):
        yield
