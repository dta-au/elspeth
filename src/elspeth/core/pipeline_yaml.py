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

    def compose_node(reader: Any, parent: Any, index: Any) -> Any:
        mark = reader.peek_event().start_mark
        node = base.compose_node(reader, parent, index)
        if index is None and isinstance(parent, yaml.MappingNode) and isinstance(node, yaml.ScalarNode):
            seen = vars(parent).setdefault("pipeline_keys", set())
            name = node.value if node.tag.endswith((":merge", ":value")) else reader.construct_object(node)
            if (node.tag.endswith(":merge"), name) in seen:
                raise yaml.YAMLError(f"{mark.name}: repeated key {name!r} on line {mark.line + 1}. Rename or remove it.")
            seen.add((node.tag.endswith(":merge"), name))
        return node

    loader.compose_node = compose_node if issubclass(base, yaml.SafeLoader) else base.compose_node
    return loader
