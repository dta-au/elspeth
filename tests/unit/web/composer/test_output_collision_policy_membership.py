"""Pin file-sink policy membership without exercising transport dispatch."""

import pytest

from elspeth.contracts.literal_values import literal_values
from elspeth.plugins.infrastructure.config_base import (
    AppendOutputCollisionPolicy,
    OutputCollisionPolicy,
    WriteOutputCollisionPolicy,
)
from elspeth.plugins.infrastructure.output_paths import validate_output_collision_policy_mode
from elspeth.web.composer.tools._common import validate_composer_file_sink_collision_policy

# Independently specified so moving a member in the owner cannot change the oracle.
_MODE_POLICY_CASES = (
    ("write", "fail_if_exists", True),
    ("write", "auto_increment", True),
    ("write", "append_or_create", False),
    ("append", "fail_if_exists", False),
    ("append", "auto_increment", False),
    ("append", "append_or_create", True),
)


def test_mode_policy_partition_covers_the_public_literal() -> None:
    write = frozenset(literal_values(WriteOutputCollisionPolicy))
    append = frozenset(literal_values(AppendOutputCollisionPolicy))
    assert write | append == frozenset(literal_values(OutputCollisionPolicy))


def test_mode_policy_partition_is_disjoint() -> None:
    write = frozenset(literal_values(WriteOutputCollisionPolicy))
    append = frozenset(literal_values(AppendOutputCollisionPolicy))
    assert write.isdisjoint(append)


def test_mode_policy_table_covers_every_public_policy() -> None:
    policies = frozenset(literal_values(OutputCollisionPolicy))
    assert {(mode, policy) for mode, policy, _ in _MODE_POLICY_CASES} == {
        (mode, policy) for mode in ("write", "append") for policy in policies
    }


@pytest.mark.parametrize(("mode", "policy", "accepted"), _MODE_POLICY_CASES)
def test_plugin_collision_policy_admission(mode: str, policy: OutputCollisionPolicy, accepted: bool) -> None:
    try:
        validate_output_collision_policy_mode(plugin_name="JSONSink", mode=mode, collision_policy=policy)
    except ValueError:
        admitted = False
    else:
        admitted = True
    assert admitted is accepted


@pytest.mark.parametrize(("mode", "policy", "accepted"), _MODE_POLICY_CASES)
def test_composer_collision_policy_admission(mode: str, policy: OutputCollisionPolicy, accepted: bool) -> None:
    error = validate_composer_file_sink_collision_policy("json", {"mode": mode, "collision_policy": policy}, require_explicit=True)
    assert (error is None) is accepted


def test_plugin_collision_policy_keeps_none_before_mode_validation() -> None:
    validate_output_collision_policy_mode(plugin_name="JSONSink", mode="unknown", collision_policy=None)
    with pytest.raises(ValueError, match="mode must be 'write' or 'append'"):
        validate_output_collision_policy_mode(plugin_name="JSONSink", mode="unknown", collision_policy="fail_if_exists")


def test_composer_collision_policy_keeps_write_arm_for_non_append_mode() -> None:
    assert (
        validate_composer_file_sink_collision_policy(
            "json", {"mode": "unknown", "collision_policy": "fail_if_exists"}, require_explicit=True
        )
        is None
    )
    assert (
        validate_composer_file_sink_collision_policy(
            "json", {"mode": "unknown", "collision_policy": "append_or_create"}, require_explicit=True
        )
        is not None
    )


@pytest.mark.parametrize("policy", ["unknown", None])
def test_composer_explicit_collision_policy_refuses_unknown_or_null(policy: str | None) -> None:
    for mode in ("write", "append"):
        error = validate_composer_file_sink_collision_policy("json", {"mode": mode, "collision_policy": policy}, require_explicit=True)
        assert error is not None
