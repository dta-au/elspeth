"""Tutorial run orchestration for ``POST /api/tutorial/run``."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog
from fastapi import HTTPException, Request
from sqlalchemy import Connection, func, select

from elspeth.contracts import CallType
from elspeth.contracts.plugin_capabilities import PluginCapability
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.rejected_rows import discarded_by_source
from elspeth.core.landscape.schema import (
    artifacts_table,
    calls_table,
    node_states_table,
    operations_table,
    rows_table,
    validation_errors_table,
)
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.audit_readiness.service import build_plugin_policy_readiness
from elspeth.web.auth.models import UserIdentity
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tutorial_models import (
    TutorialCancelResponse,
    TutorialOrphanCleanupResponse,
    TutorialRunOutput,
    TutorialRunResponse,
)
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationFenceLost, SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import SessionOperationConflictError
from elspeth.web.execution.errors import PipelineValidationError, UnresolvedInterpretationPlaceholderError
from elspeth.web.execution.http_errors import pipeline_validation_http_exception
from elspeth.web.execution.outputs import filesystem_path_candidates
from elspeth.web.execution.protocol import ExecutionService
from elspeth.web.execution.service import acquire_execute_lease, close_execute_lease_before_transfer
from elspeth.web.landscape_access import open_landscape_db
from elspeth.web.paths import allowed_sink_directories
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId, WebPluginPolicy
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from elspeth.web.plugin_policy.validation import PolicyValidationStage, validate_plugin_policy
from elspeth.web.preferences.service import PreferencesService
from elspeth.web.sessions.converters import state_from_committed_record
from elspeth.web.sessions.http_group_reduction import route_session_operation
from elspeth.web.sessions.ownership import verify_session_ownership
from elspeth.web.sessions.protocol import (
    OPERATOR_COMPLETION_RUN_STATUS_VALUES,
    SESSION_TERMINAL_RUN_STATUS_VALUES,
    RunRecord,
    SessionServiceProtocol,
)
from elspeth.web.sessions.titles import abandoned_tutorial_session_title

slog = structlog.get_logger()

_TUTORIAL_RUN_POLL_SECONDS = 0.25
# Mirrors HELLO_WORLD_PENDING_SESSION_TITLE in the frontend tutorial copy
# (src/elspeth/web/frontend/src/components/tutorial/copy.ts). Sessions carry
# this title from creation until graduation, when the frontend renames them
# to HELLO_WORLD_SESSION_TITLE ("First-run tutorial").
# Orphan cleanup matches ONLY the pending title: a graduated session is the
# user's keep-forever pipeline and must never be swept, even when a tutorial
# RETAKE has reset ``tutorial_completed_at`` back to None.
_TUTORIAL_PENDING_SESSION_TITLE = "First-run tutorial (in progress)"
_TUTORIAL_RUN_FAILED_PUBLIC_DETAIL = "The tutorial run did not complete successfully."
_TUTORIAL_BASE_TRANSFORMS = frozenset(
    {
        PluginId("transform", "web_scrape"),
        PluginId("transform", "llm"),
        PluginId("transform", "field_mapper"),
    }
)
# Capabilities a deployment may declare `required` (WebSettings.plugin_control_modes).
# The tutorial scrapes untrusted remote pages into an LLM, so it is exactly the
# shape those controls exist for.
_TUTORIAL_CONTROL_CAPABILITIES = frozenset({PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY})


def _tutorial_control_transforms(snapshot: PluginAvailabilitySnapshot) -> frozenset[PluginId]:
    """Control transforms a tutorial pipeline may carry beyond its base set.

    A deployment that sets prompt_shield/content_safety to ``required``
    (the AWS scenario module does) makes coverage a launch condition, while
    a fixed three-transform contract makes satisfying it impossible: adding
    the shield trips ``tutorial_plugin_set``, omitting it trips
    ``required_control_coverage``. The tutorial admits whichever control
    plugins THIS deployment selected, so a compliant pipeline exists
    wherever the controls do — and where they do not, the run proceeds and
    the composer's standing prompt-injection recommendation teaches why the
    exposure matters.
    """
    return frozenset(
        plugin_id for capability, plugin_id in snapshot.selected if capability in _TUTORIAL_CONTROL_CAPABILITIES and plugin_id is not None
    )


class TutorialRunIntegrityError(RuntimeError):
    """Raised when the tutorial run cannot be projected from real audit data."""


@dataclass(frozen=True, slots=True)
class _LiveTutorialProjection:
    output: TutorialRunOutput
    llm_call_count: int


@dataclass(frozen=True, slots=True)
class _LiveTutorialRun:
    response: TutorialRunResponse
    run_record: RunRecord
    projection: _LiveTutorialProjection


@dataclass(frozen=True, slots=True)
class _AuditedArtifact:
    """The audited facts of one artifact that the tutorial output is read from."""

    artifact_id: str
    artifact_type: str
    path_or_uri: str
    content_hash: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class _VerifiedArtifactBytes:
    path: Path
    content: bytes


@trust_boundary(
    tier=3,
    source=(
        "the saved tutorial draft's CompositionState: node plugin options are free-form configuration "
        "authored through the composer and stored verbatim, never schema-validated by the composer, so a "
        "persisted llm node may omit the optional 'profile' option or carry one that predates the "
        "currently configured tutorial profile"
    ),
    source_param="state",
    suppresses=("R1",),
    invariant=(
        "returns one sanitized (code, message) blocker for a draft it refuses and None only for a draft it "
        "accepts; an llm node with no authored profile option reads as None, which cannot equal the "
        "non-None configured tutorial_profile checked immediately above, so it is refused with "
        "tutorial_profile_unavailable rather than substituting a usable profile; never raises on a "
        "malformed or incomplete saved draft"
    ),
    non_raising=True,
)
def _tutorial_launch_blocker(
    *,
    state: CompositionState,
    policy: WebPluginPolicy,
    snapshot: PluginAvailabilitySnapshot,
    tutorial_profile: str | None,
    profile_registry: OperatorProfileRegistry,
    catalog: CatalogService,
) -> tuple[str, str] | None:
    """Return one sanitized launch blocker, or ``None`` when runnable."""
    try:
        source_ids = tuple(PluginId("source", source.plugin) for source in state.sources.values())
        transform_ids = tuple(PluginId("transform", node.plugin) for node in state.nodes if node.plugin is not None)
        output_ids = tuple(PluginId("sink", output.plugin) for output in state.outputs)
    except ValueError:
        return ("tutorial_plugin_set", "The saved tutorial pipeline contains an invalid source, transform, or output plugin identifier.")
    source_valid = len(source_ids) == 1 and source_ids[0] in {
        PluginId("source", "csv"),
        PluginId("source", "json"),
    }
    output_valid = len(output_ids) == 1 and output_ids[0] == PluginId("sink", "json")
    if source_valid and output_valid and not state.nodes:
        # A source→sink passthrough is a valid composition, so it can be
        # committed (tutorial run 18: the step-3 auto-proposal accepted without
        # the transforms instruction) — name the emptiness distinctly instead
        # of blaming an unsupported plugin set.
        return (
            "tutorial_transforms_missing",
            "The saved tutorial pipeline has no transform steps — it wires the source directly to the sink.",
        )
    # The base three are mandatory; this deployment's own control transforms are
    # additionally admitted so a control-required policy stays satisfiable.
    transform_set = set(transform_ids)
    if (
        not source_valid
        or not output_valid
        or len(transform_ids) != len(transform_set)
        or not transform_set >= _TUTORIAL_BASE_TRANSFORMS
        or not (transform_set - _TUTORIAL_BASE_TRANSFORMS) <= _tutorial_control_transforms(snapshot)
        or any(node.plugin is None for node in state.nodes)
    ):
        differences: list[str] = []
        if not source_valid:
            sources = ", ".join(f"{name} ({source.plugin})" for name, source in state.sources.items()) or "none"
            differences.append(f"Expected one csv or json source; found: {sources}.")
        if not output_valid:
            outputs = ", ".join(f"{output.name} ({output.plugin})" for output in state.outputs) or "none"
            differences.append(f"Expected exactly one json output; found: {outputs}.")
        missing = _TUTORIAL_BASE_TRANSFORMS - transform_set
        if missing:
            differences.append(f"Missing required transforms: {', '.join(sorted(str(plugin) for plugin in missing))}.")
        unsupported = transform_set - _TUTORIAL_BASE_TRANSFORMS - _tutorial_control_transforms(snapshot)
        if unsupported:
            differences.append(f"Unsupported transforms: {', '.join(sorted(str(plugin) for plugin in unsupported))}.")
        duplicates = {plugin for plugin in transform_ids if transform_ids.count(plugin) > 1}
        if duplicates:
            differences.append(f"Repeated transforms: {', '.join(sorted(str(plugin) for plugin in duplicates))}.")
        structural_nodes = [node.id for node in state.nodes if node.plugin is None]
        if structural_nodes:
            differences.append(f"Unsupported non-plugin steps: {', '.join(structural_nodes)}.")
        return ("tutorial_plugin_set", " ".join(differences))
    if not {*source_ids, *transform_ids, *output_ids} <= snapshot.available:
        return ("tutorial_plugin_unavailable", "One or more tutorial plugins are not currently available.")
    if tutorial_profile is None:
        return ("tutorial_profile_unavailable", "The tutorial LLM profile is not configured.")
    llm_nodes = tuple(node for node in state.nodes if node.plugin == "llm")
    if len(llm_nodes) != 1 or llm_nodes[0].options.get("profile") != tutorial_profile:
        return ("tutorial_profile_unavailable", "The saved tutorial pipeline does not select the configured tutorial profile.")

    policy_validation = validate_plugin_policy(
        state,
        snapshot=snapshot,
        profile_registry=profile_registry,
        catalog=catalog,
    )
    stage_codes: tuple[tuple[PolicyValidationStage, str], ...] = (
        ("plugin_enablement", "tutorial_plugin_unavailable"),
        ("operator_profile_options", "tutorial_profile_unavailable"),
        ("required_control_availability", "tutorial_required_control_unavailable"),
        ("required_control_coverage", "tutorial_required_control_coverage"),
    )
    for stage, code in stage_codes:
        findings = policy_validation.findings_for(stage)
        if findings:
            return (code, findings[0].message)

    readiness = build_plugin_policy_readiness(
        policy=policy,
        snapshot=snapshot,
        tutorial_profile=tutorial_profile,
        tutorial_state=state,
        profile_registry=profile_registry,
        catalog=catalog,
    )
    if not readiness.tutorial_ready:
        failing = next(row for row in readiness.rows if row.status == "error")
        return (f"tutorial_{failing.id}", failing.summary)
    return None


async def _require_tutorial_launch_readiness(
    *,
    request: Request,
    user: UserIdentity,
    session_id: UUID,
    settings: WebSettings,
    session_service: SessionServiceProtocol,
) -> UUID:
    """Recheck the principal-scoped tutorial candidate immediately pre-run."""
    record = await session_service.get_current_state(session_id)
    if record is None:
        raise HTTPException(
            status_code=409,
            detail={"error_type": "tutorial_not_ready", "code": "tutorial_state_missing", "detail": "The tutorial pipeline is not ready."},
        )
    state = state_from_committed_record(record)
    snapshot: PluginAvailabilitySnapshot = request.app.state.plugin_snapshot_factory(user)
    blocker = _tutorial_launch_blocker(
        state=state,
        policy=request.app.state.web_plugin_policy,
        snapshot=snapshot,
        tutorial_profile=settings.default_llm_profile,
        profile_registry=request.app.state.operator_profile_registry,
        catalog=request.app.state.catalog_service,
    )
    if blocker is not None:
        code, detail = blocker
        raise HTTPException(
            status_code=409,
            detail={"error_type": "tutorial_not_ready", "code": code, "detail": detail},
        )
    pending_interpretations = await session_service.list_interpretation_events(
        session_id,
        status="pending",
        composition_state_id=record.id,
    )
    if pending_interpretations:
        raise HTTPException(
            status_code=409,
            detail={
                "error_type": "tutorial_not_ready",
                "code": "tutorial_interpretations_pending",
                "detail": "Review the pending interpretation decisions before running this pipeline.",
            },
        )
    return record.id


async def get_tutorial_readiness(
    *,
    request: Request,
    user: UserIdentity,
    session_id: UUID,
) -> UUID:
    """Inspect an owned session using the same admission decision as Run."""
    await verify_session_ownership(session_id, user, request)
    return await _require_tutorial_launch_readiness(
        request=request,
        user=user,
        session_id=session_id,
        settings=request.app.state.settings,
        session_service=request.app.state.session_service,
    )


async def run_tutorial_pipeline(
    *,
    request: Request,
    user: UserIdentity,
    session_id: str,
) -> TutorialRunResponse:
    """Run the first-run tutorial pipeline LIVE for the current user.

    The tutorial run is a real execution through the normal
    ``ExecutionService``: it scrapes the hosted sample pages and summarises
    them with the configured LLM exactly as any composed pipeline would, and
    projects results only from real Landscape/artifact rows after the run
    reaches a terminal operator-completion status.

    There is deliberately NO cached/replayed fast path. A user watches the
    pipeline assemble over a second or two; returning instant pre-baked rows
    immediately afterwards is the seam that read as a fake run, and it bypassed
    the very page-hosting the live scrape depends on. Every tutorial run is now
    the same backend path a real composed pipeline takes (tutorial backend
    parity), so what the learner sees is what the system actually does.
    """
    session_uuid = UUID(session_id)
    await verify_session_ownership(session_uuid, user, request)

    settings: WebSettings = request.app.state.settings
    session_service: SessionServiceProtocol = request.app.state.session_service

    approved_state_id = await _require_tutorial_launch_readiness(
        request=request,
        user=user,
        session_id=session_uuid,
        settings=settings,
        session_service=session_service,
    )

    live_run = await _run_live_tutorial(
        request=request,
        user=user,
        session_id=session_uuid,
        state_id=approved_state_id,
        settings=settings,
        session_service=session_service,
    )
    return live_run.response


async def _run_live_tutorial(
    *,
    request: Request,
    user: UserIdentity,
    session_id: UUID,
    state_id: UUID,
    settings: WebSettings,
    session_service: SessionServiceProtocol,
) -> _LiveTutorialRun:
    execution_service: ExecutionService = request.app.state.execution_service
    obligation, lease = await acquire_execute_lease(
        session_service,
        request.app.state.execution_lease_release_registry,
        session_id=session_id,
    )
    transferred = False
    cancellation: asyncio.CancelledError | None = None
    try:
        obligation.assert_business_dispatch(lease.context)
        run_id = await execution_service.execute(
            session_id,
            state_id=state_id,
            session_operation_lease=lease,
            user_id=user.user_id,
            auth_provider_type=settings.auth_provider,
        )
        transferred = True
    except asyncio.CancelledError as error:
        cancellation = error
        raise
    except PipelineValidationError as exc:
        raise pipeline_validation_http_exception(exc) from exc
    except UnresolvedInterpretationPlaceholderError as exc:
        # A pending interpretation review (e.g. the planner-authored LLM
        # prompt awaiting its Accept card) is a launch blocker in the
        # ``tutorial_not_ready`` family, not a server fault: answer the same
        # coded 409 shape as ``_require_tutorial_launch_readiness`` so the
        # run-turn UI renders a named, actionable message instead of the
        # empty alert an unmapped 500 produced (session e1332b5a). Sanitized:
        # site component ids are planner-authored node ids — name the count
        # and the action, never the raw identifiers.
        pending_count = len(exc.sites)
        raise HTTPException(
            status_code=409,
            detail={
                "error_type": "tutorial_not_ready",
                "code": "tutorial_interpretations_pending",
                "detail": (
                    f"{pending_count} review card{'s' if pending_count != 1 else ''} "
                    "from the pipeline build still need your approval. Resolve the "
                    "review cards shown in the composer, then run the tutorial again."
                ),
            },
        ) from exc
    finally:
        if not transferred and not obligation.completion_required:
            await close_execute_lease_before_transfer(lease, primary=sys.exception() or cancellation)
    run_timeout_seconds = settings.composer_transport_idle_ceiling_seconds - settings.composer_transport_headroom_seconds
    run_record = await _wait_for_terminal_run(
        session_service,
        run_id,
        timeout_seconds=run_timeout_seconds,
    )
    if run_record.status == "cancelled":
        # Cancellation is a deliberate user action (POST /api/tutorial/cancel),
        # not a failure: 409 with a stable machine code the frontend switches
        # on, distinct from the generic live-run-failed 500 below.
        raise HTTPException(
            status_code=409,
            detail={
                "error_type": "tutorial_run_cancelled",
                "detail": "The tutorial run was cancelled before it completed.",
            },
        )
    if run_record.status not in OPERATOR_COMPLETION_RUN_STATUS_VALUES:
        raise HTTPException(
            status_code=500,
            detail={
                "error_type": "tutorial_live_run_failed",
                "status": run_record.status,
                "detail": _TUTORIAL_RUN_FAILED_PUBLIC_DETAIL,
            },
        )
    if run_record.landscape_run_id is None:
        raise TutorialRunIntegrityError(f"Completed tutorial run {run_id} has no Landscape run id")

    # These are ordinary executor outcomes, not proof of a missing artifact:
    # an empty source or a run whose rows all failed can legitimately publish
    # no sink output. Report the durable outcome before attempting a preview.
    # A completed run or a partial success still requires verified artifacts.
    if run_record.status in {"completed_with_failures", "empty"} and run_record.rows_succeeded == 0:
        raise HTTPException(
            status_code=409,
            detail={
                "error_type": "tutorial_live_run_failed",
                "status": run_record.status,
                "run_id": str(run_id),
                "rows_processed": run_record.rows_processed,
                "rows_succeeded": run_record.rows_succeeded,
                "rows_failed": run_record.rows_failed,
                "detail": "The run produced no output rows. Open the run details to review row errors and source results.",
            },
        )

    projection = await run_sync_in_worker(
        _project_live_tutorial_output,
        settings,
        run_id=str(run_id),
        landscape_run_id=run_record.landscape_run_id,
        session_id=str(session_id),
    )
    response = TutorialRunResponse(
        run_id=str(run_id),
        output=projection.output,
    )
    return _LiveTutorialRun(response=response, run_record=run_record, projection=projection)


async def _wait_for_terminal_run(
    session_service: SessionServiceProtocol,
    run_id: UUID,
    *,
    timeout_seconds: float,
) -> RunRecord:
    deadline = time.monotonic() + timeout_seconds
    while True:
        run_record = await session_service.get_run(run_id)
        if run_record.status in SESSION_TERMINAL_RUN_STATUS_VALUES:
            return run_record
        if time.monotonic() >= deadline:
            raise HTTPException(
                status_code=504,
                detail={"error_type": "tutorial_run_timeout", "detail": "The tutorial run did not finish before the request timeout."},
            )
        await asyncio.sleep(_TUTORIAL_RUN_POLL_SECONDS)


def _project_live_tutorial_output(settings: WebSettings, *, run_id: str, landscape_run_id: str, session_id: str) -> _LiveTutorialProjection:
    with (
        open_landscape_db(settings) as db,
        db.read_only_connection() as conn,
    ):
        llm_call_count = _count_calls_for_run(conn, landscape_run_id)
        discarded_row_count = _count_discarded_rows(conn, landscape_run_id)
        source_hashes = tuple(
            row.source_data_hash
            for row in conn.execute(
                select(rows_table.c.source_data_hash)
                .where(rows_table.c.run_id == landscape_run_id)
                .distinct()
                .order_by(rows_table.c.source_data_hash.asc())
            )
        )
        source_data_hash = _coalesce_run_source_hashes(source_hashes, run_id=run_id)
        artifact_rows = tuple(
            _AuditedArtifact(
                artifact_id=row.artifact_id,
                artifact_type=row.artifact_type,
                path_or_uri=row.path_or_uri,
                content_hash=row.content_hash,
                size_bytes=row.size_bytes,
            )
            for row in conn.execute(
                select(
                    artifacts_table.c.artifact_id,
                    artifacts_table.c.artifact_type,
                    artifacts_table.c.path_or_uri,
                    artifacts_table.c.content_hash,
                    artifacts_table.c.size_bytes,
                    artifacts_table.c.created_at,
                )
                .where(artifacts_table.c.run_id == landscape_run_id)
                .order_by(artifacts_table.c.created_at.desc(), artifacts_table.c.artifact_id.asc())
            )
        )
    rows = _rows_from_artifacts(
        artifact_rows,
        data_dir=settings.data_dir,
        run_id=run_id,
        session_id=session_id,
    )
    return _LiveTutorialProjection(
        output=TutorialRunOutput(
            rows=tuple(rows),
            source_data_hash=source_data_hash,
            discarded_row_count=discarded_row_count,
        ),
        llm_call_count=llm_call_count,
    )


def _coalesce_run_source_hashes(source_hashes: Sequence[str], *, run_id: str) -> str:
    if not source_hashes:
        raise TutorialRunIntegrityError(f"Tutorial live run {run_id} has no source_data_hash rows")
    if len(source_hashes) == 1:
        return source_hashes[0]
    return stable_hash({"source_data_hashes": list(source_hashes)})


def _count_calls_for_run(conn: Connection, landscape_run_id: str) -> int:
    state_call_count = conn.execute(
        select(func.count())
        .select_from(calls_table.join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id))
        .where(node_states_table.c.run_id == landscape_run_id)
        .where(calls_table.c.call_type == CallType.LLM.value)
        .where(calls_table.c.settled_at.is_not(None))
    ).scalar_one()
    operation_call_count = conn.execute(
        select(func.count())
        .select_from(calls_table.join(operations_table, calls_table.c.operation_id == operations_table.c.operation_id))
        .where(operations_table.c.run_id == landscape_run_id)
        .where(calls_table.c.call_type == CallType.LLM.value)
        .where(calls_table.c.settled_at.is_not(None))
    ).scalar_one()
    return int(state_call_count) + int(operation_call_count)


def _count_discarded_rows(conn: Connection, landscape_run_id: str) -> int:
    """Count rows the source DISCARDED for this run.

    A discarded row is a Landscape validation_errors entry whose ``destination`` is
    the sentinel ``"discard"`` (as opposed to a sink name, which is a quarantine with
    a visible destination). These rows are recorded for audit but never reach the
    output, so the tutorial UX must surface their count to avoid silently presenting
    only the survivors.
    """
    discarded = conn.execute(
        select(func.count()).select_from(validation_errors_table).where(discarded_by_source((landscape_run_id,)))
    ).scalar_one()
    return int(discarded)


_ROW_FORMAT_SUFFIXES = frozenset({".csv", ".tsv", ".jsonl", ".ndjson", ".json"})


def _has_stored_row_format_suffix(path_or_uri: str) -> bool:
    fs_paths = filesystem_path_candidates(path_or_uri)
    if fs_paths is None:
        return False
    return fs_paths[-1].suffix.lower() in _ROW_FORMAT_SUFFIXES


def _read_audited_artifact_bytes(
    artifact: _AuditedArtifact,
    *,
    allowed: Sequence[Path],
    run_id: str,
) -> _VerifiedArtifactBytes | None:
    fs_paths = filesystem_path_candidates(artifact.path_or_uri)
    if fs_paths is None:
        return None
    if not _has_stored_row_format_suffix(artifact.path_or_uri):
        return None

    saw_allowed = False
    saw_existing = False
    for fs_path in fs_paths:
        resolved = fs_path.resolve()
        if not any(resolved.is_relative_to(base) for base in allowed):
            continue
        saw_allowed = True
        try:
            with resolved.open("rb") as source:
                content = source.read(artifact.size_bytes + 1)
        except FileNotFoundError:
            continue
        saw_existing = True
        content_hash = hashlib.sha256(content).hexdigest()
        size_bytes = len(content)
        if size_bytes == artifact.size_bytes and content_hash == artifact.content_hash:
            return _VerifiedArtifactBytes(path=resolved, content=content)

    if not saw_allowed:
        raise TutorialRunIntegrityError(f"Tutorial run {run_id} artifact {artifact.artifact_id!r} is outside the sink allowlist")
    if not saw_existing:
        raise TutorialRunIntegrityError(f"Tutorial run {run_id} artifact {artifact.artifact_id!r} is missing from disk")
    raise TutorialRunIntegrityError(
        f"Tutorial run {run_id} artifact {artifact.artifact_id!r} does not match audited content_hash/size_bytes"
    )


def _rows_from_artifacts(
    artifact_rows: Sequence[_AuditedArtifact], *, data_dir: Path, run_id: str, session_id: str
) -> list[dict[str, Any]]:
    """Project the rows produced by a tutorial run from its file artifacts.

    Three distinct Tier-1 failure modes are surfaced separately rather than
    collapsed into one "empty result" message:

    1. **Corrupt row-format artifact** — ``_parse_rows_content`` raises
       ``TutorialRunIntegrityError`` directly. Caller never sees the
       ambiguous empty list.
    2. **No row-bearing artifact** — every file artifact has a suffix outside
       ``_ROW_FORMAT_SUFFIXES`` (e.g. only ``.txt`` or ``.parquet`` files
       were emitted). Distinct error names the recognised formats so the
       operator can fix the sink configuration or extend the parser.
    3. **All row-bearing artifacts yielded zero rows** — distinct error makes
       it clear the parse succeeded but the pipeline produced no output rows.
    """
    allowed = allowed_sink_directories(str(data_dir), session_id=session_id)
    saw_row_format = False
    for artifact in artifact_rows:
        if artifact.artifact_type != "file":
            continue
        verified = _read_audited_artifact_bytes(artifact, allowed=allowed, run_id=run_id)
        if verified is None:
            continue
        rows = _parse_rows_content(verified.path, verified.content)
        if rows is None:
            # Non-row-bearing artifact (auxiliary debug file, parquet we
            # don't read, etc.). Skip cleanly — distinct from "this row
            # artifact parsed empty".
            continue
        saw_row_format = True
        if rows:
            return rows
    if saw_row_format:
        raise TutorialRunIntegrityError(
            f"Tutorial run {run_id} row-bearing artifacts yielded zero rows after parsing — the pipeline succeeded but produced no output"
        )
    raise TutorialRunIntegrityError(
        f"Tutorial run {run_id}: no row-bearing artifact found (recognised formats: {sorted(_ROW_FORMAT_SUFFIXES)})"
    )


def _parse_rows_content(path: Path, content: bytes) -> list[dict[str, Any]] | None:
    """Parse a file artifact as a row sequence.

    Returns:
        ``list[dict[str, Any]]`` — rows successfully parsed from a recognised
            row format (the list may be empty: a legitimate "header-only
            CSV" or "empty JSON list" yields zero rows).
        ``None`` — the file's suffix is not in ``_ROW_FORMAT_SUFFIXES``. The
            caller should skip this artifact and try the next; distinct
            from "this row artifact yielded zero rows".

    Raises:
        TutorialRunIntegrityError: the file IS a row-format artifact but its
            contents are structurally corrupt (non-object JSONL row, bare
            scalar/null at the top level of a JSON document, JSON object
            without a ``rows: object[]`` field, etc.). Corruption in a
            Tier-1 audit artifact must crash — silently coalescing to an
            empty list would shadow the corruption behind the misleading
            ``"no row-bearing artifact"`` projection message.
    """
    suffix = path.suffix.lower()
    if suffix not in _ROW_FORMAT_SUFFIXES:
        return None
    if suffix == ".csv":
        return [dict(row) for row in csv.DictReader(io.StringIO(content.decode("utf-8"), newline=""))]
    if suffix == ".tsv":
        return [dict(row) for row in csv.DictReader(io.StringIO(content.decode("utf-8"), newline=""), delimiter="\t")]
    if suffix in {".jsonl", ".ndjson"}:
        rows: list[dict[str, Any]] = []
        for line in content.decode("utf-8").splitlines():
            if not line.strip():
                continue
            value = json.loads(line)
            if type(value) is not dict:
                raise TutorialRunIntegrityError(f"Tutorial artifact {path} contains a non-object JSONL row")
            rows.append(dict(value))
        return rows
    # suffix == ".json"
    value = json.loads(content.decode("utf-8"))
    if type(value) is list:
        if not all(type(item) is dict for item in value):
            raise TutorialRunIntegrityError(f"Tutorial artifact {path} JSON list contains a non-object row")
        return [dict(item) for item in value]
    if type(value) is dict:
        rows_value = value["rows"] if "rows" in value else None
        if type(rows_value) is not list or not all(type(item) is dict for item in rows_value):
            raise TutorialRunIntegrityError(f"Tutorial artifact {path} JSON object must contain rows: object[]")
        return [dict(item) for item in rows_value]
    raise TutorialRunIntegrityError(
        f"Tutorial artifact {path} JSON top-level must be a list of objects or an object with a "
        f"'rows: object[]' field; got {type(value).__name__}"
    )


async def cancel_tutorial_run(
    *,
    request: Request,
    user: UserIdentity,
    session_id: str,
) -> TutorialCancelResponse:
    """Cancel the session's active tutorial run, if one exists.

    Reuses the existing run-cancel machinery (``ExecutionService.cancel``,
    keyed by run_id) rather than growing a tutorial-special execution path:
    the session's pending/running run is looked up via the same one-active-
    run-per-session invariant the execute path enforces, then cancelled
    exactly as ``POST /api/runs/{run_id}/cancel`` would.

    Idempotent: when no active run exists (never started, already terminal)
    the response is ``cancelled=False``, never an error.
    """
    session_uuid = UUID(session_id)
    await verify_session_ownership(session_uuid, user, request)

    session_service: SessionServiceProtocol = request.app.state.session_service
    active_run = await session_service.get_active_run(session_uuid)
    if active_run is None:
        return TutorialCancelResponse(cancelled=False)

    execution_service: ExecutionService = request.app.state.execution_service
    await execution_service.cancel(active_run.id, user=user)
    return TutorialCancelResponse(cancelled=True)


async def cleanup_tutorial_orphans(
    *,
    request: Request,
    user: UserIdentity,
    method: str,
    route: str | None,
) -> TutorialOrphanCleanupResponse:
    """Soft-delete abandoned tutorial sessions by renaming them.

    The frontend calls this on FRESH tutorial entry (never on a resume). The
    response preserves the historical ``deleted_count`` contract, but the
    operation is intentionally a rename so the user's audit history remains
    available.

    A session recorded as the user's in-progress tutorial
    (``preferences.tutorial_session_id`` — elspeth-918f4434b3) is never
    swept, even when it carries the pending title: it is resumable, not
    abandoned. This is defence in depth behind the frontend's
    skip-cleanup-on-resume gate — a stray cleanup call must not rename the
    session a reload is about to resume.
    """
    preferences_service: PreferencesService = request.app.state.preferences_service
    settings: WebSettings = request.app.state.settings
    session_service: SessionServiceProtocol = request.app.state.session_service
    prefs = await preferences_service.get_composer_preferences(user.user_id)
    if prefs.tutorial_completed_at is not None:
        return TutorialOrphanCleanupResponse(deleted_count=0)
    resumable_session_id = prefs.tutorial_session_id

    deleted_count = 0
    offset = 0
    limit = 200
    # Human-register rename (elspeth-ef8c18a6cb): the old
    # "abandoned-<title>-<ISO timestamp>" title leaked machine
    # register into the session switcher. Same-day duplicates are fine — the
    # switcher shows last-modified metadata to disambiguate.
    abandoned_title = abandoned_tutorial_session_title(datetime.now(UTC).astimezone())
    while True:
        sessions = await session_service.list_sessions(
            user.user_id,
            settings.auth_provider,
            limit=limit,
            offset=offset,
        )
        if not sessions:
            break
        for session in sessions:
            if session.title == _TUTORIAL_PENDING_SESSION_TITLE and str(session.id) != resumable_session_id:
                # The rename is a fenced session write (P4-D6 family A2b):
                # it holds the same COMPOSE operation the message writers
                # hold, so a session mid-compose is not renamed underneath
                # its owner. A session that cannot be claimed is SKIPPED
                # rather than allowed to abort the sweep: a live operation
                # means the session is in use, not abandoned, and a fence
                # that vanished between the listing and the claim means the
                # session is already gone. Neither is a cleanup failure, and
                # neither may cost the remaining orphans their sweep --
                # letting either propagate would turn one busy session into a
                # 409/404 on fresh tutorial entry.
                try:
                    lease = await SessionOperationLease.acquire(
                        session_service.session_operation_authority,
                        session_id=session.id,
                        operation_kind=SessionOperationKind.COMPOSE,
                        owner_instance_id=session_service.session_operation_owner_instance_id,
                        lease_seconds=session_service.session_operation_lease_seconds,
                    )
                except (SessionOperationConflictError, SessionOperationFenceLost):
                    continue
                # Count once the rename commits. Losing the fence during
                # close cannot undo that write.
                try:
                    async with route_session_operation(lease, method=method, route=route) as compose_operation_lease:
                        await session_service.update_session_title(
                            session.id,
                            abandoned_title,
                            session_operation_context=compose_operation_lease.context,
                        )
                        deleted_count += 1
                except SessionOperationFenceLost:
                    continue
        if len(sessions) < limit:
            break
        offset += limit
    return TutorialOrphanCleanupResponse(deleted_count=deleted_count)


if TYPE_CHECKING:
    from elspeth.web.catalog.protocol import CatalogService
