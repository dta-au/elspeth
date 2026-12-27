"""Say what differs between the pipeline that started a run and the one that would resume it.

The text names steps and options. It holds no value and no fingerprint.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from elspeth.contracts.audited_url import read_recorded_url
from elspeth.contracts.enums import NodeType
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.security import SecretFingerprintError
from elspeth.core.canonical import canonical_json
from elspeth.core.config import recorded_credential, recorded_web_address, sanitize_node_config_for_audit
from elspeth.core.dag import ExecutionGraph

_IN_THE_QUERY = "in the query"


@dataclass(frozen=True, slots=True)
class _Options:
    """The recorded options of one step.

    Each credential stands apart under its place, with its fingerprint, or None
    if it was recorded without a key. Raw recorded values are retained only to
    compare them while building the value-free message.
    """

    plain: Mapping[str, object]
    credentials: Mapping[tuple[str, ...], str | None]
    unfingerprinted: Mapping[tuple[str, ...], str]

    def __post_init__(self) -> None:
        freeze_fields(self, "plain", "credentials", "unfingerprinted")

    def option_at(self, place: tuple[str, ...]) -> str:
        return place[0] if place[-1] == _IN_THE_QUERY else ".".join(place)


def _read(config: Mapping[str, object], plugin_name: str) -> _Options:
    plain: dict[str, object] = {}
    credentials: dict[tuple[str, ...], str | None] = {}
    unfingerprinted: dict[tuple[str, ...], str] = {}

    def without_credentials(value: object, path: tuple[str, ...]) -> object:
        if type(value) is list:
            return [without_credentials(item, (*path, str(place))) for place, item in enumerate(value)]
        if type(value) is not dict:
            return value
        rest: dict[str, object] = {}
        for key, item in value.items():
            credential = recorded_credential(key, item)
            if credential is None:
                rest[key] = without_credentials(item, (*path, key))
            else:
                name, fingerprint = credential
                place = (*path, name)
                credentials[place] = fingerprint
                if fingerprint is None and key == name and type(item) is str:
                    unfingerprinted[place] = item
        return rest

    # The node of an aggregation or collector holds the options of its plugin one level down.
    nested = config["options"] if "options" in config else None
    options = {**{key: value for key, value in config.items() if key != "options"}, **nested} if type(nested) is dict else dict(config)
    address = recorded_web_address(options, plugin_name)
    if address is not None:
        name, url = address
        options[name], withheld = read_recorded_url(url)
        credentials.update({(name, str(place), _IN_THE_QUERY): fingerprint for place, fingerprint in withheld.items()})
    for option, value in options.items():
        cleaned = without_credentials({option: value}, ())
        if type(cleaned) is dict:
            plain.update(cleaned)
    return _Options(plain, credentials, unfingerprinted)


def _step(node_id: str) -> str:
    """The id of a node ends in the hash of its options."""
    return node_id.rpartition("_")[0] or node_id


def _name(step: str) -> str:
    """The kind of a step and its name in the pipeline."""
    for kind in NodeType:
        prefix = "config_gate_" if kind is NodeType.GATE else f"{kind.value}_"
        if step.startswith(prefix):
            return f"{kind.value.replace('_', ' ')} '{step.removeprefix(prefix)}'"
    return f"'{step}'"


def _named(step: str, options: set[str]) -> str:
    return f"{_name(step)} ({', '.join(sorted(options))})" if options else _name(step)


def describe_changes(recorded: Mapping[str, Mapping[str, object]], graph: ExecutionGraph) -> str:
    """Say which steps and options differ from ``recorded``, the configuration of each node of the run, and what to put back."""
    at_the_start = {_step(node_id): (node_id, config) for node_id, config in recorded.items()}
    new, different = [], []
    key_added = key_removed = same_key = other_fingerprint = other_options = False
    nodes = sorted(graph.get_nx_graph().nodes())
    for node_id in nodes:
        step = _step(node_id)
        if step not in at_the_start:
            new.append(_name(step))
            continue
        recorded_id, config = at_the_start[step]
        info = graph.get_node_info(node_id)
        old = _read(config, info.plugin_name)
        try:
            current = json.loads(canonical_json(sanitize_node_config_for_audit(info.config, plugin_name=info.plugin_name)))
        except SecretFingerprintError:
            # The step holds a credential, and no key is set. The rest of its options is not compared.
            key_removed = key_removed or any(old.credentials.values())
            if recorded_id != node_id:
                different.append(_named(step, {old.option_at(place) for place in old.credentials}))
            continue
        now = _read(current, info.plugin_name)
        both = old.credentials.keys() & now.credentials.keys()
        # The same fingerprint at the same place needs the same key.
        same_key = same_key or any(
            old.credentials[place] is not None and old.credentials[place] == now.credentials[place] for place in both
        )
        if recorded_id == node_id:
            continue
        options = {
            name
            for name in old.plain.keys() | now.plain.keys()
            if name not in old.plain or name not in now.plain or old.plain[name] != now.plain[name]
        }
        options |= {now.option_at(place) for place in old.credentials.keys() ^ now.credentials.keys()}
        other_options = other_options or bool(options)
        for place in both:
            before, after = old.credentials[place], now.credentials[place]
            if before == after:
                if before is None and old.unfingerprinted.get(place) != now.unfingerprinted.get(place):
                    other_options = True
                    options.add(now.option_at(place))
                continue
            key_added = key_added or before is None
            key_removed = key_removed or after is None
            other_fingerprint = other_fingerprint or (before is not None and after is not None)
            options.add(now.option_at(place))
        different.append(_named(step, options))
    missing = [_name(step) for step in sorted(at_the_start.keys() - {_step(node_id) for node_id in nodes})]

    text = "".join(
        f"{what} since the start: {', '.join(steps)}. "
        for what, steps in (("New", new), ("Missing", missing), ("Changed", different))
        if steps
    )
    if key_removed:
        text += "The run started with ELSPETH_FINGERPRINT_KEY, and now it is not set. Set the old key again, and the run can be resumed. "
    elif key_added:
        text += "The run started without ELSPETH_FINGERPRINT_KEY, and now it is set. Remove it again, and the run can be resumed. "
    elif other_fingerprint and not same_key:
        text += (
            "ELSPETH_FINGERPRINT_KEY or a credential in these options is not the one that the run started with. "
            "Put the old one back, and the run can be resumed. "
        )
    if new or missing or other_options or same_key or not (key_removed or key_added or other_fingerprint):
        text += "Put the old steps and options back to resume the run. "
    return text
