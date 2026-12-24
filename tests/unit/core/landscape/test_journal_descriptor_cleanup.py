"""Resource cleanup during journal file opening."""

import _pyio
import errno
import io
import os
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, TextIO

import pytest

from elspeth.core.landscape import journal as journal_module
from elspeth.core.landscape.journal import LandscapeJournal

_JournalOpen = Callable[[LandscapeJournal], TextIO | BinaryIO]
_OpenTarget = str | bytes | os.PathLike[str] | os.PathLike[bytes] | int
_JOURNAL_OPENERS = [
    pytest.param(LandscapeJournal._open_owner_only_append, id="append"),
    pytest.param(LandscapeJournal._open_owner_only_read, id="read"),
    pytest.param(LandscapeJournal._open_owner_only_read_write, id="read-write"),
]


@dataclass
class _DescriptorProbe:
    path: Path
    journal: LandscapeJournal
    opened: list[int] = field(default_factory=list)
    close_calls: list[int] = field(default_factory=list)

    def matches(self, file: _OpenTarget) -> bool:
        if isinstance(file, int):
            return file in self.opened
        return os.fspath(file) == str(self.path)

    def assert_closed_once(self) -> None:
        (fd,) = self.opened
        with pytest.raises(OSError) as closed:
            os.fstat(fd)
        assert closed.value.errno == errno.EBADF
        assert self.close_calls == [fd]


@pytest.fixture
def descriptor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_DescriptorProbe]:
    journal_path = tmp_path.resolve() / "journal.jsonl"
    journal_path.touch(mode=0o600)
    probe = _DescriptorProbe(journal_path, LandscapeJournal(str(journal_path), fail_on_error=True))
    real_open = os.open
    real_close = os.close

    def track_open(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, *args, **kwargs)
        if probe.matches(path):
            probe.opened.append(fd)
        return fd

    def track_close(fd: int) -> None:
        if fd in probe.opened:
            probe.close_calls.append(fd)
        real_close(fd)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", track_open)
            patch.setattr(os, "close", track_close)
            yield probe
    finally:
        for fd in probe.opened:
            if fd not in probe.close_calls:
                with suppress(OSError):
                    real_close(fd)


@pytest.mark.parametrize("open_file", _JOURNAL_OPENERS)
def test_verification_failure_closes_descriptor(
    descriptor: _DescriptorProbe, monkeypatch: pytest.MonkeyPatch, open_file: _JournalOpen
) -> None:
    class VerificationStopped(BaseException):
        pass

    failure = VerificationStopped()

    def fail_verification(fd: int) -> None:
        assert descriptor.opened == [fd]
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(LandscapeJournal, "_verify_owner_only_file", staticmethod(fail_verification))
        with pytest.raises(VerificationStopped) as excinfo, open_file(descriptor.journal):
            pass

    assert excinfo.value is failure
    descriptor.assert_closed_once()


@pytest.mark.parametrize("open_file", _JOURNAL_OPENERS)
def test_stream_validation_failure_precedes_descriptor_open(
    descriptor: _DescriptorProbe, monkeypatch: pytest.MonkeyPatch, open_file: _JournalOpen
) -> None:
    real_open = io.open

    def invalid_mode(file: _OpenTarget, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        return real_open(file, "invalid" if descriptor.matches(file) else mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(journal_module, "open", invalid_mode, raising=False)
        # The integer-descriptor path also reaches io.open through os.fdopen.
        patch.setattr(io, "open", invalid_mode)
        with pytest.raises(ValueError, match="invalid mode"), open_file(descriptor.journal):
            pass

    assert descriptor.opened == []
    assert descriptor.close_calls == []


@pytest.mark.parametrize(
    ("open_file", "wrapper"),
    [
        pytest.param(LandscapeJournal._open_owner_only_append, _pyio.BufferedWriter, id="append"),
        pytest.param(LandscapeJournal._open_owner_only_read, _pyio.BufferedReader, id="read"),
        pytest.param(LandscapeJournal._open_owner_only_read_write, _pyio.BufferedRandom, id="read-write"),
    ],
)
def test_stream_wrapper_failure_closes_descriptor_once(
    descriptor: _DescriptorProbe,
    monkeypatch: pytest.MonkeyPatch,
    open_file: _JournalOpen,
    wrapper: type[_pyio.BufferedWriter] | type[_pyio.BufferedReader] | type[_pyio.BufferedRandom],
) -> None:
    failure = IsADirectoryError("buffered stream construction stopped")
    cause = LookupError("wrapper failure cause")
    failure.__cause__ = cause
    real_open = io.open

    def observable_open(file: _OpenTarget, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if descriptor.matches(file):
            # The stdlib Python implementation exposes the raw close to the os.close spy.
            return _pyio.open(file, mode, *args, **kwargs)
        return real_open(file, mode, *args, **kwargs)

    def fail_after_adoption(raw: _pyio.FileIO, buffer_size: int) -> _pyio.BufferedIOBase:
        if descriptor.matches(raw.fileno()):
            assert raw.closefd
            raise failure
        return wrapper(raw, buffer_size)

    with monkeypatch.context() as patch:
        patch.setattr(journal_module, "open", observable_open, raising=False)
        patch.setattr(io, "open", observable_open)
        patch.setattr(_pyio, wrapper.__name__, fail_after_adoption)
        with pytest.raises(IsADirectoryError) as excinfo, open_file(descriptor.journal):
            pass

    assert excinfo.value is failure
    assert excinfo.value.__cause__ is cause
    descriptor.assert_closed_once()
