"""Direct use and refusal controls for source validation, retries and cold recovery."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select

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
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.result_payloads import require_barrier_tokens_on
from elspeth.core.landscape.scheduler.payloads import _Envelope
from elspeth.core.landscape.scheduler.work_items import work_item_id
from elspeth.core.landscape.schema import coalesce_effects_table, tokens_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.rejections import RefusedReference, refused_references_on
from elspeth.core.payload_ledger.row_references import RowReferences
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import (
    PayloadUse,
    membership_uses,
    reader_refusal,
    refusal_key,
    require_coalesce_hashes,
    settled_dependencies,
    site_prefix,
    site_uses,
)
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import active_run_payload
from tests.unit.core.landscape.test_token_payload_controls import _Path, _prepare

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
    return _Envelope(
        cursor=(0, None, "[]", None, None, None, None),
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
    ).prefix


@pytest.fixture
def refused_member(ledger_db: LandscapeDB, tmp_path: Path) -> RunPayloadStore:
    store = active_run_payload(ledger_db, tmp_path / "payload", "run")
    assert (
        RowReferences(store, row_id="b").prepare(
            DependencyManifest((_LATER,)), owner_table="tokens", prefix=_image(row="b"), refused=lambda: ("member", _GOOD)
        )
        == ()
    )
    # Registration after the refusal must not change what batch outputs inherit.
    assert store.store(b"registered later") == _SHARED
    return store


@pytest.mark.parametrize("branch", ["left", "right"])
def test_waiting_sibling_keeps_its_role_but_new_outputs_continue_member_refusal(branch: str, refused_member: RunPayloadStore) -> None:
    waiting = _image(branch=branch, barrier="four")
    manifest = DependencyManifest((_LATER,))
    roles = site_uses(namespace="ns", run_id="run", prefix=waiting, direct=(), manifest=manifest)
    for members in (("a", "b"), ("b",)):
        assert (
            RowReferences(refused_member, row_id="a", batch_rows=members).prepare(
                manifest,
                owner_table="aggregation_result_outputs",
                prefix=site_prefix(run_id="run", table="aggregation_result_outputs", durable_key=canonical_json((branch, 0))),
                refused=lambda: (branch, _GOOD),
            )
            == ()
        )
        with refused_member.db.read_only_connection() as conn:
            decisions = refused_references_on(
                conn, namespace=refused_member.binding.namespace, run_id="run", references=(("a", _SHARED), ("b", _SHARED))
            )
        assert decisions == {("a", _SHARED): _BATCH, ("b", _SHARED): replace(_BATCH, batch_output=False)}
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
            (
                f"token_work_items:{item}:{phase}",
                "run",
                "right",
                "a",
                "read",
                2,
                (0, None, "[]", None, None, None, None),
                1,
                "out",
                sink,
                queue,
                barrier,
                sha256(b"{}").hexdigest(),
            )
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


def test_producer_evidence_cannot_inherit_a_members_row_refusal(refused_member: RunPayloadStore) -> None:
    producer = PayloadDependency(_SHARED, "fetch", "blob_ref", DependencyKind.FETCH)
    manifest = DependencyManifest((producer, _LATER))
    with pytest.raises(AuditIntegrityError, match="producer"):
        RowReferences(refused_member, row_id="a", batch_rows=("b",)).prepare(
            manifest, owner_table="aggregation_result_outputs", prefix=_image(), refused=lambda: ("out", _GOOD)
        )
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


_PARENTS = ("right", "left")
_PARENT_HASH = stable_hash(("left", "right"))
_EFFECT_HASH = stable_hash({"ordered_parent_ids": _PARENTS, "step_in_pipeline": 3, "token_data_ref": _GOOD})


def test_coalesce_agrees_with_token_identity_and_retains_nested_token_sites() -> None:
    require_coalesce_hashes(_PARENTS, 3, _GOOD, _PARENT_HASH, _EFFECT_HASH)
    prefix = site_prefix(run_id="run", table="tokens", durable_key="child")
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
    for parents, step, digest, parent_hash in (
        (_PARENTS, 3, _SHARED, _PARENT_HASH),
        (tuple(reversed(_PARENTS)), 3, _GOOD, _PARENT_HASH),
        (_PARENTS, 3, _GOOD, _GOOD),
        (_PARENTS, 4, _GOOD, _PARENT_HASH),
    ):
        with pytest.raises(AuditIntegrityError, match="hashes"):
            require_coalesce_hashes(parents, step, digest, parent_hash, _EFFECT_HASH)


def test_coalesce_receipt_must_belong_to_the_exact_result(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    drive = _prepare(ledger_db, tmp_path, _Path.COALESCE, finalize_coalesce=True)
    (child,) = drive.perform(drive.factory, drive.digest).token_ids
    with ledger_db.write_connection() as conn:
        token = conn.execute(select(tokens_table).where(tokens_table.c.token_id == child)).one()
        expected = {child: ("coalesce", token.token_data_ref)}
        require_barrier_tokens_on(conn, token.run_id, expected, merged=True)
        with pytest.raises(AuditIntegrityError, match="Missing"):
            require_barrier_tokens_on(conn, token.run_id, expected, merged=True, effect_id="other")
        for run_id, token_id, node, digest in (
            ("other", child, "coalesce", token.token_data_ref),
            (token.run_id, "other", "coalesce", token.token_data_ref),
            (token.run_id, child, "other", token.token_data_ref),
            (token.run_id, child, "coalesce", drive.other),
        ):
            with pytest.raises(AuditIntegrityError, match="differs"):
                require_barrier_tokens_on(conn, run_id, {token_id: (node, digest)}, merged=True)
        # Read the damaged receipt before the composite foreign keys are checked at commit.
        conn.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
        for field in ("row_id", "result_join_group_id"):
            savepoint = conn.begin_nested()
            assert conn.execute(coalesce_effects_table.update().values({field: "other"})).rowcount == 1
            with pytest.raises(AuditIntegrityError, match="receipt differs"):
                require_barrier_tokens_on(conn, token.run_id, expected, merged=True)
            savepoint.rollback()
