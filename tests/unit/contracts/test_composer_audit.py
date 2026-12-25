"""Unit tests for the composer-audit L0 contract.

Pin the invariants reviewers identified as load-bearing:
- canonical-JSON round-trip determinism
- StrEnum and datetime serialization in to_dict()
- frozen=True prevents post-construction mutation
- cache_hit defaults to False
- the dataclass imports nothing above L0
"""

from __future__ import annotations

import dataclasses
import inspect
import sys
from datetime import UTC, datetime

import pytest

from elspeth.contracts.composer_audit import (
    ComposerToolInvocation,
    ComposerToolRecorder,
    ComposerToolStatus,
    PrivateToolAuthoring,
    ToolArgumentErrorCategory,
)
from elspeth.core.canonical import canonical_json, stable_hash


def _make_invocation(**overrides: object) -> ComposerToolInvocation:
    """Construct a ComposerToolInvocation with sensible defaults."""
    base_args = {"node_id": "n1", "plugin": "csv_source"}
    canon = canonical_json(base_args)
    h = stable_hash(base_args)
    t = datetime(2026, 5, 4, 12, 0, 0, tzinfo=UTC)
    defaults: dict[str, object] = {
        "tool_call_id": "tc-abc",
        "tool_name": "upsert_node",
        "arguments_canonical": canon,
        "arguments_hash": h,
        "result_canonical": canon,
        "result_hash": h,
        "status": ComposerToolStatus.SUCCESS,
        "error_class": None,
        "error_message": None,
        "version_before": 1,
        "version_after": 2,
        "started_at": t,
        "finished_at": t,
        "latency_ms": 5,
        "actor": "test",
    }
    defaults.update(overrides)
    return ComposerToolInvocation(**defaults)  # type: ignore[arg-type]


def test_to_dict_roundtrip_through_canonical_json_is_deterministic() -> None:
    """to_dict() output must canonicalize to a stable hash across construction order."""
    inv = _make_invocation()
    d1 = inv.to_dict()
    d2 = inv.to_dict()
    # Same invocation → same canonical → same hash.
    assert stable_hash(d1) == stable_hash(d2)
    # Status + datetimes should be ISO/string-rendered for JSON safety.
    assert d1["status"] == "success"
    assert isinstance(d1["started_at"], str)
    assert isinstance(d1["finished_at"], str)
    # Round-trip through canonical_json without raising.
    canonical_json(d1)


def test_to_dict_records_every_public_field_in_field_order() -> None:
    private = {"private_authoring", "sent_field_count", "private_failure", "admission"}
    names = [field.name for field in dataclasses.fields(ComposerToolInvocation)]
    call = _make_invocation(
        authority_arguments_canonical="{}",
        authority_arguments_hash=stable_hash({}),
        staged_proposal_id="00000000-0000-0000-0000-000000000007",
    )

    assert private < set(names)
    assert list(call.to_dict()) == [name for name in names if name not in private]


def test_cache_hit_defaults_false() -> None:
    inv = _make_invocation()
    assert inv.cache_hit is False
    assert inv.to_dict()["cache_hit"] is False


def test_internal_authoring_receipt_does_not_change_public_bytes_or_repr() -> None:
    receipt = PrivateToolAuthoring(
        "tc-abc", "upsert_node", '"PRIVATE RECEIPT CANARY"', '"PRIVATE RECEIPT CANARY"', "PRIVATE RECEIPT CANARY"
    )
    original = _make_invocation()
    with_receipt = dataclasses.replace(original, private_authoring=receipt)
    assert with_receipt.private_authoring is receipt
    assert with_receipt.to_dict() == original.to_dict()
    assert canonical_json(with_receipt.to_dict()) == canonical_json(original.to_dict())
    assert stable_hash(with_receipt.to_dict()) == stable_hash(original.to_dict())
    assert "private_authoring" not in with_receipt.to_dict()
    assert "PRIVATE RECEIPT CANARY" not in repr(receipt)
    assert "PRIVATE RECEIPT CANARY" not in repr(with_receipt)
    stamped = dataclasses.replace(with_receipt, strict_sent=True)
    assert stamped.private_authoring is receipt
    with pytest.raises(dataclasses.FrozenInstanceError):
        receipt.__setattr__("raw_arguments", "changed")


@pytest.mark.parametrize("call_id,tool_name", [("another-call", "upsert_node"), ("tc-abc", "another-tool")])
def test_internal_authoring_receipt_must_name_its_invocation(call_id: str, tool_name: str) -> None:
    with pytest.raises(ValueError, match="another dispatch"):
        _make_invocation(private_authoring=PrivateToolAuthoring(call_id, tool_name, "{}", None, "{}"))


def test_internal_authoring_receipt_requires_owned_nominal_type() -> None:
    with pytest.raises(TypeError, match="owned receipt"):
        _make_invocation(private_authoring=object())


def test_sent_field_count_is_private_to_a_refused_call() -> None:
    refused = {"status": ComposerToolStatus.ARG_ERROR, "error_category": ToolArgumentErrorCategory.SCHEMA_BOUND}
    counted = _make_invocation(**refused, sent_field_count=2)
    assert counted.to_dict() == _make_invocation(**refused).to_dict()
    assert "sent_field_count" not in counted.to_dict() and "sent_field_count" not in repr(counted)
    for value in (True, -1, "2"):
        with pytest.raises(TypeError, match="must be a count"):
            _make_invocation(**refused, sent_field_count=value)
    with pytest.raises(ValueError, match="must not carry a sent_field_count"):
        _make_invocation(sent_field_count=2)


def test_cache_hit_set_true_serializes_correctly() -> None:
    inv = _make_invocation(cache_hit=True)
    assert inv.cache_hit is True
    assert inv.to_dict()["cache_hit"] is True


def test_frozen_dataclass_blocks_mutation() -> None:
    inv = _make_invocation()
    with pytest.raises(dataclasses.FrozenInstanceError):
        inv.tool_name = "different"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        inv.version_after = 99  # type: ignore[misc]


def test_status_strenum_values() -> None:
    """Status values must match the canonical strings to keep records portable."""
    assert ComposerToolStatus.SUCCESS.value == "success"
    assert ComposerToolStatus.FAILED.value == "failed"
    assert ComposerToolStatus.ARG_ERROR.value == "arg_error"
    assert ComposerToolStatus.PLUGIN_CRASH.value == "plugin_crash"


def _make_failed_invocation() -> ComposerToolInvocation:
    refusal = {"success": False}
    return _make_invocation(
        status=ComposerToolStatus.FAILED,
        result_canonical=canonical_json(refusal),
        result_hash=stable_hash(refusal),
        version_after=1,
    )


@pytest.mark.parametrize("missing", ["result_canonical", "result_hash"])
def test_failed_invocation_requires_a_result_binding(missing: str) -> None:
    invocation = _make_failed_invocation()
    with pytest.raises(ValueError, match="requires a result binding"):
        dataclasses.replace(invocation, **{missing: None})


def test_failed_invocation_must_preserve_the_revision() -> None:
    invocation = _make_failed_invocation()
    with pytest.raises(ValueError, match="must preserve the revision"):
        dataclasses.replace(invocation, version_after=invocation.version_before + 1)


def test_arg_error_invocation_shape() -> None:
    """ARG_ERROR invocations should record version_after=None per the plan."""
    inv = _make_invocation(
        status=ComposerToolStatus.ARG_ERROR,
        error_class="ToolArgumentError",
        error_message="'plugin' must be a string, got int",
        error_category=ToolArgumentErrorCategory.MODEL_VALIDATION,
        version_after=None,
        result_canonical=None,
        result_hash=None,
    )
    d = inv.to_dict()
    assert d["status"] == "arg_error"
    assert d["version_after"] is None
    assert d["result_canonical"] is None
    assert d["result_hash"] is None
    # The category is persisted as its plain string value, exactly like status.
    assert d["error_category"] == "model_validation"
    assert type(d["error_category"]) is str


def test_arg_error_without_category_is_rejected() -> None:
    """An ARG_ERROR record must say which closed category rejected the call."""
    with pytest.raises(ValueError, match="error_category"):
        _make_invocation(
            status=ComposerToolStatus.ARG_ERROR,
            error_class="ToolArgumentError",
            error_message="m",
            version_after=None,
        )


@pytest.mark.parametrize(
    "status",
    [ComposerToolStatus.SUCCESS, ComposerToolStatus.CANCELLED, ComposerToolStatus.PLUGIN_CRASH],
)
def test_category_on_a_non_arg_error_status_is_rejected(status: ComposerToolStatus) -> None:
    """A category describes an argument rejection; no other status may carry one."""
    with pytest.raises(ValueError, match="error_category"):
        _make_invocation(status=status, error_category=ToolArgumentErrorCategory.SEMANTIC_RULE)


def test_category_must_be_the_owned_enum() -> None:
    """A bare string with a category's value is not the owned closed type."""
    with pytest.raises(TypeError, match="error_category"):
        _make_invocation(
            status=ComposerToolStatus.ARG_ERROR,
            error_class="ToolArgumentError",
            error_message="m",
            version_after=None,
            error_category="semantic_rule",
        )


def test_non_arg_error_to_dict_carries_null_category() -> None:
    assert _make_invocation().to_dict()["error_category"] is None


# --- Wire facts (S1 T5, D16/C23) --------------------------------------------
# ``strict_sent`` mirrors the ``strict`` key sent for the tool (``True``,
# ``False`` for an explicit ``strict:false``, ``None`` when no key was sent).
# ``wire_conformant`` is ``None`` exactly where no arguments were decoded.
# There is no implication between them.


def test_wire_facts_default_to_none() -> None:
    inv = _make_invocation()
    assert inv.strict_sent is None
    assert inv.wire_conformant is None


@pytest.mark.parametrize("strict_sent", [True, False, None])
@pytest.mark.parametrize("wire_conformant", [True, False, None])
def test_wire_facts_accept_every_exact_bool_or_none_pair(strict_sent: bool | None, wire_conformant: bool | None) -> None:
    """Includes ``strict_sent=None`` with ``wire_conformant=False``: a decoded call on the ``none`` dialect."""
    inv = _make_invocation(strict_sent=strict_sent, wire_conformant=wire_conformant)
    assert inv.strict_sent is strict_sent
    assert inv.wire_conformant is wire_conformant


@pytest.mark.parametrize("field_name", ["strict_sent", "wire_conformant"])
@pytest.mark.parametrize("value", [1, 0, "true", "false"], ids=["int-1", "int-0", "str-true", "str-false"])
def test_wire_facts_must_be_exact_bool_or_none(field_name: str, value: object) -> None:
    with pytest.raises(TypeError, match=field_name):
        _make_invocation(**{field_name: value})


def test_to_dict_carries_the_wire_facts() -> None:
    d = _make_invocation(strict_sent=False, wire_conformant=True).to_dict()
    assert d["strict_sent"] is False
    assert d["wire_conformant"] is True


def test_to_dict_carries_null_wire_facts_rather_than_omitting_them() -> None:
    d = _make_invocation().to_dict()
    assert "strict_sent" in d
    assert d["strict_sent"] is None
    assert "wire_conformant" in d
    assert d["wire_conformant"] is None


def test_plugin_crash_invocation_shape() -> None:
    """PLUGIN_CRASH must record class-name only (no message detail) and version_after=None."""
    inv = _make_invocation(
        status=ComposerToolStatus.PLUGIN_CRASH,
        error_class="RuntimeError",
        error_message="RuntimeError",
        version_after=None,
        result_canonical=None,
        result_hash=None,
    )
    d = inv.to_dict()
    assert d["status"] == "plugin_crash"
    assert d["error_class"] == "RuntimeError"
    # By design: error_message is the class name, NOT str(exc) — plugin
    # exception messages can carry secrets / paths.
    assert d["error_message"] == "RuntimeError"


def test_l0_module_has_no_upward_imports() -> None:
    """The L0 contract must import only stdlib + typing (and freeze module if used).

    Any import of elspeth.core, elspeth.engine, elspeth.plugins, or
    elspeth.web from within composer_audit module would violate the L0
    layer rule. This test pins the invariant.
    """
    # Already imported at top of file — re-import to capture module state.
    import elspeth.contracts.composer_audit as ca

    forbidden_prefixes = ("elspeth.core", "elspeth.engine", "elspeth.plugins", "elspeth.web", "elspeth.cli")
    for name, _mod in list(sys.modules.items()):
        if name == "elspeth.contracts.composer_audit":
            # Inspect the module's __dict__ for direct module references.
            for ref in ca.__dict__.values():
                # Classes and functions carry their own ``__module__``; for any
                # other value the name resolves through its type, which is what
                # the old sentinel ``getattr`` was already reading. Narrow to
                # the two cases and read the owned attribute directly.
                ref_module = ref.__module__ if isinstance(ref, type) or inspect.isroutine(ref) else type(ref).__module__
                for prefix in forbidden_prefixes:
                    assert not ref_module.startswith(prefix), f"composer_audit imports {ref!r} from forbidden L1+ module {ref_module}"


def test_recorder_protocol_runtime_check() -> None:
    """A class with .record() and .resolve_session() satisfies the Protocol."""

    class _StubRecorder:
        def record(self, invocation: ComposerToolInvocation) -> None:
            return

        def resolve_session(self, session_id: str) -> None:
            return

    # Protocol type-check by structural conformance.
    rec: ComposerToolRecorder = _StubRecorder()
    rec.record(_make_invocation())
    rec.resolve_session("abc")
