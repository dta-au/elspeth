"""In ELSPETH schemas a pattern beginning with ^ and ending with an unescaped $ means the whole value. Other patterns use search."""

import re
from collections.abc import Callable, Iterator
from typing import cast

from jsonschema import Draft202012Validator, ValidationError
from jsonschema.validators import extend


def _pattern(validator: Draft202012Validator, pattern: str, instance: object, schema: object) -> Iterator[ValidationError]:
    if not re.fullmatch(r"\^.*(?<!\\)(?:\\\\)*\$", pattern):
        yield from Draft202012Validator.VALIDATORS["pattern"](validator, pattern, instance, schema)
    elif isinstance(instance, str) and re.fullmatch(pattern, instance) is None:
        yield ValidationError("String must match the complete pattern")


SchemaValidator = cast(Callable[..., type[Draft202012Validator]], extend)(Draft202012Validator, {"pattern": _pattern})
