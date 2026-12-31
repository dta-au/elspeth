from functools import cache
from typing import Any

import yaml


def pipeline_text(loader: Any, node: Any, *, errors: str = "strict") -> str:
    text: str = loader.construct_scalar(node)
    try:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", errors)
    except UnicodeDecodeError as exc:
        raise yaml.constructor.ConstructorError(None, None, "found half of a surrogate pair", node.start_mark) from exc


@cache
def pipeline_loader(base: type[Any]) -> type[Any]:
    """Give each safe reader its own string constructor for user-written YAML."""
    loader: type[Any] = type("PipelineLoader", (base,), {})
    loader.add_constructor("tag:yaml.org,2002:str", pipeline_text)
    return loader
