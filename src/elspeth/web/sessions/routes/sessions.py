from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from elspeth.contracts import errors as contract_errors
from elspeth.contracts.blobs import BLOB_REF_PATH_PREFIX, StorageAccountingUnavailableError
from elspeth.contracts.blobs_inline import WidenedBlobRefShape, is_headless_blob_ref_fragment, is_widened_blob_ref
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.blobs.protocol import (
    BlobContentMissingError,
    BlobError,
    BlobForkFenceLostError,
    BlobForkWriteFence,
    BlobIntegrityError,
    BlobNotFoundError,
    BlobQuotaExceededError,
    BlobRecord,
    BlobServiceProtocol,
)
from elspeth.web.composer.implicit_decisions import merge_implicit_decisions_meta
from elspeth.web.composer.reviewed_source_authority import _canonical_blob_id
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.stored_tool_invocation import require_readable_stored_tool_invocations
from elspeth.web.composer.tools._common import _options_with_default_prompt_template_review
from elspeth.web.composer_metadata import ComposerMetadata
from elspeth.web.coordination.composer_progress_authority import ComposerProgressIdentityInactive
from elspeth.web.coordination.contracts import (
    FenceLossReason,
    SessionOperationContext,
    SessionOperationFenceLost,
    SessionOperationKind,
)
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import SessionOperationConflictError
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, parse_interpretation_requirements, reopen_prompt_terms
from elspeth.web.paths import locate_in_session_folder, session_folder_path
from elspeth.web.session_operation_handlers import record_session_operation_fence_loss
from elspeth.web.sessions.converters import composition_payload_from_columns, require_readable_stored_state
from elspeth.web.sessions.fork_custody import _free_text_embeds_parent_blob, _value_references_parent_blob
from elspeth.web.sessions.graph_recovery import UnreadableCheckpoint
from elspeth.web.sessions.http_group_reduction import (
    _group_leaves,
    http_route_template,
    preserve_http_exception_context,
    reduce_for_http,
    route_session_operation,
)
from elspeth.web.sessions.inline_blob_preflight import InlinePreflightState, inline_blob_refs
from elspeth.web.sessions.operation_receipts import operation_receipt_request_hash, operation_receipt_response_hash
from elspeth.web.sessions.prompt_file_review import prompt_file_binding_paths
from elspeth.web.sessions.protocol import (
    DAMAGED_RUN_DETAIL,
    CompositionStateRecord,
    OperationReceiptActive,
    OperationReceiptCompleted,
    OperationReceiptFailed,
    OperationReceiptFailureCode,
    OperationReceiptFence,
    OperationReceiptFenceLostError,
    OperationReceiptResult,
    SessionForkParentAuthority,
    SessionForkReceiptResult,
    SessionForkSettlementCommand,
    SessionNotFoundError,
    SessionReceiptInProgressError,
    serialize_composition_validation_errors,
)
from elspeth.web.sessions.routes.operation_receipts import (
    OperationReceiptLease,
    raise_operation_receipt_failure,
    reserve_or_replay_operation_receipt,
)
from elspeth.web.sessions.telemetry import (
    record_fork_settle_error_after_commit,
    record_fork_settle_reread_failed,
    record_fork_settled_close_failed,
)
from elspeth.web.sessions.titles import mint_default_session_title

from ._helpers import (
    UUID,
    APIRouter,
    AuditIntegrityError,
    ComposerProgressSnapshot,
    CompositionStateData,
    CreateSessionRequest,
    Depends,
    ForkSessionRequest,
    ForkSessionResponse,
    HTTPException,
    InvalidForkTargetError,
    Query,
    Request,
    SessionResponse,
    SessionServiceProtocol,
    SQLAlchemyError,
    UpdateSessionRequest,
    UserIdentity,
    _get_composer_progress_registry,
    _get_session_compose_lock_registry,
    _log_last_resort_diagnostic,
    _session_response,
    _unavailable_graph,
    _verify_session_ownership,
    deep_thaw,
    require_pipeline_user,
    slog,
)

# Upper bound on consecutive fence-loss rejoin attempts in the session-fork
# settlement loop; repeated losses are pathological lease churn and terminate
# in AuditIntegrityError instead of an unbounded retry.
_FORK_FENCE_REJOIN_ATTEMPTS = 5
_FORK_FAILURE_DIAGNOSTIC_MAX_ITEMS = 32
_FORK_FAILURE_DIAGNOSTIC_MAX_LENGTH = 512

# Only these application-authored literals may cross from exception text to
# durable diagnostics. Other exceptions may contain SQL parameters or secrets.
_FORK_STATIC_DIAGNOSTICS = frozenset(
    {
        "Fork settlement requires exactly one retained frozen blob plan",
        "Fork settlement child blob ids do not exactly match the frozen plan",
        "Fork settlement child blob status, hash, or size does not match the frozen plan",
        "Fork settlement parent blob custody no longer matches the frozen plan",
        "Fork settlement state retains parent blob custody",
        "Fork settlement child is not bound to the exact operation fence",
        "Fork settlement parent is missing",
        "Fork settlement child failed staged custody validation",
        "Fork settlement staged current state changed",
        "Fork settlement child checkpoint is malformed",
        "Fork settlement edited message failed staged custody validation",
        "Fork settlement lost edited-message compare-and-swap",
        "Fork settlement could not remove superseded staged state",
        "Fork settlement could not bind replacement state",
        "Fork settlement lost archived-to-active compare-and-swap",
    }
)


def _fork_failure_diagnostic(exc: Exception, *, phase: str) -> str:
    """Admit only known static integrity reasons; never render a foreign error."""
    if type(exc) is AuditIntegrityError and len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in _FORK_STATIC_DIAGNOSTICS:
        return exc.args[0]
    return f"ForkFailure[{type(exc).__name__}]: phase={phase}"


def _bounded_fork_diagnostics(notes: list[str]) -> tuple[str, ...]:
    """Keep primary evidence first and explicitly account for omitted residue."""
    if len(notes) > _FORK_FAILURE_DIAGNOSTIC_MAX_ITEMS:
        retained = _FORK_FAILURE_DIAGNOSTIC_MAX_ITEMS - 1
        notes = [*notes[:retained], f"DiagnosticsOmitted: {len(notes) - retained} additional notes"]
    marker = "... [truncated]"
    return tuple(
        note if len(note) <= _FORK_FAILURE_DIAGNOSTIC_MAX_LENGTH else note[: _FORK_FAILURE_DIAGNOSTIC_MAX_LENGTH - len(marker)] + marker
        for note in notes
    )


def _copied_blob_for_inline_marker(
    marker: WidenedBlobRefShape,
    blob_map: dict[UUID, BlobRecord],
    *,
    composition_state_id: UUID,
    new_session_id: UUID,
    field_path: str,
) -> BlobRecord:
    if marker.blob_id not in blob_map:
        raise AuditIntegrityError(
            f"Tier 1 audit anomaly: composition_state {composition_state_id} "
            f"has inline_content blob_ref {marker.blob_id} at {field_path}, but "
            f"the source blob was not copied into forked session {new_session_id}."
        )
    copied_blob = blob_map[marker.blob_id]
    if copied_blob.content_hash != marker.sha256:
        raise AuditIntegrityError(
            f"Tier 1 audit anomaly: copied blob {copied_blob.id} hash does "
            f"not match inline_content marker at {field_path} in forked "
            f"session {new_session_id}."
        )
    return copied_blob


def _rewrite_inline_content_blob_refs(
    value: Any,
    blob_map: dict[UUID, BlobRecord],
    *,
    composition_state_id: UUID,
    new_session_id: UUID | None,
    field_path: str,
) -> bool:
    """Before reserving a child, check only marker shape. Recheck and rebase during the copy."""
    if type(value) is dict:
        mode = value["mode"] if "mode" in value else None
        if mode == "inline_content" and ("blob_ref" in value or is_headless_blob_ref_fragment(value)):
            marker = is_widened_blob_ref(value)
            if new_session_id is None:
                if marker is None:
                    raise HTTPException(
                        status_code=409, detail=f"Invalid file reference at {field_path}. Reattach the file before forking."
                    )
                return False
            if marker is None:
                # Preserve the primary reference diagnosis even if the digest is also absent.
                if "blob_ref" not in value:
                    raise AuditIntegrityError(f"Missing inline_content blob_ref at {field_path}")
                old_ref = value["blob_ref"]
                if type(old_ref) is not str:
                    raise AuditIntegrityError(f"Unexpected inline_content blob_ref type {type(old_ref).__name__} at {field_path}")
                try:
                    old_uuid = UUID(old_ref)
                except ValueError as exc:
                    raise AuditIntegrityError(f"Found non-UUID inline_content blob_ref at {field_path}") from exc
                if old_uuid not in blob_map:
                    raise AuditIntegrityError(f"Invalid inline_content marker at {field_path}, the source blob was not copied")
                raise AuditIntegrityError(f"Invalid inline_content marker or sha256 at {field_path}")
            copied_blob = _copied_blob_for_inline_marker(
                marker,
                blob_map,
                composition_state_id=composition_state_id,
                new_session_id=new_session_id,
                field_path=field_path,
            )
            value["blob_ref"] = str(copied_blob.id)
            return True

        rewritten = False
        for key, child in value.items():
            if type(key) is str:
                rewritten = (
                    _rewrite_inline_content_blob_refs(
                        child,
                        blob_map,
                        composition_state_id=composition_state_id,
                        new_session_id=new_session_id,
                        field_path=f"{field_path}.{key}",
                    )
                    or rewritten
                )
        return rewritten

    if type(value) is list:
        rewritten = False
        for index, child in enumerate(value):
            rewritten = (
                _rewrite_inline_content_blob_refs(
                    child,
                    blob_map,
                    composition_state_id=composition_state_id,
                    new_session_id=new_session_id,
                    field_path=f"{field_path}[{index}]",
                )
                or rewritten
            )
        return rewritten

    return False


def _reopen_fork_prompt_reviews(nodes: Any) -> None:
    """Give the child its own evidence for rebased files and settled definitions."""
    if nodes is None:
        return
    if type(nodes) is not list:
        raise AuditIntegrityError("Tier 1 audit anomaly: forked composition nodes must be an exact list")
    for index, node in enumerate(nodes):
        if type(node) is not dict:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: nodes[{index}] must be an exact dict")
        options = node["options"]
        if node["plugin"] != "llm" or options is None:
            continue
        if not prompt_file_binding_paths(options) and not any(
            row["kind"] == InterpretationKind.VAGUE_TERM.value and row["status"] == "resolved"
            for row in parse_interpretation_requirements(options) or ()
        ):
            continue
        requirements, rendered = reopen_prompt_terms(options)
        cleared = dict(options)
        cleared[INTERPRETATION_REQUIREMENTS_KEY] = [
            row for row in requirements if row["kind"] != InterpretationKind.LLM_PROMPT_TEMPLATE.value
        ]
        if rendered is not None:
            cleared["prompt_template"] = rendered
            cleared.pop("approved_prompt_artifact_hash", None)
        node["options"] = dict(
            _options_with_default_prompt_template_review(
                node_id=node["id"],
                plugin=node["plugin"],
                options=cleared,
                existing_options=options,
            )
        )


def _rewrite_source_blob_options(
    options: object,
    blob_map: dict[UUID, BlobRecord],
    source_blob_path_map: dict[str, BlobRecord],
    *,
    field_path: str,
) -> tuple[dict[str, Any], bool]:
    """Strictly rebuild one source options object with parent blob custody rebased.

    Top-level id carriers (``blob_ref``, ``blob_id``, ``*_blob_id``) and path
    carriers (``path``, ``file``) are rewritten by name and re-bind the source's
    blob; the WHOLE options tree -- inline samples included -- is then walked by
    ``_rebase_known_parent_refs`` so a nested parent reference is rebased too.
    """
    if type(options) is not dict:
        raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path} must be an exact dict")
    rebuilt = deep_thaw(options)
    if type(rebuilt) is not dict:  # pragma: no cover - deep_thaw contract
        raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path} thaw did not produce a dict")
    targets: dict[UUID, BlobRecord] = {}
    id_option_keys = tuple(
        key
        for key, value in rebuilt.items()
        if value is not None and type(key) is str and (key in {"blob_ref", "blob_id"} or key.endswith("_blob_id"))
    )
    for key in id_option_keys:
        old_ref = rebuilt[key]
        if type(old_ref) is not str:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path}.{key} must be a UUID string")
        try:
            old_blob_id = UUID(old_ref)
        except ValueError as exc:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path}.{key} is not a UUID string") from exc
        try:
            copied = blob_map[old_blob_id]
        except KeyError:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path}.{key} was absent from the frozen fork plan") from None
        targets[old_blob_id] = copied
        rebuilt[key] = str(copied.id)
    for carrier in ("path", "file"):
        if carrier not in rebuilt:
            continue
        value = rebuilt[carrier]
        if value is None:
            continue
        if type(value) is not str:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path}.{carrier} must be a string")
        if value.startswith(BLOB_REF_PATH_PREFIX):
            try:
                old_blob_id = UUID(value.removeprefix(BLOB_REF_PATH_PREFIX))
            except ValueError as exc:
                raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path}.{carrier} has malformed blob sentinel") from exc
            try:
                copied = blob_map[old_blob_id]
            except KeyError:
                raise AuditIntegrityError(
                    f"Tier 1 audit anomaly: {field_path}.{carrier} blob sentinel was absent from the frozen fork plan"
                ) from None
            targets[old_blob_id] = copied
            rebuilt[carrier] = f"{BLOB_REF_PATH_PREFIX}{copied.id}"
        elif value in source_blob_path_map:
            copied = source_blob_path_map[value]
            targets[next(source_id for source_id, record in blob_map.items() if record.id == copied.id)] = copied
            rebuilt[carrier] = copied.storage_path
    if len(targets) > 1:
        raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path} binds more than one source blob")
    # The carriers handled above are TOP-LEVEL only. A source whose options nest
    # their blob reference (an S3-shaped ``options.dataset.path``, say) kept the
    # parent's path and leaked custody into the child. Rebasing the whole tree
    # is a no-op for the keys already rewritten -- they now name the CHILD, which
    # matches no parent key -- so this only reaches what the enumeration missed.
    # It deliberately does not participate in ``targets``/``blob_ref`` stamping:
    # a nested carrier does not re-bind which blob the source is bound to.
    rebuilt, nested_rewritten = _rebase_known_parent_refs(rebuilt, blob_map, source_blob_path_map)
    if type(rebuilt) is not dict:  # pragma: no cover - rebase preserves container type
        raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path} nested rebase did not produce a dict")
    target = next(iter(targets.values()), None)
    if target is None:
        return rebuilt, nested_rewritten
    rebuilt["blob_ref"] = str(target.id)
    if ("path" in rebuilt and not str(rebuilt["path"]).startswith(BLOB_REF_PATH_PREFIX)) or (
        "path" not in rebuilt and "file" not in rebuilt
    ):
        rebuilt["path"] = target.storage_path
    if "file" in rebuilt and not str(rebuilt["file"]).startswith(BLOB_REF_PATH_PREFIX):
        rebuilt["file"] = target.storage_path
    return rebuilt, True


def _rewrite_session_owned_sink_options(
    options: object,
    *,
    data_dir: Path,
    parent_session_id: UUID,
    child_session_id: UUID,
    field_path: str,
) -> tuple[dict[str, Any], bool]:
    """Rebase managed sink targets from the parent namespace to the child."""
    if type(options) is not dict:
        raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path} must be an exact dict")
    rebuilt = deep_thaw(options)
    if type(rebuilt) is not dict:  # pragma: no cover - deep_thaw contract
        raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path} thaw did not produce a dict")

    base = data_dir.resolve()
    rewritten = False
    for key in ("path", "file", "persist_directory"):
        if key not in rebuilt:
            continue
        value = rebuilt[key]
        if value is None:
            continue
        if type(value) is not str:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: {field_path}.{key} must be a string")
        raw = Path(value)
        resolved = raw.resolve() if raw.is_absolute() else (base / raw).resolve()
        located = locate_in_session_folder(resolved, base, session_id=str(parent_session_id))
        if located is None:
            continue
        folder, relative = located
        rebuilt[key] = str(session_folder_path(base, folder, session_id=str(child_session_id), relative_path=relative))
        rewritten = True
    return rebuilt, rewritten


def _rebase_known_parent_refs(
    value: object,
    blob_map: dict[UUID, BlobRecord],
    source_blob_path_map: dict[str, BlobRecord],
) -> tuple[object, bool]:
    """Return a copy of ``value`` with every KNOWN parent blob reference rebased
    onto its child copy, plus whether anything changed. The input is not mutated.

    The exact inverse of ``_value_references_parent_blob``:
    every shape those walks DETECT is a shape this walk CORRECTS -- a bare parent
    blob id, a raw parent ``storage_path``, and either of them behind the
    ``blob:`` sentinel prefix -- whether it appears as a str value or as a
    mapping KEY. Keeping detection and correction on one shape is what stops
    them drifting apart (the drift that produced elspeth-f478b01787).

    Deliberately conservative: it substitutes only where the fork plan already
    proves a parent->child mapping, and never invents structure, so it is safe
    to run over a nested options tree whose keys we do not model. It is NOT
    safe to run over ``composer_meta`` keys owned by other subsystems -- those
    fail closed at the rewrite boundary instead.

    Because this walk corrects and never raises, any residue it leaves inside
    ``sources`` / ``outputs`` is caught only by the settlement verifier, after
    staging. That is acceptable today ONLY because a source can bind a parent
    blob solely while that blob is ``ready`` (every binding tool in
    ``composer/tools/sources.py`` and ``composer/tools/blobs.py`` checks
    ``status == "ready"``) and ``ready`` is terminal (every status UPDATE in
    ``web/blobs/service.py`` requires the row to be ``pending`` first), so every
    blob a source can name is in the ``status == "ready"`` fork plan and hence
    in ``blob_map``. A change that re-quarantines a ready blob would silently
    reopen the after-staging failure class for sources and outputs.
    """
    if type(value) is str:
        for parent_id, copied in blob_map.items():
            if value == str(parent_id):
                return str(copied.id), True
            if value == f"{BLOB_REF_PATH_PREFIX}{parent_id}":
                return f"{BLOB_REF_PATH_PREFIX}{copied.id}", True
        if value in source_blob_path_map:
            return source_blob_path_map[value].storage_path, True
        if value.startswith(BLOB_REF_PATH_PREFIX) and value.removeprefix(BLOB_REF_PATH_PREFIX) in source_blob_path_map:
            return f"{BLOB_REF_PATH_PREFIX}{source_blob_path_map[value.removeprefix(BLOB_REF_PATH_PREFIX)].storage_path}", True
        return value, False
    if type(value) is dict:
        rebuilt_map: dict[Any, Any] = {}
        changed = False
        for key, item in value.items():
            # Keys are custody carriers too: a str key is rebased by the same
            # predicate as a str value (any other key type falls through unchanged).
            rebuilt_key, key_changed = _rebase_known_parent_refs(key, blob_map, source_blob_path_map)
            rebuilt_map[rebuilt_key], item_changed = _rebase_known_parent_refs(item, blob_map, source_blob_path_map)
            changed = changed or key_changed or item_changed
        return rebuilt_map, changed
    if type(value) is list:
        rebuilt_list: list[Any] = []
        changed = False
        for item in value:
            rebuilt_item, item_changed = _rebase_known_parent_refs(item, blob_map, source_blob_path_map)
            rebuilt_list.append(rebuilt_item)
            changed = changed or item_changed
        return rebuilt_list, changed
    return value, False


def _rewrite_fork_state_blob_custody(
    state: CompositionStateRecord | None,
    blob_map: dict[UUID, BlobRecord],
    source_blob_path_map: dict[str, BlobRecord],
    *,
    parent_blob_refs: frozenset[str],
    data_dir: Path,
    parent_session_id: UUID,
    child_session_id: UUID,
) -> CompositionStateData | None:
    """Rebase every parent blob reference in ``state`` onto the child's copies.

    ``blob_map`` / ``source_blob_path_map`` are the frozen fork plan (only
    ``status == "ready"`` parent blobs have a child copy) and drive CORRECTION.
    ``parent_blob_refs`` is every parent blob row's id and storage_path, ANY
    status -- the settlement verifier's own scope -- and drives the fail-closed
    DETECTION backstop over ``composer_meta``, so a parent blob the plan excluded
    is still named here instead of surfacing only at settlement.
    """
    if state is None:
        return None
    sources = deep_thaw(state.sources) if state.sources is not None else None
    nodes = deep_thaw(state.nodes)
    edges = deep_thaw(state.edges)
    outputs = deep_thaw(state.outputs)
    metadata = deep_thaw(state.metadata_)
    composer_meta: ComposerMetadata | None = deep_thaw(state.composer_meta) if state.composer_meta is not None else None
    rewritten = False
    # ``options`` presence is asserted rather than defaulted past: every
    # persisted source and output dict is written from
    # ``CompositionState.to_dict``, which emits ``"options"`` unconditionally
    # for both (``description`` is the field it omits when absent). A row
    # missing the key is a Tier-1 audit anomaly on exactly the field this
    # function rewrites, so it must abort the fork with a named error rather
    # than be skipped and produce a child whose blob custody was never rebased.
    if sources is not None:
        if type(sources) is not dict:
            raise AuditIntegrityError("Tier 1 audit anomaly: forked composition sources must be an exact dict")
        for source_name, source in sources.items():
            if type(source) is not dict:
                raise AuditIntegrityError(f"Tier 1 audit anomaly: sources.{source_name} must be an exact dict")
            if "options" not in source:
                raise AuditIntegrityError(f"Tier 1 audit anomaly: sources.{source_name} carries no options field")
            if source["options"] is not None:
                source["options"], changed = _rewrite_source_blob_options(
                    source["options"],
                    blob_map,
                    source_blob_path_map,
                    field_path=f"sources.{source_name}.options",
                )
                rewritten = rewritten or changed
    if outputs is not None and type(outputs) is not list:
        raise AuditIntegrityError("Tier 1 audit anomaly: forked composition outputs must be an exact list")
    for index, output in enumerate(outputs or []):
        if type(output) is not dict:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: outputs[{index}] must be an exact dict")
        if "options" not in output:
            raise AuditIntegrityError(f"Tier 1 audit anomaly: outputs[{index}] carries no options field")
        if output["options"] is not None:
            output["options"], changed = _rewrite_session_owned_sink_options(
                output["options"],
                data_dir=data_dir,
                parent_session_id=parent_session_id,
                child_session_id=child_session_id,
                field_path=f"outputs[{index}].options",
            )
            rewritten = rewritten or changed
    for field_name, value in (("sources", sources), ("nodes", nodes), ("outputs", outputs)):
        rewritten = (
            _rewrite_inline_content_blob_refs(
                value,
                blob_map,
                composition_state_id=state.id,
                new_session_id=child_session_id,
                field_path=field_name,
            )
            or rewritten
        )
    # Runs after the rebase so each reopened draft names the child's blobs.
    _reopen_fork_prompt_reviews(nodes)
    # ``implicit_decisions`` is not authored state: it is a pure PROJECTION of the
    # composition state, regenerated unconditionally on every save via
    # ``merge_implicit_decisions_meta``. A fork mints a NEW state row, so carrying
    # the parent's report onto it violates the atomicity those saves declare --
    # "the report is generated from the state that is about to be saved ... so the
    # new version and its disclosure are atomic" -- and strands parent blob ids and
    # raw parent storage paths the child must not name (elspeth-f478b01787; the
    # private-path disclosure on an ordinary 200 projection is elspeth-d178282593).
    # RE-DERIVING from the already-rewritten payload retires every stale class at
    # once, where a blob-id remap would have retired only the first.
    if composer_meta is not None and "implicit_decisions" in composer_meta:
        # Shape and Tier-1 posture both mirror ``sessions/converters.py::state_from_record``,
        # the canonical persisted-record -> CompositionState reconstruction: a row with
        # no ``metadata_`` is corrupt. Such a row already fails every ordinary state read,
        # so refusing to fork it reports an existing defect rather than creating one --
        # and fabricating metadata to proceed would hide it.
        #
        # ``rederived_state`` is a THROWAWAY used only to compute the projection; the
        # state returned below keeps this row's own ``metadata_`` untouched.
        if metadata is None:
            raise AuditIntegrityError("Tier 1 audit anomaly: forked composition state carries no metadata to re-derive its disclosure from")
        rederived_state = CompositionState.from_dict(
            composition_payload_from_columns(
                version=state.version,
                sources=sources,
                nodes=nodes,
                edges=edges,
                outputs=outputs,
                metadata=metadata,
            )
        )
        composer_meta = merge_implicit_decisions_meta(composer_meta, rederived_state)
        rewritten = True
    # Fail-closed backstop over the shared ``composer_meta`` envelope.
    # ``merge_composer_meta_updates`` is contractually REQUIRED to carry forward
    # keys owned by other subsystems -- so a field-targeted rewriter over it can
    # never be complete, while the settlement verifier walks it exhaustively. Any
    # residue therefore belongs to a key this function does not model (or to a
    # field of a modelled key its rewriter does not reach), and we must not
    # blind-rewrite another subsystem's data to silence it.
    #
    # What this buys, precisely: the route has ALREADY committed the staged child
    # (``service.fork_session``) before this function runs, so a raise here lands
    # in the same failure arm as a settlement abort and the child is retained
    # archived like any failed fork. It does NOT prevent that archived child. It
    # fails BEFORE blob settlement and NAMES the offending key in the error
    # message, which the route records as a last-resort diagnostic
    # (``session.fork_rewrite_integrity_error``) -- where a settlement abort
    # names nothing. Keys OUTSIDE ``FORK_REWRITTEN_COMPOSER_META_KEYS`` are
    # already refused inside ``fork_session`` before any child row exists
    # (``_refuse_unrewritable_fork_custody``); what reaches this backstop in
    # practice is residue in a modelled key after its rewriter ran.
    #
    # The needle set is ``parent_blob_refs`` -- every parent blob row, any
    # status -- and the predicate is the settlement verifier's own
    # ``_value_references_parent_blob``, applied to the top-level key as well
    # as its value: one definition of "references a parent blob", so the two
    # cannot drift. Correction (``_rebase_known_parent_refs``) still runs on
    # ``blob_map`` alone, because only planned blobs have a child copy to
    # rebase onto.
    if composer_meta is not None and parent_blob_refs:
        for meta_key, meta_value in composer_meta.items():
            if _value_references_parent_blob(meta_key, parent_blob_refs) or _value_references_parent_blob(meta_value, parent_blob_refs):
                raise AuditIntegrityError(
                    f"Tier 1 audit anomaly: forked composer_meta key {meta_key!r} retains parent blob custody "
                    "the fork rewriter did not rebase -- teach the fork path this key before forking sessions that use it"
                )
    # ``validation_errors`` is copied verbatim below and served on GET /state;
    # it is free text no rewriter can rebase, so parent custody in it is refused.
    serialized_errors = serialize_composition_validation_errors(state.validation_errors)
    if serialized_errors and parent_blob_refs and _free_text_embeds_parent_blob(serialized_errors, parent_blob_refs):
        raise AuditIntegrityError(
            "Tier 1 audit anomaly: forked validation_errors retains parent blob custody the fork rewriter did not rebase "
            "-- clear the validation errors before forking this session"
        )
    # A copied strict verdict covers only the parent's content. Disclosure
    # re-derivation alone does not change that content. Compare thawed values,
    # not ``rewritten``, to identify custody rewrites.
    content_changed = (sources, nodes, edges, outputs, metadata) != (
        deep_thaw(state.sources),
        deep_thaw(state.nodes),
        deep_thaw(state.edges),
        deep_thaw(state.outputs),
        deep_thaw(state.metadata_),
    )
    if not rewritten and not content_changed:
        return None
    if content_changed:
        if composer_meta is None:
            composer_meta = {}
        composer_meta["validation_lane"] = "authoring_only"
    return CompositionStateData(
        sources=sources,
        nodes=nodes,
        edges=edges,
        outputs=outputs,
        metadata_=metadata,
        is_valid=state.is_valid,
        validation_errors=list(state.validation_errors) if state.validation_errors else None,
        composer_meta=composer_meta,
    )


def _carries_tier_1_error(error: BaseException) -> bool:
    return isinstance(error, contract_errors.TIER_1_ERRORS) or (
        isinstance(error, BaseExceptionGroup) and error.subgroup(contract_errors.TIER_1_ERRORS) is not None
    )


def _tier_1_leaf_classes(error: BaseException) -> list[str]:
    """Name every Tier-1 leaf in ``error``, in order, however deeply grouped."""
    if isinstance(error, contract_errors.TIER_1_ERRORS):
        return [type(error).__name__]
    if not isinstance(error, BaseExceptionGroup):
        return []
    integrity = error.subgroup(contract_errors.TIER_1_ERRORS)
    pending: list[BaseException] = [] if integrity is None else [integrity]
    classes: list[str] = []
    while pending:
        current = pending.pop()
        if isinstance(current, BaseExceptionGroup):
            pending.extend(reversed(current.exceptions))
        else:
            classes.append(type(current).__name__)
    return classes


async def _close_fork_operation_leases(
    child: SessionOperationLease | None,
    parent: SessionOperationLease | None,
    primary: BaseException | None,
    *,
    method: str = "POST",
    route: str | None = None,
) -> None:
    """Drain both leases, then propagate integrity failures before ordinary primaries.

    A cancellation or exit raised by a close is never demoted to a note: once
    both close attempts finish it propagates as itself. A process exit outranks
    a cancellation; otherwise the first wins, and every other one is noted on it.
    Before it is raised, every close failure and any pending integrity primary
    is logged as a diagnostic, so an integrity failure is never silent.
    """
    first_close_error: BaseException | None = None
    cleanup_diagnostics: list[tuple[SessionOperationLease, BaseException]] = []
    integrity_errors: list[BaseException] = []
    control_errors: list[BaseException] = []
    for lease in (child, parent):
        if lease is None or lease.closed:
            continue
        try:
            await lease.close()
        except BaseException as close_error:
            cleanup_diagnostics.append((lease, close_error))
            if not isinstance(close_error, Exception):
                control_errors.append(close_error)
                continue
            if _carries_tier_1_error(close_error):
                integrity_errors.append(close_error)
            if primary is not None:
                primary.add_note(f"Fork lease reverse-close also failed with {type(close_error).__name__}.")
            elif first_close_error is None:
                first_close_error = close_error
    # These exceptions are the authoritative failure channel. Fallible logging
    # must not replace them after both mandatory close attempts have finished.
    if control_errors:
        # A cancellation or exit propagates as itself: inside a group asyncio
        # would no longer treat it as a cancellation. Every other failure,
        # including a pending integrity primary such as a settlement that
        # committed and then failed, is logged before it is raised. A process
        # exit outranks a cancellation; any other control error is noted.
        exits = [error for error in control_errors if isinstance(error, (SystemExit, KeyboardInterrupt))]
        control_error = exits[0] if exits else control_errors[0]
        for other_control_error in control_errors:
            if other_control_error is not control_error:
                control_error.add_note(f"Fork lease close also raised {type(other_control_error).__name__}.")
        reports = [(lease, "session.fork_lease_cleanup_failed", queued_error) for lease, queued_error in cleanup_diagnostics]
        if primary is not None and _carries_tier_1_error(primary):
            fence_lease = next(lease for lease in (parent, child) if lease is not None)
            reports.append((fence_lease, "session.fork_lease_cleanup_pending_integrity_failure", primary))
        for lease, event, reported_error in reports:
            try:
                _log_last_resort_diagnostic(
                    slog.error,
                    event,
                    session_id=lease.context.fence.session_id,
                    operation_id=lease.context.fence.operation_id,
                    exc_class=type(reported_error).__name__,
                    integrity_classes=_tier_1_leaf_classes(reported_error),
                )
            except BaseException as diagnostic_error:
                control_error.add_note(f"Fork lease cleanup diagnostic also failed with {type(diagnostic_error).__name__}.")
        raise control_error
    if integrity_errors:
        integrity_error = (
            integrity_errors[0]
            if len(integrity_errors) == 1
            else BaseExceptionGroup("Fork lease cleanup integrity failures", integrity_errors)
        )
        if not isinstance(integrity_error, BaseExceptionGroup):
            if integrity_error is primary:
                raise integrity_error
            raise integrity_error from primary
        # Keep the explicit cause on the group if it escapes unchanged.
        # The selected leaf keeps its own chain.
        if integrity_error is not primary:
            integrity_error.__cause__ = primary
        with preserve_http_exception_context(integrity_error):
            raise reduce_for_http(integrity_error, method=method, route=route)
    try:
        try:
            if first_close_error is not None:
                raise first_close_error
        finally:
            for lease, queued_error in cleanup_diagnostics:
                _log_last_resort_diagnostic(
                    slog.error,
                    "session.fork_lease_cleanup_failed",
                    session_id=lease.context.fence.session_id,
                    operation_id=lease.context.fence.operation_id,
                    exc_class=type(queued_error).__name__,
                )
    except BaseExceptionGroup as error:
        if error is not first_close_error:
            raise
        close_group = error
    else:
        return
    with preserve_http_exception_context(close_group):
        raise reduce_for_http(close_group, method=method, route=route)


async def _await_fork_authority_adoption[T](
    awaitable: Awaitable[T],
) -> tuple[T, asyncio.CancelledError | None]:
    """Join stage+adoption before allowing request cancellation to unwind."""
    authority_task = asyncio.ensure_future(awaitable)
    caller_task = asyncio.current_task()
    cancellation: asyncio.CancelledError | None = None
    while True:
        try:
            result = await asyncio.shield(authority_task)
        except asyncio.CancelledError as exc:
            if authority_task.done() and authority_task.cancelled():
                if cancellation is not None:
                    cancellation.add_note("Fork staging/adoption was cancelled after request cancellation.")
                    raise cancellation from exc
                raise
            if caller_task is None or caller_task.cancelling() == 0:
                raise
            if cancellation is None:
                cancellation = exc
            if not authority_task.done():
                continue
            try:
                result = authority_task.result()
            except BaseException as failure:
                cancellation.add_note(f"Fork staging/adoption failed after request cancellation with {type(failure).__name__}.")
                raise cancellation from failure
        except Exception as failure:
            if cancellation is None:
                raise
            cancellation.add_note(f"Fork staging/adoption failed after request cancellation with {type(failure).__name__}.")
            raise cancellation from failure
        return result, cancellation


def register_session_routes(router: APIRouter) -> None:

    @router.post("", status_code=201, response_model=SessionResponse)
    async def create_session(
        body: CreateSessionRequest,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> SessionResponse:
        """Create a new session for the authenticated user."""
        service = request.app.state.session_service
        settings = request.app.state.settings
        title = body.title
        if title is not None:
            try:
                require_no_credential_material(title, (), surface="session_title")
            except CredentialMaterialRefused as exc:
                raise HTTPException(status_code=422, detail=exc.to_payload()) from exc
        if title is None:
            # Mint the app-wide default title server-side (one convention,
            # elspeth-ef8c18a6cb). Archived sessions are included in the
            # collision set so an unarchive never resurfaces a duplicate
            # default row in the switcher. Local server time so the date in
            # the title matches the operator's wall clock, not UTC.
            existing = await service.list_sessions(
                user.user_id,
                settings.auth_provider,
                limit=200,
                offset=0,
                include_archived=True,
            )
            title = mint_default_session_title(
                datetime.now(UTC).astimezone(),
                (existing_session.title for existing_session in existing),
            )
        session = await service.create_session(
            user.user_id,
            title,
            settings.auth_provider,
        )
        return _session_response(session)

    @router.get("", response_model=list[SessionResponse])
    async def list_sessions(
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        include_archived: bool = Query(False),
    ) -> list[SessionResponse]:
        """List sessions for the authenticated user."""
        service = request.app.state.session_service
        settings = request.app.state.settings
        sessions = await service.list_sessions(
            user.user_id,
            settings.auth_provider,
            limit=limit,
            offset=offset,
            include_archived=include_archived,
        )
        return [_session_response(s) for s in sessions]

    # NOTE: Registered before "/{session_id}" so FastAPI matches "_active"
    # against this exact-path route rather than attempting to parse "_active"
    # as a UUID (which would 422). The leading underscore also guarantees
    # the path can never collide with a real session id (UUIDs only contain
    # hex digits and hyphens).
    @router.get("/_active", response_model=list[ComposerProgressSnapshot])
    async def list_active_composer_requests(
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> list[ComposerProgressSnapshot]:
        """List in-flight composer requests for the authenticated user.

        Closes the operator-visibility gap captured in the source report:
        Uvicorn's access log only writes the POST line when the response
        completes, so an in-flight or client-cancelled composer request
        was previously invisible to operators unless they polled
        ``/composer-progress`` for a specific session id.

        Returns snapshots whose phase is in NON_TERMINAL_PROGRESS_PHASES
        (starting / calling_model / using_tools / validating / saving),
        ordered by ``updated_at`` ascending so the longest-running request
        is at the top — typical triage starting point. Filtered by the
        authenticated user's id against the registry's internal user
        index, so a caller cannot see other users' active sessions even
        when they share a server.

        ``cancelled``, ``failed``, ``complete``, and ``idle`` snapshots
        are intentionally excluded from this view: those requests are no
        longer in flight and the per-session ``/composer-progress`` GET
        is the right surface for inspecting a terminal outcome.
        """
        registry = _get_composer_progress_registry(request)
        # The durable authority re-checks the committed identity inside its
        # own snapshot; an identity disabled after authentication is denied
        # there and answered with the same opaque 401 the per-request token
        # check gives a revoked principal (auth/session_token.py), not a
        # server error.
        try:
            snapshots = await registry.list_active(user_id=str(user.user_id))
        except ComposerProgressIdentityInactive:
            raise HTTPException(status_code=401, detail="Invalid token") from None
        return list(snapshots)

    @router.get("/{session_id}", response_model=SessionResponse)
    async def get_session(
        session_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> SessionResponse:
        """Get a single session. IDOR-protected."""
        session = await _verify_session_ownership(session_id, user, request)
        return _session_response(session)

    @router.patch("/{session_id}", response_model=SessionResponse)
    async def update_session(
        session_id: UUID,
        body: UpdateSessionRequest,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> SessionResponse:
        """Update a session's user-visible metadata. IDOR-protected.

        The rename is a fenced session write (P4-D6 family A2b): it holds the
        same COMPOSE operation the message writers hold, so a concurrent
        compose, fork or archive is serialised against it rather than raced.
        """
        try:
            require_no_credential_material(body.title, (), surface="session_title")
        except CredentialMaterialRefused as exc:
            raise HTTPException(status_code=422, detail=exc.to_payload()) from exc
        session = await _verify_session_ownership(session_id, user, request)
        service = request.app.state.session_service
        async with route_session_operation(
            await SessionOperationLease.acquire(
                service.session_operation_authority,
                session_id=session.id,
                operation_kind=SessionOperationKind.COMPOSE,
                owner_instance_id=service.session_operation_owner_instance_id,
                lease_seconds=service.session_operation_lease_seconds,
            ),
            method=request.method,
            route=http_route_template(request),
        ) as compose_operation_lease:
            updated = await service.update_session_title(
                session.id,
                body.title,
                session_operation_context=compose_operation_lease.context,
            )
        return _session_response(updated)

    @router.delete("/{session_id}", status_code=204)
    async def delete_session(
        session_id: UUID,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> None:
        """Archive a session, or delete it if it has no durable history.

        A session with durable history (a run, a completion event, a fork,
        an approval, review or library record, usage records, or a fork or
        revert operation left in progress past its lease) is archived: it
        is hidden from the default session list, and its transcript and
        records are kept. A session with none of these is deleted together
        with its stored files. Archived sessions cannot be restored.

        Returns 409 while a pipeline run is active (cancel the run first)
        or while a fork or revert operation on the session is in progress.
        """
        session = await _verify_session_ownership(session_id, user, request)
        service: SessionServiceProtocol = request.app.state.session_service
        execution_service = request.app.state.execution_service
        session_key = str(session.id)
        execution_lock = execution_service.get_session_lock(session_key)

        async with execution_lock:
            active_run = await service.get_active_run(session.id)
            if active_run is not None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Cannot delete this session yet. {DAMAGED_RUN_DETAIL}"
                        if str(active_run.id) in execution_service.get_damaged_run_ids()
                        else SessionOperationConflictError.active_run_detail
                    ),
                )

            archive_error: BaseExceptionGroup[BaseException] | None = None
            try:
                try:
                    await service.archive_session(session.id)
                except BaseExceptionGroup as error:
                    archive_error = error
                if archive_error is not None:
                    with preserve_http_exception_context(archive_error):
                        raise reduce_for_http(
                            archive_error,
                            method=request.method,
                            route=http_route_template(request),
                        )
            except SessionReceiptInProgressError as exc:
                raise HTTPException(
                    status_code=409,
                    detail="Cannot archive a session while a session operation is in progress.",
                ) from exc
            # Archive is the durable boundary: preserve the live session's
            # ephemeral coordination state when it fails. Registry cleanup
            # retires held/waited locks only after their current users drain,
            # so deletion cannot split one session across old and new locks.
            execution_service.cleanup_session_lock(session_key)
            compose_lock_registry = _get_session_compose_lock_registry(request)
            await compose_lock_registry.cleanup_session_lock(session_key)
            progress_registry = _get_composer_progress_registry(request)
            await progress_registry.clear(session_key, user.user_id)

    @router.post(
        "/{session_id}/fork",
        status_code=201,
        response_model=ForkSessionResponse,
    )
    async def fork_from_message(
        session_id: UUID,
        body: ForkSessionRequest,
        request: Request,
        user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    ) -> ForkSessionResponse:
        """Fork a session from a specific user message.

        Creates a new session inheriting history and composition state up to
        the fork point, with the edited message replacing the original.
        The original session is never mutated.
        """
        try:
            require_no_credential_material(body.new_message_content, (), surface="web_fork_message_ingress")
        except CredentialMaterialRefused as exc:
            raise HTTPException(status_code=422, detail=exc.to_payload()) from exc
        await _verify_session_ownership(session_id, user, request)
        service: SessionServiceProtocol = request.app.state.session_service
        blob_service: BlobServiceProtocol = request.app.state.blob_service

        # Give structurally invalid fork targets their stable public status
        # before reserving durable retry state. The service rechecks under the
        # parent write lock so this read is never relied on for integrity.
        parent_messages = await service.get_messages(session_id, limit=None, include_private_evidence=False, through=body.from_message_id)
        fork_target = next((message for message in parent_messages if message.id == body.from_message_id), None)
        if fork_target is None:
            raise HTTPException(status_code=404, detail=f"Message {body.from_message_id} not found")
        if fork_target.role != "user":
            raise HTTPException(status_code=422, detail=str(InvalidForkTargetError(str(fork_target.id), fork_target.role)))
        # Refuse an unregistered decision at the fork point before any
        # operation is reserved: the checkpoint is immutable, so a repeat of
        # the same operation id re-reads it and answers the same 409. An
        # unreadable or foreign checkpoint fails closed here the same way.
        # The copy check under the parent write lock stays.
        files: dict[UUID, str] = {}
        if fork_target.composition_state_id is not None:
            try:
                fork_point = await service.get_state_in_session(fork_target.composition_state_id, session_id)
            except UnreadableCheckpoint as exc:
                raise await _unavailable_graph(service, session_id, exc.head, type(exc).__name__) from exc
            state = require_readable_stored_state(fork_point)
            for name, source in state.sources.items():
                if "blob_ref" in source.options:
                    files[UUID(_canonical_blob_id(source.options["blob_ref"], field_name="Source blob_ref"))] = f"Source '{name}'"
            for ref in inline_blob_refs(InlinePreflightState.from_stored_state(fork_point)):
                kind, _, label = ref.field_path.partition(".options.")[0].partition(":")
                files[ref.blob_id] = f"{'Step' if kind == 'node' else kind.title()} '{label}'"
            for name, value in (("sources", fork_point.sources), ("nodes", fork_point.nodes), ("outputs", fork_point.outputs)):
                _rewrite_inline_content_blob_refs(
                    deep_thaw(value), {}, composition_state_id=fork_point.id, new_session_id=None, field_path=name
                )
        require_readable_stored_tool_invocations(parent_messages, before=fork_target.id)

        async def check_files(context: SessionOperationContext) -> None:
            if files:
                try:
                    await run_sync_in_worker(blob_service.get_blobs_sync, tuple(files), context)
                except BlobNotFoundError as exc:
                    owner = files[UUID(exc.blob_id)]
                    detail = f"{owner} is missing file {exc.blob_id}. Fork from an earlier message or start a new session."
                    raise HTTPException(status_code=409, detail=detail) from None

        async def _replay(result: OperationReceiptResult) -> ForkSessionResponse:
            if type(result) is not SessionForkReceiptResult:
                raise AuditIntegrityError("Session fork replay locator has the wrong result kind")
            return ForkSessionResponse(session_id=result.session_id)

        # Bounded fence-loss rejoin (was ``while True``): each iteration either
        # returns a durable result, raises, or observes a lost fence and
        # rejoins through ``reserve_or_replay_operation_receipt``. Repeated
        # losses are pathological lease churn and terminate in an explicit
        # integrity failure instead of an unbounded retry.
        for _fence_rejoin_attempt in range(_FORK_FENCE_REJOIN_ATTEMPTS):
            # Per-attempt lease state: hoisting these out of the loop would
            # leak the previous attempt's lease into the next one. The
            # reservation itself lives in the guarded block below, which is a
            # strict superset of the pre-fence form (it adds the
            # ``SessionOperationFenceLost``/``MISSING`` 404 arm and binds
            # ``parent_lease``) — reserving here as well would allocate two
            # operation rows per attempt.
            parent_lease: SessionOperationLease | None = None
            child_lease: SessionOperationLease | None = None
            fence: OperationReceiptFence | None = None
            staged = None
            settled = False
            close_primary: BaseException | None = None
            failure_phase = "reservation"
            try:
                try:
                    reserved = await reserve_or_replay_operation_receipt(
                        service=service,
                        session_id=session_id,
                        kind="session_fork",
                        request=body,
                        replay=_replay,
                        before_reserve=check_files,
                    )
                except SessionOperationFenceLost as exc:
                    # An archived parent (OWNER_INACTIVE) is absent to the user
                    # exactly as a missing one is: every rejoin re-enters here,
                    # so neither may loop into the exhausted-rejoin failure.
                    if exc.reason in (FenceLossReason.MISSING, FenceLossReason.OWNER_INACTIVE):
                        record_session_operation_fence_loss(request, exc)
                        raise HTTPException(status_code=404, detail="Session not found") from exc
                    raise
                except SessionNotFoundError as exc:
                    raise HTTPException(status_code=404, detail="Session not found") from exc
                if reserved is None:  # pragma: no cover - reservation is enabled
                    raise AuditIntegrityError("Session fork operation was not reserved")
                if not isinstance(reserved, OperationReceiptLease):
                    return reserved
                parent_lease = reserved.session_lease
                active_parent_lease = parent_lease

                initial_fence = reserved.fence
                fence = initial_fence

                async def _stage_and_adopt_child_authority(
                    parent_context: SessionOperationContext = active_parent_lease.context,
                    receipt_fence: OperationReceiptFence = initial_fence,
                ) -> None:
                    nonlocal child_lease, staged
                    staged = await service.fork_session(
                        SessionForkParentAuthority(
                            parent_context=parent_context,
                            receipt_fence=receipt_fence,
                        ),
                        fork_message_id=body.from_message_id,
                        new_message_content=body.new_message_content,
                    )
                    child_lease = await SessionOperationLease.adopt_fork_child(
                        service.session_operation_authority,
                        staged.authority,
                        lease_seconds=service.session_operation_lease_seconds,
                    )

                failure_phase = "staging"
                _, staging_cancellation = await _await_fork_authority_adoption(_stage_and_adopt_child_authority())
                if staged is None or child_lease is None:
                    raise AuditIntegrityError("Fork staging completed without adopted child authority")
                active_child_lease = child_lease
                if staging_cancellation is not None:
                    raise staging_cancellation

                async def _checkpoint(
                    parent_operation_lease: SessionOperationLease = active_parent_lease,
                    child_operation_lease: SessionOperationLease = active_child_lease,
                ) -> None:
                    nonlocal fence
                    if fence is None:
                        raise AuditIntegrityError("Fork checkpoint lost its reserved receipt fence")
                    parent_operation_lease.raise_if_lost()
                    child_operation_lease.raise_if_lost()
                    fence = await service.renew_operation_receipt(
                        fence,
                        actor="composer_route",
                        lease_seconds=300,
                        session_operation_context=parent_operation_lease.context,
                    )

                failure_phase = "blob_copy"
                source_blobs = {
                    entry.source_blob_id: await blob_service.get_blob(
                        entry.source_blob_id,
                        session_operation_context=active_parent_lease.context,
                    )
                    for entry in staged.blob_plan
                }
                blob_map = await blob_service.copy_blobs_for_fork(
                    session_id,
                    staged.session.id,
                    staged.blob_plan,
                    BlobForkWriteFence(
                        source_session_id=session_id,
                        target_session_id=staged.session.id,
                        operation_id=fence.operation_id,
                        lease_token=fence.lease_token,
                        attempt=fence.attempt,
                    ),
                    checkpoint=_checkpoint,
                )
                source_blob_path_map = {source_blobs[source_id].storage_path: copied for source_id, copied in blob_map.items()}
                # Every parent blob row, ANY status: the settlement verifier's
                # own ``forbidden`` scope, so the rewrite-boundary backstop names
                # exactly what settlement would otherwise reject after staging.
                parent_blob_refs = frozenset(
                    ref
                    for parent_blob in await blob_service.list_blobs(session_id, limit=None)
                    for ref in (str(parent_blob.id), parent_blob.storage_path)
                )
                failure_phase = "state_rewrite"
                rewritten_state = _rewrite_fork_state_blob_custody(
                    staged.state,
                    blob_map,
                    source_blob_path_map,
                    parent_blob_refs=parent_blob_refs,
                    data_dir=Path(request.app.state.settings.data_dir),
                    parent_session_id=session_id,
                    child_session_id=staged.session.id,
                )
                response = ForkSessionResponse(session_id=staged.session.id)
                await _checkpoint()
                failure_phase = "settlement"
                await service.settle_fork_operation_receipt(
                    SessionForkSettlementCommand(
                        authority=staged.authority,
                        expected_current_state_id=staged.state.id if staged.state is not None else None,
                        edited_message_id=staged.messages[-1].id,
                        rewritten_state_id=uuid4() if rewritten_state is not None else None,
                        rewritten_state=rewritten_state,
                        response_hash=operation_receipt_response_hash(response),
                        actor="composer_route",
                    )
                )
                settled = True
                return response
            except (
                OperationReceiptFenceLostError,
                BlobForkFenceLostError,
                SessionOperationFenceLost,
            ) as retry_error:
                # A stale worker never cleans a child now owned by takeover.
                close_primary = retry_error
                continue
            except Exception as primary_exc:
                if failure_phase == "settlement":
                    # A fresh active receipt permits compensation. A completed
                    # receipt confirms settlement. A failed or missing receipt
                    # or a read error lets the original settlement error escape.
                    try:
                        receipt = await service.get_operation_receipt(
                            session_id=session_id,
                            operation_id=body.operation_id,
                            kind="session_fork",
                            request_hash=operation_receipt_request_hash(session_id=session_id, kind="session_fork", request=body),
                        )
                    except Exception as reread_error:
                        record_fork_settle_reread_failed(request.app.state.sessions_telemetry, outcome="read_error", error=reread_error)
                        close_primary = route_error = primary_exc
                        break
                    if isinstance(receipt, OperationReceiptCompleted):
                        settled = True
                        settle_leaves = _group_leaves(primary_exc) if isinstance(primary_exc, BaseExceptionGroup) else [primary_exc]
                        if any(isinstance(leaf, contract_errors.TIER_1_ERRORS) for leaf in settle_leaves):
                            close_primary = route_error = primary_exc
                            break
                        for leaf in settle_leaves:
                            record_fork_settle_error_after_commit(request.app.state.sessions_telemetry, leaf=leaf)
                        return response
                    if not isinstance(receipt, OperationReceiptActive):
                        if isinstance(receipt, OperationReceiptFailed) or receipt is None:
                            record_fork_settle_reread_failed(
                                request.app.state.sessions_telemetry,
                                outcome="missing" if receipt is None else "failed",
                                error=primary_exc,
                            )
                        close_primary = route_error = primary_exc
                        break
                close_primary = primary_exc
                failure_diagnostics = [_fork_failure_diagnostic(primary_exc, phase=failure_phase)]
                failure_code: OperationReceiptFailureCode = (
                    "quota_exceeded"
                    if isinstance(primary_exc, BlobQuotaExceededError)
                    else "storage_accounting_unavailable"
                    if isinstance(primary_exc, StorageAccountingUnavailableError)
                    else "integrity_error"
                    if isinstance(primary_exc, (AuditIntegrityError, BlobContentMissingError, BlobIntegrityError))
                    else "operation_failed"
                )
                if isinstance(primary_exc, AuditIntegrityError):
                    # The public failure envelope intentionally excludes internal
                    # diagnostics. For pre-staging custody detection
                    # (inside ``fork_session``, no child row yet) and for the
                    # rewrite-boundary backstop, that message NAMES the
                    # offending composer_meta key -- the whole point of failing
                    # there rather than at settlement -- so it gets a
                    # last-resort record; the failed operation (and, after
                    # staging, the archived child) is the audit evidence, this
                    # is the diagnostic that says which key.
                    #
                    # This record is taken BEFORE the ``staged is None`` arm
                    # below, which raises: the pre-staging case is the one that
                    # names a key no other surface can, so settling the
                    # operation first would discard exactly the diagnostic this
                    # exists for.
                    _log_last_resort_diagnostic(
                        slog.error,
                        "session.fork_rewrite_integrity_error",
                        session_id=str(session_id),
                        child_session_id=str(staged.session.id) if staged is not None else None,
                        operation_id=fence.operation_id if fence is not None else body.operation_id,
                        exc_class=type(primary_exc).__name__,
                        message=str(primary_exc),
                    )

                if parent_lease is None or fence is None:
                    route_error = primary_exc
                    break
                if staged is None:
                    # Staging itself failed: the reserved row must still reach
                    # a terminal state under the parent authority, otherwise
                    # every replay joiner polls until the lease expires.
                    try:
                        failed = await service.fail_operation_receipt(
                            fence,
                            failure_code=failure_code,
                            actor="composer_route",
                            session_operation_context=parent_lease.context,
                            failure_diagnostics=_bounded_fork_diagnostics(failure_diagnostics),
                        )
                    except (OperationReceiptFenceLostError, SessionOperationFenceLost) as failure_fence_error:
                        close_primary = failure_fence_error
                        continue
                    raise_operation_receipt_failure(failed)

                cleanup_integrity_exc: AuditIntegrityError | BlobContentMissingError | BlobIntegrityError | None = None

                if staged is not None:
                    try:
                        cleanup = await blob_service.cleanup_blobs_for_fork(
                            session_id,
                            staged.session.id,
                            fence.operation_id,
                            live_write_fence=BlobForkWriteFence(
                                source_session_id=session_id,
                                target_session_id=staged.session.id,
                                operation_id=fence.operation_id,
                                lease_token=fence.lease_token,
                                attempt=fence.attempt,
                            ),
                        )
                    except BlobForkFenceLostError:
                        # A stale worker never cleans a child now owned by takeover.
                        continue
                    except (AuditIntegrityError, BlobContentMissingError, BlobIntegrityError) as integrity_exc:
                        # A Tier-1 integrity failure inside compensation
                        # outranks the primary coded failure and must reach
                        # the app-level ``AuditIntegrityError`` handler with
                        # its type intact; demoting it to a note under the
                        # generic terminal-failure envelope loses both the
                        # handler's structured record and the failed-turn
                        # metadata the client reads. The residue record still
                        # lands first, because leaked child blobs stay
                        # operator-actionable either way.
                        _log_last_resort_diagnostic(
                            slog.error,
                            "session.fork_blob_cleanup_failed",
                            session_id=str(session_id),
                            child_session_id=str(staged.session.id),
                            operation_id=fence.operation_id,
                            exc_class=type(integrity_exc).__name__,
                        )
                        cleanup_integrity_exc = integrity_exc
                        failure_code = "integrity_error"
                        cleanup_note = (
                            f"RecoveryFailed[{type(integrity_exc).__name__}]: fork blob cleanup failed for child {staged.session.id}"
                        )
                        if isinstance(integrity_exc, (BlobContentMissingError, BlobIntegrityError)):
                            cleanup_note += f" (blob {integrity_exc.blob_id})"
                        failure_diagnostics.append(cleanup_note)
                    except (BlobError, SQLAlchemyError, OSError) as cleanup_exc:
                        # The exception note alone is not a record: the tail
                        # below surfaces the PRIMARY failure through
                        # raise_operation_receipt_failure, which raises a new
                        # HTTPException — FastAPI answers it without logging
                        # the chained context, so notes on primary_exc reach
                        # nobody. Leaked fork blobs are operator-actionable
                        # residue and get an explicit last-resort record.
                        note = f"RecoveryFailed[{type(cleanup_exc).__name__}]: fork blob cleanup failed for child {staged.session.id}"
                        primary_exc.add_note(note)
                        failure_diagnostics.append(note)
                        _log_last_resort_diagnostic(
                            slog.error,
                            "session.fork_blob_cleanup_failed",
                            session_id=str(session_id),
                            child_session_id=str(staged.session.id),
                            operation_id=fence.operation_id,
                            exc_class=type(cleanup_exc).__name__,
                        )
                    else:
                        omitted_notes = 0
                        for error in cleanup.errors:
                            # Keep raw detail on the local exception only. Durable
                            # evidence uses the owned class and custody identifiers.
                            if len(failure_diagnostics) < _FORK_FAILURE_DIAGNOSTIC_MAX_ITEMS:
                                failure_diagnostics.append(
                                    f"RecoveryFailed[{error.exc_type}]: could not delete fork blob {error.blob_id} "
                                    f"from child {staged.session.id}"
                                )
                            else:
                                omitted_notes += 1
                            primary_exc.add_note(
                                f"RecoveryFailed[{error.exc_type}]: could not delete fork blob {error.blob_id} "
                                f"from child {staged.session.id} ({error.detail})"
                            )
                            _log_last_resort_diagnostic(
                                slog.error,
                                "session.fork_blob_cleanup_failed",
                                session_id=str(session_id),
                                child_session_id=str(staged.session.id),
                                operation_id=fence.operation_id,
                                exc_class=error.exc_type,
                                blob_id=str(error.blob_id),
                            )
                        if omitted_notes:
                            failure_diagnostics[-1] = f"DiagnosticsOmitted: {omitted_notes + 1} additional notes"
                    # The failed child is retained as archived audit evidence.
                    # Only its copied blobs are compensatable; deleting the
                    # session would also destroy the frozen plan envelope.

                try:
                    # A staged fork settles through the fork authority, not the
                    # bare receipt fence: the parent context, the child context
                    # and the receipt fence must all still be live for the CAS
                    # to win, and ``fail_operation_receipt`` would settle under
                    # the receipt fence alone. ``SessionOperationFenceLost`` is
                    # the second fence's loss signal and rejoins like the
                    # first: only the fail-CAS winner owns settlement.
                    failed = await service.fail_fork_operation_receipt(
                        staged.authority,
                        failure_code=failure_code,
                        actor="composer_route",
                        failure_diagnostics=_bounded_fork_diagnostics(failure_diagnostics),
                    )
                except (OperationReceiptFenceLostError, SessionOperationFenceLost) as failure_fence_error:
                    close_primary = failure_fence_error
                    if cleanup_integrity_exc is not None:
                        raise cleanup_integrity_exc from failure_fence_error
                    continue

                if cleanup_integrity_exc is not None:
                    raise cleanup_integrity_exc from primary_exc

                raise_operation_receipt_failure(failed)
            finally:
                if settled and close_primary is None and child_lease is not None and parent_lease is not None:
                    # Both routes to the created response use the same close
                    # policy once the receipt is known to be completed.
                    child_close_error: BaseException | None = None
                    parent_close_error: BaseException | None = None
                    try:
                        await child_lease.close()
                    except BaseException as caught_close_error:
                        child_close_error = caught_close_error
                    try:
                        await parent_lease.close()
                    except BaseException as caught_close_error:
                        parent_close_error = caught_close_error

                    close_failure_leaves: list[BaseException] = []
                    for close_error in (child_close_error, parent_close_error):
                        if close_error is None:
                            continue
                        leaves = _group_leaves(close_error) if isinstance(close_error, BaseExceptionGroup) else [close_error]
                        if not isinstance(close_error, Exception) or any(not isinstance(leaf, Exception) for leaf in leaves):
                            raise close_error
                        if any(isinstance(leaf, contract_errors.TIER_1_ERRORS) for leaf in leaves):
                            with preserve_http_exception_context(close_error):
                                raise reduce_for_http(close_error, method=request.method, route=http_route_template(request))
                        close_failure_leaves.extend(leaves)

                    for leaf in close_failure_leaves:
                        record_fork_settled_close_failed(request.app.state.sessions_telemetry, leaf=leaf)
                    if staged is not None:
                        from elspeth.web.sessions.routes.composer.state import open_cards_of_a_copied_session

                        await open_cards_of_a_copied_session(
                            service, session_id=staged.session.id, method=request.method, route=http_route_template(request)
                        )
                else:
                    await _close_fork_operation_leases(
                        child_lease,
                        parent_lease,
                        sys.exception() or close_primary,
                        method=request.method,
                        route=http_route_template(request),
                    )
        else:
            raise AuditIntegrityError("Session fork lost its operation fence on every rejoin attempt without a joinable winner")

        with preserve_http_exception_context(route_error):
            raise reduce_for_http(
                route_error,
                method=request.method,
                route=http_route_template(request),
            )
