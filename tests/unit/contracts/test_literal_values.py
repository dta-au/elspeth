"""Runtime extraction of owned string Literal vocabularies."""

from typing import Literal

import pytest

from elspeth.contracts.literal_values import literal_values

_PlainAlias = Literal["zeta", "alpha"]
type _OrderedAlias = Literal["zeta", "alpha", "middle"]
type _WithNestedLiteral = Literal[_PlainAlias, "middle"]
type _EmptyAlias = Literal[()]
type _MixedAlias = Literal["alpha", 7]


def test_pep_695_alias_preserves_declaration_order() -> None:
    assert literal_values(_OrderedAlias) == ("zeta", "alpha", "middle")


def test_plain_alias_preserves_declaration_order() -> None:
    assert literal_values(_PlainAlias) == ("zeta", "alpha")


def test_nested_plain_literal_is_flattened_in_declaration_order() -> None:
    assert literal_values(_WithNestedLiteral) == ("zeta", "alpha", "middle")


def test_empty_alias_is_refused() -> None:
    with pytest.raises(ValueError, match="non-empty string Literal"):
        literal_values(_EmptyAlias)


def test_non_string_member_is_refused() -> None:
    with pytest.raises(TypeError, match="every Literal member"):
        literal_values(_MixedAlias)


def test_non_literal_generic_is_refused() -> None:
    with pytest.raises(TypeError, match="Expected a string Literal"):
        literal_values(tuple[str])
