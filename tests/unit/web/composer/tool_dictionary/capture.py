"""Capture new candidates and check the reviewed Composer observation inventory."""

from __future__ import annotations

import subprocess
from pathlib import Path

from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tool_dictionary.yaml_contracts import WITNESS_ROOT, EntryDocument, ReviewedClaim, decode_witness_identities

_CANDIDATES = Path(".claude/lanes/composer-tool-contracts/candidates")


def write_candidate(repo: Path, tool: ToolId, case_id: str, raw: bytes) -> Path:
    """Only create a new candidate. There is no refresh or approval mode."""
    if not case_id or case_id in (".", "..") or Path(case_id).name != case_id or "\\" in case_id:
        raise ValueError("invalid candidate case name")
    decode_witness_identities(raw, tool, case_id)
    destination = repo.resolve() / _CANDIDATES / tool.value / f"{case_id}.candidate.json"
    if destination.resolve() != destination:
        raise ValueError("candidate path must not contain a symbolic link")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as output:
        output.write(raw)
    return destination


def audit_observations(repo: Path, entries: tuple[EntryDocument, ...]) -> frozenset[ObservationRef]:
    """Compare every approved variant with the identities named by reviewed cases."""
    tracked = subprocess.run(
        ("git", "-C", str(repo), "ls-files", "-z", "--", str(_CANDIDATES), "*.candidate.json"), capture_output=True, check=True
    )
    if tracked.stdout:
        raise ValueError("tracked candidate observations are not allowed")
    expected = {
        ObservationRef(entry.namespace, binding.case_id, binding.variant_id)
        for entry in entries
        for claim in entry.claims
        if type(claim) is ReviewedClaim
        for case in claim.cases
        for binding in case.observation_bindings
    }
    observed: set[ObservationRef] = set()
    root = repo.resolve() / WITNESS_ROOT
    if root.resolve() != root or (root.exists() and not root.is_dir()):
        raise ValueError("invalid approved observation directory")
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("observation paths cannot be symbolic links")
        if path.is_dir() and path.parent == root:
            continue
        if path.parent.parent != root or path.suffix != ".json" or not path.is_file():
            raise ValueError(f"unexpected observation path {path.relative_to(root)}")
        observed.update(decode_witness_identities(path.read_bytes(), ToolId(path.parent.name), path.stem))
    if observed != expected:
        missing = sorted(str(ref) for ref in expected - observed)
        orphan = sorted(str(ref) for ref in observed - expected)
        raise ValueError(f"observation mismatch, missing {missing}, orphan {orphan}")
    return frozenset(observed)
