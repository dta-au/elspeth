"""Installed wheel controls using real dist-info records and synthetic binaries."""

import base64
import csv
import hashlib
import sys
from pathlib import Path

import pytest
from gateway.compiled_notices.inventory import Binary, Wheel, inventory


def _install(root: Path, name: str, files: dict[str, bytes]) -> Path:
    info = root / f"{name}-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Name: {name}\nVersion: 1.0\n", encoding="utf-8")
    record = info / "RECORD"
    with record.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        for path, content in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(content)
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode("ascii").rstrip("=")
            writer.writerow([path, f"sha256={digest}", len(content)])
        writer.writerow([f"{info.name}/METADATA", "", ""])
        writer.writerow([f"{info.name}/RECORD", "", ""])
    return record


def test_native_inventory_reads_magic_and_rust_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "site"
    _install(root, "pure", {"not.so": b"stub\x7fELF"})
    _install(root, "zzz", {"lib.so": b"\x7fELF"})
    compiler = "b" * 40
    registry = b"index.crates.io-0123456789abcdef/zip-2.1.3-beta+abc/src/"
    _install(
        root,
        "Demo._Pkg",
        {
            "lib/a,b.so.1": b"\x7fELF",
            "../bin/tool": b"\x7fELF" + registry * 2 + b"github.com-123456789abc/a_b-1.2.3/src/" + f"/rustc/{compiler}/".encode(),
            "demo/NOTICE.md": b"notice",
            "demo/COPYING.LESSER": b"terms",
            "demo/LICENCE": b"terms",
            "Demo._Pkg-1.0.dist-info/licenses/sub/credits": b"credits",
            "demo/license_helper.py": b"pass",
        },
    )
    monkeypatch.setattr(sys, "path", [str(root)])
    wheels = inventory()
    assert list(wheels) == ["demo-pkg", "zzz"]
    wheel = wheels["demo-pkg"]
    assert list(wheel.elf) == ["../bin/tool", "lib/a,b.so.1"]
    assert wheel == Wheel(
        "1.0",
        ("Demo._Pkg-1.0.dist-info/licenses/sub/credits", "demo/COPYING.LESSER", "demo/LICENCE", "demo/NOTICE.md"),
        {"../bin/tool": Binary(("a_b-1.2.3", "zip-2.1.3-beta+abc"), (compiler,)), "lib/a,b.so.1": Binary((), ())},
    )


@pytest.mark.parametrize("path", ["lib.so.1", "bin/tool"])
def test_missing_native_file_is_not_filtered_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    _install(tmp_path, "demo", {path: b"\x7fELF"})
    (tmp_path / path).unlink()
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    with pytest.raises(FileNotFoundError, match=path):
        inventory()


def test_no_inventory_without_wheel_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(tmp_path, "demo", {"tool": b"\x7fELF"}).unlink()
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    with pytest.raises(ValueError, match="RECORD"):
        inventory()


@pytest.mark.parametrize(("original", "installed"), [(b"", b""), (b"first", b"other")])
def test_installed_notice_must_be_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original: bytes, installed: bytes) -> None:
    _install(tmp_path, "demo", {"tool": b"\x7fELF", "NOTICE": original})
    (tmp_path / "NOTICE").write_bytes(installed)
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    with pytest.raises(ValueError, match="NOTICE"):
        inventory()


def test_canonical_name_collision_cannot_replace_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(tmp_path, "foo_bar", {"a": b"\x7fELF"})
    _install(tmp_path, "Foo.Bar", {"b": b"\x7fELF"})
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    with pytest.raises(ValueError, match="foo-bar"):
        inventory()
