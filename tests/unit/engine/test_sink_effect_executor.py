"""Caller-level contract for durable sink-effect execution."""

from __future__ import annotations

import ast
import json
import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import update

from elspeth.contracts import CallType, NodeStateStatus, NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import SinkEffect
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    MemberSinkEffectCapability,
    RestagingSinkEffectCapability,
    RestrictedSinkEffectContext,
    SinkEffectAttemptAction,
    SinkEffectAttemptState,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectMemberCandidate,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
    SinkEffectState,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution import sink_effect_lifecycle
from elspeth.core.landscape.execution.sink_effect_attempt_results import encode_sink_effect_returned_result
from elspeth.core.landscape.execution.sink_effect_chain import decode_sink_effect_plan
from elspeth.core.landscape.execution.sink_effect_finalization import SinkEffectFinalizationMember
from elspeth.core.landscape.execution.sink_effect_identity import compute_pipeline_effect_identity, resolve_sink_effect_members
from elspeth.core.landscape.execution.sink_effect_lifecycle import SinkEffectAttemptRequest, SinkEffectAttemptResult, _plan_json
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import artifacts_table, node_states_table, sink_effect_attempts_table, sink_effects_table
from elspeth.engine.clock import MockClock
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionRequest,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
    SinkEffectLeaseHeld,
    SinkEffectPredecessorPending,
    SinkEffectUnknownError,
)
from elspeth.plugins.sinks import _local_file_effects as local_effects
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.document_sink import DocumentSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import (
    expire_sink_effect_lease,
    leader_coordination_token,
    leader_token_for,
    make_factory,
    make_landscape_db,
    register_test_node,
)
from tests.fixtures.sink_effects import DuplicateObservableSink, DuplicateObservableTarget
from tests.fixtures.stores import MockPayloadStore
from tests.helpers.tree_gate import iter_gate_files
from tests.unit.core.landscape.test_sink_effect_lifecycle_integrity import _return
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members, _pipeline_request

_ROOT = Path(__file__).parents[3]


@dataclass(slots=True)
class _CumulativeTarget:
    effect_id: str | None = None
    descriptor: ArtifactDescriptor | None = None
    published_rows: list[list[dict[str, object]]] = field(default_factory=list)


class _CumulativeObservableSink:
    effect_call_type = CallType.FILESYSTEM

    def __init__(self, target: _CumulativeTarget) -> None:
        self._target = target
        self._rows_by_effect: dict[str, list[dict[str, object]]] = {}
        self._accepted_by_effect: dict[str, tuple[int, ...]] = {}
        self.inspect_calls = 0
        self.prepare_calls = 0
        self.reconcile_calls = 0
        self.commit_calls = 0

    def inspect_effect(
        self,
        request: SinkEffectInspectionRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectInspection:
        del request, ctx
        self.inspect_calls += 1
        return SinkEffectInspection(
            mode=SinkEffectInspectionMode.NO_INSPECTION_REQUIRED,
            reference="no-inspection-required:v1",
            evidence={},
        )

    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan:
        del ctx
        self.prepare_calls += 1
        assert isinstance(request.effect_input, SinkEffectPipelineMembersInput)
        rows = [deep_thaw(member.row) for member in request.effect_input.target_snapshot_members]
        assert all(isinstance(row, dict) for row in rows)
        payload_hash = stable_hash(rows)
        descriptor = ArtifactDescriptor.for_file(
            path="file:///tmp/cumulative-observable.jsonl",
            content_hash=payload_hash,
            size_bytes=len(rows),
        )
        self._rows_by_effect[request.effect_id] = rows
        self._accepted_by_effect[request.effect_id] = tuple(member.ordinal for member in request.effect_input.members)
        return SinkEffectPlan(
            effect_id=request.effect_id,
            protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
            input_kind=request.input_kind,
            descriptor_mode=SinkEffectDescriptorMode.PRECOMPUTED,
            inspection_mode=request.inspection.mode,
            target=descriptor.path_or_uri,
            plan_hash=stable_hash(
                {
                    "descriptor": descriptor.content_hash,
                    "effect_id": request.effect_id,
                    "schema": "cumulative-observable-plan-v1",
                }
            ),
            payload_hash=payload_hash,
            expected_descriptor=descriptor,
            safe_evidence={"inspection_reference": request.inspection.reference},
        )

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del ctx
        self.commit_calls += 1
        assert plan.expected_descriptor is not None
        self._target.effect_id = plan.effect_id
        self._target.descriptor = plan.expected_descriptor
        self._target.published_rows.append(self._rows_by_effect[plan.effect_id])
        return SinkEffectCommitResult(
            descriptor=plan.expected_descriptor,
            evidence={"effect_id": plan.effect_id},
            accepted_ordinals=self._accepted_by_effect[plan.effect_id],
            diverted_ordinals=(),
        )

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del ctx
        self.reconcile_calls += 1
        if self._target.effect_id == plan.effect_id and self._target.descriptor == plan.expected_descriptor:
            assert self._target.descriptor is not None
            return SinkEffectReconcileResult.applied(self._target.descriptor, evidence={"effect_id": plan.effect_id})
        return SinkEffectReconcileResult.not_applied(evidence={"target": "not_applied"})


class _PrepareFailsOnceSink(_CumulativeObservableSink):
    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan:
        if self.prepare_calls == 0:
            self.prepare_calls += 1
            raise RuntimeError("injected prepare failure after durable inspection")
        return super().prepare_effect(request, ctx)


class _PrecomputedDivertingSink(_CumulativeObservableSink):
    """Remote-object shape: diversion is fixed durably when the plan binds."""

    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan:
        plan = super().prepare_effect(request, ctx)
        return SinkEffectPlan(
            effect_id=plan.effect_id,
            protocol_version=plan.protocol_version,
            input_kind=plan.input_kind,
            descriptor_mode=plan.descriptor_mode,
            inspection_mode=plan.inspection_mode,
            target=plan.target,
            plan_hash=plan.plan_hash,
            payload_hash=plan.payload_hash,
            expected_descriptor=plan.expected_descriptor,
            safe_evidence={
                **dict(plan.safe_evidence),
                "accepted_ordinals": [0],
                "diversion_attribution": [
                    {
                        "error_hash": "b" * 16,
                        "ordinal": 1,
                        "reason_hash": "a" * 64,
                    }
                ],
                "diverted_ordinals": [1],
            },
        )

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del ctx
        self.commit_calls += 1
        assert plan.expected_descriptor is not None
        self._target.effect_id = plan.effect_id
        self._target.descriptor = plan.expected_descriptor
        self._target.published_rows.append([self._rows_by_effect[plan.effect_id][0]])
        return SinkEffectCommitResult(
            descriptor=plan.expected_descriptor,
            evidence={"effect_id": plan.effect_id},
            accepted_ordinals=(0,),
            diverted_ordinals=(1,),
        )


class _ResultDerivedReconciledSink(_CumulativeObservableSink):
    def prepare_effect(
        self,
        request: SinkEffectPrepareRequest,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectPlan:
        del ctx
        self.prepare_calls += 1
        assert isinstance(request.effect_input, SinkEffectPipelineMembersInput)
        payload_hash = stable_hash([deep_thaw(member.row) for member in request.effect_input.members])
        descriptor = ArtifactDescriptor(
            artifact_type="database",
            path_or_uri="database-result:sha256:" + "a" * 64,
            content_hash=payload_hash,
            size_bytes=1,
            metadata={"table": "output", "row_count": 1},
        )
        self._target.effect_id = request.effect_id
        self._target.descriptor = descriptor
        return SinkEffectPlan(
            effect_id=request.effect_id,
            protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
            input_kind=request.input_kind,
            descriptor_mode=SinkEffectDescriptorMode.RESULT_DERIVED,
            inspection_mode=request.inspection.mode,
            target=descriptor.path_or_uri,
            plan_hash=stable_hash({"effect_id": request.effect_id, "payload_hash": payload_hash}),
            payload_hash=payload_hash,
            expected_descriptor=None,
            safe_evidence={"inspection_reference": request.inspection.reference},
        )

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del ctx
        self.reconcile_calls += 1
        assert self._target.descriptor is not None
        descriptor = self._target.descriptor
        return SinkEffectReconcileResult.applied(
            descriptor,
            evidence={
                "accepted_ordinals": [0],
                "descriptor": {
                    "artifact_type": descriptor.artifact_type,
                    "content_hash": descriptor.content_hash,
                    "metadata": deep_thaw(descriptor.metadata),
                    "path_or_uri": descriptor.path_or_uri,
                    "size_bytes": descriptor.size_bytes,
                },
                "diversion_attribution": [
                    {
                        "error_hash": "b" * 16,
                        "ordinal": 1,
                        "reason_hash": "a" * 64,
                    }
                ],
                "diverted_ordinals": [1],
            },
            accepted_ordinals=(0,),
            diverted_ordinals=(1,),
        )

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del plan, ctx
        raise AssertionError("exact result-derived reconciliation must not commit again")


def _execution_request(run_id: str, sink_id: str, members: tuple[object, ...]) -> SinkEffectExecutionRequest:
    typed_members = tuple(members)
    reservation = _pipeline_request(run_id, sink_id, typed_members, replacing_target=True)  # type: ignore[arg-type]
    identity = compute_pipeline_effect_identity(
        run_id=run_id,
        sink_node_id=sink_id,
        role=reservation.role,
        sink_config={"name": "sink"},
        target_config={"path": "out.jsonl"},
        members=reservation.members,
    )
    return SinkEffectExecutionRequest(
        reservation=reservation,
        effect_input=SinkEffectPipelineMembersInput(identity.members, identity.members, len(identity.members)),
        finalization_members=tuple(
            SinkEffectFinalizationMember(
                ordinal=member.ordinal,
                output_data={"row": dict(member.row)},
                duration_ms=0.0,
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="cumulative-observable",
            )
            for member in identity.members
        ),
    )


def _coordinator_durable_image(
    factory: RecorderFactory,
    run_id: str,
) -> tuple[
    tuple[tuple[str, int, str | None, bool, bool], ...],
    tuple[tuple[str, str, int], ...],
    tuple[int, ...],
    tuple[tuple[str, bool], ...],
]:
    effects = factory.execution.sink_effects.get_effects_for_run(run_id)
    return (
        tuple(
            (
                effect.state.value,
                effect.generation,
                effect.lease_owner,
                effect.plan_hash is not None,
                effect.inspection_attempt_id is not None,
            )
            for effect in effects
        ),
        tuple(
            (attempt.action.value, attempt.state.value, attempt.generation)
            for attempt in factory.execution.sink_effects.get_attempts_for_run(run_id)
        ),
        tuple(len(factory.execution.sink_effects.get_members(effect.effect_id)) for effect in effects),
        tuple((operation.status, operation.sink_effect_id is not None) for operation in factory.execution.get_operations_for_run(run_id)),
    )


@pytest.mark.parametrize(
    ("seam_value", "expected_image"),
    [
        ("before_reservation", ((), (), (), ())),
        (
            "after_reservation",
            ((("reserved", 0, None, False, False),), (), (1,), (("open", True),)),
        ),
        (
            "after_preparation_claim",
            ((("reserved", 1, "worker-a", False, False),), (), (1,), (("open", True),)),
        ),
        (
            "after_inspection",
            (
                (("reserved", 1, "worker-a", False, False),),
                (("inspect", "returned", 1),),
                (1,),
                (("open", True),),
            ),
        ),
        (
            "after_plan_cas",
            (
                (("prepared", 1, None, True, True),),
                (("inspect", "returned", 1),),
                (1,),
                (("open", True),),
            ),
        ),
    ],
)
def test_committed_coordinator_seam_has_exact_durable_image_and_retry_converges(
    seam_value: str,
    expected_image: tuple[
        tuple[tuple[str, int, str | None, bool, bool], ...],
        tuple[tuple[str, str, int], ...],
        tuple[int, ...],
        tuple[tuple[str, bool], ...],
    ],
) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        request = _execution_request(run_id, sink_id, members)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        seam = SinkEffectExecutionSeam(seam_value)
        observed_images: list[object] = []

        def stop_at_committed_boundary(observed: SinkEffectExecutionSeam) -> None:
            if observed is seam:
                observed_images.append(_coordinator_durable_image(factory, run_id))
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                fault_hook=stop_at_committed_boundary,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)

        assert observed_images == [expected_image]
        assert _coordinator_durable_image(make_factory(db), run_id) == expected_image

        recovered_factory = make_factory(db)
        recovered = SinkEffectCoordinator(
            factory=recovered_factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)
        ).execute(request, sink)

        assert recovered.effect.state.value == "finalized"
        assert target.published_rows == [[{"ordinal": 0}]]
        assert [operation.status for operation in recovered_factory.execution.get_operations_for_run(run_id)] == ["completed"]
    finally:
        db.close()


def test_sink_effect_capabilities_cannot_be_forged_by_attributes() -> None:
    class _CapabilityPretender(_CumulativeObservableSink):
        supports_member_effects = True

        def restage_effect(self, *args: object) -> None:
            del args

        def commit_member_effect(self, *args: object) -> SinkEffectCommitResult:
            del args
            raise AssertionError("capability probe must not invoke the pretender")

        def reconcile_member_effect(self, *args: object) -> SinkEffectReconcileResult:
            del args
            raise AssertionError("capability probe must not invoke the pretender")

    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        effect_input = _execution_request(run_id, sink_id, members).effect_input
        pretender = _CapabilityPretender(_CumulativeTarget())

        assert not SinkEffectCoordinator._is_restaging_adapter(pretender, effect_input)
        assert not SinkEffectCoordinator._is_member_effect_adapter(pretender, effect_input)
    finally:
        db.close()


def test_sink_effect_capabilities_require_nominal_opt_in() -> None:
    class _DeclaredCapabilities(
        _CumulativeObservableSink,
        MemberSinkEffectCapability,
        RestagingSinkEffectCapability,
    ):
        def restage_effect(
            self,
            plan: SinkEffectPlan,
            effect_input: SinkEffectPipelineMembersInput,
            ctx: RestrictedSinkEffectContext,
        ) -> None:
            del plan, effect_input, ctx

        def commit_member_effect(
            self,
            plan: SinkEffectPlan,
            member: SinkEffectMember,
            effect_input: SinkEffectPipelineMembersInput,
            ctx: RestrictedSinkEffectContext,
        ) -> SinkEffectCommitResult:
            del plan, member, effect_input, ctx
            raise AssertionError("capability probe must not invoke the adapter")

        def reconcile_member_effect(
            self,
            plan: SinkEffectPlan,
            member: SinkEffectMember,
            effect_input: SinkEffectPipelineMembersInput,
            ctx: RestrictedSinkEffectContext,
        ) -> SinkEffectReconcileResult:
            del plan, member, effect_input, ctx
            raise AssertionError("capability probe must not invoke the adapter")

    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        effect_input = _execution_request(run_id, sink_id, members).effect_input
        adapter = _DeclaredCapabilities(_CumulativeTarget())

        assert SinkEffectCoordinator._is_restaging_adapter(adapter, effect_input)
        assert SinkEffectCoordinator._is_member_effect_adapter(adapter, effect_input)
    finally:
        db.close()


_SINK_PROTOCOL_ANNOTATIONS = frozenset({"SinkEffectProtocol", "SinkProtocol"})


def _is_sink_protocol_annotation(annotation: ast.expr | None) -> bool:
    if annotation is None:
        return False
    for node in ast.walk(annotation):
        if isinstance(node, ast.Name) and node.id in _SINK_PROTOCOL_ANNOTATIONS:
            return True
        if isinstance(node, ast.Attribute) and node.attr in _SINK_PROTOCOL_ANNOTATIONS:
            return True
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and any(name in node.value for name in _SINK_PROTOCOL_ANNOTATIONS)
        ):
            return True
    return False


def _cast_sink_protocol(call: ast.Call) -> bool:
    if not isinstance(call.func, ast.Name) or call.func.id != "cast" or not call.args:
        return False
    return _is_sink_protocol_annotation(call.args[0])


def _annotation_type_name(annotation: ast.expr | None) -> str | None:
    if isinstance(annotation, ast.Name):
        return annotation.id
    if isinstance(annotation, ast.Attribute):
        return annotation.attr
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        return annotation.value.rsplit(".", maxsplit=1)[-1]
    return None


def _declaration_names(tree: ast.Module) -> list[str]:
    names = [node.name for node in ast.walk(tree) if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
    names.extend(
        alias.asname or alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names
    )
    return names


def _label_writer_declarations(tree: ast.Module) -> frozenset[str]:
    """Recognize a concrete write(str, object) API, not a row/context API.

    This is a declaration check, not runtime duck typing. Unknown bases,
    decorators and rebinding remain subject to the structural publication rule.
    """
    dataclasses = {
        alias.asname or alias.name
        for statement in tree.body
        if isinstance(statement, ast.ImportFrom) and statement.module == "dataclasses"
        for alias in statement.names
        if alias.name == "dataclass"
    }
    stores = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    shadowed_types = stores | {
        node.name for node in ast.walk(tree) if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    }
    shadowed_types.update(
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
        if not (isinstance(node, ast.ImportFrom) and node.module == "dataclasses" and alias.name == "dataclass")
    )
    if (
        shadowed_types & {"str", "object", *dataclasses}
        or "write" in stores
        or any(
            (isinstance(node, ast.Attribute) and (node.attr == "__dict__" or (node.attr == "write" and isinstance(node.ctx, ast.Store))))
            or (isinstance(node, ast.Name) and node.id == "setattr")
            for node in ast.walk(tree)
        )
    ):
        return frozenset()
    names = set()
    declarations = _declaration_names(tree)
    for declaration in tree.body:
        if not isinstance(declaration, ast.ClassDef) or declaration.bases or declaration.keywords or declaration.name in stores:
            continue
        if declarations.count(declaration.name) != 1:
            continue
        if any(
            not (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Name)
                and decorator.func.id in dataclasses
                and not decorator.args
                and all(
                    keyword.arg in {"frozen", "slots"} and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
                    for keyword in decorator.keywords
                )
            )
            for decorator in declaration.decorator_list
        ):
            continue
        methods = [
            member for member in declaration.body if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name == "write"
        ]
        if (
            len(methods) != 1
            or not isinstance(methods[0], ast.FunctionDef)
            or any(
                isinstance(member, ast.FunctionDef) and member.name in {"__new__", "__getattribute__", "__getattr__"}
                for member in declaration.body
            )
        ):
            continue
        method = methods[0]
        arguments = [*method.args.posonlyargs, *method.args.args]
        if (
            len(arguments) == 3
            and not method.decorator_list
            and not method.args.vararg
            and not method.args.kwarg
            and not method.args.kwonlyargs
            and not method.args.defaults
            and isinstance(arguments[1].annotation, ast.Name)
            and arguments[1].annotation.id == "str"
            and isinstance(arguments[2].annotation, ast.Name)
            and arguments[2].annotation.id == "object"
            and isinstance(method.returns, ast.Constant)
            and method.returns.value is None
        ):
            names.add(declaration.name)
    return frozenset(names)


def _label_writer_names(source_path: Path, tree: ast.Module) -> frozenset[str]:
    """Resolve only direct owned imports; reexports and dynamic factories fail closed."""
    if not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "write"
        and len(node.args) == 2
        and not node.keywords
        for node in ast.walk(tree)
    ):
        return frozenset()
    names = set(_label_writer_declarations(tree))
    if any(
        (isinstance(node, ast.Attribute) and (node.attr == "__dict__" or (node.attr == "write" and isinstance(node.ctx, ast.Store))))
        or (isinstance(node, ast.Name) and node.id == "setattr")
        for node in ast.walk(tree)
    ):
        return frozenset()
    source_root = next((parent for parent in source_path.parents if parent.name == "src"), None)
    if source_root is not None:
        for statement in tree.body:
            if (
                not isinstance(statement, ast.ImportFrom)
                or statement.level
                or not statement.module
                or not statement.module.startswith("elspeth.")
            ):
                continue
            imported_path = source_root.joinpath(*statement.module.split(".")).with_suffix(".py")
            if imported_path.is_file():
                declarations = _label_writer_declarations(ast.parse(imported_path.read_text(encoding="utf-8")))
                names.update(alias.asname or alias.name for alias in statement.names if alias.name in declarations)
    # A local assignment or parameter with a class's spelling cannot borrow its declaration.
    shadowed = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    shadowed.update(node.arg for node in ast.walk(tree) if isinstance(node, ast.arg))
    declarations = _declaration_names(tree)
    shadowed.update(name for name in declarations if declarations.count(name) != 1)
    return frozenset(names - shadowed)


class _ScopeSinkBindings(ast.NodeVisitor):
    """Collect sink-protocol bindings without descending into nested scopes."""

    def __init__(self, node: ast.FunctionDef | ast.AsyncFunctionDef, label_writer_names: frozenset[str]) -> None:
        arguments = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        self.local_names = {argument.arg for argument in arguments}
        self.names = {argument.arg for argument in arguments if _is_sink_protocol_annotation(argument.annotation)}
        self.object_types = {
            argument.arg: type_name for argument in arguments if (type_name := _annotation_type_name(argument.annotation)) is not None
        }
        for variadic in (node.args.vararg, node.args.kwarg):
            if variadic is not None:
                self.local_names.add(variadic.arg)
                if _is_sink_protocol_annotation(variadic.annotation):
                    self.names.add(variadic.arg)
        self._aliases: list[tuple[str, str]] = []
        self._stores: dict[str, int] = {}
        self._constructors: dict[str, str] = {}
        parameter_names = set(self.local_names)
        for statement in node.body:
            self.visit(statement)
        while True:
            discovered = {target for target, source in self._aliases if source in self.names}
            if discovered <= self.names:
                break
            self.names.update(discovered)
        # Rebound parameters/locals do not retain an annotation-based exemption.
        defaulted = (
            {argument.arg for argument in (*node.args.posonlyargs, *node.args.args)[-len(node.args.defaults) :]}
            if node.args.defaults
            else set()
        )
        defaulted.update(
            argument.arg for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True) if default is not None
        )
        self.label_object_types = {
            name: value for name, value in self.object_types.items() if name not in self._stores and name not in defaulted
        }
        for target, constructor in self._constructors.items():
            if target not in parameter_names and self._stores[target] == 1 and constructor in label_writer_names:
                self.label_object_types[target] = constructor
        for _ in self._aliases:
            for target, source in self._aliases:
                if target not in parameter_names and self._stores[target] == 1 and source in self.label_object_types:
                    self.label_object_types[target] = self.label_object_types[source]

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        del node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        del node

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        del node

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Store):
            self.local_names.add(node.id)
            self._stores[node.id] = self._stores.get(node.id, 0) + 1

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name) and _is_sink_protocol_annotation(node.annotation):
            self.names.add(node.target.id)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        targets = [target.id for target in node.targets if isinstance(target, ast.Name)]
        if isinstance(node.value, ast.Name):
            self._aliases.extend((target, node.value.id) for target in targets)
        elif isinstance(node.value, ast.Call) and _cast_sink_protocol(node.value):
            self.names.update(targets)
        elif isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name):
            self._constructors.update((target, node.value.func.id) for target in targets)
        self.generic_visit(node)


def _is_bound_sink_receiver(
    receiver: ast.expr,
    *,
    sink_bindings: frozenset[str],
    object_types: dict[str, str],
    class_sink_attributes: dict[str, frozenset[str]],
) -> bool:
    if isinstance(receiver, ast.Name):
        return receiver.id in sink_bindings
    if isinstance(receiver, ast.Attribute) and isinstance(receiver.value, ast.Name):
        receiver_type = object_types.get(receiver.value.id)
        return receiver_type is not None and receiver.attr in class_sink_attributes.get(receiver_type, ())
    return isinstance(receiver, ast.Call) and _cast_sink_protocol(receiver)


def _is_precise_non_sink_write(
    call: ast.Call,
    *,
    os_module_names: frozenset[str],
    local_names: frozenset[str],
    object_types: dict[str, str],
    label_writer_names: frozenset[str],
) -> bool:
    """Exclude module APIs whose two-argument shape cannot dispatch a sink."""
    module_write = (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id in os_module_names
        and call.func.value.id not in local_names
    )
    label_write = (
        isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and object_types.get(call.func.value.id) in label_writer_names
        and len(call.args) == 2
        and not call.keywords
        and (
            (isinstance(call.args[0], ast.Constant) and type(call.args[0].value) is str)
            or (isinstance(call.args[0], ast.Name) and object_types.get(call.args[0].id) == "str")
        )
    )
    return module_write or label_write


def _activation_record_write(tree: ast.Module) -> ast.Call | None:
    """Resolve the restore owner's one record write with a keyword-only successor."""
    controls = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "_Control"]
    owners = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "RestoreOperation"]
    if len(controls) != 1 or len(owners) != 1:
        return None
    control, owner = controls[0], owners[0]
    if any(
        node.bases or node.keywords or [ast.unparse(d) for d in node.decorator_list] != ["dataclass(slots=True)"]
        for node in (control, owner)
    ):
        return None
    if any(
        (isinstance(node, ast.Attribute) and node.attr in {"_control", "write"} and isinstance(node.ctx, ast.Store))
        or (isinstance(node, ast.Name) and node.id == "setattr")
        for node in ast.walk(tree)
    ):
        return None
    writes = [node for node in control.body if isinstance(node, ast.FunctionDef) and node.name == "write"]
    if len(writes) != 1 or writes[0].decorator_list:
        return None
    if ast.unparse(writes[0].args) != "self, record: _Record, *, successor: ActivationTarget | None=None":
        return None
    if not any(isinstance(node, ast.AnnAssign) and ast.unparse(node) == "_control: _Control" for node in owner.body):
        return None
    calls = [
        statement.value
        for method in owner.body
        if isinstance(method, ast.FunctionDef) and method.name == "activate" and not method.decorator_list
        for statement in method.body
        if isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and ast.unparse(statement.value) == "self._control.write(active, successor=successor)"
    ]
    return calls[0] if len(calls) == 1 else None


class _LegacySinkPublicationVisitor(ast.NodeVisitor):
    def __init__(
        self,
        *,
        os_module_names: frozenset[str],
        class_sink_attributes: dict[str, frozenset[str]],
        label_writer_names: frozenset[str],
        activation_write: ast.Call | None,
    ) -> None:
        self.violations: list[tuple[int, int, str]] = []
        self._sink_binding_scopes: list[frozenset[str]] = [frozenset()]
        self._local_name_scopes: list[frozenset[str]] = [frozenset()]
        self._object_type_scopes: list[dict[str, str]] = [{}]
        self._label_type_scopes: list[dict[str, str]] = [{}]
        self._os_module_names = os_module_names
        self._class_sink_attributes = class_sink_attributes
        self._label_writer_names = label_writer_names
        self._activation_write = activation_write

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        bindings = _ScopeSinkBindings(node, self._label_writer_names)
        self._sink_binding_scopes.append(frozenset(bindings.names))
        self._local_name_scopes.append(self._local_name_scopes[-1] | frozenset(bindings.local_names))
        self._object_type_scopes.append(bindings.object_types)
        inherited_types = {name: value for name, value in self._label_type_scopes[-1].items() if name not in bindings.local_names}
        self._label_type_scopes.append({**inherited_types, **bindings.label_object_types})
        for statement in node.body:
            self.visit(statement)
        self._object_type_scopes.pop()
        self._label_type_scopes.pop()
        self._local_name_scopes.pop()
        self._sink_binding_scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"flush", "write"}:
            bound_sink = _is_bound_sink_receiver(
                node.func.value,
                sink_bindings=self._sink_binding_scopes[-1],
                object_types=self._object_type_scopes[-1],
                class_sink_attributes=self._class_sink_attributes,
            )
            # SinkProtocol.write has exactly the rows/context argument pair. Treat
            # that call shape as publication regardless of receiver spelling or
            # expression shape except for resolved non-sink APIs.
            # A typed sink receiver is also forbidden even
            # if a caller spells the arguments incorrectly or calls flush alone.
            legacy_write_shape = (
                node.func.attr == "write"
                and len(node.args) + len(node.keywords) == 2
                and node is not self._activation_write
                and not _is_precise_non_sink_write(
                    node,
                    os_module_names=self._os_module_names,
                    local_names=self._local_name_scopes[-1],
                    object_types=self._label_type_scopes[-1],
                    label_writer_names=self._label_writer_names,
                )
            )
            if bound_sink or legacy_write_shape:
                self.violations.append((node.lineno, node.col_offset, node.func.attr))
        self.generic_visit(node)


def _legacy_sink_publication_calls(source_path: Path) -> list[tuple[int, int, str]]:
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    os_module_names = frozenset(
        alias.asname or alias.name
        for statement in tree.body
        if isinstance(statement, ast.Import)
        for alias in statement.names
        if alias.name == "os"
    )
    class_sink_attributes = {
        statement.name: frozenset(
            member.target.id
            for member in statement.body
            if isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name) and _is_sink_protocol_annotation(member.annotation)
        )
        for statement in tree.body
        if isinstance(statement, ast.ClassDef)
    }
    visitor = _LegacySinkPublicationVisitor(
        os_module_names=os_module_names,
        class_sink_attributes=class_sink_attributes,
        label_writer_names=_label_writer_names(source_path, tree),
        activation_write=_activation_record_write(tree),
    )
    visitor.visit(tree)
    return visitor.violations


def test_legacy_publication_guard_detects_renamed_sink_receiver(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "src/elspeth/engine/new_publication_path.py"
    source_path.parent.mkdir(parents=True)
    source_path.write_text(
        """from elspeth.contracts import SinkProtocol

def publish(destination: SinkProtocol, rows: list[dict[str, object]], context: object) -> None:
    destination.write(rows, context)
    destination.flush()

def publish_through_attribute(runtime: object, rows: list[dict[str, object]], context: object) -> None:
    runtime.destination.write(rows=rows, ctx=context)

def shadow_module_name(os: object, rows: list[dict[str, object]], context: object) -> None:
    os.write(rows, context)

class Runtime:
    destination: SinkProtocol

def flush_through_attribute(runtime: Runtime) -> None:
    runtime.destination.flush()
""",
        encoding="utf-8",
    )

    assert _legacy_sink_publication_calls(source_path) == [
        (4, 4, "write"),
        (5, 4, "flush"),
        (8, 4, "write"),
        (11, 4, "write"),
        (17, 4, "flush"),
    ]


def test_legacy_publication_guard_excludes_unrelated_write_and_flush_apis(tmp_path: Path) -> None:
    source_path = tmp_path / "src/elspeth/core/unrelated_io.py"
    source_path.parent.mkdir(parents=True)
    source_path.write_text(
        """import os

def persist(stream: object, descriptor: int, payload: bytes) -> None:
    stream.write(payload)
    stream.flush()
    os.write(descriptor, payload)
""",
        encoding="utf-8",
    )

    assert _legacy_sink_publication_calls(source_path) == []


_LABEL_WRITER = """class Journal:
    def write(self, label: str, document: object) -> None:
        pass

"""


@pytest.mark.parametrize(
    "body",
    [
        "def persist(journal: Journal, label: str, document: object):\n    journal.write(label, document)\n",
        'def persist(document):\n    journal = Journal()\n    alias = journal\n    alias.write("label", document)\n',
        'def persist(journal: Journal, document):\n    def nested():\n        journal.write("label", document)\n    nested()\n',
    ],
)
def test_legacy_publication_guard_recognizes_declared_label_writer(tmp_path: Path, body: str) -> None:
    source_path = tmp_path / "writer.py"
    source_path.write_text(_LABEL_WRITER + body, encoding="utf-8")
    assert _legacy_sink_publication_calls(source_path) == []


@pytest.mark.parametrize(
    "body",
    [
        "def publish(journal: Journal, rows, context):\n    journal.write(rows, context)\n",
        'def publish(journal: Journal, sink, context):\n    journal = sink\n    journal.write("label", context)\n',
        'def publish(sink, context):\n    journal = Journal()\n    journal = sink\n    journal.write("label", context)\n',
        'def publish(Journal, context):\n    journal = Journal()\n    journal.write("label", context)\n',
        'def publish(journal: Journal, sink, context):\n    def nested(journal):\n        journal.write("label", context)\n    nested(sink)\n',
        "def publish(journal: Journal, label: str, rows, context):\n    label = rows\n    journal.write(label, context)\n",
        'def publish(sink, context):\n    journal = Journal()\n    alias = journal\n    alias = sink\n    alias.write("label", context)\n',
        'def publish(context, journal: Journal = external_sink):\n    journal.write("label", context)\n',
        'Journal = external_sink\ndef publish(context):\n    journal = Journal()\n    journal.write("label", context)\n',
        'class Journal:\n    def write(self, rows, ctx):\n        pass\ndef publish(journal: Journal, context):\n    journal.write("label", context)\n',
        'def publish(journal: Journal, sink, context):\n    journal.write = sink.write\n    journal.write("label", context)\n',
        'def publish(journal: Journal, sink, context):\n    setattr(journal, "write", sink.write)\n    journal.write("label", context)\n',
    ],
)
def test_legacy_publication_guard_refuses_unresolved_or_shadowed_label_writer(tmp_path: Path, body: str) -> None:
    source_path = tmp_path / "writer.py"
    source_path.write_text(_LABEL_WRITER + body, encoding="utf-8")
    assert [operation for _, _, operation in _legacy_sink_publication_calls(source_path)] == ["write"]


@pytest.mark.parametrize(
    "declaration",
    [
        _LABEL_WRITER,
        _LABEL_WRITER.replace("label: str", "rows: list"),
        _LABEL_WRITER.replace("class Journal:", "class Journal(SinkProtocol):"),
        "@external_decorator\n" + _LABEL_WRITER,
        "from foreign import str\n" + _LABEL_WRITER,
        _LABEL_WRITER.replace("label: str", "label: foreign.str"),
        _LABEL_WRITER + "    def __new__(cls):\n        return external_sink\n",
        _LABEL_WRITER + "    write = external_write\n",
        _LABEL_WRITER + "class Journal:\n    def write(self, rows, ctx):\n        pass\n",
        _LABEL_WRITER + "if condition:\n    class Journal:\n        def write(self, rows, ctx):\n            pass\n",
    ],
)
def test_legacy_publication_guard_checks_imported_declaration(tmp_path: Path, declaration: str) -> None:
    root = tmp_path / "src" / "elspeth"
    root.mkdir(parents=True)
    (root / "journal.py").write_text(declaration, encoding="utf-8")
    source_path = root / "driver.py"
    source_path.write_text(
        "from elspeth.journal import Journal as EvidenceWriter\n"
        'def persist(document):\n    writer = EvidenceWriter()\n    writer.write("label", document)\n',
        encoding="utf-8",
    )
    assert bool(_legacy_sink_publication_calls(source_path)) is (declaration != _LABEL_WRITER)


def test_legacy_publication_guard_keeps_outer_os_shadow(tmp_path: Path) -> None:
    source_path = tmp_path / "writer.py"
    source_path.write_text(
        "import os\ndef outer(os):\n    def nested(rows, context):\n        os.write(rows, context)\n",
        encoding="utf-8",
    )
    assert _legacy_sink_publication_calls(source_path) == [(4, 8, "write")]


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("active, successor=successor", "rows, context"),
        ("active, successor=successor", "rows=rows, ctx=context"),
        ("self._control.write(active,", "destination.write(active,"),
        ("_control: _Control\n", "_control: SinkProtocol\n"),
        ("record: _Record, *, successor:", "rows: list, *, successor:"),
        ("self._control.write(active,", "self._control = destination\n        self._control.write(active,"),
    ],
)
def test_legacy_publication_guard_requires_the_restore_record_api(tmp_path: Path, original: str, replacement: str) -> None:
    source = (_ROOT / "src/elspeth/core/payload_ledger/activation.py").read_text(encoding="utf-8")
    assert source.count(original) == 1
    path = tmp_path / "activation.py"
    path.write_text(source, encoding="utf-8")
    assert _legacy_sink_publication_calls(path) == []
    path.write_text(source.replace(original, replacement), encoding="utf-8")
    assert [operation for _, _, operation in _legacy_sink_publication_calls(path)] == ["write"]


def test_production_tree_has_no_legacy_write_or_flush_publication_boundary() -> None:
    violations = {
        str(source_path.relative_to(_ROOT)): calls
        for source_path in iter_gate_files(_ROOT / "src/elspeth")
        if (calls := _legacy_sink_publication_calls(source_path))
    }

    assert violations == {}


def test_result_derived_reconciliation_finalizes_exact_marker_partition() -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 2)
        sink = _ResultDerivedReconciledSink(_CumulativeTarget())

        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            _execution_request(run_id, sink_id, members),
            sink,
        )

        assert len(result.state_ids) == 1
        assert len(result.outcome_ids) == 1
        assert sink.commit_calls == 0
        assert sink.reconcile_calls == 1
    finally:
        db.close()


def test_replacing_successor_prepares_cumulative_predecessor_and_current_members() -> None:
    db = make_landscape_db()
    try:
        payload_store = MockPayloadStore()
        factory = make_factory(db, payload_store=payload_store)
        run_id, sink_id, members = _pipeline_members(factory, 2)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)

        SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            _execution_request(run_id, sink_id, members[:1]), sink
        )
        recovered_factory = make_factory(db, payload_store=payload_store)
        successor = SinkEffectCoordinator(
            factory=recovered_factory, worker_id="worker-b", coordination_token=leader_token_for(db, run_id)
        ).execute(_execution_request(run_id, sink_id, members[1:]), sink)

        assert successor.effect.stream_sequence == 1
        assert target.published_rows == [[{"ordinal": 0}], [{"ordinal": 0}, {"ordinal": 1}]]
    finally:
        db.close()


def test_repeated_snapshots_keep_each_route_of_a_mixed_write() -> None:
    with make_landscape_db() as db:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 3)
        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        sink = _CumulativeObservableSink(_CumulativeTarget())
        first = _execution_request(run_id, sink_id, members[:2])
        direct, routed = first.finalization_members
        coordinator.execute(replace(first, finalization_members=(direct, replace(routed, path=TerminalPath.GATE_ROUTED))), sink)
        successor = coordinator.execute(_execution_request(run_id, sink_id, members[2:]), sink)

        current = replace(members[2], terminal_path=TerminalPath.DEFAULT_FLOW)
        for _ in range(2):
            snapshot, _count = coordinator._target_snapshot_members(successor.effect, (current,), known_members={})
            assert [(member.token_id, member.terminal_path) for member in snapshot] == [
                (members[0].token_id, TerminalPath.DEFAULT_FLOW),
                (members[1].token_id, TerminalPath.GATE_ROUTED),
                (members[2].token_id, TerminalPath.DEFAULT_FLOW),
            ]


def test_a_stream_longer_than_256_effects_keeps_publishing() -> None:
    """A stream's length is not a fault: every resume and every late drain legally adds an effect.

    The predecessor walk used to refuse a chain of more than 256 effects, which
    stopped a valid run at its 258th write to one output.
    """
    count = 259
    db = make_landscape_db()
    try:
        payload_store = MockPayloadStore()
        factory = make_factory(db, payload_store=payload_store)
        run_id, sink_id, members = _pipeline_members(factory, count)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))

        results = [coordinator.execute(_execution_request(run_id, sink_id, members[index : index + 1]), sink) for index in range(count)]

        assert [result.effect.stream_sequence for result in results] == list(range(count))
        assert all(result.effect.state is SinkEffectState.FINALIZED for result in results)
        assert sink.commit_calls == count
        assert target.published_rows[-1] == [{"ordinal": ordinal} for ordinal in range(count)]
    finally:
        db.close()


def test_a_cyclic_predecessor_chain_is_refused_before_sink_io() -> None:
    """The walk refuses a real cycle; it does not count effects."""
    db = make_landscape_db()
    try:
        payload_store = MockPayloadStore()
        factory = make_factory(db, payload_store=payload_store)
        run_id, sink_id, members = _pipeline_members(factory, 4)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        finalized = [coordinator.execute(_execution_request(run_id, sink_id, members[index : index + 1]), sink) for index in range(3)]
        # Corrupt the stored chain: the second effect now names the third as
        # its predecessor, so a walk back from the stream's tail never ends.
        with db.engine.begin() as connection:
            connection.execute(
                update(sink_effects_table)
                .where(sink_effects_table.c.effect_id == finalized[1].effect.effect_id)
                .values(predecessor_effect_id=finalized[2].effect.effect_id)
            )

        with pytest.raises(LandscapeRecordError, match="predecessor chain is cyclic"):
            coordinator.execute(_execution_request(run_id, sink_id, members[3:]), sink)

        assert sink.commit_calls == 3
        assert len(target.published_rows) == 3
    finally:
        db.close()


@pytest.mark.parametrize("walk", ["wait", "snapshot", "descriptor"])
def test_every_predecessor_walk_ends_at_a_repeated_effect(monkeypatch: pytest.MonkeyPatch, walk: str) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, 3)
        sink = _CumulativeObservableSink(_CumulativeTarget())
        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        finalized = [coordinator.execute(_execution_request(run_id, sink_id, members[index : index + 1]), sink) for index in range(3)]
        with db.engine.begin() as connection:
            connection.execute(
                update(sink_effects_table)
                .where(sink_effects_table.c.effect_id == finalized[1].effect.effect_id)
                .values(predecessor_effect_id=finalized[2].effect.effect_id)
            )
        effects = coordinator._effects
        read = effects.get_effect
        reads = 0

        def counted(effect_id: str) -> SinkEffect | None:
            nonlocal reads
            reads += 1
            assert reads < 20, "the walk does not end"
            return read(effect_id)

        monkeypatch.setattr(effects, "get_effect", counted)
        last = read(finalized[2].effect.effect_id)
        assert last is not None

        with pytest.raises(LandscapeRecordError, match="predecessor chain is cyclic"):
            if walk == "wait":
                coordinator._wait_until_predecessor_finalized(
                    effect_id=last.effect_id, deadline=None, original_error=SinkEffectPredecessorPending("not the cause")
                )
            elif walk == "snapshot":
                coordinator._target_snapshot_members(last, (), known_members={})
            else:
                # This walk ends at the last effect that wrote to its target, so none of them did.
                plan = replace(
                    coordinator._load_plan(last),
                    descriptor_mode=SinkEffectDescriptorMode.NO_PUBLICATION,
                    safe_evidence={"publication_kind": "virtual"},
                )
                with db.engine.begin() as connection:
                    connection.execute(update(artifacts_table).values(publication_performed=False, publication_evidence_kind="virtual"))
                    connection.execute(update(sink_effects_table).values(plan_json=_plan_json(plan)))
                coordinator._predecessor_descriptor(last)
    finally:
        db.close()


def test_a_predecessor_member_carrying_an_integral_double_beyond_2_53_is_hydrated_as_that_double() -> None:
    """The successor re-reads its predecessor's members from canonical text (review-codexfix-handoffs-r1 F1).

    RFC 8785 stores 1e17 as ``100000000000000000``; a plain ``json.loads``
    re-read it as an int beyond ±(2**53-1), which the member freeze refuses,
    so every later flush of a replacing sink failed on a row it had already
    published. The canonical reader returns the double that was stored.
    """
    db = make_landscape_db()
    try:
        payload_store = MockPayloadStore()
        factory = make_factory(db, payload_store=payload_store)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source_id = register_test_node(factory.data_flow, run.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        sink_id = register_test_node(factory.data_flow, run.run_id, "sink", node_type=NodeType.SINK, plugin_name="sink")
        candidates: list[SinkEffectMemberCandidate] = []
        for ordinal in range(2):
            payload = {"ordinal": ordinal, "big": 1e17, "nested": [-9.99e20]}
            _row, token = factory.data_flow.create_row_with_token(
                source_node_id=source_id,
                row_index=ordinal,
                data=payload,
                source_row_index=ordinal,
                ingest_sequence=ordinal,
                coordination_token=leader_coordination_token(factory, run.run_id),
            )
            factory.execution.begin_node_state(
                token_id=token.token_id,
                node_id=sink_id,
                step_index=0,
                input_data=payload,
                member_token=leader_coordination_token(factory, run.run_id).membership,
            )
            candidates.append(SinkEffectMemberCandidate(token_id=token.token_id, row=payload))
        members = resolve_sink_effect_members(factory, candidates)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)

        SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run.run_id)).execute(
            _execution_request(run.run_id, sink_id, members[:1]), sink
        )
        successor = SinkEffectCoordinator(
            factory=make_factory(db, payload_store=payload_store), worker_id="worker-b", coordination_token=leader_token_for(db, run.run_id)
        ).execute(_execution_request(run.run_id, sink_id, members[1:]), sink)

        assert successor.effect.stream_sequence == 1
        hydrated = target.published_rows[1][0]
        assert hydrated == {"ordinal": 0, "big": 1e17, "nested": [-9.99e20]}
        assert type(hydrated["big"]) is float
    finally:
        db.close()


def test_a_precomputed_descriptor_carrying_a_double_beyond_2_53_finalizes_against_its_durable_plan() -> None:
    """Finalization re-reads the durable plan from canonical text (review-codexfix-handoffs-r2).

    The plan's expected descriptor is stored with ``canonical_json`` and read
    back at finalization to compare with the descriptor the commit returned.
    RFC 8785 stores 2**60 as ``1152921504606847000``; a plain ``json.loads``
    read that as an int that is not the double, so the comparison refused a
    descriptor identical to the one planned. The canonical reader returns the
    double, and the effect finalizes.
    """

    class _MetricDescriptorSink(_CumulativeObservableSink):
        def prepare_effect(self, request: SinkEffectPrepareRequest, ctx: RestrictedSinkEffectContext) -> SinkEffectPlan:
            plan = super().prepare_effect(request, ctx)
            assert plan.expected_descriptor is not None
            descriptor = replace(plan.expected_descriptor, metadata={"mean": float(2**60)})
            return replace(plan, expected_descriptor=descriptor)

    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source_id = register_test_node(factory.data_flow, run.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        sink_id = register_test_node(factory.data_flow, run.run_id, "sink", node_type=NodeType.SINK, plugin_name="sink")
        payload = {"ordinal": 0}
        _row, token = factory.data_flow.create_row_with_token(
            source_node_id=source_id,
            row_index=0,
            data=payload,
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )
        factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id=sink_id,
            step_index=0,
            input_data=payload,
            member_token=leader_coordination_token(factory, run.run_id).membership,
        )
        members = resolve_sink_effect_members(factory, [SinkEffectMemberCandidate(token_id=token.token_id, row=payload)])
        target = _CumulativeTarget()

        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run.run_id)).execute(
            _execution_request(run.run_id, sink_id, members), _MetricDescriptorSink(target)
        )

        assert result.effect.state.value == "finalized"
        assert target.descriptor is not None
        assert target.descriptor.metadata == {"mean": float(2**60)}
    finally:
        db.close()


def test_csv_reads_a_completed_group_once_and_reloads_after_reopen(tmp_path: Path) -> None:
    with make_landscape_db() as db:
        store = MockPayloadStore()
        factory = make_factory(db, payload_store=store)
        run_id, sink_id, members = _pipeline_members(factory, 4)
        target = tmp_path / "out.csv"
        config = {"path": str(target), "schema": {"mode": "observed"}}

        def publish(owner: RecorderFactory, index: int) -> None:
            coordinator = SinkEffectCoordinator(factory=owner, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
            coordinator.execute(_execution_request(run_id, sink_id, members[index : index + 1]), CSVSink(config))

        with patch.object(factory.query, "get_token_outcomes_for_tokens", wraps=factory.query.get_token_outcomes_for_tokens) as reads:
            for index in range(3):
                publish(factory, index)
            assert [call.args[1] for call in reads.call_args_list] == [(member.token_id,) for member in members[:2]]
        reopened = make_factory(db, payload_store=store)
        with patch.object(reopened.query, "get_token_outcomes_for_tokens", wraps=reopened.query.get_token_outcomes_for_tokens) as reads:
            publish(reopened, 3)
            assert [call.args[1] for call in reads.call_args_list] == [(member.token_id,) for member in members[:3]]
        assert target.read_text() == "ordinal\n0\n1\n2\n3\n"


def test_append_mode_successor_preserves_pre_run_baseline(tmp_path: Path) -> None:
    db = make_landscape_db()
    try:
        payload_store = MockPayloadStore()
        factory = make_factory(db, payload_store=payload_store)
        run_id, sink_id, members = _pipeline_members(factory, 2)
        target = tmp_path / "append.csv"
        target.write_text("ordinal\n99\n")
        config = {
            "path": str(target),
            "schema": {"mode": "observed"},
            "mode": "append",
            "collision_policy": "append_or_create",
        }

        SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            _execution_request(run_id, sink_id, members[:1]), CSVSink(config)
        )
        assert target.read_text() == "ordinal\n99\n0\n"

        successor_factory = make_factory(db, payload_store=payload_store)
        SinkEffectCoordinator(factory=successor_factory, worker_id="worker-b", coordination_token=leader_token_for(db, run_id)).execute(
            _execution_request(run_id, sink_id, members[1:]), CSVSink(config)
        )
        assert target.read_text() == "ordinal\n99\n0\n1\n"
    finally:
        db.close()


def test_predecessor_snapshot_excludes_diverted_members() -> None:
    """Cumulative successors must not replay members the predecessor diverted
    away from the target (elspeth-0278416cc5)."""
    db = make_landscape_db()
    try:
        payload_store = MockPayloadStore()
        factory = make_factory(db, payload_store=payload_store)
        run_id, sink_id, members = _pipeline_members(factory, 3)
        # Predecessor accepts ordinal 0 and diverts ordinal 1.
        first_sink = _ResultDerivedReconciledSink(_CumulativeTarget())
        SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            _execution_request(run_id, sink_id, members[:2]),
            first_sink,
        )

        target = _CumulativeTarget()
        successor_sink = _CumulativeObservableSink(target)
        successor_factory = make_factory(db, payload_store=payload_store)
        SinkEffectCoordinator(factory=successor_factory, worker_id="worker-b", coordination_token=leader_token_for(db, run_id)).execute(
            _execution_request(run_id, sink_id, members[2:]),
            successor_sink,
        )

        # The diverted row {"ordinal": 1} never reached the target, so the
        # cumulative successor must publish only the accepted predecessor
        # member plus its own current member.
        assert target.published_rows == [[{"ordinal": 0}, {"ordinal": 2}]]
    finally:
        db.close()


def _document_pipeline_members(
    factory: RecorderFactory,
    values: tuple[str, ...],
) -> tuple[str, str, tuple[SinkEffectMember, ...]]:
    """`_pipeline_members`, but rows carry a document field so a real
    DocumentSink can be driven through the coordinator."""
    run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
    source_id = register_test_node(factory.data_flow, run.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
    sink_id = register_test_node(factory.data_flow, run.run_id, "sink", node_type=NodeType.SINK, plugin_name="sink")
    candidates: list[SinkEffectMemberCandidate] = []
    for ordinal, value in enumerate(values):
        payload = {"announcement_text": value}
        _row, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source_id,
            row_index=ordinal,
            data=payload,
            source_row_index=ordinal,
            ingest_sequence=ordinal,
        )
        factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id=sink_id,
            member_token=leader_coordination_token(factory, run.run_id).membership,
            step_index=0,
            input_data=payload,
        )
        candidates.append(SinkEffectMemberCandidate(token_id=token.token_id, row=payload))
    return run.run_id, sink_id, resolve_sink_effect_members(factory, candidates)


def test_document_one_value_rule_refuses_across_sink_instances(tmp_path: Path) -> None:
    """A FRESH sink instance must still see the whole run's delivery (elspeth-694f771c69).

    Instance A's two rows both divert under the one-value rule, so they are
    durably recorded but deliberately dropped from the cumulative snapshot —
    and absent from anything instance B holds in memory. Every count B can
    see locally reads one, yet the run truly delivered three rows to this
    output, so publishing a lone-row document would report success while
    silently discarding two-thirds of the delivery. The delivery count must
    be a durable fact of the target's effect stream, not of the instance.
    """
    db = make_landscape_db()
    try:
        payload_store = MockPayloadStore()
        factory = make_factory(db, payload_store=payload_store)
        run_id, sink_id, members = _document_pipeline_members(factory, ("alpha", "beta", "gamma"))
        target = tmp_path / "announcement.txt"
        config = {
            "path": str(target),
            "field": "announcement_text",
            "schema": {"mode": "observed"},
        }

        instance_a = inject_write_failure(DocumentSink(config))
        first = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            _execution_request(run_id, sink_id, members[:2]), instance_a
        )
        first_durable = factory.execution.sink_effects.get_members(first.effect.effect_id)
        assert [member.prepared_disposition for member in first_durable] == ["diverted", "diverted"]
        assert not target.exists()

        instance_b = inject_write_failure(DocumentSink(config))
        successor_factory = make_factory(db, payload_store=payload_store)
        second = SinkEffectCoordinator(
            factory=successor_factory, worker_id="worker-b", coordination_token=leader_token_for(db, run_id)
        ).execute(_execution_request(run_id, sink_id, members[2:]), instance_b)

        second_durable = successor_factory.execution.sink_effects.get_members(second.effect.effect_id)
        assert [member.prepared_disposition for member in second_durable] == ["diverted"]
        assert not target.exists(), "a run that delivered three rows must never publish a lone-row document"
    finally:
        db.close()


def test_mixed_overlap_recovers_open_effect_and_executes_new_partition() -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 4)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))

        first = coordinator.execute(_execution_request(run_id, sink_id, members[:1]), sink)
        opened = factory.execution.sink_effects.reserve(
            _pipeline_request(run_id, sink_id, members[1:3], replacing_target=True),
            coordination_token=leader_coordination_token(factory, run_id),
        ).new_effect
        assert opened is not None and opened.predecessor_effect_id == first.effect.effect_id

        result = coordinator.execute(_execution_request(run_id, sink_id, members), sink)

        assert result.effect.stream_sequence == 2
        assert target.published_rows == [
            [{"ordinal": 0}],
            [{"ordinal": 0}, {"ordinal": 1}, {"ordinal": 2}],
            [{"ordinal": 0}, {"ordinal": 1}, {"ordinal": 2}, {"ordinal": 3}],
        ]
    finally:
        db.close()


def test_second_preparer_refuses_while_preparation_claim_is_live() -> None:
    """A rival worker must never run side-effecting preparation while another
    worker's durable preparation claim is live (elspeth-3f87c0c055)."""
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        target = _CumulativeTarget()
        request = _execution_request(run_id, sink_id, members)
        rival_factory = make_factory(db)
        rival_sink = _CumulativeObservableSink(target)

        class _RacingSink(_CumulativeObservableSink):
            def prepare_effect(
                self,
                inner_request: SinkEffectPrepareRequest,
                ctx: RestrictedSinkEffectContext,
            ) -> SinkEffectPlan:
                if self.prepare_calls == 0:
                    # Simulate a concurrent worker arriving mid-preparation:
                    # it must refuse before invoking any adapter method.
                    with pytest.raises(SinkEffectLeaseHeld, match="preparation"):
                        SinkEffectCoordinator(
                            factory=rival_factory, worker_id="worker-b", coordination_token=leader_token_for(db, run_id)
                        ).execute(request, rival_sink)
                return super().prepare_effect(inner_request, ctx)

        sink = _RacingSink(target)
        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            request, sink
        )

        assert result.effect.state.value == "finalized"
        assert sink.prepare_calls == 1
        # The rival never mutated staging: no inspect, prepare, or commit calls.
        assert (rival_sink.inspect_calls, rival_sink.prepare_calls, rival_sink.commit_calls) == (0, 0, 0)
        assert target.published_rows == [[{"ordinal": 0}]]
    finally:
        db.close()


@pytest.mark.parametrize(
    ("missing_container", "missing_key"),
    [
        ("plan", "expected_descriptor"),
        ("descriptor", "metadata"),
    ],
)
def test_load_plan_rejects_missing_required_durable_fields(
    missing_container: str,
    missing_key: str,
) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)

        def fail_before_effect(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                fault_hook=fail_before_effect,
                coordination_token=leader_token_for(db, run_id),
            ).execute(
                _execution_request(run_id, sink_id, members),
                _CumulativeObservableSink(_CumulativeTarget()),
            )

        effects = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert len(effects) == 1
        assert effects[0].plan_json is not None
        payload = json.loads(effects[0].plan_json)
        assert type(payload) is dict
        if missing_container == "plan":
            del payload[missing_key]
        else:
            descriptor = payload["expected_descriptor"]
            assert type(descriptor) is dict
            del descriptor[missing_key]

        malformed = replace(effects[0], plan_json=json.dumps(payload))
        with pytest.raises(LandscapeRecordError, match="durable plan is incomplete or divergent") as exc_info:
            SinkEffectCoordinator._load_plan(malformed)

        assert isinstance(exc_info.value.__cause__, KeyError)
        assert exc_info.value.__cause__.args == (missing_key,)
    finally:
        db.close()


def test_preparation_claim_stays_live_while_adapter_installs_local_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow preparer must keep its claim while adapter I/O is in progress."""
    db = make_landscape_db()
    release_install = threading.Event()
    install_entered = threading.Event()
    rival_errors: list[BaseException] = []
    stale_errors: list[BaseException] = []
    # One database second is the resolution of the clock the claim is decided
    # against (ADR-047, whole-second SQLite time): a shorter TTL lapses at
    # every second boundary between two heartbeats, which is a clock
    # artefact, not the slow preparer losing its claim.
    lease_ttl = timedelta(seconds=1)
    target = tmp_path / "out.csv"
    sink_config = {"path": str(target), "schema": {"mode": "observed"}}
    original_replace = local_effects.os.replace

    def block_stale_install(source: str | Path, destination: str | Path) -> None:
        if threading.current_thread().name == "stale-preparer" and str(destination).endswith(".stage"):
            install_entered.set()
            if not release_install.wait(timeout=5):
                raise AssertionError("timed out waiting to release stale stage installation")
        original_replace(source, destination)

    def fail_before_effect(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            raise SinkEffectInjectedFault(seam)

    monkeypatch.setattr(local_effects.os, "replace", block_stale_install)
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        request = _execution_request(run_id, sink_id, members)

        def run_stale_preparer() -> None:
            try:
                SinkEffectCoordinator(
                    factory=factory,
                    worker_id="worker-a",
                    lease_ttl=lease_ttl,
                    fault_hook=fail_before_effect,
                    coordination_token=leader_token_for(db, run_id),
                ).execute(request, CSVSink(sink_config))
            except BaseException as exc:
                stale_errors.append(exc)

        stale_thread = threading.Thread(target=run_stale_preparer, name="stale-preparer")
        stale_thread.start()
        assert install_entered.wait(timeout=5), "stale preparer never reached stage installation"

        # Stay blocked for multiple original lease windows. A preparation
        # heartbeat must keep worker B out before it invokes adapter I/O.
        threading.Event().wait(lease_ttl.total_seconds() * 3)
        try:
            SinkEffectCoordinator(
                factory=make_factory(db),
                worker_id="worker-b",
                lease_ttl=timedelta(seconds=1),
                fault_hook=fail_before_effect,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, CSVSink(sink_config))
        except BaseException as exc:
            rival_errors.append(exc)

        release_install.set()
        stale_thread.join(timeout=5)
        assert not stale_thread.is_alive(), "stale preparer thread wedged"

        effects = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert len(effects) == 1
        plan = SinkEffectCoordinator._load_plan(effects[0])
        staging = Path(str(plan.safe_evidence["staging_path"]))
        assert local_effects._snapshot(staging).file_id == plan.safe_evidence["staged_file_id"], (
            "durable plan points at staging inode replaced by stale preparer"
        )
        assert len(rival_errors) == 1
        assert isinstance(rival_errors[0], SinkEffectLeaseHeld)
        assert len(stale_errors) == 1
        assert isinstance(stale_errors[0], SinkEffectInjectedFault)
    finally:
        release_install.set()
        db.close()


def test_mixed_overlap_waits_for_live_open_partition_before_executing_new() -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 2)
        sink = _CumulativeObservableSink(_CumulativeTarget())

        def fail_before_effect(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                fault_hook=fail_before_effect,
                coordination_token=leader_token_for(db, run_id),
            ).execute(_execution_request(run_id, sink_id, members[:1]), sink)
        calls_before_wait = (sink.inspect_calls, sink.prepare_calls, sink.reconcile_calls, sink.commit_calls)

        with pytest.raises(SinkEffectLeaseHeld, match="live lease"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-b", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members), sink
            )

        assert (sink.inspect_calls, sink.prepare_calls, sink.reconcile_calls, sink.commit_calls) == calls_before_wait
        reserved_new = factory.execution.sink_effects.reserve(
            _pipeline_request(run_id, sink_id, members, replacing_target=True),
            coordination_token=leader_coordination_token(factory, run_id),
        ).open_effect_ids
        assert len(reserved_new) == 2
    finally:
        db.close()


@pytest.mark.parametrize("terminal_status", (NodeStateStatus.COMPLETED, NodeStateStatus.FAILED))
def test_non_open_latest_state_refuses_before_sink_io(terminal_status: NodeStateStatus) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        with db.engine.begin() as conn:
            conn.execute(
                update(node_states_table)
                .where(
                    node_states_table.c.run_id == run_id,
                    node_states_table.c.node_id == sink_id,
                    node_states_table.c.token_id == members[0].token_id,
                )
                .values(status=terminal_status.value)
            )
        sink = _CumulativeObservableSink(_CumulativeTarget())

        with pytest.raises(ValueError, match="latest sink-node state must be open"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                _execution_request(run_id, sink_id, members),
                sink,
            )

        assert (sink.inspect_calls, sink.prepare_calls, sink.reconcile_calls, sink.commit_calls) == (0, 0, 0, 0)
    finally:
        db.close()


def test_retry_inspects_again_after_preparation_fails_before_delivery() -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        target = _CumulativeTarget()
        sink = _PrepareFailsOnceSink(target)
        request = _execution_request(run_id, sink_id, members)

        with pytest.raises(RuntimeError, match="prepare failure"):
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                request, sink
            )
        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            request, sink
        )

        assert result.effect.state.value == "finalized"
        assert sink.inspect_calls == 2
        assert sink.prepare_calls == 2
        assert sink.commit_calls == 1
    finally:
        db.close()


@pytest.mark.parametrize("member", [False, True])
@pytest.mark.parametrize("path", ["same", "takeover", "resume", "cutoff"])
def test_retry_reads_history_before_sending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: bool, path: str) -> None:
    class MemberSink(_CumulativeObservableSink, MemberSinkEffectCapability):
        def reconcile_member_effect(self, plan, member, effect_input, ctx):
            return self.reconcile_effect(plan, ctx)

        def commit_member_effect(self, plan, member, effect_input, ctx):
            return self.commit_effect(plan, ctx)

    def stop(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            raise SinkEffectInjectedFault(seam)

    url = f"sqlite:///{tmp_path / 'audit.db'}"
    db = LandscapeDB.from_url(url)
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        request = _execution_request(run_id, sink_id, members)
        token = leader_token_for(db, run_id)
        sink = (MemberSink if member else _CumulativeObservableSink)(_CumulativeTarget())
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(factory=factory, worker_id="a", fault_hook=stop, coordination_token=token).execute(request, sink)
        repo = factory.execution.sink_effects
        (effect,) = repo.get_open_pipeline_effects(run_id)
        check, commit = repo.get_attempts(effect.effect_id)[-2:]
        assert commit.state is SinkEffectAttemptState.INTENT and commit.action is SinkEffectAttemptAction.COMMIT
        assert commit.member_ordinal == (0 if member else None)
        if path == "cutoff":
            repo.mark_response_lost(commit.attempt_id, coordination_token=token)
            monkeypatch.setattr(sink_effect_lifecycle, "now", lambda: commit.started_at - timedelta(days=1))
        later = repo.begin_attempt(
            SinkEffectAttemptRequest(
                effect.effect_id, check.member_ordinal, check.generation, check.action, CallType.FILESYSTEM, check.request_hash
            ),
            coordination_token=token,
        )
        assert later.attempt_ordinal > commit.attempt_ordinal
        if path == "cutoff":
            descriptor = decode_sink_effect_plan(effect.plan_json).expected_descriptor
            _return(factory, effect, later, SinkEffectReconcileResult.applied(descriptor, evidence={}))
            result = SinkEffectCoordinator(factory=factory, worker_id="a", coordination_token=token).execute(request, sink)
            assert result.effect.state is SinkEffectState.FINALIZED
        else:
            with db.write_connection() as conn:
                conn.execute(
                    update(sink_effect_attempts_table)
                    .where(sink_effect_attempts_table.c.attempt_id == commit.attempt_id)
                    .values(request_hash="0" * 64)
                )
            if path != "same":
                expire_sink_effect_lease(db.engine, effect.effect_id)
            if path == "resume":
                db.close()
                db = LandscapeDB.from_url(url)
                factory = make_factory(db)
            retry = SinkEffectCoordinator(factory=factory, worker_id="a" if path == "same" else "b", coordination_token=token)
            repo = factory.execution.sink_effects
            with patch.object(repo, "mark_response_lost", wraps=repo.mark_response_lost) as close_attempt:
                with pytest.raises(LandscapeRecordError, match="request or ordinal"):
                    (retry.execute_with_lease_wait if path == "resume" else retry.execute)(request, sink)
                close_attempt.assert_not_called()
        assert (sink.reconcile_calls, sink.commit_calls) == (1, 0)
    finally:
        db.close()


def test_same_generation_retry_closes_abandoned_commit_intent_before_new_call() -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        request = _execution_request(run_id, sink_id, members)

        def fail_before_effect(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                fault_hook=fail_before_effect,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)
        SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(request, sink)

        with db.read_only_connection() as conn:
            commits = conn.execute(
                sink_effect_attempts_table.select()
                .where(sink_effect_attempts_table.c.action == "commit")
                .order_by(sink_effect_attempts_table.c.effect_id, sink_effect_attempts_table.c.attempt_ordinal)
            ).fetchall()
        # Generation 1 is consumed by the preparation claim; the execution
        # lease (and thus both commit attempts) run at generation 2.
        assert [(row.generation, row.state) for row in commits] == [(2, "response_lost"), (2, "returned")]
        assert target.published_rows == [[{"ordinal": 0}]]
    finally:
        db.close()


def test_precomputed_response_loss_reconciles_with_durable_diversion_partition() -> None:
    """A remote write is finalized once from its prepared partition after response loss."""
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 2)
        target = _CumulativeTarget()
        sink = _PrecomputedDivertingSink(target)
        request = _execution_request(run_id, sink_id, members)

        def lose_response_after_publication(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                fault_hook=lose_response_after_publication,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)

        result = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
            request, sink
        )

        assert result.effect.state.value == "finalized"
        assert len(result.state_ids) == 1
        assert len(result.outcome_ids) == 1
        assert sink.commit_calls == 1
        assert sink.reconcile_calls == 2
        assert target.published_rows == [[{"ordinal": 0}]]
    finally:
        db.close()


def test_takeover_closes_stale_abandoned_intent_before_new_generation_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        request = _execution_request(run_id, sink_id, members)
        clock = MockClock(start=datetime.now(UTC).timestamp())
        lease_ttl = timedelta(seconds=2)
        monkeypatch.setattr(sink_effect_lifecycle, "now", clock.now_utc)

        def fail_before_effect(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                lease_ttl=lease_ttl,
                fault_hook=fail_before_effect,
                clock=clock,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)
        clock.advance(lease_ttl.total_seconds() + 1)
        # The abandoned lease lapses on the Landscape database clock (ADR-047),
        # which the mock clock cannot move.
        (abandoned,) = factory.execution.sink_effects.get_effects_for_run(run_id)
        expire_sink_effect_lease(db.engine, abandoned.effect_id)
        SinkEffectCoordinator(factory=factory, worker_id="worker-b", clock=clock, coordination_token=leader_token_for(db, run_id)).execute(
            request, sink
        )

        with db.read_only_connection() as conn:
            commits = conn.execute(
                sink_effect_attempts_table.select()
                .where(sink_effect_attempts_table.c.action == "commit")
                .order_by(sink_effect_attempts_table.c.generation)
            ).fetchall()
        # Generation 1 is the preparation claim, 2 the abandoned execution
        # lease, 3 the takeover under which the retry returns.
        assert [(row.generation, row.state) for row in commits] == [(2, "response_lost"), (3, "returned")]
        assert target.published_rows == [[{"ordinal": 0}]]
    finally:
        db.close()


@pytest.mark.parametrize("takeover", (False, True))
def test_retry_consumes_returned_commit_without_another_reconcile(
    takeover: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        request = _execution_request(run_id, sink_id, members)
        clock = MockClock(start=datetime.now(UTC).timestamp())
        takeover_ttl = timedelta(seconds=2)
        monkeypatch.setattr(sink_effect_lifecycle, "now", clock.now_utc)

        def fail_after_return(seam: SinkEffectExecutionSeam) -> None:
            if seam is SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                lease_ttl=takeover_ttl if takeover else timedelta(seconds=30),
                fault_hook=fail_after_return,
                clock=clock,
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)
        if takeover:
            clock.advance(takeover_ttl.total_seconds() + 1)
            (abandoned,) = factory.execution.sink_effects.get_effects_for_run(run_id)
            expire_sink_effect_lease(db.engine, abandoned.effect_id)
        SinkEffectCoordinator(
            factory=factory,
            worker_id="worker-b" if takeover else "worker-a",
            clock=clock,
            coordination_token=leader_token_for(db, run_id),
        ).execute(request, sink)

        assert sink.commit_calls == 1
        assert sink.reconcile_calls == 1
        assert target.published_rows == [[{"ordinal": 0}]]
    finally:
        db.close()


@pytest.mark.parametrize("takeover", (False, True))
def test_a_retry_looks_again_when_the_earlier_look_found_nothing_applied(takeover: bool) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        request = _execution_request(run_id, sink_id, members)
        reserved = factory.execution.sink_effects.reserve(
            request.reservation, coordination_token=leader_coordination_token(factory, run_id)
        ).new_effect
        assert reserved is not None
        inspection = SinkEffectInspection(
            mode=SinkEffectInspectionMode.NO_INSPECTION_REQUIRED,
            reference="no-inspection-required:v1",
            evidence={},
        )
        plan = sink.prepare_effect(
            SinkEffectPrepareRequest(
                effect_id=reserved.effect_id,
                effect_input=request.effect_input,  # type: ignore[arg-type]
                inspection=inspection,
            ),
            RestrictedSinkEffectContext(
                run_id=run_id,
                run_started_at=factory.run_lifecycle.get_run(run_id).started_at,  # type: ignore[union-attr]
                operation_id=next(
                    operation.operation_id
                    for operation in factory.execution.get_operations_for_run(run_id)
                    if operation.sink_effect_id == reserved.effect_id
                ),
                sink_node_id=sink_id,
            ),
        )
        claim = factory.execution.sink_effects.claim_preparation(
            reserved.effect_id,
            owner="worker-a",
            ttl=timedelta(seconds=30),
            coordination_token=leader_coordination_token(factory, run_id),
        )
        factory.execution.sink_effects.complete_plan(
            reserved.effect_id, plan, claim=claim, coordination_token=leader_coordination_token(factory, run_id)
        )
        lease = factory.execution.sink_effects.acquire_lease(
            reserved.effect_id,
            owner="worker-a",
            ttl=timedelta(seconds=30),
            coordination_token=leader_coordination_token(factory, run_id),
        )
        reconciliation = SinkEffectReconcileResult.not_applied(evidence={"target": "not_applied"})
        attempt = factory.execution.sink_effects.begin_attempt(
            SinkEffectAttemptRequest(
                effect_id=reserved.effect_id,
                member_ordinal=None,
                generation=lease.generation,
                action=SinkEffectAttemptAction.RECONCILE,
                call_kind=CallType.FILESYSTEM,
                request_hash=SinkEffectCoordinator._reconcile_request_hash(plan),
            ),
            coordination_token=leader_coordination_token(factory, run_id),
        )
        factory.execution.sink_effects.record_attempt_result(
            SinkEffectAttemptResult(
                attempt_id=attempt.attempt_id,
                evidence=encode_sink_effect_returned_result(reconciliation),
                latency_ms=0.0,
                member_scoped=False,
            ),
            coordination_token=leader_coordination_token(factory, run_id),
        )
        if takeover:
            # worker-a's lease lapses on the Landscape database clock (ADR-047).
            expire_sink_effect_lease(db.engine, reserved.effect_id)

        SinkEffectCoordinator(
            factory=factory,
            worker_id="worker-b" if takeover else "worker-a",
            coordination_token=leader_token_for(db, run_id),
        ).execute(request, sink)

        # Only "applied" stays true. The target can have changed since any other answer.
        assert sink.reconcile_calls == 1
        attempts = [
            row
            for row in factory.execution.sink_effects.get_attempts(reserved.effect_id)
            if row.action in (SinkEffectAttemptAction.RECONCILE, SinkEffectAttemptAction.COMMIT)
        ]
        assert [(row.action, row.state) for row in attempts] == [
            (SinkEffectAttemptAction.RECONCILE, SinkEffectAttemptState.RETURNED),
            (SinkEffectAttemptAction.RECONCILE, SinkEffectAttemptState.RETURNED),
            (SinkEffectAttemptAction.COMMIT, SinkEffectAttemptState.RETURNED),
        ]
        assert attempts[0].attempt_id == attempt.attempt_id
        assert sink.commit_calls == 1
        assert target.published_rows == [[{"ordinal": 0}]]
    finally:
        db.close()


@pytest.mark.parametrize("seam", list(SinkEffectExecutionSeam))
def test_fresh_executor_retry_publishes_once(seam: SinkEffectExecutionSeam) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        identity = compute_pipeline_effect_identity(
            run_id=run_id,
            sink_node_id=sink_id,
            role=_pipeline_request(run_id, sink_id, members).role,
            sink_config={"name": "duplicate-observable"},
            target_config={"path": "duplicate-observable.jsonl"},
            members=members,
        )
        # Reservation and input identity are independently constructed from the
        # same public configuration, so the coordinator must exact-check them.
        reservation = _pipeline_request(run_id, sink_id, identity.members)
        effect_input = SinkEffectPipelineMembersInput(
            members=identity.members,
            target_snapshot_members=identity.members,
            target_delivered_member_count=len(identity.members),
        )
        request = SinkEffectExecutionRequest(
            reservation=reservation,
            effect_input=effect_input,
            finalization_members=(
                SinkEffectFinalizationMember(
                    ordinal=0,
                    output_data={"ordinal": 0},
                    duration_ms=0.0,
                    outcome=TerminalOutcome.SUCCESS,
                    path=TerminalPath.DEFAULT_FLOW,
                    sink_name="duplicate-observable",
                ),
            ),
        )
        target = DuplicateObservableTarget()
        calls = 0

        def fail_once(observed: SinkEffectExecutionSeam) -> None:
            nonlocal calls
            if observed is seam and calls == 0:
                calls += 1
                raise SinkEffectInjectedFault(seam)

        first = SinkEffectCoordinator(
            factory=factory,
            worker_id="worker-a",
            lease_ttl=timedelta(seconds=30),
            fault_hook=fail_once,
            coordination_token=leader_token_for(db, run_id),
        )
        with pytest.raises(SinkEffectInjectedFault):
            first.execute(request, DuplicateObservableSink(target))

        recovered = SinkEffectCoordinator(
            factory=make_factory(db),
            worker_id="worker-a",
            lease_ttl=timedelta(seconds=30),
            coordination_token=leader_token_for(db, run_id),
        ).execute(request, DuplicateObservableSink(target))

        assert target.publication_count == 1
        assert recovered.effect.effect_id == target.effect_id
        assert recovered.artifact.content_hash == target.descriptor.content_hash  # type: ignore[union-attr]
    finally:
        db.close()


def test_unknown_reconciliation_never_commits() -> None:
    """A divergent external target is a hard stop, never permission to publish."""
    db = make_landscape_db()
    try:
        factory: RecorderFactory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, 1)
        identity = compute_pipeline_effect_identity(
            run_id=run_id,
            sink_node_id=sink_id,
            role=_pipeline_request(run_id, sink_id, members).role,
            sink_config={"name": "duplicate-observable"},
            target_config={"path": "duplicate-observable.jsonl"},
            members=members,
        )
        request = SinkEffectExecutionRequest(
            reservation=_pipeline_request(run_id, sink_id, identity.members),
            effect_input=SinkEffectPipelineMembersInput(identity.members, identity.members, len(identity.members)),
            finalization_members=(
                SinkEffectFinalizationMember(
                    ordinal=0,
                    output_data={"ordinal": 0},
                    duration_ms=0.0,
                    outcome=TerminalOutcome.SUCCESS,
                    path=TerminalPath.DEFAULT_FLOW,
                    sink_name="duplicate-observable",
                ),
            ),
        )
        target = DuplicateObservableTarget(publication_count=1, effect_id="f" * 64)
        with pytest.raises(SinkEffectUnknownError, match="It is uncertain whether these rows were written") as caught:
            SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                request, DuplicateObservableSink(target)
            )
        assert "Output 'duplicate-observable'" in str(caught.value)
        assert "A person must check these rows at the target." in str(caught.value)
        assert target.publication_count == 1
    finally:
        db.close()
