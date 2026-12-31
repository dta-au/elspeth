"""Payload directory inquiries distinguish an absent entry from an unavailable disk."""

import errno
from pathlib import Path

import pytest

from elspeth.core.payload_store import FilesystemPayloadStore
from tests.helpers.storage_queries import fail_stat_once

_DATA = b"a,b\n1,2\n"


@pytest.mark.parametrize("operation", ["exists", "retrieve", "retrieve_bounded", "store", "prefix_create", "root"])
def test_payload_directory_io_error_preserves_bytes_and_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    store = FilesystemPayloadStore(tmp_path / "payload")
    digest = store.store(_DATA)
    assert store.exists(digest) and store.retrieve(digest) == _DATA
    assert not store.exists("0" * 64)
    payload = store._path_for_hash(digest)
    inode = payload.stat().st_ino
    target = store.base_path if operation == "root" else payload.parent
    target.chmod(0o750)
    calls = {
        "exists": lambda: store.exists(digest),
        "retrieve": lambda: store.retrieve(digest),
        "retrieve_bounded": lambda: store.retrieve_bounded(digest, max_bytes=100),
        "store": lambda: store.store(_DATA),
        "prefix_create": lambda: store.store(_DATA),
        "root": lambda: FilesystemPayloadStore(target),
    }
    with monkeypatch.context() as patch:
        if operation == "prefix_create":
            payload.unlink()
            open_parent = store._open_payload_parent
            hits: list[Path] = []

            def intercept(directory: Path, *, create: bool) -> int | None:
                if not create:
                    return open_parent(directory, create=False)
                with monkeypatch.context() as query:
                    injected = fail_stat_once(query, directory, include_lstat=False)
                    try:
                        return open_parent(directory, create=True)
                    finally:
                        hits.extend(injected)

            patch.setattr(store, "_open_payload_parent", intercept)
        else:
            hits = fail_stat_once(patch, target, include_lstat=False)
        with pytest.raises(OSError) as caught:
            calls[operation]()
    assert hits == [target]
    assert caught.value.errno == errno.EIO and caught.value.filename == str(target)
    assert target.stat().st_mode & 0o777 == 0o750
    if operation == "prefix_create":
        assert not payload.exists()
    else:
        assert store.retrieve(digest) == _DATA and payload.stat().st_ino == inode


@pytest.mark.parametrize("root", [True, False], ids=["root", "prefix"])
def test_payload_directory_created_by_another_writer_keeps_its_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: bool) -> None:
    base = tmp_path / "payload"
    mkdir = Path.mkdir
    created: list[Path] = []

    def race(path, *args, **kwargs):
        if not created and (path == base if root else path.parent == base):
            mkdir(path)
            path.chmod(0o750)
            created.append(path)
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", race)
    store = FilesystemPayloadStore(base)
    digest = store.store(_DATA)
    assert created == [base if root else store._path_for_hash(digest).parent]
    assert created[0].stat().st_mode & 0o777 == 0o750
    assert store.retrieve(digest) == _DATA
