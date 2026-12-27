"""Direct use and refusal controls for source validation, retries and cold recovery."""

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

import pytest

from elspeth.contracts.audit import Token
from elspeth.contracts.enums import NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.payload_dependencies import (
    DependencyFailure,
    DependencyKind,
    DependencyManifest,
    DependencyRejection,
    PayloadDependency,
    PayloadDependencyError,
)
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.core.checkpoint.serialization import checkpoint_dumps
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.scheduler.queue_identity import queue_image_identity
from elspeth.core.landscape.scheduler.work_items import work_item_id
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.rejections import RefusedReference
from elspeth.core.payload_ledger.uses import (
    CoalesceEffect,
    PayloadUse,
    inherited_refusals,
    membership_uses,
    reader_refusal,
    refusal_key,
    require_coalesce_effect,
    settled_dependencies,
    site_prefix,
    site_uses,
)

_SHARED = sha256(b"registered later").hexdigest()
_GOOD = sha256(b"ok").hexdigest()
_EARLY = PayloadDependency(_SHARED, "first", "early_ref", DependencyKind.SCALAR)
_LATER = PayloadDependency(_SHARED, "expand", "blob_ref", DependencyKind.SCALAR)
_BATCH = RefusedReference(_SHARED, DependencyFailure.UNREGISTERED_PAYLOAD, ("blob_ref",), ("expand",), batch_output=True)
_EMPTY = DependencyManifest()


def test_refusal_keys_distinguish_row_step_and_malformed_coordinates() -> None:
    error = DependencyRejection("read", "images", DependencyKind.IMAGE, DependencyFailure.INVALID_BLOB_REF, index=0, limit=2)
    assert refusal_key(row_id="a", reference=_SHARED) == stable_hash(("a", _SHARED))
    assert refusal_key(row_id="a", reference=_SHARED, step="read") == stable_hash(("a", _SHARED, "read"))
    key = refusal_key(row_id="a", reference=error)
    assert key == stable_hash(("a", "read", "image", "images", 0, "invalid_blob_ref"))
    assert key == refusal_key(row_id="a", reference=replace(error, limit=3))
    assert key != refusal_key(row_id="b", reference=error)
    for changed in (
        replace(error, index=1),
        replace(error, field="photo"),
        replace(error, node_id="other"),
        replace(error, kind=DependencyKind.MULTIPART),
        replace(error, failure=DependencyFailure.NON_STRING_REF),
    ):
        assert key != refusal_key(row_id="a", reference=changed)
    with pytest.raises(AuditIntegrityError):
        refusal_key(row_id="a", reference=replace(error, kind=DependencyKind.FETCH))


@pytest.mark.parametrize("kind", [DependencyKind.MULTIPART, DependencyKind.PDF])
def test_repeated_digest_keeps_each_occurrence_and_rejects_extra_sites(kind: DependencyKind) -> None:
    prefix = site_prefix(run_id="run", table="calls", durable_key="call")
    fields = (("request_ref", _SHARED),)
    entries = tuple(PayloadDependency(_SHARED, "node", "part", kind, i) for i in range(2))
    uses = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=fields * 2, manifest=DependencyManifest(entries))
    assert uses == tuple(
        sorted(
            PayloadUse("ns", "RUN", "run", "CONTENT", prefix + stable_hash(role), _SHARED)
            for role in ("request_ref", canonical_json([kind.value, "node", "part", 0]), canonical_json([kind.value, "node", "part", 1]))
        )
    )
    with pytest.raises(AuditIntegrityError, match="Unexpected"):
        settled_dependencies(
            namespace="ns",
            run_id="run",
            prefix=prefix,
            direct=fields,
            manifest=DependencyManifest(entries[:1]),
            row_id=None,
            recorded=uses,
            decisions={},
        )
    with pytest.raises(AuditIntegrityError, match="Conflicting"):
        site_uses(namespace="ns", run_id="run", prefix=prefix, direct=(*fields, ("request_ref", _GOOD)), manifest=_EMPTY)


# A1. The source query maps (source node, source index) to the original row ID.
@pytest.mark.parametrize(("table", "key", "direct"), [("rows", "a", "source_data_ref"), ("tokens", "child", "token_data_ref")])
def test_earlier_reader_keeps_its_own_acceptance_before_batch(table: str, key: str, direct: str) -> None:
    prefix = site_prefix(run_id="run", table=table, durable_key=key)
    fields = ((direct, _SHARED),)
    manifest = DependencyManifest((_EARLY, _LATER))
    sites = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=fields, manifest=manifest)
    decisions: dict[tuple[str, ...], RefusedReference] = {("a", _SHARED): _BATCH}
    accepted = settled_dependencies(
        namespace="ns", run_id="run", prefix=prefix, direct=fields, manifest=manifest, row_id="a", recorded=sites, decisions=decisions
    )
    readers = {("a", entry.node_id, entry.sha256) for entry in accepted.entries}
    assert reader_refusal(row_ids=("a",), digest=_SHARED, step="first", decisions=decisions, accepted_before_batch=readers) is None
    for step in ("expand", None):
        assert reader_refusal(row_ids=("a",), digest=_SHARED, step=step, decisions=decisions, accepted_before_batch=readers) == _BATCH


def test_other_reader_or_direct_ref_cannot_replace_missing_early_site() -> None:
    prefix = site_prefix(run_id="run", table="rows", durable_key="a")
    fields = (("source_data_ref", _SHARED),)
    uses = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=fields, manifest=DependencyManifest((_LATER,)))
    decisions: dict[tuple[str, ...], RefusedReference] = {("a", _SHARED): _BATCH}
    accepted = settled_dependencies(
        namespace="ns",
        run_id="run",
        prefix=prefix,
        direct=fields,
        manifest=DependencyManifest((_EARLY, _LATER)),
        row_id="a",
        recorded=uses,
        decisions=decisions,
    )
    assert accepted.entries == (_LATER,)
    readers = {("b", "first", _SHARED), ("a", "first", _GOOD), ("a", "expand", _SHARED)}
    assert reader_refusal(row_ids=("a",), digest=_SHARED, step="first", decisions=decisions, accepted_before_batch=readers) == _BATCH
    readers.add(("a", "first", _SHARED))
    for decision in (replace(_BATCH, batch_output=False), replace(_BATCH, steps=("first", "expand"))):
        assert (
            reader_refusal(
                row_ids=("a",), digest=_SHARED, step="first", decisions={("a", _SHARED): decision}, accepted_before_batch=readers
            )
            == decision
        )
    explicit = replace(_BATCH, failure=DependencyFailure.NOT_YET_VISIBLE, steps=("first",), batch_output=False)
    assert (
        reader_refusal(
            row_ids=("a",),
            digest=_SHARED,
            step="first",
            decisions={**decisions, ("a", _SHARED, "first"): explicit},
            accepted_before_batch=readers,
        )
        == explicit
    )


def _image(
    *,
    row: str = "a",
    branch: str = "right",
    text: str = "{}",
    attempt: int = 1,
    step: int = 2,
    sink: str | None = None,
    queue: str | None = None,
    barrier: str | None = None,
    success: str = "out",
) -> str:
    return queue_image_identity(
        run_id="run",
        token_id=branch,
        row_id=row,
        node_id="read",
        step_index=step,
        attempt=attempt,
        row_payload_json=text,
        on_success_sink=success,
        pending_sink_name=sink,
        held_queue=queue,
        held_barrier=barrier,
    )


@pytest.mark.parametrize("branch", ["left", "right"])
def test_waiting_sibling_keeps_its_role_but_new_outputs_continue_member_refusal(branch: str) -> None:
    decisions: dict[tuple[str, ...], RefusedReference] = {("b", _SHARED): replace(_BATCH, batch_output=False)}
    waiting = _image(branch=branch, barrier="four")
    manifest = DependencyManifest((_LATER,))
    roles = site_uses(namespace="ns", run_id="run", prefix=waiting, direct=(), manifest=manifest)
    assert inherited_refusals(row_id="a", member_rows=("a", "b"), manifest=manifest, decisions=decisions) == {_SHARED: _BATCH.failure}
    decisions["a", _SHARED] = _BATCH
    assert inherited_refusals(row_id="a", member_rows=("b",), manifest=manifest, decisions=decisions) == {}
    assert (
        settled_dependencies(
            namespace="ns", run_id="run", prefix=waiting, direct=(), manifest=manifest, row_id="a", recorded=roles, decisions=decisions
        )
        == manifest
    )
    for ordinal, row in enumerate("abcd"):
        entry = _LATER if row in "ab" else replace(_LATER, sha256=_GOOD)
        prefix = site_prefix(run_id="run", table="aggregation_result_outputs", durable_key=canonical_json((branch, ordinal)))
        output = DependencyManifest((entry,))
        refusal = reader_refusal(row_ids=(row,), digest=entry.sha256, step=entry.node_id, decisions=decisions, accepted_before_batch=set())
        sites = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=(), manifest=_EMPTY if refusal else output)
        assert settled_dependencies(
            namespace="ns", run_id="run", prefix=prefix, direct=(), manifest=output, row_id=row, recorded=sites, decisions=decisions
        ) == (_EMPTY if row in "ab" else output)


def test_cold_sibling_without_its_site_cannot_use_another_image_or_unnamed_late_refusal() -> None:
    late = replace(_BATCH, failure=DependencyFailure.NOT_YET_VISIBLE, batch_output=False)
    decisions: dict[tuple[str, ...], RefusedReference] = {("a", _SHARED): late}
    manifest = DependencyManifest((_EARLY,))
    right = _image(barrier="four")
    original = site_uses(namespace="ns", run_id="run", prefix=right, direct=(), manifest=manifest)
    assert (
        settled_dependencies(
            namespace="ns", run_id="run", prefix=right, direct=(), manifest=manifest, row_id="a", recorded=original, decisions=decisions
        )
        == manifest
    )
    wrong = site_uses(namespace="ns", run_id="run", prefix=_image(branch="left", barrier="two"), direct=(), manifest=manifest)
    for recorded in (original[1:], wrong):
        with pytest.raises(AuditIntegrityError, match="lacks"):
            settled_dependencies(
                namespace="ns", run_id="run", prefix=right, direct=(), manifest=manifest, row_id="a", recorded=recorded, decisions=decisions
            )
    assert reader_refusal(row_ids=("a",), digest=_SHARED, step="expand", decisions=decisions, accepted_before_batch=set()) == late
    assert reader_refusal(row_ids=("a",), digest=_SHARED, step=None, decisions=decisions, accepted_before_batch=set()) == late


def test_queue_identity_preserves_phase_exact_text_and_zero_file_destinations() -> None:
    item = work_item_id("run", "right", "read", 1)
    for phase, sink, queue, barrier in (
        ("ready", None, None, None),
        ("blocked", None, "one", None),
        ("blocked", None, None, "one"),
        ("pending_sink", "one", None, None),
    ):
        assert _image(sink=sink, queue=queue, barrier=barrier) == stable_hash(
            (f"token_work_items:{item}:{phase}", "run", "right", "a", "read", 2, 1, "out", sink, queue, barrier, sha256(b"{}").hexdigest())
        )
    images = (
        _image(),
        _image(text="{} "),
        _image(row="b"),
        _image(step=3),
        _image(attempt=2),
        _image(success="other"),
        _image(sink="one"),
        _image(sink="two"),
        _image(queue="one"),
        _image(barrier="one"),
    )
    assert len(set(images)) == len(images)
    assert all(site_uses(namespace="ns", run_id="run", prefix=image, direct=(), manifest=_EMPTY) == () for image in images)
    with pytest.raises(AuditIntegrityError):
        site_prefix(run_id="run", table="token_work_items", durable_key=item)


def test_settled_retry_honours_saved_refusal_and_self_evident_malformed_input() -> None:
    malformed = DependencyRejection("read", "other", DependencyKind.SCALAR, DependencyFailure.INVALID_BLOB_REF)
    manifest = DependencyManifest((_LATER,), (malformed,))
    decisions: dict[tuple[str, ...], RefusedReference] = {("a", _SHARED): _BATCH}
    assert (
        settled_dependencies(
            namespace="ns", run_id="run", prefix=_image(), direct=(), manifest=manifest, row_id="a", recorded=(), decisions=decisions
        )
        == _EMPTY
    )
    assert (
        settled_dependencies(
            namespace="ns",
            run_id="run",
            prefix=_image(),
            direct=(),
            manifest=DependencyManifest((), (malformed,)),
            row_id="a",
            recorded=(),
            decisions={},
        )
        == _EMPTY
    )
    with pytest.raises(PayloadDependencyError):
        site_uses(
            namespace="ns",
            run_id="run",
            prefix=_image(),
            direct=(),
            manifest=DependencyManifest((), (replace(malformed, kind=DependencyKind.FETCH),)),
        )


def test_producer_evidence_cannot_inherit_a_members_row_refusal() -> None:
    producer = PayloadDependency(_SHARED, "fetch", "blob_ref", DependencyKind.FETCH)
    manifest = DependencyManifest((producer, _LATER))
    with pytest.raises(AuditIntegrityError, match="producer"):
        inherited_refusals(row_id="a", member_rows=("b",), manifest=manifest, decisions={("b", _SHARED): _BATCH})
    with pytest.raises(AuditIntegrityError, match="lacks"):
        settled_dependencies(
            namespace="ns",
            run_id="run",
            prefix=_image(),
            direct=(),
            manifest=manifest,
            row_id="a",
            recorded=(),
            decisions={("a", _SHARED): _BATCH},
        )


@pytest.mark.parametrize("table", ["rows", "tokens", "aggregation_result_outputs", "token_work_items"])
def test_missing_decision_cannot_be_rebuilt_from_members_or_new_registration(table: str) -> None:
    key = canonical_json(("batch", 0)) if table == "aggregation_result_outputs" else "a"
    prefix = _image() if table == "token_work_items" else site_prefix(run_id="run", table=table, durable_key=key)
    elsewhere = membership_uses(
        namespace="ns", owner_kind="RUN", owner_id="other", content=(_SHARED,), snapshot=None, supplied=(), web_run=False
    )
    for recorded in ((), elsewhere):
        with pytest.raises(AuditIntegrityError, match="lacks"):
            settled_dependencies(
                namespace="ns",
                run_id="run",
                prefix=prefix,
                direct=(),
                manifest=DependencyManifest((_LATER,)),
                row_id="a",
                recorded=recorded,
                decisions={("b", _SHARED): _BATCH},
            )


# A2. A digest proves the bytes. The site identifies the owner and location.
def test_expansion_uses_winning_child_and_preserves_fork_only_roles() -> None:
    winner = site_prefix(run_id="run", table="tokens", durable_key="winner")
    proposed = site_prefix(run_id="run", table="tokens", durable_key="proposal")
    assert winner == stable_hash(("run", "tokens", "winner"))
    nested = DependencyManifest((_LATER,))
    direct = (("token_data_ref", _GOOD),)
    uses = site_uses(namespace="ns", run_id="run", prefix=winner, direct=direct, manifest=nested)
    assert PayloadUse("ns", "RUN", "run", "CONTENT", winner + stable_hash("token_data_ref"), _GOOD) in uses
    assert (
        settled_dependencies(
            namespace="ns", run_id="run", prefix=winner, direct=direct, manifest=nested, row_id="a", recorded=uses, decisions={}
        )
        == nested
    )
    with pytest.raises(AuditIntegrityError, match="direct"):
        settled_dependencies(
            namespace="ns", run_id="run", prefix=proposed, direct=direct, manifest=nested, row_id="a", recorded=uses, decisions={}
        )
    assert site_uses(namespace="ns", run_id="run", prefix=winner, direct=(), manifest=nested) == (
        PayloadUse("ns", "RUN", "run", "CONTENT", winner + stable_hash('["scalar","expand","blob_ref",null]'), _SHARED),
    )
    assert site_uses(namespace="ns", run_id="run", prefix=proposed, direct=(), manifest=_EMPTY) == ()


def test_cold_expansion_rejects_swapped_valid_children_despite_same_registered_set() -> None:
    children = ("first", "second")
    contract = SchemaContract(mode="OBSERVED", fields=(), locked=True)
    refs = tuple(
        sha256(checkpoint_dumps({"data": {"line": line}, "contract": contract.to_checkpoint_format()}).encode()).hexdigest()
        for line in ("one", "two")
    )
    for child, original, swapped in zip(children, refs, reversed(refs), strict=True):
        assert swapped in refs and swapped != original
        prefix = site_prefix(run_id="run", table="tokens", durable_key=child)
        uses = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=(("token_data_ref", original),), manifest=_EMPTY)
        with pytest.raises(AuditIntegrityError, match="direct"):
            settled_dependencies(
                namespace="ns",
                run_id="run",
                prefix=prefix,
                direct=(("token_data_ref", swapped),),
                manifest=_EMPTY,
                row_id="a",
                recorded=uses,
                decisions={},
            )


def _fetch(plugin: str, digest: str) -> DependencyManifest:
    graph = ExecutionGraph()
    graph.add_node("producer", node_type=NodeType.TRANSFORM, plugin_name=plugin)
    reason = canonical_json({"action": "enriched", "metadata": {"fetch_payload_hash": digest, "fetch_response_processed_hash": digest}})
    return PayloadDependencyPlan.from_graph(graph).fetch_dependencies_from_json("producer", reason)


@pytest.mark.parametrize(
    ("plugin", "kind", "field"),
    [("blob_fetch", "fetch", "fetch_payload_hash"), ("web_scrape", "processed", "fetch_response_processed_hash")],
)
def test_fetch_preserves_registered_producer_location(plugin: str, kind: str, field: str) -> None:
    manifest = _fetch(plugin, _SHARED)
    prefix = site_prefix(run_id="run", table="node_states", durable_key="state")
    uses = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=(), manifest=manifest)
    assert uses == (
        PayloadUse("ns", "RUN", "run", "CONTENT", prefix + stable_hash(canonical_json([kind, "producer", field, None])), _SHARED),
    )
    assert _fetch("passthrough", _SHARED) == _EMPTY
    assert (
        settled_dependencies(
            namespace="ns", run_id="run", prefix=prefix, direct=(), manifest=manifest, row_id=None, recorded=uses, decisions={}
        )
        == manifest
    )


def test_fetch_exchange_with_unchanged_output_or_wrong_producer_fails() -> None:
    states = (("left", _SHARED), ("right", _GOOD))
    for state, digest in states:
        prefix = site_prefix(run_id="run", table="node_states", durable_key=state)
        uses = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=(), manifest=_fetch("blob_fetch", digest))
        other = _GOOD if digest == _SHARED else _SHARED
        # Both completions returned {"ok": True}. Only the typed metadata differs.
        for changed in (_fetch("blob_fetch", other), _fetch("web_scrape", digest)):
            with pytest.raises(AuditIntegrityError, match="lacks"):
                settled_dependencies(
                    namespace="ns", run_id="run", prefix=prefix, direct=(), manifest=changed, row_id=None, recorded=uses, decisions={}
                )


def test_aggregation_slot_and_member_row_are_both_required() -> None:
    prefix = site_prefix(run_id="run", table="aggregation_result_outputs", durable_key=canonical_json(("batch", 1)))
    assert prefix == stable_hash(("run", "aggregation_result_outputs", '["batch",1]'))
    direct = (("token_data_ref", _GOOD),)
    uses = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=direct, manifest=_EMPTY)
    manifest = DependencyManifest((_LATER,))
    decisions: dict[tuple[str, ...], RefusedReference] = {("member", _SHARED): _BATCH}
    assert (
        settled_dependencies(
            namespace="ns",
            run_id="run",
            prefix=prefix,
            direct=direct,
            manifest=manifest,
            row_id="member",
            recorded=uses,
            decisions=decisions,
        )
        == _EMPTY
    )
    other = site_prefix(run_id="run", table="aggregation_result_outputs", durable_key=canonical_json(("batch", 0)))
    for slot, row in ((prefix, "other"), (other, "member")):
        with pytest.raises(AuditIntegrityError):
            settled_dependencies(
                namespace="ns", run_id="run", prefix=slot, direct=direct, manifest=manifest, row_id=row, recorded=uses, decisions=decisions
            )


def test_aggregation_equal_decoded_values_cannot_replace_the_envelope_contract() -> None:
    values = {"blob_ref": _SHARED}
    field = FieldContract.inferred("blob_ref", "blob_ref", _SHARED)
    contract = SchemaContract(mode="OBSERVED", fields=(field,), locked=True)
    changed = replace(contract, fields=(replace(field, original_name="source_blob"),))
    refs = []
    for schema in (contract, changed):
        assert SchemaContract.from_checkpoint(schema.to_checkpoint_format()) == schema
        content = checkpoint_dumps({"data": values, "contract": schema.to_checkpoint_format()}).encode()
        refs.append(sha256(content).hexdigest())
    original, swapped = refs
    assert original != swapped
    prefix = site_prefix(run_id="run", table="aggregation_result_outputs", durable_key=canonical_json(("batch", 1)))
    nested = DependencyManifest((_LATER,))
    uses = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=(("token_data_ref", original),), manifest=nested)
    with pytest.raises(AuditIntegrityError, match="direct"):
        settled_dependencies(
            namespace="ns",
            run_id="run",
            prefix=prefix,
            direct=(("token_data_ref", swapped),),
            manifest=nested,
            row_id="member",
            recorded=uses,
            decisions={},
        )


_RESULT = Token("child", "a", datetime(2026, 1, 1, tzinfo=UTC), "run", join_group_id="join", step_in_pipeline=3, token_data_ref=_GOOD)
_PARENTS = ("right", "left")
_EFFECT = CoalesceEffect(
    run_id="run",
    coalesce_node_id="merge",
    result_token_id="child",
    row_id="a",
    result_join_group_id="join",
    expected_token_data_ref=_GOOD,
    parent_set_hash=stable_hash(("left", "right")),
    effect_hash=stable_hash({"ordered_parent_ids": _PARENTS, "step_in_pipeline": 3, "token_data_ref": _GOOD}),
)


def test_coalesce_agrees_with_token_identity_and_retains_nested_token_sites() -> None:
    require_coalesce_effect(token=_RESULT, node_id="merge", ordered_parent_ids=_PARENTS, effect=_EFFECT)
    prefix = site_prefix(run_id="run", table="tokens", durable_key=_RESULT.token_id)
    manifest = DependencyManifest((_LATER,))
    direct = (("token_data_ref", _GOOD),)
    uses = site_uses(namespace="ns", run_id="run", prefix=prefix, direct=direct, manifest=manifest)
    assert (
        settled_dependencies(
            namespace="ns", run_id="run", prefix=prefix, direct=direct, manifest=manifest, row_id="a", recorded=uses, decisions={}
        )
        == manifest
    )
    with pytest.raises(AuditIntegrityError, match="lacks"):
        settled_dependencies(
            namespace="ns",
            run_id="run",
            prefix=prefix,
            direct=direct,
            manifest=manifest,
            row_id="a",
            recorded=tuple(use for use in uses if use.digest == _GOOD),
            decisions={},
        )


def test_coalesce_ref_equality_alone_misses_changes_to_both_refs_or_parent_order() -> None:
    with pytest.raises(AuditIntegrityError, match="Missing"):
        require_coalesce_effect(token=_RESULT, node_id="merge", ordered_parent_ids=_PARENTS, effect=None)
    for token in (
        replace(_RESULT, token_id="other"),
        replace(_RESULT, row_id="other"),
        replace(_RESULT, run_id="other"),
        replace(_RESULT, join_group_id="other"),
        replace(_RESULT, token_data_ref=_SHARED),
    ):
        with pytest.raises(AuditIntegrityError, match="differs"):
            require_coalesce_effect(token=token, node_id="merge", ordered_parent_ids=_PARENTS, effect=_EFFECT)
    with pytest.raises(AuditIntegrityError, match="differs"):
        require_coalesce_effect(token=_RESULT, node_id="other", ordered_parent_ids=_PARENTS, effect=_EFFECT)
    with pytest.raises(AuditIntegrityError, match="hashes"):
        require_coalesce_effect(
            token=replace(_RESULT, token_data_ref=_SHARED),
            node_id="merge",
            ordered_parent_ids=_PARENTS,
            effect=_EFFECT._replace(expected_token_data_ref=_SHARED),
        )
    with pytest.raises(AuditIntegrityError, match="hashes"):
        require_coalesce_effect(token=_RESULT, node_id="merge", ordered_parent_ids=tuple(reversed(_PARENTS)), effect=_EFFECT)
    with pytest.raises(AuditIntegrityError, match="hashes"):
        require_coalesce_effect(token=_RESULT, node_id="merge", ordered_parent_ids=_PARENTS, effect=_EFFECT._replace(parent_set_hash=_GOOD))
    with pytest.raises(AuditIntegrityError, match="hashes"):
        require_coalesce_effect(token=replace(_RESULT, step_in_pipeline=4), node_id="merge", ordered_parent_ids=_PARENTS, effect=_EFFECT)
