"""Offline controls for the developer-side registry collector."""

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from scripts.cicd.native_notices.rust import CrateNotice, collect_crate

_INDEX = "https://index.crates.io/on/ig/onig_sys"
_URL = "https://static.crates.io/crates/onig_sys/onig_sys-69.9.1.crate"
_ID = ("onig_sys", "69.9.1")
_PACKAGE = b'[package]\nname = "onig_sys"\nversion = "69.9.1"\n'
_METADATA = _PACKAGE + b'license = "MIT"\nauthors = ["A", "B"]\n'


def _offline(url: str) -> bytes:
    pytest.fail(f"Unexpected network request to {url}")


def _archive(files: dict[str, bytes], *, manifest: bytes = _METADATA) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for path, data in {"Cargo.toml": manifest, **files}.items():
            member = tarfile.TarInfo(f"onig_sys-69.9.1/{path}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


def _row(digest: str, *, version: str = "69.9.1") -> bytes:
    return json.dumps({"name": "onig_sys", "vers": version, "cksum": digest}).encode() + b"\n"


def _pinned(data: bytes) -> CrateNotice:
    return collect_crate(*_ID, sha256=hashlib.sha256(data).hexdigest(), fetch={_URL: data}.__getitem__)


def test_registry_selects_exact_release_and_retains_attributions_and_nested_licenses(tmp_path: Path) -> None:
    texts = {
        "oniguruma/AUTHORS": "Author A\n",
        "oniguruma/COPYING": "  Copyright ©\r\nConditions\r\n",
        "LICENSE.md": "Permission\n",
        "NOTICE": "Attribution",
        "LICENSES/Apache-2.0.txt": "Alternative\n",
    }
    data = _archive({path: text.encode() for path, text in texts.items()} | {"src/lib.rs": b"source", "build.rs": b"ignored"})
    digest = hashlib.sha256(data).hexdigest()
    registry = {_INDEX: _row("a" * 64, version="69.9.0") + _row(digest) + _row("b" * 64, version="69.9.2"), _URL: data}

    expected = CrateNotice(*_ID, _URL, digest, "MIT", ("A", "B"), texts, ())
    result = collect_crate(*_ID, cache=tmp_path, fetch=registry.__getitem__)
    assert result == expected
    assert list(result.texts) == sorted(texts)
    assert collect_crate(*_ID, cache=tmp_path, sha256=digest, fetch=_offline) == expected
    (tmp_path / "onig_sys-69.9.1.crate").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        collect_crate(*_ID, cache=tmp_path, sha256=digest, fetch=_offline)


@pytest.mark.parametrize("index", [_row("a" * 64, version="69.9.0"), _row("a" * 64) * 2, _row("malformed")])
def test_no_archive_download_without_one_valid_index_checksum(index: bytes) -> None:
    with pytest.raises(ValueError, match=r"checksum|SHA-256"):
        collect_crate(*_ID, fetch={_INDEX: index}.__getitem__)


def test_archive_verified_before_parsing_or_caching(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        collect_crate(*_ID, cache=tmp_path, fetch={_INDEX: _row("0" * 64), _URL: b"not an archive"}.__getitem__)
    assert not list(tmp_path.iterdir())


def test_nested_license_and_attribution_do_not_substitute_for_crate_license() -> None:
    notice = _pinned(_archive({"oniguruma/COPYING": b"nested", "AUTHORS": b"author", "NOTICE": b"notice"}))
    assert notice.review == ("No crate license text",)


def test_manifest_license_file_resolves_nonstandard_path() -> None:
    manifest = _PACKAGE + b'license-file = "./docs/terms"\n'
    notice = _pinned(_archive({"docs/terms": b"terms"}, manifest=manifest))
    assert notice.texts == {"docs/terms": "terms"}
    assert notice.review == ()
    missing = _pinned(_archive({"LICENSE": b"other terms"}, manifest=manifest))
    assert missing.review == ("Missing declared license-file docs/terms",)


def test_blank_file_and_absent_declaration_need_review() -> None:
    notice = _pinned(_archive({"LICENSE": b" \n"}, manifest=_PACKAGE))
    assert notice.texts == {}
    assert notice.review == ("No license or license-file declaration", "Empty notice file LICENSE", "No crate license text")


@pytest.mark.parametrize("name,version", [("../invalid", "1.0.0"), ("crate", "1.0.0/other"), ("crate", "latest")])
def test_invalid_identity_rejected_before_fetch(name: str, version: str) -> None:
    with pytest.raises(ValueError, match="Invalid crate identity"):
        collect_crate(name, version, fetch=_offline)


def test_manifest_and_archive_must_belong_to_requested_release() -> None:
    with pytest.raises(ValueError, match="identity mismatch"):
        _pinned(_archive({}, manifest=_METADATA.replace(b"69.9.1", b"69.9.2")))
    with pytest.raises(ValueError, match="Invalid or duplicate"):
        _pinned(_archive({"../COPYING": b"outside"}))
    with pytest.raises(ValueError, match="Invalid or duplicate"):
        _pinned(_archive({"LICENSE": b"one", "./LICENSE": b"two"}))
