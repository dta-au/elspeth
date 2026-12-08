"""scenario.json contract for the composer battery (spec §2)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from evals.lib.battery_topology import TNode, Topology
from evals.lib.scenario_from_example import BUILD_FAILURE_SENTINELS, extract_structural_target

if TYPE_CHECKING:
    from elspeth.web.catalog.policy_view import PolicyCatalogView
    from elspeth.web.composer.redaction import SetPipelineArgumentsModel

_REQUIRED_KEYS = (
    "case",
    "example",
    "variant",
    "corpus_version",
    "surface",
    "canonical_arguments",
    "expected_topology",
    "option_assertions",
    "floor",
    "red_criteria",
    "green_criteria",
)
_FLOOR_KEYS = ("tool_bearing_calls", "components", "repairs", "backtracks", "derivation", "pre_calibration", "post_calibration")
_SURFACE_KEYS = ("required", "classifier_decision")


@dataclass
class Floor:
    tool_bearing_calls: int
    components: dict[str, int]
    repairs: int
    backtracks: int
    derivation: list[str]
    pre_calibration: int
    post_calibration: int | None


@dataclass(frozen=True)
class GreenCriteria:
    topology_matches_expected: bool = True
    must_discover_schema_before_first_mutation: bool = True
    is_valid: bool = True


def _load_criteria(path: Path, red: dict[str, Any], green: dict[str, Any]) -> GreenCriteria:
    """Check the policy recorded in the historical files and retain the switches the scorer uses."""
    if not isinstance(red, dict) or not isinstance(green, dict):
        raise ValueError(f"{path}: red_criteria and green_criteria must be objects")
    fixed_red = {"passivity_phrases", "build_failure_sentinels"}
    green_switches = {f.name for f in fields(GreenCriteria)}
    unknown = (red.keys() - fixed_red) | (green.keys() - green_switches - {"option_assertions_hold"})
    if unknown:
        raise ValueError(f"{path}: unknown criteria keys {sorted(unknown)}")
    if red.get("passivity_phrases", "rgr_default") != "rgr_default":
        raise ValueError(f"{path}: passivity_phrases must select rgr_default")
    if "build_failure_sentinels" in red:
        sentinels = red["build_failure_sentinels"]
        if (
            not isinstance(sentinels, list)
            or not all(isinstance(s, str) for s in sentinels)
            or tuple(s.lower() for s in sentinels) != BUILD_FAILURE_SENTINELS
        ):
            raise ValueError(f"{path}: build_failure_sentinels must match the shared scoring vocabulary")
    if any(not isinstance(v, bool) for v in green.values()):
        raise ValueError(f"{path}: green_criteria values must be booleans")
    if green.get("option_assertions_hold", True) is False:
        raise ValueError(f"{path}: option_assertions_hold must be true because topology matching enforces every option assertion")
    return GreenCriteria(**{k: v for k, v in green.items() if k in green_switches})


@dataclass
class Scenario:
    case: str
    example: str | None
    variant: str | None
    corpus_version: int
    surface_required: str
    classifier_decision: str
    canonical_arguments: dict[str, Any]
    expected_topology: dict[str, Any]
    option_assertions: list[list[Any]]
    floor: Floor
    green_criteria: GreenCriteria
    path: Path = field(default_factory=Path)


def load_scenario(path: Path) -> Scenario:
    doc = json.loads(Path(path).read_text())
    missing = [k for k in _REQUIRED_KEYS if k not in doc]
    if missing:
        raise ValueError(f"{path}: scenario missing keys {missing}")
    floor_doc = doc["floor"]
    fmissing = [k for k in _FLOOR_KEYS if k not in floor_doc]
    if fmissing:
        raise ValueError(f"{path}: floor missing keys {fmissing}")
    surface = doc["surface"]
    smissing = [k for k in _SURFACE_KEYS if k not in surface]
    if smissing:
        raise ValueError(f"{path}: surface missing keys {smissing}")
    return Scenario(
        case=str(doc["case"]),
        example=doc["example"],
        variant=doc["variant"],
        corpus_version=int(doc["corpus_version"]),
        surface_required=str(surface["required"]),
        classifier_decision=str(surface["classifier_decision"]),
        canonical_arguments=dict(doc["canonical_arguments"]),
        expected_topology=dict(doc["expected_topology"]),
        option_assertions=[list(a) for a in doc["option_assertions"]],
        floor=Floor(**{k: floor_doc[k] for k in _FLOOR_KEYS}),
        green_criteria=_load_criteria(path, doc["red_criteria"], doc["green_criteria"]),
        path=Path(path),
    )


def topology_to_dict(t: Topology) -> dict[str, Any]:
    return {
        "nodes": [{"kind": n.kind, "plugin": n.plugin, "extras": dict(n.extras)} for n in t.nodes],
        "edges": [[a, b, k] for a, b, k in t.edges],
    }


def topology_from_dict(d: Mapping[str, Any]) -> Topology:
    nodes = tuple(
        TNode(str(n["kind"]), n.get("plugin"), tuple(sorted((str(k), str(v)) for k, v in dict(n.get("extras") or {}).items())))
        for n in d["nodes"]
    )
    edges = tuple(sorted((int(a), int(b), str(k)) for a, b, k in d["edges"]))
    return Topology(nodes, edges)


def trained_operator_catalog() -> PolicyCatalogView:
    from elspeth.web.catalog.policy_view import PolicyCatalogView
    from elspeth.web.dependencies import create_catalog_service
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot

    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return PolicyCatalogView.for_trained_operator(catalog, snapshot)


def validate_canonical_arguments(args: Mapping[str, Any], *, catalog: PolicyCatalogView | None = None) -> SetPipelineArgumentsModel:
    """Validate argument shape and plugin availability for a battery or parity fixture."""
    from elspeth.web.composer.redaction import SetPipelineArgumentsModel
    from elspeth.web.plugin_policy.models import PluginId

    model = SetPipelineArgumentsModel.model_validate(dict(args))
    # A pipeline needs a terminal sink, but NOT a node: an ``llm`` source wired straight to a sink is a
    # complete, server-accepted pipeline (``examples/llm_source``), and requiring a node here forced a
    # passthrough into that scenario's canonical payload that no faithful live run would ever author.
    if not model.outputs:
        raise ValueError("canonical_arguments must declare at least one output")
    view = trained_operator_catalog() if catalog is None else catalog
    refs: set[PluginId] = set()
    if model.source is not None:
        refs.add(PluginId("source", model.source.plugin))
    if model.sources is not None:
        for named in model.sources.values():
            refs.add(PluginId("source", named.plugin))
    for node in model.nodes:
        if node.plugin is not None:
            refs.add(PluginId("transform", node.plugin))
    for output in model.outputs:
        refs.add(PluginId("sink", output.plugin))
    for plugin_id in sorted(refs, key=str):
        reason = view.unavailable_reason(plugin_id)
        if reason is not None:
            raise ValueError(f"plugin {plugin_id} unavailable to a trained operator ({reason})")
    return model


def extractor_cross_check(scenario: Scenario, repo_root: Path) -> list[str]:
    """The example extractor's node-kind multiset (fork→gate) must be ⊆ expected_topology's."""
    if not scenario.example:
        return []
    target = extract_structural_target(repo_root / scenario.example, scenario.variant)
    extracted: list[str] = ["gate" for _ in target["gates"]]
    extracted += ["coalesce" for _ in target["coalesce_nodes"]]
    extracted += ["aggregation" for _ in target["aggregations"]]
    extracted += ["transform" for _ in target["transforms"]]
    expected_kinds = [n["kind"] for n in scenario.expected_topology.get("nodes", [])]
    violations: list[str] = []
    for kind in set(extracted):
        if extracted.count(kind) > expected_kinds.count(kind):
            violations.append(f"extractor sees {extracted.count(kind)} x {kind}, expected_topology has {expected_kinds.count(kind)}")
    return violations


__all__ = [
    "Floor",
    "Scenario",
    "extractor_cross_check",
    "load_scenario",
    "topology_from_dict",
    "topology_to_dict",
    "trained_operator_catalog",
    "validate_canonical_arguments",
]
