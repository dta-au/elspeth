"""The exact secret values that ELSPETH itself put on the wire for a request."""

from __future__ import annotations

from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT

_MIN_BYTES = 16


class KnownSentValues:
    """Whole values named by the code that sends them; never fragments, never a guess from a field's name.

    The values can't be listed, printed or stored through this object.
    """

    __slots__ = ("__values",)

    def __init__(self, values: tuple[str, ...] = ()) -> None:
        if type(values) is not tuple or any(type(value) is not str for value in values):
            raise TypeError("KnownSentValues accepts only strings")
        encoded = {value.encode("utf-8") for value in values}
        # Longest first: a value that contains another one is replaced whole.
        self.__values = tuple(sorted((value for value in encoded if len(value) >= _MIN_BYTES), key=len, reverse=True))

    def combined(self, other: KnownSentValues) -> KnownSentValues:
        both = KnownSentValues()
        both.__values = tuple(sorted({*self.__values, *other.__values}, key=len, reverse=True))
        return both

    def replaced(self, content: bytes) -> bytes:
        for value in self.__values:
            content = content.replace(value, REDACTED_CREDENTIAL_TEXT.encode())
        return content

    def replaced_text(self, text: str) -> str:
        for value in self.__values:
            text = text.replace(value.decode("utf-8"), REDACTED_CREDENTIAL_TEXT)
        return text

    def __reduce_ex__(self, _protocol: object) -> str:
        raise TypeError("KnownSentValues cannot be serialized")


NO_KNOWN_SENT_VALUES = KnownSentValues()
