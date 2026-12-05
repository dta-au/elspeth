"""Runtime values of owned string Literal vocabularies."""

from typing import Literal, TypeAliasType, get_args, get_origin


def literal_values(alias: object) -> tuple[str, ...]:
    """Return a string Literal's members in declaration order.

    An empty Literal is a ValueError. A non-Literal or a non-string member
    is a TypeError because the supplied type does not describe strings.
    """
    literal = alias.__value__ if isinstance(alias, TypeAliasType) else alias
    if get_origin(literal) is not Literal:
        raise TypeError("Expected a string Literal")

    members = get_args(literal)
    if not members:
        raise ValueError("Expected a non-empty string Literal")

    values: list[str] = []
    for member in members:
        if not isinstance(member, str):
            raise TypeError("Expected every Literal member to be a string")
        values.append(member)
    return tuple(values)
