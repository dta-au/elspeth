"""Resource cleanup during journal file opening."""

import errno
import os
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO, TextIO

import pytest

from elspeth.core.landscape.journal import LandscapeJournal


@pytest.mark.parametrize(
    "open_file",
    [
        pytest.param(LandscapeJournal._open_owner_only_append, id="append"),
        pytest.param(LandscapeJournal._open_owner_only_read, id="read"),
        pytest.param(LandscapeJournal._open_owner_only_read_write, id="read-write"),
    ],
)
def test_verification_failure_closes_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_file: Callable[[LandscapeJournal], TextIO | BinaryIO]
) -> None:
    class VerificationStopped(BaseException):
        pass

    failure = VerificationStopped()
    path = tmp_path.resolve() / "journal.jsonl"
    path.touch(mode=0o600)
    journal = LandscapeJournal(str(path), fail_on_error=True)
    opened: list[int] = []
    real_open = os.open

    def track_open(name: Path, flags: int, mode: int = 0o777) -> int:
        fd = real_open(name, flags, mode)
        if name == path:
            opened.append(fd)
        return fd

    def fail_verification(fd: int) -> None:
        assert opened == [fd]
        raise failure

    try:
        with monkeypatch.context() as patch:
            patch.setattr("elspeth.core.landscape.journal.os.open", track_open)
            patch.setattr(LandscapeJournal, "_verify_owner_only_file", staticmethod(fail_verification))
            with pytest.raises(VerificationStopped) as excinfo, open_file(journal):
                pass

        assert excinfo.value is failure
        (fd,) = opened
        with pytest.raises(OSError) as closed:
            os.fstat(fd)
        assert closed.value.errno == errno.EBADF
        opened.clear()
    finally:
        for fd in opened:
            with suppress(OSError):
                os.close(fd)
