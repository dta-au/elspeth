"""Synthetic installed metadata controls for the dependency licence rule."""

from __future__ import annotations

import ast
import hashlib
import json
from collections.abc import Mapping
from importlib import metadata
from pathlib import Path

import pytest
import yaml
from packaging.licenses._spdx import LICENSES

from elspeth_lints.core.protocols import Finding, RuleContext, Severity
from elspeth_lints.rules.supply_chain_dependency_licence_allowlist import RULE
from elspeth_lints.rules.supply_chain_dependency_licence_allowlist import rule as licence_rule
from elspeth_lints.rules.supply_chain_dependency_licence_allowlist.metadata import CONFIG_PATH, ENVIRONMENTS_VARIABLE

_LICENCE_BYTES = b"Synthetic licence evidence\n"
_UPSTREAM_URL = "https://example.org/project/blob/v1.0/LICENSE"
_UPSTREAM_SHA256 = hashlib.sha256(_LICENCE_BYTES).hexdigest()
_MIT = "License :: OSI Approved :: MIT License"
_ISC = "License :: OSI Approved :: ISC License (ISCL)"
_BSD = "License :: OSI Approved :: BSD License"
_APACHE = "License :: OSI Approved :: Apache Software License"
_LGPL = "License :: OSI Approved :: GNU Library or Lesser General Public License (LGPL)"
_GPL3 = "License :: OSI Approved :: GNU General Public License v3 (GPLv3)"
_MPL = "License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)"
_PSF = "License :: OSI Approved :: Python Software Foundation License"
_OSI = "License :: OSI Approved"
_UNKNOWN_CLASSIFIER = "License :: OSI Approved :: Example Licence"
_UNRESOLVED_LICENCE = "licence metadata is missing, ambiguous or unparseable; a verified package entry is required"


def _environment_policy(
    *,
    allowed: tuple[str, ...] = ("MIT",),
    allowed_with: tuple[str, ...] = (),
    packages: tuple[Mapping[str, object], ...] = (),
) -> dict[str, object]:
    return {"allowed": list(allowed), "allowed_with": list(allowed_with), "packages": list(packages)}


def _write_policies(root: Path, environments: dict[str, object]) -> None:
    path = root / CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"environments": environments}), encoding="utf-8")


def _write_policy(
    root: Path,
    *,
    allowed: tuple[str, ...] = ("MIT",),
    allowed_with: tuple[str, ...] = (),
    packages: tuple[Mapping[str, object], ...] = (),
    environments: tuple[str, ...] = ("root",),
) -> None:
    _write_policies(
        root,
        {name: _environment_policy(allowed=allowed, allowed_with=allowed_with, packages=packages) for name in environments},
    )


def _write_distribution(
    site: Path,
    name: str,
    version: str,
    *,
    expression: str | None = None,
    classifiers: tuple[str, ...] = (),
    licence: str | None = None,
    licence_files: tuple[str, ...] = (),
) -> Path:
    info = site / f"{name}-{version}.dist-info"
    info.mkdir(parents=True)
    headers = ["Metadata-Version: 2.4", f"Name: {name}", f"Version: {version}"]
    if expression is not None:
        headers.append(f"License-Expression: {expression}")
    headers.extend(f"Classifier: {item}" for item in classifiers)
    if licence is not None:
        headers.append(f"License: {licence}")
    for path in licence_files:
        headers.append(f"License-File: {path}")
        file = info / "licenses" / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(_LICENCE_BYTES)
    (info / "METADATA").write_text("\n".join(headers) + "\n", encoding="utf-8")
    record = [f"{info.name}/METADATA,,", *(f"{info.name}/licenses/{path},," for path in licence_files)]
    (info / "RECORD").write_text("\n".join(record) + "\n", encoding="utf-8")
    return info


def _file_part(path: str, contents: bytes) -> dict[str, str]:
    return {"path": path, "sha256": hashlib.sha256(contents).hexdigest()}


def _metadata_sha256(parts: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()


def _metadata_parts(site: Path, info: Path, fallback: str | None) -> dict[str, object]:
    fields = metadata.Distribution.at(info).metadata
    files = fields.get_all("License-File") or []
    return {
        "License-Expression": fields.get_all("License-Expression") or [],
        "Classifier": sorted(item for item in fields.get_all("Classifier") or () if item.startswith("License ::")),
        "License": fields.get_all("License") or [],
        "License-File": [_file_part(path, (info / "licenses" / path).read_bytes()) for path in sorted(files)],
        "licence_file": _file_part(fallback, (site / fallback).read_bytes()) if fallback is not None and not files else None,
    }


def _package_entry(site: Path, info: Path, *, name: str, spdx: str, version: str | None = None) -> dict[str, str]:
    fields = metadata.Distribution.at(info).metadata
    entry = {
        "name": name,
        "spdx": spdx,
        "accepted": "Reviewed the installed licence evidence",
    }
    if version is not None:
        entry["version"] = version
    if not fields.get_all("License-File"):
        relative = f"evidence/{name}/LICENSE.txt"
        licence = site / relative
        licence.parent.mkdir(parents=True, exist_ok=True)
        licence.write_bytes(_LICENCE_BYTES)
        (info / "RECORD").write_text(f"{relative},,\n", encoding="utf-8")
        entry["licence_file"] = relative
    entry["licence_metadata_sha256"] = _metadata_sha256(_metadata_parts(site, info, entry.get("licence_file")))
    return entry


def _upstream_entry(site: Path, info: Path) -> dict[str, object]:
    return {
        "name": "upstream-example",
        "version": "1.0",
        "spdx": "LGPL-3.0-only",
        "accepted": "Reviewed the licence at the recorded release tag",
        "off_list_operands": {"LGPL-3.0-only": "Reviewed the LGPL terms at the recorded release tag"},
        "licence_metadata_sha256": _metadata_sha256(_metadata_parts(site, info, None)),
        "upstream_licence": {"url": _UPSTREAM_URL, "sha256": _UPSTREAM_SHA256},
    }


def _run(root: Path) -> list[Finding]:
    return RULE.analyze(ast.Module(body=[], type_ignores=[]), root, RuleContext(root=root))


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "site-packages"
    monkeypatch.setenv(ENVIRONMENTS_VARIABLE, f"root={path}")
    return path


@pytest.mark.parametrize(
    ("name", "version", "expression", "allowed"),
    [
        ("html2text", "2025.4.15", "GPL-3.0-or-later", False),
        ("planted", "1.0", "GPL-2.0-only", False),
        ("unrecognised", "1.0", "unrecognised licence", False),
        ("dual", "1.0", "gpl-3.0-only or mit", True),
        ("combined", "1.0", "MIT AND GPL-3.0-only", False),
        ("precedence", "1.0", "MIT OR MIT AND GPL-3.0-only", True),
        ("grouped", "1.0", "(MIT OR MIT) AND GPL-3.0-only", False),
        ("nested", "1.0", "GPL-3.0-only OR (MIT AND (GPL-2.0-only OR MIT))", True),
    ],
)
def test_spdx_expressions(tmp_path: Path, site: Path, name: str, version: str, expression: str, allowed: bool) -> None:
    _write_policy(tmp_path)
    _write_distribution(site, name, version, expression=expression)

    findings = _run(tmp_path)
    if allowed:
        assert findings == []
    else:
        (finding,) = findings
        assert f"{name} {version}" in finding.message
        assert _metadata_sha256(_metadata_parts(site, site / f"{name}-{version}.dist-info", None)) in finding.message


@pytest.mark.parametrize(
    ("allowed_with", "passes"),
    [((), False), (("Apache-2.0 WITH LLVM-exception",), True), (("Apache-2.0 WITH GCC-exception-3.1",), False)],
)
def test_with_requires_the_specific_exception(tmp_path: Path, site: Path, allowed_with: tuple[str, ...], passes: bool) -> None:
    _write_policy(tmp_path, allowed=("Apache-2.0",), allowed_with=allowed_with)
    _write_distribution(site, "exception-example", "1.0", expression="Apache-2.0 WITH LLVM-exception")
    findings = _run(tmp_path)
    if passes:
        assert findings == []
    else:
        (finding,) = findings
        assert finding.fingerprint == "distribution:root:exception-example"
        assert "SPDX expression 'Apache-2.0 WITH LLVM-exception' is not allowed" in finding.message


@pytest.mark.parametrize(
    ("expression", "classifiers", "licence", "allowed"),
    [
        (None, (_MIT,), None, True),
        (None, (_ISC,), None, True),
        (None, (_MIT, _ISC), "MIT", False),
        (None, (_MIT, "License :: Freely Distributable", "License :: DFSG approved"), None, True),
        (None, ("License :: Freely Distributable",), "MIT", False),
        (None, ("License :: DFSG approved",), "MIT", False),
        (None, ("Programming Language :: Python :: 3",), "mit", True),
        (None, (), "unrecognised licence", False),
        (None, (), None, False),
        ("invalid", (_MIT,), "MIT", False),
    ],
)
def test_metadata_source_precedence(
    tmp_path: Path,
    site: Path,
    expression: str | None,
    classifiers: tuple[str, ...],
    licence: str | None,
    allowed: bool,
) -> None:
    _write_policy(tmp_path, allowed=("MIT", "ISC"))
    _write_distribution(site, "metadata-example", "1.0", expression=expression, classifiers=classifiers, licence=licence)

    findings = _run(tmp_path)
    if allowed:
        assert findings == []
    else:
        (finding,) = findings
        assert finding.fingerprint == "distribution:root:metadata-example"
        assert "metadata-example 1.0" in finding.message
        assert _UNRESOLVED_LICENCE in finding.message


@pytest.mark.parametrize(
    ("expression", "classifiers", "licence"),
    [
        ("mit", (_MIT,), "MIT"),
        ("MIT OR Apache-2.0", (_MIT, _APACHE), None),
        ("MIT OR Apache-2.0", (_MIT, _APACHE), "MIT"),
        ("MIT OR Apache-2.0", (_MIT, _APACHE), "Apache-2.0"),
        ("BSD-3-Clause", (_BSD,), None),
        (None, (_BSD,), "BSD-3-Clause"),
        (None, (_MPL,), "MPL-2.0"),
        (None, (_PSF,), "PSF-2.0"),
        (None, (_MIT, _MPL), "MPL-2.0 AND MIT"),
        ("0BSD", (_BSD,), None),
        ("Apache-2.0", (_APACHE,), "Apache-2.0 WITH LLVM-exception"),
    ],
)
def test_agreeing_metadata_sources_pass(
    tmp_path: Path, site: Path, expression: str | None, classifiers: tuple[str, ...], licence: str | None
) -> None:
    _write_policy(tmp_path, allowed=("MIT", "BSD-3-Clause", "0BSD", "Apache-2.0", "MPL-2.0", "PSF-2.0"))
    _write_distribution(site, "metadata-example", "1.0", expression=expression, classifiers=classifiers, licence=licence)

    assert _run(tmp_path) == []


@pytest.mark.parametrize(
    ("expression", "classifiers", "licence", "sources", "offending_id"),
    [
        ("MIT", (_GPL3,), None, ("License-Expression", "Classifier"), "GPL-3.0-only"),
        (None, (_MIT,), "GPL-3.0-only", ("Classifier", "License"), "GPL-3.0-only"),
        ("MIT OR ISC", (_MIT,), "ISC", ("Classifier", "License"), "ISC"),
        ("MIT", (), "ISC", ("License-Expression", "License"), "ISC"),
        ("MIT", (_LGPL,), None, ("License-Expression", "Classifier"), "MIT"),
        # The message names a family classifier by its text when it is the higher source (rule.py _family_conflict).
        (None, (_LGPL,), "MIT", (f"Classifier {_LGPL!r}", "License"), "MIT"),
        ("MIT", (_APACHE,), None, ("License-Expression", "Classifier"), "MIT"),
        ("MIT", (_BSD,), None, ("License-Expression", "Classifier"), "MIT"),
        ("MIT", (_MPL,), None, ("License-Expression", "Classifier"), "MIT"),
        ("MIT", (_PSF,), None, ("License-Expression", "Classifier"), "MIT"),
    ],
)
def test_disagreeing_metadata_sources_require_verified_evidence(
    tmp_path: Path,
    site: Path,
    expression: str | None,
    classifiers: tuple[str, ...],
    licence: str | None,
    sources: tuple[str, str],
    offending_id: str,
) -> None:
    _write_policy(tmp_path, allowed=("MIT", "ISC"))
    _write_distribution(site, "metadata-example", "1.0", expression=expression, classifiers=classifiers, licence=licence)

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:metadata-example"
    assert finding.severity is Severity.ERROR
    assert f"licence metadata conflict between {sources[0]} and {sources[1]}" in finding.message
    assert repr(offending_id) in finding.message.partition("; a verified package entry")[0]
    assert "a verified package entry is required" in finding.message


@pytest.mark.parametrize(
    ("expression", "classifiers", "licence", "note"),
    [
        (
            "MIT",
            (),
            "Permission is hereby granted, free of charge, to any person.",
            "License field could not be canonicalised as an SPDX expression",
        ),
        ("MIT", (_OSI,), None, "Classifier 'License :: OSI Approved' does not identify a licence"),
        (None, (_OSI,), "MIT", "Classifier 'License :: OSI Approved' does not identify a licence"),
    ],
)
def test_non_identifying_metadata_is_informational(
    tmp_path: Path, site: Path, expression: str | None, classifiers: tuple[str, ...], licence: str | None, note: str
) -> None:
    _write_policy(tmp_path)
    _write_distribution(site, "metadata-example", "1.0", expression=expression, classifiers=classifiers, licence=licence)

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:metadata-example:metadata-note"
    assert finding.severity is Severity.NOTE
    assert note in finding.message


def test_family_members_are_canonical_spdx_identifiers() -> None:
    assert all(licence_rule._CLASSIFIER_FAMILIES.values())
    for family in licence_rule._CLASSIFIER_FAMILIES.values():
        for member in family:
            assert LICENSES[member.lower()]["id"] == member


@pytest.mark.parametrize("expression", [None, "MIT"])
@pytest.mark.parametrize("classifiers", [(_UNKNOWN_CLASSIFIER,), (_MIT, _UNKNOWN_CLASSIFIER)])
def test_unknown_licence_classifier_requires_evidence(
    tmp_path: Path, site: Path, expression: str | None, classifiers: tuple[str, ...]
) -> None:
    _write_policy(tmp_path)
    _write_distribution(site, "metadata-example", "1.0", expression=expression, classifiers=classifiers, licence="MIT")

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:metadata-example"
    assert _UNRESOLVED_LICENCE in finding.message
    parts = json.loads(finding.message.partition("licence metadata=")[2])
    # The diagnostic lists classifiers sorted, as the fingerprint does.
    assert parts["Classifier"] == sorted(classifiers)
    assert parts["License"] == ["MIT"]


@pytest.mark.parametrize(
    ("expression", "spdx", "version", "changed_file", "expected"),
    [
        ("MIT", "MIT", "1.0", False, None),
        ("MIT", "ISC", "1.0", False, "package entry for 'ISC' disagrees with SPDX expression 'MIT'"),
        ("MIT OR ISC", "MIT", "1.0", False, "package entry for 'MIT' disagrees with SPDX expression 'MIT OR ISC'"),
        ("MIT", "MIT", "1.0.0", False, None),
        ("MIT", "MIT", "1.0", True, "licence metadata fingerprint mismatch"),
    ],
)
def test_only_matching_evidence_clears_metadata_conflict(
    tmp_path: Path, site: Path, expression: str, spdx: str, version: str, changed_file: bool, expected: str | None
) -> None:
    info = _write_distribution(site, "metadata-example", "1.0", expression=expression, classifiers=(_GPL3,))
    entry = _package_entry(site, info, name="metadata-example", version=version, spdx=spdx)
    if changed_file:
        (site / entry["licence_file"]).write_bytes(b"Changed evidence\n")
    _write_policy(tmp_path, allowed=(), packages=({**entry, "off_list_operands": {spdx: "Reviewed the selected licence"}},))

    findings = _run(tmp_path)
    if expected is None:
        assert findings == []
    else:
        (finding,) = findings
        assert finding.fingerprint == "distribution:root:metadata-example"
        assert "licence metadata conflict between License-Expression and Classifier" in finding.message
        assert "a verified package entry is required" in finding.message
        assert expected in finding.message


def test_conflict_evidence_matches_classifier_before_legacy_licence(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "metadata-example", "1.0", classifiers=(_MIT,), licence="ISC")
    entry = _package_entry(site, info, name="metadata-example", version="1.0", spdx="ISC")
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {"ISC": "Reviewed the ISC notice"}},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:metadata-example"
    assert "licence metadata conflict between Classifier and License" in finding.message
    assert "package entry for 'ISC' disagrees with SPDX expression 'MIT'" in finding.message

    _write_policy(tmp_path, packages=({**entry, "spdx": "MIT"},))
    assert _run(tmp_path) == []


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("matching", None),
        ("version-bump", None),
        ("equivalent-version", None),
        ("missing-entry", "SPDX expression 'LGPL-3.0-only' is not allowed"),
        ("changed-evidence", "licence metadata fingerprint mismatch"),
        ("missing-evidence", "cannot verify licence file"),
        ("unrecorded-evidence", "is missing from the installed distribution"),
        ("empty-reason", ".accepted must be a non-empty string"),
        ("missing-reason", ".accepted must be a non-empty string"),
    ],
)
def test_lgpl_package_requires_matching_licence_fingerprint(tmp_path: Path, site: Path, case: str, expected: str | None) -> None:
    installed_version = {"version-bump": "3.3.5", "equivalent-version": "3.3.4.0"}.get(case, "3.3.4")
    info = _write_distribution(site, "psycopg", installed_version, expression="LGPL-3.0-only")
    entry = _package_entry(site, info, name="psycopg", version="3.3.4", spdx="LGPL-3.0-only")
    licence_file = site / entry["licence_file"]
    if case == "changed-evidence":
        licence_file.write_bytes(b"Changed evidence\n")
    elif case == "missing-evidence":
        licence_file.unlink()
    elif case == "unrecorded-evidence":
        (info / "RECORD").write_text(f"{(info / 'METADATA').relative_to(site).as_posix()},,\n", encoding="utf-8")
        assert licence_file.is_file()
    elif case == "empty-reason":
        entry["accepted"] = "  "
    elif case == "missing-reason":
        del entry["accepted"]
    packages = ({**entry, "off_list_operands": {"LGPL-3.0-only": "Reviewed the LGPL terms"}},)
    _write_policy(tmp_path, packages=() if case == "missing-entry" else packages)

    findings = _run(tmp_path)
    if expected is None:
        assert findings == []
    else:
        (finding,) = findings
        assert finding.fingerprint == ("config" if case in {"empty-reason", "missing-reason"} else "distribution:root:psycopg")
        assert expected in finding.message


@pytest.mark.parametrize("declared_files", [(), ("LICENSE.txt", "nested/NOTICE")], ids=["fallback", "declared"])
def test_package_upgrade_keeps_approval_with_unchanged_licence_metadata(
    tmp_path: Path, site: Path, declared_files: tuple[str, ...]
) -> None:
    original_site = tmp_path / "previous-site-packages"
    original = _write_distribution(original_site, "psycopg", "3.3.4", expression="LGPL-3.0-only", licence_files=declared_files)
    entry = _package_entry(original_site, original, name="psycopg", version="3.3.4", spdx="LGPL-3.0-only")
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {"LGPL-3.0-only": "Reviewed the LGPL terms"}},))
    assert RULE.analyze_repository(tmp_path, f"root={original_site}") == []

    upgraded = _write_distribution(site, "psycopg", "3.3.5", expression="LGPL-3.0-only", licence_files=declared_files)
    if not declared_files:
        relative = entry["licence_file"]
        (site / relative).parent.mkdir(parents=True)
        (site / relative).write_bytes((original_site / relative).read_bytes())
        (upgraded / "RECORD").write_bytes((original / "RECORD").read_bytes())

    assert _run(tmp_path) == []


@pytest.mark.parametrize(
    ("header", "before", "after"),
    [
        pytest.param("Classifier", (_MIT,), (_OSI,), id="classifier"),
        pytest.param("License", ("MIT",), ("mit",), id="license"),
        pytest.param("License-Expression", ("MIT",), ("mit",), id="expression"),
        pytest.param("License-File", ("LICENSE.txt",), ("LICENSE.txt", "nested/NOTICE"), id="file-added"),
        pytest.param("License-File", ("LICENSE.txt",), (), id="file-removed"),
        pytest.param("License-Expression", ("MIT",), ("MIT", "MIT"), id="expression-value"),
        pytest.param("License", ("MIT",), ("MIT", "MIT"), id="license-value"),
    ],
)
def test_changed_licence_headers_invalidate_approval(
    tmp_path: Path, site: Path, header: str, before: tuple[str, ...], after: tuple[str, ...]
) -> None:
    info = _write_distribution(site, "example", "1.0", licence_files=("LICENSE.txt", "nested/NOTICE"))
    stable_headers = {"License-Expression": ("MIT",), "License-File": ("LICENSE.txt",)}
    stable_headers.pop(header, None)
    initial = "Metadata-Version: 2.4\nName: example\nVersion: 1.0\n"
    initial += "".join(f"{key}: {value}\n" for key, values in stable_headers.items() for value in values)
    metadata_path = info / "METADATA"
    metadata_path.write_text(initial + "".join(f"{header}: {value}\n" for value in before), encoding="utf-8")
    entry = _package_entry(site, info, name="example", spdx="MIT")
    _write_policy(tmp_path, packages=(entry,))
    assert all(finding.severity is Severity.NOTE for finding in _run(tmp_path))

    metadata_path.write_text(initial + "".join(f"{header}: {value}\n" for value in after), encoding="utf-8")
    _assert_fingerprint_mismatch(tmp_path, site, info)


@pytest.mark.parametrize(
    ("header", "before", "after"),
    [
        pytest.param("Classifier", (_MIT, _OSI), (_OSI, _MIT), id="classifier-order"),
        pytest.param("License-File", ("LICENSE.txt", "nested/NOTICE"), ("nested/NOTICE", "LICENSE.txt"), id="file-order"),
    ],
)
def test_reordered_classifiers_and_licence_files_keep_the_fingerprint(
    tmp_path: Path, site: Path, header: str, before: tuple[str, ...], after: tuple[str, ...]
) -> None:
    info = _write_distribution(site, "example", "1.0", licence_files=("LICENSE.txt", "nested/NOTICE"))
    stable_headers = {"License-Expression": ("MIT",), "License-File": ("LICENSE.txt",)}
    stable_headers.pop(header, None)
    initial = "Metadata-Version: 2.4\nName: example\nVersion: 1.0\n"
    initial += "".join(f"{key}: {value}\n" for key, values in stable_headers.items() for value in values)
    metadata_path = info / "METADATA"
    metadata_path.write_text(initial + "".join(f"{header}: {value}\n" for value in before), encoding="utf-8")
    entry = _package_entry(site, info, name="example", spdx="MIT")
    _write_policy(tmp_path, packages=(entry,))
    assert all(finding.severity is Severity.NOTE for finding in _run(tmp_path))

    metadata_path.write_text(initial + "".join(f"{header}: {value}\n" for value in after), encoding="utf-8")
    assert _package_entry(site, info, name="example", spdx="MIT")["licence_metadata_sha256"] == entry["licence_metadata_sha256"]
    assert all(finding.severity is Severity.NOTE for finding in _run(tmp_path))


def _assert_fingerprint_mismatch(tmp_path: Path, site: Path, info: Path, fallback: str | None = None) -> None:
    (finding,) = _run(tmp_path)
    expected = _metadata_parts(site, info, fallback)
    assert finding.severity is Severity.ERROR
    assert "licence metadata fingerprint mismatch" in finding.message
    assert f"current licence_metadata_sha256={_metadata_sha256(expected)}" in finding.message
    assert json.loads(finding.message.partition("licence metadata=")[2]) == expected


@pytest.mark.parametrize("changed", ["contents", "wrong-digest"])
def test_declared_file_evidence_matches_current_fingerprint(tmp_path: Path, site: Path, changed: str) -> None:
    info = _write_distribution(site, "example", "1.0", expression="MIT", licence_files=("LICENSE.txt", "nested/NOTICE"))
    entry = _package_entry(site, info, name="example", spdx="MIT")
    assert "version" not in entry
    assert "licence_file" not in entry
    _write_policy(tmp_path, packages=(entry,))
    assert _run(tmp_path) == []

    if changed == "contents":
        (info / "licenses/nested/NOTICE").write_bytes(b"Changed evidence\r\n")
    else:
        _write_policy(tmp_path, packages=({**entry, "licence_metadata_sha256": "0" * 64},))
    _assert_fingerprint_mismatch(tmp_path, site, info)


def test_missing_declared_file_cannot_be_approved_by_its_diagnostic_fingerprint(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "example", "1.0", expression="MIT", licence_files=("LICENSE.txt",))
    entry = _package_entry(site, info, name="example", spdx="MIT")
    missing_file_parts = _metadata_parts(site, info, None)
    missing_file_parts["License-File"] = [{"path": "LICENSE.txt", "sha256": None}]
    digest = _metadata_sha256(missing_file_parts)
    (info / "licenses/LICENSE.txt").unlink()
    _write_policy(tmp_path, packages=({**entry, "licence_metadata_sha256": digest},))

    (finding,) = _run(tmp_path)
    assert "cannot verify licence file 'LICENSE.txt'" in finding.message
    assert f"current licence_metadata_sha256={digest}" in finding.message
    assert json.loads(finding.message.partition("licence metadata=")[2]) == missing_file_parts


@pytest.mark.parametrize("record", ["absent", "omits-licence-file"])
def test_declared_file_outside_the_installed_inventory_fails_closed(tmp_path: Path, site: Path, record: str) -> None:
    info = _write_distribution(site, "example", "1.0", expression="MIT", licence_files=("LICENSE.txt",))
    entry = _package_entry(site, info, name="example", spdx="MIT")
    _write_policy(tmp_path, allowed=(), packages=({**entry, "off_list_operands": {"MIT": "Reviewed the MIT notice"}},))
    assert _run(tmp_path) == []

    if record == "absent":
        (info / "RECORD").unlink()
    else:
        (info / "RECORD").write_text(f"{info.name}/METADATA,,\n", encoding="utf-8")

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "distribution:root:example"
    assert finding.message.startswith("root: example 1.0: ")
    assert "cannot verify licence file 'LICENSE.txt': is missing from the installed distribution's file inventory" in finding.message


@pytest.mark.parametrize(
    ("metadata_version", "location", "approved"),
    [
        pytest.param("2.1", "dist-info", True, id="2.1-in-dist-info"),
        pytest.param("2.1", "licenses", False, id="2.1-only-under-licenses"),
        pytest.param("2.4", "dist-info", False, id="2.4-only-in-dist-info"),
        pytest.param("2.4", "licenses", True, id="2.4-under-licenses"),
    ],
)
def test_declared_file_location_follows_the_metadata_version(
    tmp_path: Path, site: Path, metadata_version: str, location: str, approved: bool
) -> None:
    info = site / "example-1.0.dist-info"
    relative = "LICENSE" if location == "dist-info" else "licenses/LICENSE"
    (info / relative).parent.mkdir(parents=True)
    (info / relative).write_bytes(_LICENCE_BYTES)
    (info / "METADATA").write_text(
        f"Metadata-Version: {metadata_version}\nName: example\nVersion: 1.0\nLicense-Expression: MIT\nLicense-File: LICENSE\n",
        encoding="utf-8",
    )
    (info / "RECORD").write_text(f"{info.name}/METADATA,,\n{info.name}/{relative},,\n", encoding="utf-8")
    parts = {
        "License-Expression": ["MIT"],
        "Classifier": [],
        "License": [],
        "License-File": [_file_part("LICENSE", _LICENCE_BYTES)],
        "licence_file": None,
    }
    entry = {
        "name": "example",
        "spdx": "MIT",
        "accepted": "Reviewed the installed licence evidence",
        "off_list_operands": {"MIT": "Reviewed the MIT notice"},
    }
    _write_policy(tmp_path, allowed=(), packages=({**entry, "licence_metadata_sha256": _metadata_sha256(parts)},))

    findings = _run(tmp_path)
    if approved:
        assert findings == []
    else:
        (finding,) = findings
        assert finding.severity is Severity.ERROR
        assert finding.message.startswith("root: example 1.0: ")
        assert "cannot verify licence file 'LICENSE': is missing from the installed distribution's file inventory" in finding.message


def test_fallback_path_and_file_digest_are_required(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "example", "1.0", expression="MIT")
    entry = _package_entry(site, info, name="example", spdx="MIT")
    _write_policy(tmp_path, packages=(entry,))
    assert _run(tmp_path) == []

    fallback = entry.pop("licence_file")
    _write_policy(tmp_path, packages=(entry,))
    (finding,) = _run(tmp_path)
    assert "package entry requires licence_file" in finding.message
    _assert_fingerprint_mismatch(tmp_path, site, info)

    without_file_digest = {
        **entry,
        "licence_file": fallback,
        "licence_metadata_sha256": _metadata_sha256(_metadata_parts(site, info, None)),
    }
    _write_policy(tmp_path, packages=(without_file_digest,))
    _assert_fingerprint_mismatch(tmp_path, site, info, fallback)


def test_upstream_licence_clears_matching_no_file_distribution(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "upstream-example", "1.0", expression="LGPL-3.0-only")
    entry = _upstream_entry(site, info)
    _write_policy(tmp_path, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.NOTE
    assert finding.fingerprint == "distribution:root:upstream-example:upstream-licence-note"
    assert finding.message == (
        "root: upstream-example 1.0: licence text is not present in the installed distribution; "
        f"cleared on recorded upstream evidence {_UPSTREAM_URL} sha256 {_UPSTREAM_SHA256}"
    )

    # Canonical SPDX stays the same, but the as-read metadata is part of the fingerprint.
    metadata_path = info / "METADATA"
    metadata_path.write_text(metadata_path.read_text(encoding="utf-8").replace("LGPL-3.0-only", "lgpl-3.0-only"), encoding="utf-8")
    _assert_fingerprint_mismatch(tmp_path, site, info)


def test_upstream_evidence_must_name_the_release(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "upstream-example", "1.0", expression="LGPL-3.0-only")
    entry = _upstream_entry(site, info)
    del entry["version"]
    _write_policy(tmp_path, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "config"
    assert "upstream_licence requires a version" in finding.message


def test_upstream_evidence_binds_the_installed_version_even_when_metadata_is_unchanged(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "upstream-example", "1.1", expression="LGPL-3.0-only")
    _write_policy(tmp_path, packages=(_upstream_entry(site, info),))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "distribution:root:upstream-example"
    assert "upstream licence covers 1.0, installed 1.1" in finding.message


def test_no_file_package_entry_requires_local_or_upstream_evidence(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "upstream-example", "1.0", expression="LGPL-3.0-only")
    entry = _upstream_entry(site, info)
    del entry["upstream_licence"]
    _write_policy(tmp_path, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "distribution:root:upstream-example"
    assert "package entry requires licence_file or upstream_licence" in finding.message
    assert f"current licence_metadata_sha256={entry['licence_metadata_sha256']}" in finding.message
    assert json.loads(finding.message.partition("licence metadata=")[2])["licence_file"] is None


@pytest.mark.parametrize(
    ("upstream", "expected"),
    [
        pytest.param({}, " must define url and sha256", id="missing-keys"),
        pytest.param({"url": _UPSTREAM_URL, "sha256": _UPSTREAM_SHA256, "extra": True}, " must define url and sha256", id="extra-key"),
        pytest.param({"url": "http://example.org/v1/LICENSE", "sha256": _UPSTREAM_SHA256}, ".url must be an HTTPS URL", id="http"),
        pytest.param({"url": "https:///v1/LICENSE", "sha256": _UPSTREAM_SHA256}, ".url must be an HTTPS URL", id="missing-host"),
        pytest.param({"url": _UPSTREAM_URL, "sha256": "A" * 64}, ".sha256 must be a 64-character lowercase", id="uppercase"),
        pytest.param({"url": _UPSTREAM_URL, "sha256": "a" * 63}, ".sha256 must be a 64-character lowercase", id="short"),
        pytest.param({"url": _UPSTREAM_URL, "sha256": "g" * 64}, ".sha256 must be a 64-character lowercase", id="non-hex"),
    ],
)
def test_invalid_upstream_licence_is_rejected_at_policy_load(tmp_path: Path, site: Path, upstream: object, expected: str) -> None:
    info = _write_distribution(site, "upstream-example", "1.0", expression="LGPL-3.0-only")
    entry = _upstream_entry(site, info)
    _write_policy(tmp_path, packages=({**entry, "upstream_licence": upstream},))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "config"
    assert f"root.packages[upstream-example].upstream_licence{expected}" in finding.message


def test_upstream_licence_cannot_be_combined_with_a_local_file(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "upstream-example", "1.0", expression="LGPL-3.0-only")
    local = _package_entry(site, info, name="upstream-example", spdx="LGPL-3.0-only")
    entry = _upstream_entry(site, info)
    _write_policy(tmp_path, packages=({**entry, **local},))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "config"
    assert "cannot combine licence_file with upstream_licence" in finding.message


def test_upstream_licence_is_refused_when_distribution_declares_a_file(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "upstream-example", "1.0", expression="LGPL-3.0-only", licence_files=("LICENSE.txt",))
    _write_policy(tmp_path, packages=(_upstream_entry(site, info),))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "distribution:root:upstream-example"
    assert "package entry cannot use upstream_licence when the distribution declares License-File" in finding.message


def test_denial_reports_fingerprint_without_printing_the_full_licence(tmp_path: Path, site: Path) -> None:
    licence = "Texte de licence synthétique. " * 6 + "End of the licence text."
    info = _write_distribution(site, "example", "1.0", licence=licence, licence_files=("LICENSE.txt",))
    _write_policy(tmp_path)

    (finding,) = _run(tmp_path)
    expected = _metadata_parts(site, info, None)
    assert f"current licence_metadata_sha256={_metadata_sha256(expected)}" in finding.message
    parts = json.loads(finding.message.partition("licence metadata=")[2])
    (preview,) = parts["License"]
    assert preview.startswith(licence[:40])
    assert len(preview) < len(licence)
    assert "End of the licence text." not in finding.message
    assert parts["License-File"] == expected["License-File"]


@pytest.mark.parametrize(
    ("classifier", "spdx"),
    [(_BSD, "BSD-2-Clause"), (_APACHE, "Apache-2.0"), (_LGPL, "LGPL-3.0-only"), (_MPL, "MPL-2.0"), (_PSF, "PSF-2.0")],
)
def test_ambiguous_package_passes_with_matching_evidence(tmp_path: Path, site: Path, classifier: str, spdx: str) -> None:
    info = _write_distribution(site, "example_package", "1.0", classifiers=(classifier,))
    entry = _package_entry(site, info, name="Example-Package", version="1.0", spdx=spdx)
    allowed = () if classifier == _LGPL else (spdx,)
    _write_policy(tmp_path, allowed=allowed)
    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:example-package"
    assert _UNRESOLVED_LICENCE in finding.message

    package = {**entry, "off_list_operands": {spdx: "Reviewed the LGPL terms"}} if classifier == _LGPL else entry
    _write_policy(tmp_path, allowed=allowed, packages=(package,))
    assert _run(tmp_path) == []


@pytest.mark.parametrize("forbidden", ["GPL-2.0-only", "AGPL-3.0-only", "LGPL-3.0-only"])
def test_gpl_family_cannot_be_on_environment_allowlist(tmp_path: Path, site: Path, forbidden: str) -> None:
    _write_policy(tmp_path, allowed=(forbidden,))
    _write_distribution(site, "package-example", "1.0", expression=forbidden)
    (finding,) = _run(tmp_path)
    assert "must exclude GPL, AGPL and LGPL" in finding.message


@pytest.mark.parametrize("forbidden", ["GPL-2.0-only", "AGPL-3.0-only"])
def test_package_entry_cannot_accept_gpl_or_agpl(tmp_path: Path, site: Path, forbidden: str) -> None:
    info = _write_distribution(site, "package-example", "1.0", expression=forbidden)
    entry = _package_entry(site, info, name="package-example", version="1.0", spdx=forbidden)
    _write_policy(tmp_path, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[package-example].spdx must exclude GPL and AGPL licences" in finding.message


@pytest.mark.parametrize(
    ("expression", "operand"),
    [
        ("MIT AND GPL-3.0-only", "GPL-3.0-only"),
        ("MIT OR (Apache-2.0 AND AGPL-3.0-only)", "AGPL-3.0-only"),
        ("MIT OR GPL-2.0-with-classpath-exception", "GPL-2.0-with-classpath-exception"),
        ("MIT OR GPL-3.0-only+", "GPL-3.0-only+"),
    ],
)
def test_package_entry_rejects_any_restricted_operand(tmp_path: Path, site: Path, expression: str, operand: str) -> None:
    info = _write_distribution(site, "package-example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="package-example", spdx=expression)
    _write_policy(tmp_path, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert f"without an allowed WITH exception ({operand!r})" in finding.message


def test_package_entry_requires_the_allowed_gpl_exception(tmp_path: Path, site: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expression = "GPL-3.0-or-later WITH GCC-exception-3.1"
    info = _write_distribution(site, "package-example", "1.0", expression=expression)
    entry = {
        **_package_entry(site, info, name="package-example", spdx=expression.lower()),
        "off_list_operands": {expression: "Reviewed the exception terms"},
    }
    _write_policy(tmp_path, packages=(entry,))

    monkeypatch.setattr(licence_rule, "_ALLOWED_GPL_PAIRS", frozenset())
    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "without an allowed WITH exception ('GPL-3.0-or-later')" in finding.message

    monkeypatch.setattr(licence_rule, "_ALLOWED_GPL_PAIRS", frozenset({("GPL-3.0-or-later", "GCC-exception-3.1")}))
    assert _run(tmp_path) == []

    _write_policy(tmp_path, packages=({**entry, "spdx": f"{expression} OR GPL-3.0-or-later"},))
    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "without an allowed WITH exception ('GPL-3.0-or-later')" in finding.message


def test_package_entry_clears_gpl_with_gcc_runtime_library_exception(tmp_path: Path, site: Path) -> None:
    expression = "GPL-3.0-or-later WITH GCC-exception-3.1"
    info = _write_distribution(site, "gcc-runtime", "1.0", expression=expression, licence_files=("LICENSE.txt",))
    entry = _package_entry(site, info, name="gcc-runtime", spdx=expression)
    off_list = {expression: "Reviewed the GCC Runtime Library Exception terms"}
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": off_list},))

    assert _run(tmp_path) == []


def test_gpl_with_gcc_runtime_library_exception_requires_its_own_entry(tmp_path: Path, site: Path) -> None:
    expression = "GPL-3.0-or-later WITH GCC-exception-3.1"
    info = _write_distribution(site, "gcc-runtime", "1.0", expression=expression, licence_files=("LICENSE.txt",))
    _write_distribution(site, "other-runtime", "1.0", expression=expression, licence_files=("LICENSE.txt",))
    entry = _package_entry(site, info, name="gcc-runtime", spdx=expression)
    off_list = {expression: "Reviewed the GCC Runtime Library Exception terms"}
    _write_policy(tmp_path, allowed_with=(), packages=({**entry, "off_list_operands": off_list},))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "distribution:root:other-runtime"
    assert f"SPDX expression {expression!r} is not allowed" in finding.message


def test_package_entry_refuses_plain_gpl_3_or_later(tmp_path: Path, site: Path) -> None:
    expression = "GPL-3.0-or-later"
    info = _write_distribution(site, "package-example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="package-example", spdx=expression)
    off_list = {expression: "Reviewed the GPL terms"}
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": off_list},))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "config"
    assert "root.packages[package-example].spdx must exclude GPL and AGPL licences without an allowed WITH exception" in finding.message


def test_package_entry_refuses_gpl_with_classpath_exception(tmp_path: Path, site: Path) -> None:
    expression = "GPL-3.0-or-later WITH Classpath-exception-2.0"
    info = _write_distribution(site, "package-example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="package-example", spdx=expression)
    off_list = {expression: "Reviewed the Classpath exception terms"}
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": off_list},))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "config"
    assert "root.packages[package-example].spdx must exclude GPL and AGPL licences without an allowed WITH exception" in finding.message


@pytest.mark.parametrize(
    "licence",
    # GPL-3.0-or-later+ keeps its suffix under canonicalisation, so it fails only if the pair lookup does not strip '+'.
    ["GPL-2.0-only", "GPL-2.0-or-later", "AGPL-3.0-only", "GPL-3.0-only", "GPL-3.0", "GPL-3.0+", "GPL-3.0-or-later+"],
)
def test_package_entry_refuses_gcc_exception_with_other_restricted_licences(tmp_path: Path, site: Path, licence: str) -> None:
    expression = f"{licence} WITH GCC-exception-3.1"
    info = _write_distribution(site, "gcc-runtime", "1.0", expression=expression, licence_files=("LICENSE.txt",))
    entry = _package_entry(site, info, name="gcc-runtime", spdx=expression)
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {expression: "Reviewed the exception terms"}},))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "config"
    expected = f"root.packages[gcc-runtime].spdx must exclude GPL and AGPL licences without an allowed WITH exception ({licence!r})"
    assert expected in finding.message


@pytest.mark.parametrize(
    ("entry_fields", "diagnostic"),
    [
        pytest.param(
            {},
            " keys must match off-list operands (missing: ['GPL-3.0-or-later WITH GCC-exception-3.1'], stale: [])",
            id="missing",
        ),
        pytest.param(
            {"off_list_operands": {}},
            " keys must match off-list operands (missing: ['GPL-3.0-or-later WITH GCC-exception-3.1'], stale: [])",
            id="empty",
        ),
        pytest.param(
            {"off_list_operands": {"GPL-3.0-or-later WITH GCC-exception-3.1": " \t "}},
            "['GPL-3.0-or-later WITH GCC-exception-3.1'] must be a non-empty string",
            id="whitespace-reason",
        ),
        pytest.param(
            {"off_list_operands": {"GPL-3.0-or-later": "Reviewed the GPL terms"}},
            " keys must match off-list operands (missing: ['GPL-3.0-or-later WITH GCC-exception-3.1'], stale: ['GPL-3.0-or-later'])",
            id="bare-licence-key",
        ),
    ],
)
def test_package_entry_requires_evidence_for_gcc_exception_pair(
    tmp_path: Path, site: Path, entry_fields: dict[str, object], diagnostic: str
) -> None:
    expression = "GPL-3.0-or-later WITH GCC-exception-3.1"
    info = _write_distribution(site, "gcc-runtime", "1.0", expression=expression, licence_files=("LICENSE.txt",))
    entry = _package_entry(site, info, name="gcc-runtime", spdx=expression)
    _write_policy(tmp_path, packages=({**entry, **entry_fields},))

    (finding,) = _run(tmp_path)
    assert finding.severity is Severity.ERROR
    assert finding.fingerprint == "config"
    assert f"root.packages[gcc-runtime].off_list_operands{diagnostic}" in finding.message


def test_tracked_policy_pins_numpy_operands_and_gpl_exception() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    document = yaml.load((repo_root / CONFIG_PATH).read_text(encoding="utf-8"), Loader=licence_rule._UniqueKeySafeLoader)
    policies = licence_rule._load_policies(document)
    assert not policies["root"].allowed_with
    assert not policies["gateway"].allowed_with
    assert "numpy" in policies["root"].packages
    assert "numpy" not in policies["gateway"].packages
    assert {("GPL-3.0-or-later", "GCC-exception-3.1")} == licence_rule._ALLOWED_GPL_PAIRS

    gcc_exception_operands = {
        (environment, package, operand)
        for environment, policy in policies.items()
        for package, entry in policy.packages.items()
        for operand in licence_rule._off_list_operands(entry.spdx, frozenset(), frozenset())
        if operand.endswith(" WITH GCC-exception-3.1")
    }
    assert gcc_exception_operands == {("root", "numpy", "GPL-3.0-or-later WITH GCC-exception-3.1")}

    (numpy,) = [entry for entry in document["environments"]["root"]["packages"] if entry["name"] == "numpy"]
    assert numpy["off_list_operands"].keys() == {
        "BSD-3-Clause-Open-MPI",
        "GPL-3.0-or-later WITH GCC-exception-3.1",
        "LGPL-2.1-or-later",
        "NCSA",
        "Zlib",
    }


def test_package_entry_compares_canonical_expressions(tmp_path: Path, site: Path) -> None:
    expression = "(MIT OR Apache-2.0 WITH LLVM-exception) AND LGPL-3.0-only"
    info = _write_distribution(site, "package-example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="package-example", spdx=" ( mit or apache-2.0 with llvm-exception ) and lgpl-3.0-only ")
    off_list = {
        "MIT": "Reviewed the MIT notice",
        "Apache-2.0 WITH LLVM-exception": "Reviewed the LLVM exception",
        "LGPL-3.0-only": "Reviewed the LGPL terms",
    }
    _write_policy(tmp_path, allowed=(), packages=({**entry, "off_list_operands": off_list},))

    assert _run(tmp_path) == []

    different_expression = {
        **entry,
        "spdx": "(MIT OR Apache-2.0) AND LGPL-3.0-only",
        "off_list_operands": {
            "MIT": off_list["MIT"],
            "Apache-2.0": "Reviewed the Apache terms",
            "LGPL-3.0-only": off_list["LGPL-3.0-only"],
        },
    }
    _write_policy(tmp_path, allowed=(), packages=(different_expression,))
    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:package-example"
    assert f"disagrees with SPDX expression {expression!r}" in finding.message


def test_package_entry_requires_off_list_operands_field(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "example", "1.0", expression="ISC")
    entry = _package_entry(site, info, name="example", spdx="ISC")
    _write_policy(tmp_path, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[example].off_list_operands" in finding.message
    assert "missing: ['ISC'], stale: []" in finding.message


def test_package_entry_rejects_missing_off_list_operand(tmp_path: Path, site: Path) -> None:
    expression = "ISC OR LGPL-3.0-only"
    info = _write_distribution(site, "example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="example", spdx=expression)
    entry["accepted"] = "Reviewed the ISC and LGPL-3.0-only terms"
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {"ISC": "Reviewed the ISC notice"}},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[example].off_list_operands" in finding.message
    assert "missing: ['LGPL-3.0-only'], stale: []" in finding.message


def test_package_entry_rejects_off_list_key_absent_from_expression(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "example", "1.0", expression="ISC")
    entry = _package_entry(site, info, name="example", spdx="ISC")
    off_list = {"ISC": "Reviewed the ISC notice", "BSD-3-Clause": "Reviewed the BSD terms"}
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": off_list},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[example].off_list_operands" in finding.message
    assert "missing: [], stale: ['BSD-3-Clause']" in finding.message


def test_package_entry_rejects_off_list_key_for_on_list_operand(tmp_path: Path, site: Path) -> None:
    expression = "MIT AND ISC"
    info = _write_distribution(site, "example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="example", spdx=expression)
    off_list = {"ISC": "Reviewed the ISC notice", "MIT": "Reviewed the MIT notice"}
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": off_list},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[example].off_list_operands" in finding.message
    assert "missing: [], stale: ['MIT']" in finding.message


@pytest.mark.parametrize(
    "key",
    ["isc", "Apache-2.0  WITH LLVM-exception", "No-Such-Licence", "LicenseRef-Reviewed", "(ISC)", "MIT AND ISC", 10],
)
def test_package_entry_rejects_invalid_off_list_operand_key(tmp_path: Path, site: Path, key: object) -> None:
    info = _write_distribution(site, "example", "1.0", expression="ISC")
    entry = _package_entry(site, info, name="example", spdx="ISC")
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {key: "Reviewed the terms"}},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert f"root.packages[example].off_list_operands key {key!r} must be a canonical SPDX licence operand" in finding.message


@pytest.mark.parametrize("reason", ["", " \t ", 42], ids=["empty", "whitespace", "not-text"])
def test_package_entry_requires_non_empty_off_list_operand_reason(tmp_path: Path, site: Path, reason: object) -> None:
    info = _write_distribution(site, "example", "1.0", expression="ISC")
    entry = _package_entry(site, info, name="example", spdx="ISC")
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {"ISC": reason}},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[example].off_list_operands['ISC'] must be a non-empty string" in finding.message


def test_package_entry_rejects_off_list_operands_when_all_operands_are_allowed(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "example", "1.0", expression="MIT")
    entry = _package_entry(site, info, name="example", spdx="MIT")
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {"MIT": "Reviewed the MIT notice"}},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[example].off_list_operands" in finding.message
    assert "missing: [], stale: ['MIT']" in finding.message


def test_package_entry_rejects_empty_off_list_operands(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "example", "1.0", expression="MIT")
    entry = _package_entry(site, info, name="example", spdx="MIT")
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {}},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[example].off_list_operands must be omitted when there are no off-list operands" in finding.message


@pytest.mark.parametrize("operands", [None, ["ISC"]], ids=["null", "list"])
def test_package_entry_requires_off_list_operands_mapping(tmp_path: Path, site: Path, operands: object) -> None:
    info = _write_distribution(site, "example", "1.0", expression="ISC")
    entry = _package_entry(site, info, name="example", spdx="ISC")
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": operands},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[example].off_list_operands must be a mapping (expected keys: ['ISC'])" in finding.message


def test_package_entry_clears_with_complete_off_list_operands(tmp_path: Path, site: Path) -> None:
    expression = "MIT AND (Apache-2.0 WITH LLVM-exception OR ISC)"
    info = _write_distribution(site, "example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="example", spdx=expression)
    allowed = ("MIT", "Apache-2.0")
    _write_policy(tmp_path, allowed=allowed)
    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:example"
    assert f"SPDX expression {expression!r} is not allowed" in finding.message

    off_list = {"ISC": "Reviewed the ISC notice", "Apache-2.0 WITH LLVM-exception": "Reviewed the LLVM exception"}
    _write_policy(tmp_path, allowed=allowed, packages=({**entry, "off_list_operands": off_list},))
    assert _run(tmp_path) == []


def test_package_entry_with_only_on_list_operands_omits_field(tmp_path: Path, site: Path) -> None:
    expression = "MIT AND Apache-2.0 WITH LLVM-exception"
    info = _write_distribution(site, "example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="example", spdx=expression)
    _write_policy(tmp_path, allowed=("MIT", "Apache-2.0"), allowed_with=("Apache-2.0 WITH LLVM-exception",), packages=(entry,))

    assert _run(tmp_path) == []


def test_package_entry_rejects_replaced_off_list_operand(tmp_path: Path, site: Path) -> None:
    # Same number of keys as off-list operands, but the wrong operand: only set equality catches it.
    info = _write_distribution(site, "example", "1.0", expression="ISC")
    entry = _package_entry(site, info, name="example", spdx="ISC")
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {"BSD-3-Clause": "Reviewed the BSD terms"}},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "root.packages[example].off_list_operands" in finding.message
    assert "missing: ['ISC'], stale: ['BSD-3-Clause']" in finding.message


def test_package_entry_requires_off_list_operand_in_allowed_or_expression(tmp_path: Path, site: Path) -> None:
    expression = "MIT OR ISC"
    info = _write_distribution(site, "example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="example", spdx=expression)
    _write_policy(tmp_path)
    assert _run(tmp_path) == []

    _write_policy(tmp_path, packages=(entry,))
    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "missing: ['ISC'], stale: []" in finding.message

    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {"ISC": "Reviewed the ISC notice"}},))
    assert _run(tmp_path) == []


def test_package_entry_requires_the_specific_with_exception(tmp_path: Path, site: Path) -> None:
    expression = "Apache-2.0 WITH LLVM-exception"
    info = _write_distribution(site, "example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="example", spdx=expression)
    allowed, allowed_with = ("Apache-2.0",), ("Apache-2.0 WITH Classpath-exception-2.0",)
    _write_policy(tmp_path, allowed=allowed, allowed_with=allowed_with, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "missing: ['Apache-2.0 WITH LLVM-exception'], stale: []" in finding.message

    off_list = {expression: "Reviewed the LLVM exception"}
    _write_policy(tmp_path, allowed=allowed, allowed_with=allowed_with, packages=({**entry, "off_list_operands": off_list},))
    assert _run(tmp_path) == []


def test_package_entry_rejects_empty_off_list_operands_when_operands_are_expected(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "example", "1.0", expression="ISC")
    entry = _package_entry(site, info, name="example", spdx="ISC")
    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {}},))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "missing: ['ISC'], stale: []" in finding.message


def test_package_entry_preserves_plus_suffix_in_off_list_operand(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "example", "1.0", expression="MIT+")
    entry = _package_entry(site, info, name="example", spdx="MIT+")
    _write_policy(tmp_path, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "missing: ['MIT+'], stale: []" in finding.message

    _write_policy(tmp_path, packages=({**entry, "off_list_operands": {"MIT+": "Reviewed the MIT terms"}},))
    assert _run(tmp_path) == []


def test_package_entry_refuses_licence_ref_inside_expression(tmp_path: Path, site: Path) -> None:
    expression = "MIT OR LicenseRef-Reviewed"
    info = _write_distribution(site, "package-example", "1.0", expression=expression)
    entry = _package_entry(site, info, name="package-example", spdx=expression)
    _write_policy(tmp_path, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert ".spdx must exclude LicenseRef- identifiers" in finding.message


def test_package_entry_requires_an_installed_distribution(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "installed", "1.0", expression="MIT")
    entry = _package_entry(site, info, name="absent", version="1.0", spdx="MIT")
    _write_policy(tmp_path, packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:absent"
    assert finding.message == "root: package entry for 'absent' has no installed distribution"


def test_package_entry_cannot_override_a_conflicting_expression(tmp_path: Path, site: Path) -> None:
    info = _write_distribution(site, "package-example", "1.0", expression="MIT")
    entry = _package_entry(site, info, name="package-example", version="1.0", spdx="ISC")
    _write_policy(tmp_path, allowed=("MIT", "ISC"), packages=(entry,))

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:package-example"
    assert "package entry for 'ISC' disagrees with SPDX expression 'MIT'" in finding.message


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        ("Version: 1.0", "requires exactly one Name header"),
        ("Name: \nVersion: 1.0", "distribution Name must be a non-empty string"),
        ("Name: example!\nVersion: 1.0", "example!"),
        ("Name: example\nName: other\nVersion: 1.0", "requires exactly one Name header"),
        ("Name: example\nname: example\nVersion: 1.0", "requires exactly one Name header"),
        ("Name: example", "requires exactly one Version header"),
        ("Name: example\nVersion: ", "distribution Version must be a non-empty string"),
        ("Name: example\nVersion: invalid-version", "Invalid version: 'invalid-version'"),
        ("Name: example\nVersion: 1.0\nVersion: 2.0", "requires exactly one Version header"),
        ("Name: example\nVersion: 1.0\nversion: 1.0", "requires exactly one Version header"),
    ],
)
def test_distribution_requires_valid_unique_identity_headers(tmp_path: Path, site: Path, identity: str, expected: str) -> None:
    info = _write_distribution(site, "example", "1.0")
    (info / "METADATA").write_text(f"Metadata-Version: 2.4\n{identity}\nLicense-Expression: MIT\n", encoding="utf-8")
    _write_policy(tmp_path)

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "environment:root:metadata"
    assert expected in finding.message


def test_duplicate_canonical_distribution_names_fail(tmp_path: Path, site: Path) -> None:
    _write_policy(tmp_path)
    _write_distribution(site, "same_name", "1.0", expression="MIT")
    _write_distribution(site, "Same-Name", "2.0", expression="MIT")

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:root:same-name"
    assert "duplicate installed distribution" in finding.message


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ("[]", "Expected one environments mapping"),
        ("unrelated: {}", "Expected one environments mapping"),
        ("environments: []", "Expected at least one configured environment"),
        ("environments: {root: []}", "root must define allowed, allowed_with and packages"),
        ("environments: {root: {allowed: [MIT], packages: []}}", "root must define allowed, allowed_with and packages"),
        (
            "environments: {root: {allowed: MIT, allowed_with: [], packages: []}}",
            "root.allowed, allowed_with and packages must be lists",
        ),
        (
            "environments: {root: {allowed: [MIT], allowed_with: [], packages: [MIT]}}",
            "root.packages entries must be mappings",
        ),
        ("environments: {}\nenvironments: {root: {allowed: [MIT], allowed_with: [], packages: []}}", "duplicate YAML mapping key"),
        (
            "environments: {root: {}, root: {allowed: [MIT], allowed_with: [], packages: []}}",
            "duplicate YAML mapping key",
        ),
        (
            "environments: {root: {allowed: [], allowed: [MIT], allowed_with: [], packages: []}}",
            "duplicate YAML mapping key",
        ),
        (
            "environments: {root: {allowed: [MIT], allowed_with: [], packages: [\n"
            "  {name: other, name: example, version: '1.0', spdx: MIT, accepted: reviewed, "
            "licence_file: example-1.0.dist-info/licenses/LICENSE.txt, licence_metadata_sha256: '" + "0" * 64 + "'}\n"
            "]}}",
            "duplicate YAML mapping key",
        ),
        (
            "environments:\n"
            "  root: {allowed: [], allowed_with: [], packages: []}\n"
            "  ' root ': {allowed: [MIT], allowed_with: [], packages: []}",
            "duplicate configured environment name 'root'",
        ),
    ],
)
def test_malformed_licence_policy_is_rejected(tmp_path: Path, site: Path, document: str, expected: str) -> None:
    policy_path = tmp_path / CONFIG_PATH
    policy_path.parent.mkdir(parents=True)
    policy_path.write_text(document, encoding="utf-8")
    _write_distribution(site, "example", "1.0", expression="MIT")

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert expected in finding.message


@pytest.mark.parametrize(
    ("env_template", "expected"),
    [
        (None, f"{ENVIRONMENTS_VARIABLE} is required"),
        ("root={root}\nextra={gateway}", "unknown environment 'extra'"),
        ("root={root}", "omits configured environments: gateway"),
        ("root={root}\ngateway={root}", "must use distinct paths"),
        ("root={root}\nroot={root}\ngateway={gateway}", "repeats environment 'root'"),
        ("root={root}\ngateway={empty}", "gateway: no installed distributions"),
        ("root={root}\ngateway={gateway}", None),
    ],
)
def test_environment_selection_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_template: str | None, expected: str | None
) -> None:
    _write_policy(tmp_path, environments=("root", "gateway"))
    root = tmp_path / "root"
    gateway = tmp_path / "gateway"
    empty = tmp_path / "empty"
    empty.mkdir()
    _write_distribution(root, "root-only", "1.0", expression="MIT")
    _write_distribution(gateway, "gateway-only", "2.0", expression="MIT")
    if env_template is None:
        monkeypatch.delenv(ENVIRONMENTS_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(ENVIRONMENTS_VARIABLE, env_template.format(root=root, gateway=gateway, empty=empty))

    findings = _run(tmp_path)
    if expected is None:
        assert findings == []
    else:
        (finding,) = findings
        assert expected in finding.message


def test_environment_policies_are_applied_separately(tmp_path: Path, site: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_policies(tmp_path, {"root": _environment_policy(allowed=("MIT",)), "gateway": _environment_policy(allowed=("ISC",))})
    gateway = tmp_path / "gateway"
    _write_distribution(site, "shared", "1.0", expression="MIT")
    _write_distribution(gateway, "shared", "1.0", expression="MIT")
    monkeypatch.setenv(ENVIRONMENTS_VARIABLE, f"root={site}\ngateway={gateway}")

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:gateway:shared"
    assert "SPDX expression 'MIT' is not allowed" in finding.message


def test_package_off_list_operands_are_environment_scoped(tmp_path: Path, site: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = tmp_path / "gateway"
    root_info = _write_distribution(site, "shared", "1.0", expression="MIT")
    gateway_info = _write_distribution(gateway, "shared", "1.0", expression="MIT")
    root_entry = _package_entry(site, root_info, name="shared", spdx="MIT")
    gateway_entry = _package_entry(gateway, gateway_info, name="shared", spdx="MIT")
    root_policy = _environment_policy(packages=(root_entry,))
    monkeypatch.setenv(ENVIRONMENTS_VARIABLE, f"root={site}\ngateway={gateway}")

    _write_policies(tmp_path, {"root": root_policy, "gateway": _environment_policy(allowed=(), packages=(gateway_entry,))})
    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "config"
    assert "gateway.packages[shared].off_list_operands" in finding.message
    assert "missing: ['MIT'], stale: []" in finding.message

    gateway_package = {**gateway_entry, "off_list_operands": {"MIT": "Reviewed the MIT notice for this environment"}}
    _write_policies(tmp_path, {"root": root_policy, "gateway": _environment_policy(allowed=(), packages=(gateway_package,))})
    assert _run(tmp_path) == []


def test_package_evidence_is_approved_per_environment(tmp_path: Path, site: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = tmp_path / "gateway"
    root_info = _write_distribution(site, "shared", "1.0", expression="LGPL-3.0-only")
    gateway_info = _write_distribution(gateway, "shared", "1.0", expression="LGPL-3.0-only")
    entry = _package_entry(site, root_info, name="shared", version="1.0", spdx="LGPL-3.0-only")
    _package_entry(gateway, gateway_info, name="shared", version="1.0", spdx="LGPL-3.0-only")
    package = {**entry, "off_list_operands": {"LGPL-3.0-only": "Reviewed the LGPL terms"}}
    _write_policies(tmp_path, {"root": _environment_policy(packages=(package,)), "gateway": _environment_policy()})
    monkeypatch.setenv(ENVIRONMENTS_VARIABLE, f"root={site}\ngateway={gateway}")

    (finding,) = _run(tmp_path)
    assert finding.fingerprint == "distribution:gateway:shared"
    assert "SPDX expression 'LGPL-3.0-only' is not allowed" in finding.message
