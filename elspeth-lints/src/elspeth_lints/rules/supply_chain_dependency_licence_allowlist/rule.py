"""Check installed distribution metadata without importing the distributions.

Package evidence is the SHA-256 of UTF-8 JSON encoded with sorted keys, ASCII
escapes and separators ``,`` and ``:`` (no whitespace between tokens). The keys
``License-Expression`` and ``License`` hold arrays of the values returned by the
metadata reader in header order. ``Classifier`` holds the ``License ::``
classifiers, sorted. ``License-File`` holds an array of
``{"path": ..., "sha256": ...}`` objects sorted by path, with the declared paths
and digests of the installed file bytes, each located through the installed file
inventory. Every value is kept byte-exact. ``licence_file`` holds the same
object for an entry's site-packages relative fallback, or null (including
when the entry relies on upstream evidence). A file that cannot be verified
has a null digest for diagnostics and blocks approval. Name, version and
recorded upstream evidence are outside the digest. Upstream evidence
additionally requires the exact version of the release it documents.

An entry's ``off_list_operands`` maps each SPDX operand outside its
environment's allow lists to a non-empty reason. A ``WITH`` pair is a single
operand checked against ``allowed_with``. Entries with no off-list operands
omit the field.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
from collections import deque
from collections.abc import Hashable, Sequence, Set
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import yaml

from elspeth_lints.core.protocols import Finding, RuleContext, RuleMetadata, RuleScope, Severity
from elspeth_lints.rules.supply_chain_dependency_licence_allowlist.metadata import (
    CONFIG_PATH,
    ENVIRONMENTS_VARIABLE,
    RULE_ID,
    RULE_METADATA,
)

_CLASSIFIER_LICENCES = {
    "License :: OSI Approved :: GNU General Public License v3 (GPLv3)": "GPL-3.0-only",  # Trove has a separate v3-or-later label.
    "License :: OSI Approved :: ISC License (ISCL)": "ISC",  # Names the standard ISC licence. ISC-Veillard is separately named.
    "License :: OSI Approved :: MIT License": "MIT",  # Names the standard MIT licence. MIT variants have distinct names.
}

_CLASSIFIER_FAMILIES = {
    # SPDX lists all three published Apache Software License versions.
    "License :: OSI Approved :: Apache Software License": frozenset({"Apache-1.0", "Apache-1.1", "Apache-2.0"}),
    # The BSD text variants include the zero-clause form and historical BSD wordings.
    "License :: OSI Approved :: BSD License": frozenset(
        {
            "0BSD",
            "BSD-1-Clause",
            "BSD-2-Clause",
            "BSD-2-Clause-Darwin",
            "BSD-2-Clause-first-lines",
            "BSD-2-Clause-FreeBSD",
            "BSD-2-Clause-NetBSD",
            "BSD-2-Clause-Patent",
            "BSD-2-Clause-pkgconf-disclaimer",
            "BSD-2-Clause-Views",
            "BSD-3-Clause",
            "BSD-3-Clause-acpica",
            "BSD-3-Clause-Attribution",
            "BSD-3-Clause-Clear",
            "BSD-3-Clause-flex",
            "BSD-3-Clause-HP",
            "BSD-3-Clause-LBNL",
            "BSD-3-Clause-Modification",
            "BSD-3-Clause-No-Military-License",
            "BSD-3-Clause-No-Nuclear-License",
            "BSD-3-Clause-No-Nuclear-License-2014",
            "BSD-3-Clause-No-Nuclear-Warranty",
            "BSD-3-Clause-Open-MPI",
            "BSD-3-Clause-Sun",
            "BSD-4-Clause",
            "BSD-4-Clause-Shortened",
            "BSD-4-Clause-UC",
            "BSD-4.3RENO",
            "BSD-4.3TAHOE",
            "BSD-Advertising-Acknowledgement",
            "BSD-Attribution-HPND-disclaimer",
            "BSD-Inferno-Nettverk",
            "BSD-Protection",
            "BSD-Source-beginning-file",
            "BSD-Source-Code",
            "BSD-Systemics",
            "BSD-Systemics-W3Works",
        }
    ),
    # GNU Library v2 and Lesser v2.1/v3, including the deprecated SPDX spellings.
    "License :: OSI Approved :: GNU Library or Lesser General Public License (LGPL)": frozenset(
        {
            "LGPL-2.0",
            "LGPL-2.0+",
            "LGPL-2.0-only",
            "LGPL-2.0-or-later",
            "LGPL-2.1",
            "LGPL-2.1+",
            "LGPL-2.1-only",
            "LGPL-2.1-or-later",
            "LGPL-3.0",
            "LGPL-3.0+",
            "LGPL-3.0-only",
            "LGPL-3.0-or-later",
        }
    ),
    # The classifier names version 2.0, which SPDX records in two forms.
    "License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)": frozenset({"MPL-2.0", "MPL-2.0-no-copyleft-exception"}),
    # The unversioned foundation label can refer to the PSF licence or the Python licences that incorporate it.
    "License :: OSI Approved :: Python Software Foundation License": frozenset({"PSF-2.0", "Python-2.0", "Python-2.0.1"}),
}

# GNU GPL and AGPL identifiers from the SPDX catalogue, including deprecated
# spellings and historical licence IDs with bundled exceptions.
_GPL_LICENCES = frozenset(
    {
        "GPL-1.0",
        "GPL-1.0+",
        "GPL-1.0-only",
        "GPL-1.0-or-later",
        "GPL-2.0",
        "GPL-2.0+",
        "GPL-2.0-only",
        "GPL-2.0-or-later",
        "GPL-2.0-with-GCC-exception",
        "GPL-2.0-with-autoconf-exception",
        "GPL-2.0-with-bison-exception",
        "GPL-2.0-with-classpath-exception",
        "GPL-2.0-with-font-exception",
        "GPL-3.0",
        "GPL-3.0+",
        "GPL-3.0-only",
        "GPL-3.0-or-later",
        "GPL-3.0-with-GCC-exception",
        "GPL-3.0-with-autoconf-exception",
    }
)
_AGPL_LICENCES = frozenset(
    {
        "AGPL-1.0",
        "AGPL-1.0-only",
        "AGPL-1.0-or-later",
        "AGPL-3.0",
        "AGPL-3.0-only",
        "AGPL-3.0-or-later",
    }
)
_ENTRY_RESTRICTED_LICENCES = _GPL_LICENCES | _AGPL_LICENCES
# Change only at the maintainer's direction.
_ALLOWED_GPL_PAIRS: frozenset[tuple[str, str]] = frozenset({("GPL-3.0-or-later", "GCC-exception-3.1")})

_OSI_APPROVED = "License :: OSI Approved"
# DFSG and freely distributable labels can accompany an identifying classifier.
# On their own they require evidence. The general OSI label is informational.
_NON_IDENTIFYING_CLASSIFIERS = frozenset({"License :: DFSG approved", "License :: Freely Distributable", _OSI_APPROVED})


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """Reject repeated mapping keys at every depth of a licence policy."""

    def construct_mapping(self, node: yaml.nodes.MappingNode, deep: bool = False) -> dict[Hashable, object]:
        # SafeLoader flattens merge keys before constructing the mapping.
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.constructor.ConstructorError(None, None, "duplicate YAML mapping key", node.start_mark)
        return mapping


@dataclass(frozen=True, slots=True)
class _UpstreamLicence:
    url: str
    sha256: str


@dataclass(frozen=True, slots=True)
class _PackageEntry:
    name: str
    version: str | None
    spdx: str
    licence_file: str | None
    upstream_licence: _UpstreamLicence | None
    licence_metadata_sha256: str
    accepted: str


@dataclass(frozen=True, slots=True)
class _Policy:
    allowed: frozenset[str]
    allowed_with: frozenset[str]
    packages: dict[str, _PackageEntry]


@dataclass(frozen=True, slots=True)
class _LicenceAssessment:
    expression: str | None
    unknown_classifiers: frozenset[str]
    conflicts: tuple[str, ...]
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _LicenceEvidence:
    sha256: str
    parts: dict[str, object]
    problems: tuple[str, ...]

    def describe(self, licences: _LicenceFields) -> str:
        preview = {
            **self.parts,
            "License-Expression": [_header_preview(value) for value in licences.expressions],
            "License": [_header_preview(value) for value in licences.licences],
        }
        return f"current licence_metadata_sha256={self.sha256}; licence metadata={_canonical_json(preview)}"


@dataclass(frozen=True, slots=True)
class _LicenceFields:
    expressions: tuple[str, ...]
    classifiers: tuple[str, ...]
    licences: tuple[str, ...]
    files: tuple[str, ...]

    def assess(self) -> _LicenceAssessment:
        expression = _canonical_expression(self.expressions[0]) if len(self.expressions) == 1 else None
        licence = _canonical_expression(self.licences[0]) if len(self.licences) == 1 else None
        classifiers = frozenset(self.classifiers)
        classified = frozenset(_CLASSIFIER_LICENCES[item] for item in classifiers.intersection(_CLASSIFIER_LICENCES))
        families = classifiers.intersection(_CLASSIFIER_FAMILIES)
        unknown = classifiers.difference(_CLASSIFIER_LICENCES, families, _NON_IDENTIFYING_CLASSIFIERS)

        expression_ids, licence_ids = _licence_ids(expression), _licence_ids(licence)
        conflicts = [
            *_source_conflicts("License-Expression", expression_ids, "Classifier", classified),
            *_source_conflicts("License-Expression", expression_ids, "License", licence_ids),
        ]
        if classified:
            classifier_ids = classified.union(*(_CLASSIFIER_FAMILIES[item] for item in families))
            conflicts.extend(_source_conflicts("Classifier", classifier_ids, "License", licence_ids))

        # Compare family labels with the primary expression when it identifies
        # licences. Otherwise the legacy field can corroborate a family.
        for classifier in sorted(families):
            family = _CLASSIFIER_FAMILIES[classifier]
            if expression_ids:
                if family.isdisjoint(expression_ids):
                    conflicts.append(_family_conflict("License-Expression", f"Classifier {classifier!r}", expression_ids))
            elif licence_ids and family.isdisjoint(licence_ids):
                conflicts.append(_family_conflict(f"Classifier {classifier!r}", "License", licence_ids))

        notes: list[str] = []
        if _OSI_APPROVED in classifiers:
            notes.append(f"Classifier {_OSI_APPROVED!r} does not identify a licence")
        if len(self.licences) == 1 and licence is None:
            notes.append("License field could not be canonicalised as an SPDX expression")

        if self.expressions:
            selected = expression
        elif not classifiers - {_OSI_APPROVED} or (families and not unknown and classified <= licence_ids):
            # Family labels cannot determine an expression. License can supply it
            # when it also covers every specific classifier.
            selected = licence
        elif len(classified) == 1 and not families and not unknown:
            selected = next(iter(classified))
        else:
            # Trove supplies no AND/OR semantics when classifiers differ.
            selected = None
        return _LicenceAssessment(selected, unknown, tuple(conflicts), tuple(notes))


@dataclass(frozen=True, slots=True)
class DependencyLicenceAllowlistRule:
    """Apply dependency licence policy when its configuration is in scope."""

    id: str = RULE_ID
    scope: RuleScope = RuleScope.WHOLE_REPO
    metadata: RuleMetadata = RULE_METADATA

    def analyze(self, tree: ast.AST, file_path: Path, context: RuleContext) -> list[Finding]:
        return self.analyze_repository(context.root, os.environ.get(ENVIRONMENTS_VARIABLE))

    def analyze_repository(self, root: Path, environment_spec: str | None) -> list[Finding]:
        config_file = root / CONFIG_PATH
        try:
            config = config_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError) as exc:
            return [_finding("config", f"Cannot read {CONFIG_PATH}: {exc}")]

        try:
            policies = _load_policies(yaml.load(config, Loader=_UniqueKeySafeLoader))
        except (ValueError, yaml.YAMLError) as exc:
            return [_finding("config", f"Invalid {CONFIG_PATH}: {exc}")]
        try:
            paths = _environment_paths(environment_spec, policies.keys())
        except (OSError, ValueError) as exc:
            return [_finding("environments", str(exc))]

        return [finding for name, path in sorted(paths.items()) for finding in _scan_environment(name, path, policies[name])]


def _finding(fingerprint: str, message: str, *, severity: Severity = Severity.ERROR) -> Finding:
    return Finding(rule_id=RULE_ID, file_path=CONFIG_PATH, line=1, column=0, message=message, fingerprint=fingerprint, severity=severity)


def _canonical_expression(raw: str) -> str | None:
    # Packaging is available in the frozen audit environment. Keep it out
    # of the import path for standalone lint commands that do not use this rule.
    from packaging.licenses import InvalidLicenseExpression, canonicalize_license_expression

    try:
        return canonicalize_license_expression(raw)
    except InvalidLicenseExpression:
        return None


def _normal_name(raw: str) -> str:
    from packaging.utils import canonicalize_name

    return canonicalize_name(raw, validate=True)


def _expression_tokens(expression: str) -> list[str]:
    return expression.replace("(", " ( ").replace(")", " ) ").split()


def _licence_ids(expression: str | None) -> frozenset[str]:
    tokens = _expression_tokens(expression or "")
    return frozenset(
        token
        for index, token in enumerate(tokens)
        if token not in {"(", ")", "AND", "OR", "WITH"} and (index == 0 or tokens[index - 1] != "WITH")
    )


def _source_conflicts(higher_name: str, higher: frozenset[str], lower_name: str, lower: frozenset[str]) -> list[str]:
    if not higher:
        return []
    return [
        f"licence metadata conflict between {higher_name} and {lower_name}: {item!r} is absent from {higher_name}"
        for item in sorted(lower - higher)
    ]


def _family_conflict(higher_name: str, lower_name: str, ids: frozenset[str]) -> str:
    offending = ", ".join(repr(item) for item in sorted(ids))
    return f"licence metadata conflict between {higher_name} and {lower_name}: {offending} outside the classifier's SPDX family"


def _expression_allowed(expression: str, policy: _Policy) -> bool:
    # Packaging validates and canonicalises SPDX. Substitute each licence
    # atom with its verdict and let Python's parser apply AND/OR precedence.
    tokens = deque(_expression_tokens(expression))
    boolean_tokens: list[str] = []
    while tokens:
        token = tokens.popleft()
        if token in {"(", ")", "AND", "OR"}:
            boolean_tokens.append(token.lower())
            continue
        allowed = token in policy.allowed
        if tokens and tokens[0] == "WITH":
            tokens.popleft()
            exception = tokens.popleft()
            allowed = allowed and f"{token} WITH {exception}" in policy.allowed_with
        boolean_tokens.append(str(allowed))
    return _evaluate_boolean(ast.parse(" ".join(boolean_tokens), mode="eval").body)


def _evaluate_boolean(node: ast.expr) -> bool:
    match node:
        case ast.Constant(value=bool() as allowed):
            return allowed
        case ast.BoolOp(op=ast.And(), values=operands):
            return all(_evaluate_boolean(item) for item in operands)
        case ast.BoolOp(op=ast.Or(), values=operands):
            return any(_evaluate_boolean(item) for item in operands)
    raise AssertionError("Unexpected operator in canonical licence expression")


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _identity_header(values: Sequence[object] | None, name: str) -> str:
    if values is None or len(values) != 1:
        raise ValueError(f"distribution metadata requires exactly one {name} header")
    return _text(values[0], f"distribution {name}")


def _spdx_id(value: object, label: str) -> str:
    expression = _canonical_expression(_text(value, label))
    if expression is None or any(char in expression for char in " ()+") or expression.startswith("LicenseRef-"):
        raise ValueError(f"{label} must be a single SPDX licence identifier")
    return expression


def _entry_expression(value: object, label: str) -> str:
    expression = _canonical_expression(_text(value, label))
    if expression is None:
        raise ValueError(f"{label} must be an SPDX expression")
    tokens = _expression_tokens(expression)
    for index, token in enumerate(tokens):
        if token.startswith("LicenseRef-"):
            raise ValueError(f"{label} must exclude LicenseRef- identifiers")
        # Packaging also accepts the SPDX '+' suffix on catalogue IDs.
        if token.removesuffix("+") in _ENTRY_RESTRICTED_LICENCES:
            clause = tokens[index + 1 : index + 3]
            if len(clause) != 2 or clause[0] != "WITH" or (token, clause[1]) not in _ALLOWED_GPL_PAIRS:
                raise ValueError(f"{label} must exclude GPL and AGPL licences without an allowed WITH exception ({token!r})")
    return expression


def _off_list_operands(expression: str, allowed: Set[str], allowed_with: Set[str]) -> set[str]:
    tokens = deque(_expression_tokens(expression))
    operands: set[str] = set()
    while tokens:
        token = tokens.popleft()
        if token in {"(", ")", "AND", "OR"}:
            continue
        if tokens and tokens[0] == "WITH":
            tokens.popleft()
            operand = f"{token} WITH {tokens.popleft()}"
            if operand not in allowed_with:
                operands.add(operand)
        elif token not in allowed:
            operands.add(token)
    return operands


def _validate_off_list_operands(entry: dict[Hashable, object], expected: set[str], label: str) -> None:
    raw_operands = entry.get("off_list_operands", {})
    if not isinstance(raw_operands, dict):
        raise ValueError(f"{label} must be a mapping (expected keys: {sorted(expected)!r})")

    keys: set[str] = set()
    for key, reason in raw_operands.items():
        tokens = _expression_tokens(key) if isinstance(key, str) else []
        if (
            not isinstance(key, str)
            or _canonical_expression(key) != key
            or key.startswith("LicenseRef-")
            or (len(tokens) != 1 and (len(tokens) != 3 or tokens[1] != "WITH"))
        ):
            raise ValueError(f"{label} key {key!r} must be a canonical SPDX licence operand")
        _text(reason, f"{label}[{key!r}]")
        keys.add(key)

    if keys != expected:
        raise ValueError(
            f"{label} keys must match off-list operands (missing: {sorted(expected - keys)!r}, stale: {sorted(keys - expected)!r})"
        )
    if not keys and "off_list_operands" in entry:
        raise ValueError(f"{label} must be omitted when there are no off-list operands")


def _load_policies(document: object) -> dict[str, _Policy]:
    if not isinstance(document, dict) or set(document) != {"environments"}:
        raise ValueError("Expected one environments mapping")
    environments = document["environments"]
    if not isinstance(environments, dict) or not environments:
        raise ValueError("Expected at least one configured environment")
    policies: dict[str, _Policy] = {}
    for raw_name, value in environments.items():
        name = _text(raw_name, "environment name")
        if name in policies:
            raise ValueError(f"duplicate configured environment name {name!r}")
        policies[name] = _load_policy(name, value)
    return policies


def _load_policy(name: str, value: object) -> _Policy:
    if not isinstance(value, dict) or set(value) != {"allowed", "allowed_with", "packages"}:
        raise ValueError(f"{name} must define allowed, allowed_with and packages")
    allowed_raw, with_raw, packages_raw = value["allowed"], value["allowed_with"], value["packages"]
    if not all(isinstance(item, list) for item in (allowed_raw, with_raw, packages_raw)):
        raise ValueError(f"{name}.allowed, allowed_with and packages must be lists")

    allowed = frozenset(_spdx_id(item, f"{name}.allowed licence") for item in allowed_raw)
    if any(item.startswith(("GPL-", "AGPL-", "LGPL")) for item in allowed):
        raise ValueError(f"{name}.allowed must exclude GPL, AGPL and LGPL licences")

    allowed_with: set[str] = set()
    for item in with_raw:
        canonical = _canonical_expression(_text(item, f"{name}.allowed_with licence"))
        if canonical is None:
            raise ValueError(f"{name}.allowed_with requires an SPDX licence WITH an exception")
        tokens = canonical.split()
        if len(tokens) != 3 or tokens[1] != "WITH" or tokens[0] not in allowed:
            raise ValueError(f"{name}.allowed_with requires a licence in allowed WITH an SPDX exception")
        allowed_with.add(canonical)

    packages: dict[str, _PackageEntry] = {}
    for item in packages_raw:
        entry = _load_package(item, name, allowed, allowed_with)
        if entry.name in packages:
            raise ValueError(f"{name} has duplicate package entry for {entry.name!r}")
        packages[entry.name] = entry
    return _Policy(allowed, frozenset(allowed_with), packages)


def _load_package(value: object, environment: str, allowed: Set[str], allowed_with: Set[str]) -> _PackageEntry:
    if not isinstance(value, dict):
        raise ValueError(f"{environment}.packages entries must be mappings")
    name = _normal_name(_text(value.get("name"), f"{environment}.packages name"))
    label = f"{environment}.packages[{name}]"
    if value.keys() - {
        "name",
        "version",
        "spdx",
        "licence_file",
        "upstream_licence",
        "licence_metadata_sha256",
        "accepted",
        "off_list_operands",
    }:
        raise ValueError(f"{label} has unexpected fields")
    version = _text(value["version"], f"{label}.version") if "version" in value else None
    spdx = _entry_expression(value.get("spdx"), f"{label}.spdx")
    _validate_off_list_operands(value, _off_list_operands(spdx, allowed, allowed_with), f"{label}.off_list_operands")
    if "licence_file" in value and "upstream_licence" in value:
        raise ValueError(f"{label} cannot combine licence_file with upstream_licence")
    licence_file = _text(value["licence_file"], f"{label}.licence_file") if "licence_file" in value else None
    if licence_file is not None:
        licence_file = _relative_licence_path(licence_file).as_posix()
    upstream = _load_upstream_licence(value["upstream_licence"], f"{label}.upstream_licence") if "upstream_licence" in value else None
    if upstream is not None and version is None:
        raise ValueError(f"{label}.upstream_licence requires a version")
    sha256 = _text(value.get("licence_metadata_sha256"), f"{label}.licence_metadata_sha256")
    if re.fullmatch(r"[0-9a-fA-F]{64}", sha256) is None:
        raise ValueError(f"{label}.licence_metadata_sha256 must be a SHA-256 hex digest")
    accepted = _text(value.get("accepted"), f"{label}.accepted")
    return _PackageEntry(name, version, spdx, licence_file, upstream, sha256.lower(), accepted)


def _load_upstream_licence(value: object, label: str) -> _UpstreamLicence:
    if not isinstance(value, dict) or set(value) != {"url", "sha256"}:
        raise ValueError(f"{label} must define url and sha256")
    url, sha256 = value["url"], value["sha256"]
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f]", url) is not None:
        raise ValueError(f"{label}.url must be an HTTPS URL")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"{label}.url must be an HTTPS URL") from exc
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"{label}.url must be an HTTPS URL")
    if not isinstance(sha256, str) or re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise ValueError(f"{label}.sha256 must be a 64-character lowercase SHA-256 hex digest")
    return _UpstreamLicence(url, sha256)


def _environment_paths(raw: str | None, expected: Set[str]) -> dict[str, Path]:
    if raw is None or not raw.strip():
        raise ValueError(f"{ENVIRONMENTS_VARIABLE} is required when {CONFIG_PATH} is present")
    paths: dict[str, Path] = {}
    for line in raw.splitlines():
        name, separator, directory = line.strip().partition("=")
        if not separator or not name or not directory:
            raise ValueError(f"{ENVIRONMENTS_VARIABLE} requires one name=path pair per line")
        if name not in expected:
            raise ValueError(f"{ENVIRONMENTS_VARIABLE} names unknown environment {name!r}")
        if name in paths:
            raise ValueError(f"{ENVIRONMENTS_VARIABLE} repeats environment {name!r}")
        path = Path(directory).resolve()
        if path in paths.values():
            raise ValueError(f"{ENVIRONMENTS_VARIABLE} must use distinct paths for each environment")
        paths[name] = path
    if missing := expected - paths.keys():
        raise ValueError(f"{ENVIRONMENTS_VARIABLE} omits configured environments: {', '.join(sorted(missing))}")
    return paths


def _scan_environment(name: str, path: Path, policy: _Policy) -> list[Finding]:
    from packaging.version import Version

    distributions = tuple(metadata.distributions(path=[str(path)])) if path.is_dir() else ()
    if not distributions:
        return [_finding(f"environment:{name}", f"{name}: no installed distributions found at {path}")]

    findings: list[Finding] = []
    seen: set[str] = set()
    for distribution in distributions:
        try:
            fields = distribution.metadata
            licences = _LicenceFields(
                tuple(fields.get_all("License-Expression") or ()),
                tuple(item for item in fields.get_all("Classifier") or () if item.startswith("License ::")),
                tuple(fields.get_all("License") or ()),
                tuple(fields.get_all("License-File") or ()),
            )
        except (OSError, TypeError, ValueError) as exc:
            findings.append(
                _finding(
                    f"environment:{name}:metadata", f"{name}: cannot read distribution metadata: {exc}; licence fingerprint unavailable"
                )
            )
            continue
        try:
            display_name = _identity_header(fields.get_all("Name"), "Name")
            version = _identity_header(fields.get_all("Version"), "Version")
            package = _normal_name(display_name)
            Version(version)
        except (OSError, TypeError, ValueError) as exc:
            evidence = _licence_evidence(distribution, path, licences, None)
            findings.append(
                _finding(f"environment:{name}:metadata", f"{name}: cannot read distribution metadata: {exc}; {evidence.describe(licences)}")
            )
            continue

        fingerprint = f"distribution:{name}:{package}"
        assessment = licences.assess()
        entry = policy.packages.get(package)
        upstream = entry.upstream_licence if entry is not None else None
        issue = "duplicate installed distribution" if package in seen else _licence_issue(assessment, policy, entry)
        seen.add(package)
        if issue or entry is not None:
            evidence = _licence_evidence(distribution, path, licences, entry.licence_file if entry is not None else None)
            problems = [issue] if issue else []
            problems.extend(evidence.problems)
            if entry is not None:
                if upstream is not None and version != entry.version:
                    problems.append(f"upstream licence covers {entry.version}, installed {version}")
                if licences.files and upstream is not None:
                    problems.append("package entry cannot use upstream_licence when the distribution declares License-File")
                if not licences.files and entry.licence_file is None and upstream is None:
                    problems.append("package entry requires licence_file or upstream_licence when there are no License-File headers")
                if evidence.sha256 != entry.licence_metadata_sha256:
                    problems.append(f"package entry licence metadata fingerprint mismatch (expected {entry.licence_metadata_sha256})")
            if problems:
                if entry is not None and assessment.conflicts:
                    problems[:0] = [*assessment.conflicts, "a verified package entry is required"]
                detail = "; ".join(problems)
                findings.append(_finding(fingerprint, f"{name}: {display_name} {version}: {detail}; {evidence.describe(licences)}"))
                continue
        if upstream is not None:
            findings.append(
                _finding(
                    f"{fingerprint}:upstream-licence-note",
                    f"{name}: {display_name} {version}: licence text is not present in the installed distribution; "
                    f"cleared on recorded upstream evidence {upstream.url} sha256 {upstream.sha256}",
                    severity=Severity.NOTE,
                )
            )
        if assessment.notes:
            notes = "; ".join(assessment.notes)
            findings.append(_finding(f"{fingerprint}:metadata-note", f"{name}: {display_name} {version}: {notes}", severity=Severity.NOTE))

    for package in sorted(policy.packages.keys() - seen):
        findings.append(_finding(f"distribution:{name}:{package}", f"{name}: package entry for {package!r} has no installed distribution"))
    return findings


def _licence_issue(assessment: _LicenceAssessment, policy: _Policy, entry: _PackageEntry | None) -> str | None:
    expression = assessment.expression
    if entry is not None:
        if expression is None and assessment.conflicts:
            return "package entry requires a resolved SPDX expression to clear conflicting metadata"
        if expression is not None and expression != entry.spdx:
            return f"package entry for {entry.spdx!r} disagrees with SPDX expression {expression!r}"
        return None
    if assessment.conflicts:
        return "; ".join((*assessment.conflicts, "a verified package entry is required"))
    if expression is None or assessment.unknown_classifiers:
        return "licence metadata is missing, ambiguous or unparseable; a verified package entry is required"
    if not _expression_allowed(expression, policy):
        return f"SPDX expression {expression!r} is not allowed"
    return None


def _relative_licence_path(raw: str) -> PurePosixPath:
    path = PurePosixPath(raw)
    if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in raw:
        raise ValueError(f"licence file {raw!r} requires a relative POSIX path without parent traversal")
    return path


def _canonical_json(parts: dict[str, object]) -> str:
    return json.dumps(parts, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _header_preview(value: str) -> str:
    if len(value) <= 120 and _canonical_expression(value) is not None:
        return value
    return f"{value[: min(80, len(value) // 2)]}… ({len(value)} characters)"


def _declares_licences_directory(distribution: metadata.Distribution) -> bool:
    from packaging.version import InvalidVersion, Version

    raw = distribution.metadata["Metadata-Version"]
    try:
        return raw is not None and Version(raw) >= Version("2.4")
    except InvalidVersion:
        return False


def _licence_evidence(
    distribution: metadata.Distribution, site_packages: Path, licences: _LicenceFields, fallback: str | None
) -> _LicenceEvidence:
    problems: list[str] = []

    inventory = tuple(distribution.files or ())
    # Core metadata 2.4 (PEP 639) places declared licence files under
    # <name>.dist-info/licenses/. Earlier wheels that declare License-File
    # place them directly in <name>.dist-info/.
    declared_prefix = ("licenses",) if _declares_licences_directory(distribution) else ()

    def file_part(raw_path: str, *, declared: bool) -> dict[str, str | None]:
        # Both kinds of licence file are located through the installed file
        # inventory (RECORD), never by guessing a directory. A fallback path
        # is given relative to site-packages.
        digest = None
        try:
            path = _relative_licence_path(raw_path)
            if declared:
                depth = 1 + len(declared_prefix)
                matches = [
                    item
                    for item in inventory
                    if len(item.parts) == len(path.parts) + depth
                    and item.parts[0].endswith(".dist-info")
                    and item.parts[1:depth] == declared_prefix
                    and PurePosixPath(*item.parts[depth:]) == path
                ]
            else:
                matches = [item for item in inventory if PurePosixPath(*item.parts) == path]
            if len(matches) != 1:
                raise ValueError("is missing from the installed distribution's file inventory")
            # RECORD paths are relative to site-packages; resolving refuses
            # any path that leaves it.
            root = site_packages.resolve(strict=True)
            file_path = (root / PurePosixPath(*matches[0].parts)).resolve(strict=True)
            if not file_path.is_relative_to(root) or not file_path.is_file():
                raise ValueError("must be a file inside the installed distribution")
            with file_path.open("rb") as licence_file:
                digest = hashlib.file_digest(licence_file, "sha256").hexdigest()
        except (OSError, TypeError, ValueError) as exc:
            problems.append(f"cannot verify licence file {raw_path!r}: {exc}")
        return {"path": raw_path, "sha256": digest}

    # Classifiers and License-File paths are sorted: their order carries no
    # licence meaning. Each value is kept byte-exact.
    parts: dict[str, object] = {
        "License-Expression": licences.expressions,
        "Classifier": sorted(licences.classifiers),
        "License": licences.licences,
        "License-File": [file_part(raw_path, declared=True) for raw_path in sorted(licences.files)],
        "licence_file": file_part(fallback, declared=False) if fallback is not None and not licences.files else None,
    }
    return _LicenceEvidence(hashlib.sha256(_canonical_json(parts).encode("utf-8")).hexdigest(), parts, tuple(problems))


RULE = DependencyLicenceAllowlistRule()
