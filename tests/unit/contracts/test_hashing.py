"""Tests for contracts/hashing.py — NaN/Infinity rejection and primitives."""

import json
from datetime import UTC, datetime

import pytest
from hypothesis import given
from hypothesis import strategies as st

from elspeth.contracts import hashing as contracts_hashing
from elspeth.contracts.hashing import (
    CANONICAL_VERSION,
    canonical_json,
    canonical_json_loads,
    declared_json,
    declared_json_loads,
    repr_hash,
    stable_hash,
)
from elspeth.core import canonical as core_canonical
from elspeth.core.canonical import CANONICAL_VERSION as CORE_VERSION


class TestCanonicalJsonNanRejection:
    """NaN and Infinity must be rejected with clear error messages."""

    def test_rejects_nan(self) -> None:
        with pytest.raises(ValueError, match="NaN"):
            canonical_json(float("nan"))

    def test_rejects_positive_infinity(self) -> None:
        with pytest.raises(ValueError, match="Infinity"):
            canonical_json(float("inf"))

    def test_rejects_negative_infinity(self) -> None:
        with pytest.raises(ValueError, match="Infinity"):
            canonical_json(float("-inf"))

    def test_rejects_nan_nested_in_dict(self) -> None:
        with pytest.raises(ValueError, match="NaN"):
            canonical_json({"key": float("nan")})

    def test_rejects_nan_nested_in_list(self) -> None:
        with pytest.raises(ValueError, match="NaN"):
            canonical_json([1, 2, float("nan")])

    def test_rejects_nan_deeply_nested(self) -> None:
        with pytest.raises(ValueError, match="NaN"):
            canonical_json({"a": {"b": [{"c": float("nan")}]}})

    def test_rejects_nan_nested_in_tuple(self) -> None:
        with pytest.raises(ValueError, match="NaN"):
            canonical_json({"key": (1, 2, float("nan"))})

    def test_rejects_nan_deeply_nested_in_tuple(self) -> None:
        with pytest.raises(ValueError, match="NaN"):
            canonical_json({"a": ({"b": (float("nan"),)},)})

    def test_rejects_infinity_in_dict_value(self) -> None:
        with pytest.raises(ValueError, match="Infinity"):
            canonical_json({"amount": float("inf")})

    def test_accepts_normal_floats(self) -> None:
        result = canonical_json({"value": 3.14, "zero": 0.0, "neg": -1.5})
        assert "3.14" in result

    def test_accepts_primitives(self) -> None:
        result = canonical_json({"str": "hello", "int": 42, "bool": True, "null": None})
        assert '"hello"' in result


class TestStableHashNanRejection:
    """stable_hash delegates to canonical_json, so NaN rejection propagates."""

    def test_rejects_nan(self) -> None:
        with pytest.raises(ValueError, match="NaN"):
            stable_hash({"field": float("nan")})

    def test_accepts_normal_data(self) -> None:
        h = stable_hash({"key": "value"})
        assert len(h) == 64  # SHA-256 hex digest


class TestReprHash:
    """Tests for repr_hash()."""

    def test_produces_sha256_hex(self) -> None:
        result = repr_hash({"key": "value"})
        assert len(result) == 64
        assert all(c in "0123456789abcdef" for c in result)

    def test_deterministic(self) -> None:
        obj = {"key": "value", "num": 42}
        assert repr_hash(obj) == repr_hash(obj)

    def test_handles_non_serializable(self) -> None:
        repr_hash(datetime.now(UTC))  # must not raise


class TestCanonicalVersion:
    """Tests for the CANONICAL_VERSION constant."""

    def test_is_string(self) -> None:
        assert isinstance(CANONICAL_VERSION, str)

    def test_contains_sha256(self) -> None:
        assert "sha256" in CANONICAL_VERSION

    def test_contains_rfc8785(self) -> None:
        assert "rfc8785" in CANONICAL_VERSION

    def test_matches_core_canonical(self) -> None:
        assert CANONICAL_VERSION == CORE_VERSION


class TestCanonicalJsonTypeRejection:
    """Tests for non-JSON-safe types passed to canonical_json."""

    def test_rejects_datetime(self) -> None:
        with pytest.raises((TypeError, ValueError)):
            canonical_json({"ts": datetime.now(UTC)})

    def test_rejects_set(self) -> None:
        with pytest.raises((TypeError, ValueError)):
            canonical_json({"s": {1, 2, 3}})

    def test_rejects_bytes(self) -> None:
        with pytest.raises((TypeError, ValueError)):
            canonical_json({"b": b"hello"})


class TestCanonicalJsonConsistency:
    """Tests that contracts hashing matches core canonical for primitive data."""

    def test_matches_core_canonical_for_primitives(self) -> None:
        data = {"str": "hello", "int": 42, "bool": True, "null": None, "float": 3.14}
        assert contracts_hashing.canonical_json(data) == core_canonical.canonical_json(data)

    def test_stable_hash_matches_core(self) -> None:
        data = {"str": "hello", "int": 42, "bool": True, "null": None, "float": 3.14}
        assert contracts_hashing.stable_hash(data) == core_canonical.stable_hash(data)

    def test_matches_core_canonical_for_mapping_proxy(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType({"str": "hello", "int": 42, "nested": MappingProxyType({"x": 1})})
        assert contracts_hashing.canonical_json(frozen) == core_canonical.canonical_json(frozen)

    def test_stable_hash_matches_core_for_frozen(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType({"key": "value", "list": (1, 2, 3)})
        assert contracts_hashing.stable_hash(frozen) == core_canonical.stable_hash(frozen)

    def test_matches_core_canonical_for_deeply_nested_frozen(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType(
            {
                "a": MappingProxyType({"b": (MappingProxyType({"c": 3}),)}),
            }
        )
        assert contracts_hashing.canonical_json(frozen) == core_canonical.canonical_json(frozen)


class TestTelemetryLandscapeHashAlignment:
    """Verify there is only one hash computation path for call recording.

    After the architectural fix, telemetry reads hashes from the recorded Call
    object rather than recomputing them. This test validates that
    core.canonical.stable_hash (used by the recorder) handles all payload types
    that appear in practice, ensuring the single-source-of-truth design works.
    """

    def test_primitive_payload_hashes(self) -> None:
        """Primitive-only payloads hash successfully."""
        payload = {"model": "gpt-4", "temperature": 0.7, "max_tokens": 100}
        h = core_canonical.stable_hash(payload)
        assert len(h) == 64
        assert h == core_canonical.stable_hash(payload)  # deterministic

    def test_datetime_payload_hashes(self) -> None:
        """Payloads containing datetime hash successfully via normalization."""
        payload = {"model": "gpt-4", "timestamp": datetime(2026, 1, 1, tzinfo=UTC)}
        h = core_canonical.stable_hash(payload)
        assert len(h) == 64

    def test_bytes_payload_hashes(self) -> None:
        """Payloads containing bytes hash successfully via normalization."""
        payload = {"content": b"binary-data", "status": "ok"}
        h = core_canonical.stable_hash(payload)
        assert len(h) == 64

    def test_decimal_payload_hashes(self) -> None:
        """Payloads containing Decimal hash successfully via normalization."""
        from decimal import Decimal

        payload = {"cost": Decimal("0.0042"), "model": "gpt-4"}
        h = core_canonical.stable_hash(payload)
        assert len(h) == 64

    def test_contracts_and_core_agree_on_primitives(self) -> None:
        """Both hash implementations agree for primitive data (regression guard)."""
        payload = {"model": "gpt-4", "temperature": 0.7, "max_tokens": 100}
        assert contracts_hashing.stable_hash(payload) == core_canonical.stable_hash(payload)


class TestRejectNonFiniteMappingProxyType:
    """Regression: _reject_non_finite must recurse into MappingProxyType.

    deep_freeze() converts dict → MappingProxyType. If a frozen mapping
    containing NaN flows to canonical_json(), the NaN guard must still fire.
    Bugs: elspeth-cfa0007836, elspeth-6e8999df4e.
    """

    def test_rejects_nan_in_mapping_proxy(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType({"value": float("nan")})
        with pytest.raises(ValueError, match="NaN"):
            canonical_json(frozen)

    def test_rejects_nan_in_nested_mapping_proxy(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType({"inner": MappingProxyType({"x": float("nan")})})
        with pytest.raises(ValueError, match="NaN"):
            canonical_json(frozen)

    def test_rejects_infinity_in_mapping_proxy(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType({"value": float("inf")})
        with pytest.raises(ValueError, match="Infinity"):
            canonical_json(frozen)

    def test_accepts_mapping_proxy_with_normal_values(self) -> None:
        from types import MappingProxyType

        from elspeth.contracts.hashing import _normalize_frozen_and_reject_non_finite

        frozen = MappingProxyType({"key": "value", "num": 42})
        _normalize_frozen_and_reject_non_finite(frozen)  # must not raise

    def test_rejects_nan_in_deep_frozen_structure(self) -> None:
        """Simulates what deep_freeze() produces from routing reasons."""
        from elspeth.contracts.freeze import deep_freeze

        data = {"reason": "gate_match", "details": {"score": float("nan")}}
        frozen = deep_freeze(data)
        with pytest.raises(ValueError, match="NaN"):
            canonical_json(frozen)


class TestFrozenTypeHandling:
    """contracts/hashing must serialize frozen container types from deep_freeze.

    NaN/Infinity rejection inside MappingProxyType is already covered by
    TestRejectNonFiniteMappingProxyType above. These tests verify the
    serialization path: canonical_json must produce correct output from
    frozen containers, not just validate them.
    """

    def test_mapping_proxy_simple(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType({"a": 1, "b": "hello"})
        assert canonical_json(frozen) == canonical_json({"a": 1, "b": "hello"})

    def test_mapping_proxy_nested(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType({"a": MappingProxyType({"b": 2})})
        assert canonical_json(frozen) == canonical_json({"a": {"b": 2}})

    def test_mapping_proxy_with_tuple(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType({"items": (1, 2, 3)})
        assert canonical_json(frozen) == canonical_json({"items": [1, 2, 3]})

    def test_deeply_nested_frozen(self) -> None:
        from types import MappingProxyType

        frozen = MappingProxyType(
            {
                "level1": MappingProxyType(
                    {
                        "level2": (MappingProxyType({"level3": "deep"}),),
                    }
                ),
            }
        )
        expected = {"level1": {"level2": [{"level3": "deep"}]}}
        assert canonical_json(frozen) == canonical_json(expected)

    def test_stable_hash_frozen_equals_unfrozen(self) -> None:
        from types import MappingProxyType

        data = {"key": "value", "nested": {"inner": [1, 2]}}
        frozen = MappingProxyType(
            {
                "key": "value",
                "nested": MappingProxyType({"inner": (1, 2)}),
            }
        )
        assert stable_hash(frozen) == stable_hash(data)

    def test_rejects_frozenset_with_type_error(self) -> None:
        with pytest.raises(TypeError, match="frozenset"):
            canonical_json({"s": frozenset({1, 2})})

    def test_frozenset_rejection_names_the_type_not_the_members(self) -> None:
        """The message reaches audit records through every hashing seam, so it never carries the set's members (H4)."""
        with pytest.raises(TypeError) as exc_info:
            stable_hash({"tags": frozenset({"SNTL_FROZENSET_MEMBER_7"})})
        assert str(exc_info.value) == (
            "frozenset is not JSON-serializable and has no canonical ordering. Use list or tuple for ordered collections."
        )


class TestFrozenRoundTripContracts:
    """Hashing thawed output must equal hashing the frozen equivalent.

    This guarantees that to_dict() (which thaws) and direct frozen access
    produce identical hashes — the coherence invariant.
    """

    def test_simple_dict_round_trip(self) -> None:
        from elspeth.contracts.freeze import deep_freeze

        original = {"key": "value", "num": 42}
        frozen = deep_freeze(original)
        assert canonical_json(original) == canonical_json(frozen)

    def test_nested_dict_round_trip(self) -> None:
        from elspeth.contracts.freeze import deep_freeze

        original = {"outer": {"inner": [1, 2, {"deep": True}]}}
        frozen = deep_freeze(original)
        assert canonical_json(original) == canonical_json(frozen)

    def test_list_of_dicts_round_trip(self) -> None:
        from elspeth.contracts.freeze import deep_freeze

        original = [{"a": 1}, {"b": 2}, {"c": [3, 4]}]
        frozen = deep_freeze(original)
        assert canonical_json(original) == canonical_json(frozen)

    def test_stable_hash_round_trip(self) -> None:
        from elspeth.contracts.freeze import deep_freeze

        original = {"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]}
        frozen = deep_freeze(original)
        assert stable_hash(original) == stable_hash(frozen)

    def test_empty_containers_round_trip(self) -> None:
        from elspeth.contracts.freeze import deep_freeze

        original: dict[str, dict[str, object] | list[object]] = {"empty_dict": {}, "empty_list": []}
        frozen = deep_freeze(original)
        assert canonical_json(original) == canonical_json(frozen)


class TestCanonicalJsonLoadsIsTheEncodersInverse:
    """``canonical_json_loads`` reads canonical text back to the value encoded (review-codexfix-handoffs-r1 F1).

    RFC 8785 prints an integral double in [2**53, 1e21) in integer notation, so
    a plain ``json.loads`` reads it back as an int the encoder refuses: the
    sink-effect round trip of a valid row carrying such a float ended the run.
    """

    @pytest.mark.parametrize(
        "value",
        [
            1e17,
            -1e17,
            1.2345678901234568e17,  # shortest form padded with zeros: 123456789012345680
            float(2**53),
            float(2**53 + 2),
            float(2**60),  # printed 1152921504606847000, which as an int is NOT this double's value
            9.99e20,
            1e21,  # the first double RFC 8785 prints in exponent form
            6.022e23,
            1.5,
        ],
    )
    def test_a_double_comes_back_as_the_same_double(self, value: float) -> None:
        text = canonical_json({"x": value, "nested": [value, {"y": value}]})
        restored = canonical_json_loads(text)
        assert restored == {"x": value, "nested": [value, {"y": value}]}
        assert type(restored["x"]) is float
        assert type(restored["nested"][0]) is float
        assert type(restored["nested"][1]["y"]) is float
        # The restored value re-encodes to the same text: the round trip is stable.
        assert canonical_json(restored) == text

    def test_plain_json_loads_is_not_an_inverse(self) -> None:
        # Positive control for the defect the loader exists to close.
        text = canonical_json({"x": 1e17})
        assert text == '{"x":100000000000000000}'
        with pytest.raises(ValueError):
            canonical_json(json.loads(text))
        assert canonical_json(canonical_json_loads(text)) == text

    @pytest.mark.parametrize("value", [0, 5, -7, 2**53 - 1, -(2**53 - 1)])
    def test_an_integer_inside_the_safe_range_stays_an_int(self, value: int) -> None:
        restored = canonical_json_loads(canonical_json({"x": value}))
        assert restored == {"x": value}
        assert type(restored["x"]) is int

    def test_an_integral_double_inside_the_safe_range_reads_as_int(self) -> None:
        # The encoder writes 5 and 5.0 identically; int is the established reading.
        assert canonical_json(5.0) == canonical_json(5)
        assert type(canonical_json_loads(canonical_json(5.0))) is int

    @pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
    def test_a_non_finite_constant_is_a_decode_error(self, constant: str) -> None:
        with pytest.raises(json.JSONDecodeError, match="non-finite JSON constant"):
            canonical_json_loads('{"x": ' + constant + "}")

    @pytest.mark.parametrize("literal", ["1" + "0" * 400, "-1" + "0" * 400, "1e400", "-1e400"])
    def test_numeric_literal_that_overflows_to_infinity_is_a_decode_error(self, literal: str) -> None:
        with pytest.raises(json.JSONDecodeError, match="non-finite JSON number"):
            canonical_json_loads('{"x": ' + literal + "}")

    def test_integer_literal_over_python_digit_limit_is_a_decode_error(self) -> None:
        with pytest.raises(json.JSONDecodeError, match="JSON integer"):
            canonical_json_loads('{"x": ' + "9" * 5000 + "}")

    def test_large_finite_exponent_still_decodes(self) -> None:
        assert canonical_json_loads('{"x": 1e308}') == {"x": 1e308}

    @pytest.mark.parametrize("value", [float(2**60), float(2**53), -float(2**60)])
    def test_a_literal_beyond_the_safe_range_in_a_doubles_canonical_form_is_accepted(self, value: float) -> None:
        literal = canonical_json(value)
        restored = canonical_json_loads('{"x": ' + literal + "}")
        assert restored == {"x": value}
        assert type(restored["x"]) is float

    def test_the_canonical_literals_accepted_are_the_expected_digits(self) -> None:
        # Pins the encoder output the acceptance case above derives its literals from.
        assert canonical_json(float(2**60)) == "1152921504606847000"
        assert canonical_json(float(2**53)) == "9007199254740992"
        assert canonical_json(-float(2**60)) == "-1152921504606847000"

    @pytest.mark.parametrize(
        "literal",
        [
            "9007199254740993",  # rounds to 2**53, whose canonical form is 9007199254740992
            "1152921504606846976",  # 2**60's exact integer digits; its canonical form is 1152921504606847000
            "-9007199254740993",
            "1000000000000000000000",  # 1e21 and above are written in exponent form
        ],
    )
    def test_a_literal_beyond_the_safe_range_that_is_not_a_doubles_canonical_form_is_refused(self, literal: str) -> None:
        with pytest.raises(json.JSONDecodeError, match="not the canonical form of a double"):
            canonical_json_loads('{"x": ' + literal + "}")

    @given(
        value=st.one_of(
            st.floats(allow_nan=False, allow_infinity=False),
            # The band RFC 8785 writes in integer notation beyond the safe range,
            # drawn directly so every run exercises it, not only the rare draws above.
            st.floats(min_value=float(2**53), max_value=1e21),
            st.floats(min_value=-1e21, max_value=-float(2**53)),
        )
    )
    def test_the_canonical_encoding_of_every_finite_double_reads_back_exactly(self, value: float) -> None:
        top_text = canonical_json(value)
        nested_text = canonical_json({"x": value})
        top = canonical_json_loads(top_text)
        nested = canonical_json_loads(nested_text)
        # A safe-range integral double reads back as an equal int (pinned above).
        assert top == value
        assert nested["x"] == value
        if abs(value) >= 2**53:
            assert type(top) is float
            assert type(nested["x"]) is float
        assert canonical_json(top) == top_text
        assert canonical_json(nested) == nested_text

    @given(value=st.integers(min_value=-(2**53 - 1), max_value=2**53 - 1))
    def test_the_canonical_encoding_of_every_safe_integer_reads_back_as_the_same_int(self, value: int) -> None:
        top = canonical_json_loads(canonical_json(value))
        nested = canonical_json_loads(canonical_json({"x": value}))
        assert top == value
        assert type(top) is int
        assert nested == {"x": value}
        assert type(nested["x"]) is int

    def test_an_object_pairs_hook_can_refuse_a_duplicate_key(self) -> None:
        def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
            result: dict[str, object] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError(f"duplicate key {key!r}")
                result[key] = value
            return result

        with pytest.raises(ValueError, match="duplicate key 'x'"):
            canonical_json_loads('{"x": 1, "x": 2}', object_pairs_hook=unique)
        # Without the hook the decoder keeps json.loads' last-key-wins reading.
        assert canonical_json_loads('{"x": 1, "x": 2}') == {"x": 2}

    def test_an_object_pairs_hook_keeps_the_canonical_number_reading(self) -> None:
        seen: list[list[tuple[str, object]]] = []

        def record(pairs: list[tuple[str, object]]) -> dict[str, object]:
            seen.append(pairs)
            return dict(pairs)

        text = canonical_json({"x": float(2**60), "nested": {"y": float(2**60)}})
        restored = canonical_json_loads(text, object_pairs_hook=record)

        assert restored == {"x": float(2**60), "nested": {"y": float(2**60)}}
        assert type(restored["x"]) is float
        assert type(restored["nested"]["y"]) is float
        assert canonical_json(restored) == text
        # The hook saw every object, inner first, with the numbers already decoded.
        assert seen == [[("y", float(2**60))], [("nested", {"y": float(2**60)}), ("x", float(2**60))]]


_JSON_DOCUMENTS = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False) | st.text(),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(), inner, max_size=4),
    max_leaves=15,
)


class TestDeclaredJson:
    """The writer of stored pipeline documents keeps what ``canonical_json`` drops: the order of keys."""

    @given(_JSON_DOCUMENTS)
    def test_a_document_comes_back_with_its_content_types_and_order(self, document: object) -> None:
        # repr tells 1 from 1.0 and True, and shows the order of every mapping.
        text = declared_json(document)
        assert repr(declared_json_loads(text)) == repr(document)
        assert declared_json(declared_json_loads(text)) == text

    def test_the_order_is_the_declared_one(self) -> None:
        assert declared_json({"b": 1, "a": {"d": 2, "c": 3}}) == '{"b":1,"a":{"d":2,"c":3}}'

    @pytest.mark.parametrize("written", ["né", "日本", "😀"], ids=["accent", "Japanese", "emoji"])
    def test_characters_are_written_as_they_are(self, written: str) -> None:
        text = declared_json({written: [written]})
        assert text == f'{{"{written}":["{written}"]}}'
        assert declared_json_loads(text) == {written: [written]}

    @pytest.mark.parametrize(
        "document",
        [{"a": "x\ud800y"}, {"a": ["\udc80"]}, {"\ud800": 1}, {"a": "\ud83d\ude00"}],
        ids=["value", "in a list", "key", "an emoji in two halves"],
    )
    def test_half_of_a_surrogate_pair_is_refused_by_the_writer(self, document: object) -> None:
        with pytest.raises(ValueError, match="half of a surrogate pair"):
            declared_json(document)

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_a_number_that_json_does_not_have_is_refused_by_the_writer(self, value: float) -> None:
        with pytest.raises(ValueError, match="not JSON compliant"):
            declared_json({"a": value})

    @pytest.mark.parametrize("text", ["NaN", "Infinity", "-Infinity", "1e999", "{"])
    def test_a_number_that_json_does_not_have_is_refused_by_the_reader(self, text: str) -> None:
        with pytest.raises(json.JSONDecodeError):
            declared_json_loads(text)
