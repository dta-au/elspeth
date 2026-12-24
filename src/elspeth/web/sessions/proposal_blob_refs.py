"""Closed proposal-to-blob reference contract and custody validation."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import Connection

from elspeth.contracts.blobs import BLOB_REF_PATH_PREFIX, BLOB_STATUSES
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.pipeline_proposal import PipelineProposal, is_owned_composition_state_authority
from elspeth.web.resource_identity import canonical_resource_uuid
from elspeth.web.sessions.models import blobs_table, composition_proposals_table

_TOP_LEVEL_BLOB_TOOLS = frozenset(
    {
        "delete_blob",
        "set_source_from_blob",
        "update_blob",
        "wire_blob_inline_ref",
    }
)
# Where each narrow tool carries plugin options. A registry-driven test holds
# this contract to every file position the tools declare.
_OPTION_POSITIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "patch_node_options": ("patch",),
        "patch_output_options": ("patch",),
        "patch_source_options": ("patch",),
        "set_output": ("options",),
        "set_source": ("options",),
        "set_source_from_blob": ("options",),
        "set_source_from_blobs": ("options",),
        "splice_transform": ("node", "options"),
        "upsert_node": ("options",),
    }
)
_BLOB_REFERENCE_TOOLS = _TOP_LEVEL_BLOB_TOOLS | _OPTION_POSITIONS.keys() | {"set_pipeline"}

_BLOB_SENTINEL_OPTION_KEYS = frozenset({"path", "file"})

PROPOSAL_RESOURCE_UNAVAILABLE_MESSAGE = (
    "I couldn't prepare this proposal because a referenced file is no longer available for this session. "
    "Please choose the file again and retry."
)


class ProposalResourceUnavailableError(Exception):
    """A queried proposal resource is missing, foreign, or known not ready."""


class MalformedProposalBlobReferenceError(Exception):
    """Model-supplied proposal arguments carry a malformed blob reference (Tier 3).

    Raised only at proposal admission, where the arguments come from the
    planner. The message names the offending position so the planner can
    repair it. Rows already persisted by ELSPETH keep failing as
    ``AuditIntegrityError`` in ``pending_proposal_reference_id``.
    """


def _canonical_sentinel_blob_id(value: str, *, position: str) -> str:
    raw = value.removeprefix(BLOB_REF_PATH_PREFIX)
    try:
        parsed = UUID(raw)
    except ValueError as exc:
        raise ValueError(f"{position} carries a malformed blob sentinel") from exc
    if str(parsed) != raw:
        raise ValueError(f"{position} carries a non-canonical blob sentinel")
    return raw


def _collect_option_blob_references(value: Any, *, position: str, into: list[str]) -> None:
    """Recursively collect blob references from one tool-owned options value.

    Recognizes the three authoritative reference vocabularies that composer
    tooling can author into options: top-level or nested ``blob_ref`` marker
    values, and ``path``/``file`` values carrying the ``blob:<uuid>``
    sentinel.  A present-but-malformed reference raises ``ValueError`` — a
    proposal whose custody positions cannot be read must never silently shed
    its retention edges.
    """
    if type(value) is dict:
        for key, child in value.items():
            if key == "blob_ref" and child is not None:
                if type(child) is not str or not child:
                    raise ValueError(f"{position} blob_ref must be a non-empty string")
                into.append(child)
            elif key == "blob_id" and child is not None:
                # blob_rows persists custody as blobs[].blob_id
                # (elspeth-0c6a343921); treated exactly like blob_ref so a
                # pending proposal binding blobs plurally retains every one.
                if type(child) is not str or not child:
                    raise ValueError(f"{position} blob_id must be a non-empty string")
                into.append(child)
            elif key in _BLOB_SENTINEL_OPTION_KEYS and type(child) is str and child.startswith(BLOB_REF_PATH_PREFIX):
                into.append(_canonical_sentinel_blob_id(child, position=f"{position}.{key}"))
            else:
                _collect_option_blob_references(child, position=f"{position}.{key}", into=into)
        return
    if type(value) is list:
        for index, child in enumerate(value):
            _collect_option_blob_references(child, position=f"{position}[{index}]", into=into)


def _collect_component_options_references(
    component: Any,
    *,
    position: str,
    into: list[str],
) -> None:
    if type(component) is not dict:
        raise ValueError(f"{position} must be a mapping")
    options = component["options"] if "options" in component else None
    if options is None:
        return
    if type(options) is not dict:
        raise ValueError(f"{position} options must be a mapping")
    _collect_option_blob_references(options, position=f"{position}.options", into=into)


def proposal_blob_reference_ids(tool_name: str, arguments: Mapping[str, Any]) -> tuple[str, ...]:
    """Extract authoritative blob references from the closed tool allowlist.

    This deliberately does not scan arbitrary proposal JSON: only tool-owned
    schema positions can create a custody/retention edge.  Within
    ``set_pipeline`` those positions are the source/node/output ``options``
    mappings, whose blob vocabulary (``blob_ref`` markers and ``blob:<uuid>``
    path/file sentinels) is walked recursively. Missing these positions could
    let a blob be deleted while a proposal depending on it is pending.

    UUID projection here conservatively retains resources; it does not admit
    graph marker syntax or rewrite the original, exactly hashed arguments.
    Strict sentinel validation precedes this projection. Nonparseable IDs
    remain references so malformed authority never silently sheds custody.
    """
    if tool_name not in _BLOB_REFERENCE_TOOLS:
        return ()

    collected: list[str] = []
    if tool_name == "set_pipeline":
        owned = is_owned_composition_state_authority(arguments)
        if owned:
            sources = arguments["sources"] if "sources" in arguments else None
            if type(sources) is not dict:
                raise ValueError("owned composition-state sources must be a mapping")
            for source_name, source in sources.items():
                if type(source_name) is not str or type(source) is not dict:
                    raise ValueError("owned composition-state sources must contain named mappings")
                options = source["options"] if "options" in source else None
                if type(options) is not dict:
                    raise ValueError(f"owned composition-state source {source_name!r} options must be a mapping")
                _collect_option_blob_references(options, position=f"sources[{source_name!r}].options", into=collected)
        elif "sources" in arguments and arguments["sources"] is not None:
            sources = arguments["sources"]
            if type(sources) is not dict:
                raise ValueError("set_pipeline sources must be a mapping when present")
            for source_name, source in sources.items():
                _collect_component_options_references(source, position=f"sources[{source_name!r}]", into=collected)
        elif "source" in arguments and arguments["source"] is not None:
            source = arguments["source"]
            if type(source) is not dict:
                raise ValueError("set_pipeline source must be a mapping when present")
            blob_id = source["blob_id"] if "blob_id" in source else None
            if blob_id is not None:
                if type(blob_id) is not str or not blob_id:
                    raise ValueError("set_pipeline source.blob_id must be a non-empty string when present")
                collected.append(blob_id)
            options = source["options"] if "options" in source else None
            if options is not None:
                if type(options) is not dict:
                    raise ValueError("set_pipeline source.options must be a mapping when present")
                _collect_option_blob_references(options, position="source.options", into=collected)

        for collection_name in ("nodes", "outputs"):
            collection = arguments[collection_name] if collection_name in arguments else None
            if collection is None:
                continue
            if type(collection) is not list:
                authority = "owned composition-state" if owned else "set_pipeline"
                raise ValueError(f"{authority} {collection_name} must be a list")
            for index, component in enumerate(collection):
                _collect_component_options_references(component, position=f"{collection_name}[{index}]", into=collected)
        return tuple(dict.fromkeys(canonical_resource_uuid(value) or value for value in collected))

    if tool_name in _TOP_LEVEL_BLOB_TOOLS and "blob_id" in arguments and arguments["blob_id"] is not None:
        blob_id = arguments["blob_id"]
        if type(blob_id) is not str or not blob_id:
            raise ValueError(f"{tool_name} blob_id must be a non-empty string when present")
        collected.append(blob_id)
    if tool_name == "set_source_from_blobs" and "blob_ids" in arguments and arguments["blob_ids"] is not None:
        blob_ids = arguments["blob_ids"]
        if type(blob_ids) is not list:
            raise ValueError("set_source_from_blobs blob_ids must be a list when present")
        for index, member in enumerate(blob_ids):
            if type(member) is not str or not member:
                raise ValueError(f"set_source_from_blobs blob_ids[{index}] must be a non-empty string")
        collected.extend(blob_ids)
    if tool_name in _OPTION_POSITIONS:
        position = tool_name
        options = arguments
        for step in _OPTION_POSITIONS[tool_name]:
            position = f"{position}.{step}"
            options = options[step] if step in options else None
            if options is None:
                break
            if type(options) is not dict:
                raise ValueError(f"{tool_name} {step} must be a mapping")
        else:
            _collect_option_blob_references(options, position=position, into=collected)
    return tuple(dict.fromkeys(canonical_resource_uuid(value) or value for value in collected))


def approval_custody_blob_ids(proposal: PipelineProposal) -> frozenset[str]:
    """Read receipt membership from the private, hash-verified pipeline."""
    try:
        return frozenset(proposal_blob_reference_ids("set_pipeline", deep_thaw(proposal.pipeline)))
    except ValueError as exc:
        raise AuditIntegrityError("Approval custody has malformed pipeline blob references") from exc


def validate_proposal_blob_references(
    conn: Connection,
    *,
    session_id: str,
    tool_name: str,
    arguments: Mapping[str, Any],
) -> None:
    """Require every authoritative proposal blob to be owned and ready."""
    try:
        blob_ids = proposal_blob_reference_ids(tool_name, arguments)
    except ValueError as exc:
        if tool_name == "set_pipeline" and is_owned_composition_state_authority(arguments):
            # Server-owned authority is Tier 1: malformed here is our bug, not a planner error.
            raise
        raise MalformedProposalBlobReferenceError(str(exc)) from exc
    for blob_id in blob_ids:
        row = conn.execute(select(blobs_table.c.session_id, blobs_table.c.status).where(blobs_table.c.id == blob_id)).first()
        if row is None:
            raise ProposalResourceUnavailableError(PROPOSAL_RESOURCE_UNAVAILABLE_MESSAGE)
        if row.session_id != session_id:
            raise ProposalResourceUnavailableError(PROPOSAL_RESOURCE_UNAVAILABLE_MESSAGE)
        if type(row.status) is not str or row.status not in BLOB_STATUSES:
            raise AuditIntegrityError("Tier 1: owned proposal blob has invalid persisted status")
        if row.status != "ready":
            raise ProposalResourceUnavailableError(PROPOSAL_RESOURCE_UNAVAILABLE_MESSAGE)


def pending_proposal_reference_id(
    conn: Connection,
    *,
    session_id: str,
    blob_id: str,
    accepting_proposal_id: str | None = None,
    accepting_tool_name: str | None = None,
) -> str | None:
    """Return a pending proposal retaining a blob, excluding one exact acceptance.

    The exclusion is server-owned evidence, not a blanket PROPOSAL exemption.
    Its row is revalidated as pending, same-session (by the query), the expected
    tool, and an authoritative reference to this exact blob before exclusion.
    """
    if (accepting_proposal_id is None) is not (accepting_tool_name is None):
        raise AuditIntegrityError("Tier 1: accepting proposal identity and tool must be provided together")
    if accepting_proposal_id is not None and (
        type(accepting_proposal_id) is not str
        or not accepting_proposal_id
        or type(accepting_tool_name) is not str
        or accepting_tool_name not in {"update_blob", "delete_blob"}
    ):
        raise AuditIntegrityError("Tier 1: accepting proposal retention binding is malformed")
    rows = conn.execute(
        select(
            composition_proposals_table.c.id,
            composition_proposals_table.c.tool_name,
            composition_proposals_table.c.arguments_json,
        ).where(
            composition_proposals_table.c.session_id == session_id,
            composition_proposals_table.c.status == "pending",
            composition_proposals_table.c.tool_name.in_(_BLOB_REFERENCE_TOOLS),
        )
    ).fetchall()
    excluded_exact_acceptance = False
    for proposal_id, tool_name, arguments_json in rows:
        if type(arguments_json) is not dict:
            raise AuditIntegrityError(
                f"Tier 1: pending proposal {proposal_id} arguments_json is {type(arguments_json).__name__}, expected dict"
            )
        try:
            references = proposal_blob_reference_ids(tool_name, arguments_json)
        except ValueError as exc:
            raise AuditIntegrityError(f"Tier 1: pending proposal {proposal_id} has malformed blob authority: {exc}") from exc
        if blob_id not in references:
            continue
        if accepting_proposal_id is not None and str(proposal_id) == accepting_proposal_id:
            if tool_name != accepting_tool_name:
                raise AuditIntegrityError("Tier 1: accepting proposal tool does not match blob mutation")
            excluded_exact_acceptance = True
            continue
        return str(proposal_id)
    if accepting_proposal_id is not None and not excluded_exact_acceptance:
        raise AuditIntegrityError("Tier 1: accepting proposal is not a pending authoritative reference to this blob")
    return None
