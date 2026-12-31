"""Taught repairs, each paired with a rejected proposal and the literal correction.

``CASES`` holds one or more cases per closed validation code. A case submits a
rejected ``set_pipeline`` proposal, applies only what ``taught`` quotes from the
served repair, and submits again. ``UNPROVEN`` names every served repair that has
no such case, and ``WITHOUT_REPAIR`` every registered code that serves no repair,
each with its reason. ``test_taught_repairs.py`` compares the three with the live
registry and catalogue.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from elspeth.contracts.plugin_capabilities import ControlMode
from elspeth.web.composer.error_codes import NON_EMITTING_REGISTERED_ERROR_CODES
from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM, RAW_HTML_CLEANUP_USER_TERM
from tests.unit.web.composer.test_content_protection_route_contract import _pipeline as _protected_pipeline
from tests.unit.web.composer.test_fork_relay_real_config import _gate, _separate_fork_gates
from tests.unit.web.composer.test_set_pipeline_candidate import _linear_args, _structured_llm_args
from tests.unit.web.composer.test_set_pipeline_review_finalization import _wire_pending_tone_review

type Args = dict[str, Any]
type Build = Callable[[Path], Args]


@dataclass(frozen=True, slots=True)
class RepairCase:
    """``rejected`` emits ``code``; ``repaired`` changes only what ``taught`` says.

    A ``stored`` case validates saved state when proposal admission would
    refuse the input before the validator sees it.
    """

    id: str
    code: str
    rejected: Build
    repaired: Build
    taught: tuple[str, ...]
    stored: bool = False
    content_safety_mode: ControlMode | None = None


# --- proposal parts ------------------------------------------------------------------------------


def _graph(*nodes: Args, outputs: tuple[str, ...] = ("main",), on_success: str = "rows", schema: Args | None = None) -> Build:
    """A csv source, the given nodes and one json output per name."""

    def build(tmp_path: Path) -> Args:
        args = _linear_args(tmp_path)
        args["source"]["on_success"] = on_success
        if schema is not None:
            args["source"]["options"]["schema"] = deepcopy(schema)
        args["nodes"] = deepcopy(list(nodes))
        args["edges"] = []
        (output,) = args["outputs"]
        args["outputs"] = [
            output | {"sink_name": name, "options": output["options"] | {"path": f"outputs/{name}.jsonl"}} for name in outputs
        ]
        return args

    return build


def _edit(build: Build, change: Callable[[Args], None]) -> Build:
    def edited(tmp_path: Path) -> Args:
        args = build(tmp_path)
        change(args)
        return args

    return edited


def _source_schema(schema: Args) -> Callable[[Args], None]:
    def change(args: Args) -> None:
        args["source"]["options"]["schema"] = schema

    return change


def _step(node_id: str, reads: str, writes: str | None, **fields: Any) -> Args:
    return {
        "id": node_id,
        "node_type": "transform",
        "plugin": "passthrough",
        "input": reads,
        "on_success": writes,
        "on_error": "discard",
        "options": {"schema": {"mode": "observed"}},
    } | fields


def _without(node: Args, *names: str) -> Args:
    return {name: value for name, value in node.items() if name not in names}


def _route(gate_id: str = "route", **fields: Any) -> Args:
    return {
        "id": gate_id,
        "node_type": "gate",
        "on_error": "discard",
        "input": "rows",
        "condition": "row['text'] == 'a'",
        "routes": {"true": "main", "false": "main"},
    } | fields


def _coalesce(**fields: Any) -> Args:
    return {
        "id": "merge",
        "node_type": "coalesce",
        "input": "left",
        "branches": ["left", "right"],
        "policy": "require_all",
        "merge": "nested",
        "on_success": "main",
    } | fields


def _queue(node_id: str) -> Args:
    return {"id": node_id, "node_type": "queue", "input": node_id}


def _union(**fields: Any) -> Args:
    return {
        "id": "union",
        "node_type": "row_union",
        "input": "left_done",
        "branches": {"left": "left_done", "right": "right_done"},
        "on_success": "merged",
    } | fields


_FORK = _gate("fork_rows", "rows", ["left", "right"])
_AFTER = _step("after", "merged", "main")
_ARMS = (_step("left_arm", "left", "left_done"), _step("right_arm", "right", "right_done"))


def _union_graph(**fields: Any) -> Build:
    return _graph(_FORK, *_ARMS, _union(**fields), _AFTER)


def _merge_graph(**fields: Any) -> Build:
    return _graph(_FORK, _coalesce(**fields))


def _joined(coalesce_id: str) -> Build:
    """A coalesce whose reader names it by id, in front of an output called ``joined``."""
    return _graph(
        _FORK,
        _without(_coalesce(id=coalesce_id), "on_success"),
        _step("copy", coalesce_id, "joined"),
        outputs=("joined",),
    )


def _statistics(**fields: Any) -> Args:
    return {
        "id": "stats",
        "node_type": "aggregation",
        "plugin": "batch_stats",
        "input": "rows",
        "on_success": "main",
        "on_error": "discard",
        "output_mode": "transform",
        "options": {"value_field": "amount", "schema": {"mode": "observed"}},
    } | fields


_AMOUNT = {"mode": "flexible", "fields": ["amount: int", "text: str"]}


def _statistics_graph(**fields: Any) -> Build:
    return _graph(_statistics(**fields), schema=_AMOUNT)


_CONTENT = {"mode": "flexible", "fields": ["content: str"]}
_EXPLODE = _step("explode", "rows", "lines", plugin="line_explode", options={"source_field": "content", "schema": {"mode": "observed"}})


def _collector(**fields: Any) -> Args:
    return {
        "id": "collect_lines",
        "node_type": "collector",
        "plugin": "batch_stats",
        "input": "lines",
        "on_success": "main",
        "scope_name": "lines_scope",
        "scope_opener": "explode",
        "scope_policy": "require_all",
        "options": {"value_field": "line_index", "schema": {"mode": "observed"}},
    } | fields


def _collector_graph(**fields: Any) -> Build:
    return _graph(_EXPLODE, _collector(**fields), schema=_CONTENT)


def _llm(change: Callable[[Args], None] = lambda options: None, *, queries: bool = False) -> Build:
    """The structured LLM proposal, single-prompt unless ``queries``."""

    def build(tmp_path: Path) -> Args:
        args = _structured_llm_args(tmp_path)
        options = args["nodes"][0]["options"]
        if not queries:
            del options["queries"], options["pool_size"]
        change(options)
        return args

    return build


def _set(**fields: Any) -> Callable[[Args], None]:
    return lambda options: options.update(deepcopy(fields))


def _set_query(**fields: Any) -> Callable[[Args], None]:
    return lambda options: options["queries"][0].update(deepcopy(fields))


def _tone(*, own_template: bool, wired: bool = True) -> Build:
    def build(tmp_path: Path) -> Args:
        args = _structured_llm_args(tmp_path)
        (node,) = args["nodes"]
        if not own_template:
            del node["options"]["queries"][0]["template"]
        _wire_pending_tone_review(node)
        if not wired:
            del node["options"]["prompt_template_parts"]
        return args

    return build


def _forwarding(*, source: bool, relay: bool) -> Build:
    """source -> relay -> sink that requires ``text``; each flag declares ``text`` on that producer."""

    def fields(declared: bool) -> Args:
        return {"mode": "flexible", "fields": ["other: str", *(["text: str"] if declared else [])]}

    def change(args: Args) -> None:
        args["outputs"][0]["options"]["schema"] = {"mode": "observed", "required_fields": ["text"]}

    return _edit(_graph(_step("copy", "rows", "main", options={"schema": fields(relay)}), schema=fields(source)), change)


def _two_barriers(nodes: Callable[[Args, Args], list[Args]], second_reads: str) -> Build:
    left = _coalesce(id="merge_left", input="left_a", branches=["left_a", "left_b"])
    right = _coalesce(id="merge_right", input="right_a", branches=["right_a", "right_b", "left_a"], on_success="second")

    def change(args: Args) -> None:
        for output, field in zip(args["outputs"], ("left_a", second_reads), strict=True):
            output["options"]["schema"] = {"mode": "observed", "required_fields": [field]}

    return _edit(_graph(*nodes(left, right), outputs=("main", "second")), change)


_SHARED_FORK = _gate("fork_rows", "rows", ["left_a", "left_b", "right_a", "right_b"])


def _own_forks(left: Args, right: Args) -> list[Args]:
    fan_out, *forks = _separate_fork_gates(["right_a", "right_b"])
    return [fan_out | {"input": "rows"}, *forks, left, right | {"branches": ["right_a", "right_b"]}]


def _outputs(*names: str) -> Callable[[Args], None]:
    def change(args: Args) -> None:
        (output,) = args["outputs"]
        args["outputs"] = [output | {"sink_name": name} for name in names]

    return change


def _edge(**fields: Any) -> Callable[[Args], None]:
    return lambda args: args["edges"][0].update(fields)


def _edges(*edges: tuple[str, str, str]) -> Callable[[Args], None]:
    """Replace the edges with ``on_success`` edges given as (id, from, to)."""
    return lambda args: args.update(
        edges=[{"id": id_, "from_node": start, "to_node": end, "edge_type": "on_success", "label": None} for id_, start, end in edges]
    )


def _source(**fields: Any) -> Callable[[Args], None]:
    return lambda args: args["source"].update(fields)


def _csv_with_input_copy(args: Args) -> None:
    """A local file below the root of a standalone server, copied for a resume."""
    args["source"].update(plugin="csv", options={"path": "input.csv", "schema": {"mode": "observed"}, "snapshot_for_resume": True})


def _second_source(args: Args) -> None:
    """Two sources that publish to the same connection."""
    first = args.pop("source")
    args["sources"] = {"first": first, "second": deepcopy(first)}


def _named_source(name: str) -> Callable[[Args], None]:
    return lambda args: args.update(sources={name: args.pop("source")})


def _output_options(**fields: Any) -> Callable[[Args], None]:
    return lambda args: args["outputs"][0]["options"].update(fields)


def _drop_output_option(name: str) -> Callable[[Args], None]:
    return lambda args: args["outputs"][0]["options"].pop(name)


def _case(code: str, rejected: Build, repaired: Build, *taught: str, name: str | None = None, stored: bool = False) -> RepairCase:
    return RepairCase(code if name is None else f"{code}-{name}", code, rejected, repaired, taught, stored)


_SHIELD_ROW = {
    "kind": "pipeline_decision",
    "user_term": PROMPT_SHIELD_USER_TERM,
    "draft": "Add a prompt shield before the model reads the page.",
}
_LINEAR = _graph(_step("copy", "rows", "main"))
_GATED = _graph(_route())
_LEFT_UNION_FIELDS = {"mode": "flexible", "fields": ["x: int"]}


def _raw_html(*, review: bool) -> Build:
    scrape = {
        "id": "fetch",
        "node_type": "transform",
        "plugin": "web_scrape",
        "input": "rows",
        "on_success": "pages",
        "on_error": "discard",
        "options": {
            "schema": {"mode": "flexible", "fields": ["url: str"]},
            "url_field": "url",
            "content_field": "page",
            "fingerprint_field": "page_hash",
            "format": "text",
            "http": {"abuse_contact": "ops@agency.gov.au", "scraping_reason": "Public page review"},
        },
    }
    row = {"kind": "pipeline_decision", "user_term": RAW_HTML_CLEANUP_USER_TERM, "draft": "Drop the page text."}
    keep = _step(
        "keep",
        "pages",
        "main",
        plugin="field_mapper",
        options={"schema": {"mode": "observed"}, "select_only": True, "mapping": {"url": "url"}}
        | ({"interpretation_requirements": [row]} if review else {}),
    )
    return _graph(scrape, keep, schema={"mode": "flexible", "fields": ["url: str"]})


def _contact(address: str) -> Callable[[Args], None]:
    return lambda args: args["nodes"][0]["options"]["http"].update(abuse_contact=address)


def _typed_edge(args: Args, consumer_type: str) -> None:
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["amount: int"]}
    args["nodes"][0]["options"]["schema"] = {"mode": "flexible", "fields": [f"amount: {consumer_type}"]}


def _union_then_statistics(trigger: Args) -> Build:
    return _graph(_FORK, *_ARMS, _union(), _statistics(input="merged", trigger=trigger), schema=_AMOUNT)


def _two_scopes(*, second_scope: str = "more_scope", second_opener: str = "explode_more") -> Build:
    more = _EXPLODE | {"id": "explode_more", "input": "side", "on_success": "more_lines"}
    return _graph(
        _gate("copy_rows", "rows", ["first", "side"]),
        _EXPLODE | {"input": "first"},
        _collector(),
        more,
        _collector(id="collect_more", input="more_lines", on_success="other", scope_name=second_scope, scope_opener=second_opener),
        outputs=("main", "other"),
        schema=_CONTENT,
    )


def _protected_route(on_error: str) -> Build:
    def build(tmp_path: Path) -> Args:
        pipeline: Args = _protected_pipeline(tmp_path, on_error=on_error)
        (control,) = pipeline["nodes"]
        outputs = ("main", "rejected") if on_error == "rejected" else ("main",)
        return _graph(control, outputs=outputs)(tmp_path)

    return build


CASES: tuple[RepairCase, ...] = (
    *(
        RepairCase(
            f"content_protection_error_route_shares_output-{mode.value}-{route}",
            "content_protection_error_route_shares_output",
            _protected_route("main"),
            _protected_route(route),
            ("send rejected rows to a separate output or discard them", "Remove the step only when the message offers that choice"),
            content_safety_mode=mode,
        )
        for mode in (ControlMode.RECOMMEND, ControlMode.REQUIRED)
        for route in ("rejected", "discard")
    ),
    _case(
        "input_copy_requires_one_source",
        _edit(_edit(_LINEAR, _csv_with_input_copy), _second_source),
        _edit(_LINEAR, _csv_with_input_copy),
        "use one source",
    ),
    # --- node kinds and required fields ---
    _case(
        "transform_missing_on_success",
        _graph(_step("copy", "rows", None)),
        _LINEAR,
        "Set the transform's on_success to the next connection or sink name",
    ),
    *(
        _case(
            "gate_missing_on_error",
            _graph(_route(on_error=None)),
            _graph(_route(on_error=choice)),
            "Keep id, input, condition, routes and any fork_to",
            "Set on_error to a sink to keep rows",
            "'discard' for no output",
            "In a group, name the step that closes it to count the row as lost",
            "Ask the user",
            name=choice,
            stored=True,
        )
        for choice in ("discard", "main")
    ),
    _case("gate_missing_condition", _graph(_route(condition=None)), _GATED, "Set condition to a row expression"),
    _case(
        "gate_missing_routes",
        _graph(_route(condition="row['text']", routes=None)),
        _GATED,
        "Map 'true' and 'false' or each text label",
        "target 'fork' and set fork_to=[...]",
    ),
    _case("gate_condition_invalid", _graph(_route(condition="open('x')")), _GATED, "Set condition to a valid row expression"),
    _case(
        "gate_route_labels_mismatch",
        _graph(_route(routes={"yes": "main", "no": "main"})),
        _GATED,
        'use routes={"true": <destination>, "false": <destination>}',
        name="boolean",
    ),
    _case(
        "gate_route_labels_mismatch",
        _graph(_route(condition="len(row['text'])")),
        _graph(_route(condition="len(row['text']) > 3")),
        "If the condition returns a number, compare it with the intended value",
        name="numeric",
    ),
    _case(
        "gate_config_invalid",
        _graph(_route(options={"threshold": 3})),
        _GATED,
        "Remove the named keys from the gate's options",
    ),
    _case(
        "gate_on_error_unknown_sink",
        _graph(_route(on_error="nowhere")),
        _graph(_route(on_error="discard")),
        "Set the gate's on_error='discard'",
    ),
    _case(
        "gate_duplicate_fork_branch",
        _graph(_gate("fork_rows", "rows", ["left", "left", "right"]), _coalesce()),
        _merge_graph(),
        "Remove duplicate entries from the gate's fork_to list",
    ),
    _case(
        "structural_node_plugin_forbidden",
        _graph(_route(plugin="passthrough")),
        _GATED,
        "Re-emit the node with plugin=null",
    ),
    # --- routes ---
    _case(
        "source_on_success_dangling",
        _graph(_step("copy", "rows", "main"), on_success="nowhere"),
        _LINEAR,
        "Re-emit with on_success set to one of the connectivity facts' declared_sinks or consumable_connections",
    ),
    _case(
        "transform_on_success_dangling",
        _graph(_step("copy", "rows", "nowhere")),
        _LINEAR,
        "Re-emit with on_success set to one of the connectivity facts' declared_sinks or consumable_connections",
    ),
    _case(
        "aggregation_on_success_dangling",
        _statistics_graph(on_success="nowhere"),
        _statistics_graph(),
        "Re-emit with on_success set to one of the connectivity facts' declared_sinks or consumable_connections",
    ),
    _case(
        "transform_on_error_unknown_sink",
        _graph(_step("copy", "rows", "main", on_error="nowhere")),
        _LINEAR,
        "Set on_error='discard'",
    ),
    _case(
        "aggregation_on_error_unknown_sink",
        _statistics_graph(on_error="nowhere"),
        _statistics_graph(),
        "Set the aggregation's on_error='discard'",
    ),
    _case(
        "quarantine_unknown_output",
        _edit(_LINEAR, _source(on_validation_failure="rejects")),
        _edit(_graph(_step("copy", "rows", "main"), outputs=("main", "rejects")), _source(on_validation_failure="rejects")),
        "Declare the intended quarantine output",
    ),
    _case(
        "failure_route_required",
        _graph(_without(_step("copy", "rows", "main"), "on_error")),
        _LINEAR,
        "Supply the component's failure field with 'discard'",
    ),
    _case(
        "node_input_not_reachable",
        _graph(_step("copy", "rows", "main"), _step("late", "nowhere", "main")),
        _graph(_step("copy", "rows", "copied"), _step("late", "copied", "main")),
        "feeding this input from source.on_success, an upstream success connection",
    ),
    _case(
        "pipeline_cycle",
        _graph(_step("copy", "rows", "rows")),
        _LINEAR,
        "Point that route at a sink or at a connection read by a node further downstream",
    ),
    _case(
        "connection_sink_name_overlap",
        _graph(_step("first", "rows", "main"), _step("late", "main", "other"), outputs=("main", "other")),
        _graph(_step("first", "rows", "middle"), _step("late", "middle", "other"), outputs=("main", "other")),
        "rename the producer's on_success or routes destination and every consumer's corresponding input",
    ),
    _case(
        "duplicate_connection_consumer",
        _graph(_step("first", "rows", "main"), _step("late", "rows", "other"), outputs=("main", "other")),
        _graph(
            _gate("copy_rows", "rows", ["one", "two"]),
            _step("first", "one", "main"),
            _step("late", "two", "other"),
            outputs=("main", "other"),
        ),
        "For copies use a fork_to gate",
    ),
    _case(
        "edge_unknown_node",
        _edit(_linear_args, _edge(to_node="missing")),
        _linear_args,
        "with the edge corrected or dropped",
    ),
    # --- identities ---
    _case(
        "unknown_node_type",
        _graph(_FORK | {"node_type": "fork"}, _coalesce()),
        _merge_graph(),
        "forking is expressed with a GATE node",
    ),
    _case(
        "reserved_node_id",
        _graph(_step("source", "rows", "main")),
        _LINEAR,
        "Rename the node to a descriptive id",
    ),
    _case(
        "node_id_invalid",
        _graph(_step("copy rows", "rows", "main")),
        _LINEAR,
        "uses only letters, digits, underscores and hyphens",
    ),
    _case(
        "output_name_invalid",
        _graph(_step("copy", "rows", "Main"), outputs=("Main",)),
        _LINEAR,
        "Choose a lowercase sink_name",
    ),
    _case(
        "source_name_invalid",
        _edit(_LINEAR, _named_source("Bad Name")),
        _edit(_LINEAR, _named_source("orders")),
        "Choose a lowercase source name",
    ),
    _case(
        "node_id_collides_with_source_or_sink",
        _edit(_graph(_step("main", "rows", "main")), _edges(("out", "main", "main"))),
        _edit(_LINEAR, _edges(("out", "copy", "main"))),
        "Give the node an unused id. Update each input, branches value, edge and scope_opener that used the old id for the node",
        "Leave the routes and edges that meant the source or output as they are",
    ),
    _case(
        "node_id_collides_with_source_or_sink",
        _graph(_queue("main"), _step("copy", "main", "main"), on_success="main"),
        _graph(_queue("pool"), _step("copy", "pool", "main"), on_success="pool"),
        "A queue's own input and the routes that feed it change with its id",
        name="queue",
    ),
    # A coalesce without on_success is read by its id, so that reader's input changes in the same step.
    _case(
        "node_id_collides_with_source_or_sink",
        _joined("joined"),
        _joined("merged"),
        "Update each input, branches value, edge and scope_opener that used the old id for the node",
        name="read_by_id",
    ),
    _case(
        "queue_name_collision",
        _edit(_graph(_queue("orders"), _step("copy", "orders", "main"), on_success="orders"), _named_source("orders")),
        _edit(_graph(_queue("pool"), _step("copy", "pool", "main"), on_success="pool"), _named_source("orders")),
        "with an unused queue name distinct from source and sink names",
        "retarget every producer feeding the queue",
    ),
    _case(
        "checkpoint_ineligible",
        _edit(_LINEAR, _named_source("main")),
        _edit(_LINEAR, _named_source("orders")),
        "a name no other component uses",
        name="shared_name",
    ),
    _case(
        "checkpoint_ineligible",
        _edit(_linear_args, _edge(id=" ")),
        _linear_args,
        "Give every edge a non-blank id",
        name="blank_edge_id",
    ),
    _case(
        "duplicate_node_id",
        _graph(_step("copy", "rows", "middle"), _step("copy", "middle", "main")),
        _graph(_step("copy", "rows", "middle"), _step("copy_again", "middle", "main")),
        "unique node ids",
    ),
    _case("duplicate_output_name", _edit(_LINEAR, _outputs("main", "main")), _LINEAR, "unique"),
    _case(
        "duplicate_edge_id",
        _edit(_linear_args, lambda args: args["edges"].append(dict(args["edges"][0]))),
        _linear_args,
        "unique edge ids",
    ),
    _case("no_sinks_configured", _edit(_LINEAR, lambda args: args["outputs"].clear()), _LINEAR, "Include at least one outputs[] entry"),
    # --- coalesce ---
    _case(
        "coalesce_missing_branches",
        _merge_graph(branches=None),
        _merge_graph(),
        "Set branches to a mapping of fork branch name -> the connection ARRIVING at the coalesce",
    ),
    _case(
        "coalesce_branches_invalid",
        _merge_graph(branches=["left"]),
        _merge_graph(),
        "Set branches to every branch of the gate that forks these rows, each name once",
    ),
    _case(
        "coalesce_branches_invalid",
        _graph(_coalesce(input="rows", branches=["rows"])),
        _graph(_step("copy", "rows", "main")),
        "If the rows are not forked, remove the coalesce and route the previous step's on_success",
        name="no_fork",
    ),
    _case(
        "coalesce_config_invalid",
        _merge_graph(options={"schema": {"mode": "observed"}}),
        _merge_graph(),
        "without coalesce options",
    ),
    _case("coalesce_policy_invalid", _merge_graph(policy="most"), _merge_graph(), "Set policy to one of: require_all"),
    _case("coalesce_merge_invalid", _merge_graph(merge="zip"), _merge_graph(), "merge to one of: union, nested"),
    _case("coalesce_policy_quorum_unsupported", _merge_graph(policy="quorum"), _merge_graph(), "Set policy to one of: require_all"),
    _case("coalesce_merge_select_unsupported", _merge_graph(merge="select"), _merge_graph(), "merge to one of: union, nested"),
    _case(
        "coalesce_best_effort_requires_timeout",
        _merge_graph(policy="best_effort"),
        _merge_graph(policy="best_effort", timeout_seconds=30),
        "best_effort (requires timeout_seconds)",
    ),
    _case(
        "coalesce_on_success_must_be_sink",
        _graph(_FORK, _coalesce(on_success="merged"), _AFTER),
        _graph(_FORK, _coalesce(on_success=None), _step("after", "merge", "main")),
        "leave on_success null and use the coalesce ID as a downstream input or branches value",
    ),
    _case(
        "coalesce_on_success_unknown_sink",
        _merge_graph(on_success="nowhere"),
        _merge_graph(),
        "set the coalesce on_success to a sink name from outputs[]",
    ),
    _case(
        "coalesce_branch_alias_unreachable",
        _merge_graph(branches=["left", "centre"]),
        _merge_graph(),
        "Use the upstream gate's fork_to branch names, spelled exactly",
    ),
    _case(
        "coalesce_branch_unreachable",
        _graph(
            _FORK,
            *(arm | {"on_success": "main"} for arm in _ARMS),
            _coalesce(input="l", branches={"left": "left_done", "right": "right_done"}),
        ),
        _graph(_FORK, *_ARMS, _coalesce(input="left_done", branches={"left": "left_done", "right": "right_done"})),
        "that transform's on_success must be a unique connection name (NOT a sink)",
    ),
    # --- forks ---
    _case(
        "fork_roster_mismatch",
        _merge_graph(branches=["left", "right", "ghost"]),
        _merge_graph(),
        "exactly the gate's fork_to list",
    ),
    _case(
        "fork_branch_no_destination",
        _graph(_FORK, _step("left_arm", "left", "main")),
        _graph(_FORK, _step("left_arm", "left", "main"), _step("right_arm", "right", "other"), outputs=("main", "other")),
        "set each downstream transform/gate input to its gate fork_to name exactly",
    ),
    _case(
        "fork_mixed_closure_invalid",
        _graph(_gate("fork_rows", "rows", ["left", "right", "third"]), _coalesce(), outputs=("main", "third")),
        _merge_graph(),
        "Route every fork branch to the same coalesce/row_union",
    ),
    _case(
        "fork_mixed_closure_invalid",
        _graph(_gate("fork_rows", "rows", ["left", "right", "third"]), _coalesce(), outputs=("main", "third")),
        _graph(
            _gate("fork_rows", "rows", ["left", "right", "third"]),
            _step("left_arm", "left", "main"),
            _step("right_arm", "right", "main"),
            outputs=("main", "third"),
        ),
        "route every branch to a sink or an ordinary node",
        name="unbound",
    ),
    _case(
        "fork_multiple_closers_invalid",
        _two_barriers(lambda left, right: [_SHARED_FORK, left, right | {"branches": ["right_a", "right_b"]}], "right_a"),
        _two_barriers(_own_forks, "right_a"),
        "Give each barrier its own fork gate on a separate arm",
    ),
    _case(
        "fork_branch_multiple_barriers",
        _two_barriers(lambda left, right: [_SHARED_FORK, left, right], "left_a"),
        _two_barriers(_own_forks, "right_a"),
        "Give each barrier its own fork gate on a separate arm",
        "Remove or replace each stray claim",
        "update every downstream reference to a branch you rename or move",
    ),
    _case(
        "bound_region_sink_inside",
        _graph(
            _FORK,
            _step("left_arm", "left", "main"),
            _ARMS[1],
            _coalesce(input="right_done", branches={"left": "left", "right": "right_done"}),
        ),
        _graph(_FORK, *_ARMS, _coalesce(input="left_done", branches={"left": "left_done", "right": "right_done"})),
        "Route the in-region chain to the group's closer",
    ),
    _case(
        "bound_region_aggregation_invalid",
        _graph(
            _FORK,
            _statistics(input="left", on_success="left_done"),
            _coalesce(input="left_done", branches={"left": "left_done", "right": "right"}),
            schema=_AMOUNT,
        ),
        _graph(_statistics(on_success="totals"), _FORK | {"input": "totals"}, _coalesce(), schema=_AMOUNT),
        "Move the aggregation before the group's opener",
    ),
    # --- row_union ---
    _case(
        "row_union_config_invalid",
        _union_graph(policy="require_all"),
        _union_graph(),
        "Keep only id, node_type='row_union', input, branches, on_success",
    ),
    _case(
        "row_union_branches_invalid",
        _union_graph(branches={"left": "left_done"}),
        _union_graph(),
        "at least two unique branch names",
    ),
    _case(
        "row_union_branch_invalid",
        _graph(
            _gate("fork_rows", "rows", ["left arm", "right"]),
            _ARMS[0] | {"input": "left arm"},
            _ARMS[1],
            _union(branches={"left arm": "left_done", "right": "right_done"}),
            _AFTER,
        ),
        _union_graph(),
        "1-64 characters",
        "starts with a letter, a digit or one underscore",
        "Rename the matching fork_to branch",
        name="alias",
    ),
    _case(
        "row_union_branch_invalid",
        _graph(
            _FORK,
            _ARMS[0] | {"on_success": "__left"},
            _ARMS[1],
            _union(input="__left", branches={"left": "__left", "right": "right_done"}),
            _AFTER,
        ),
        _union_graph(),
        "starts with a letter, a digit or one underscore",
        "every route or input that uses the old name",
        name="connection",
    ),
    _case(
        "row_union_input_mismatch",
        _union_graph(input="right_done"),
        _union_graph(),
        "Set input to the first value in the ordered branches mapping",
    ),
    _case(
        "row_union_on_success_invalid",
        _union_graph(on_success=None),
        _union_graph(),
        "Set on_success to a downstream processing connection",
    ),
    _case(
        "row_union_branch_alias_unreachable",
        _union_graph(branches={"left": "left_done", "centre": "right_done"}),
        _union_graph(),
        "Use the upstream gate's fork_to branch names as the row_union branches keys",
    ),
    _case(
        "row_union_branch_unreachable",
        _graph(_FORK, _ARMS[0], _ARMS[1] | {"on_success": "main"}, _union(), _AFTER),
        _union_graph(),
        "Wire each branch transform's on_success to the matching row_union branches value",
    ),
    _case(
        "row_union_branch_not_downstream",
        _union_graph(input="right_done", branches={"left": "right_done", "right": "left_done"}),
        _union_graph(),
        "Wire each branches[alias] value through processing that starts at the matching gate fork branch",
    ),
    _case(
        "row_union_branch_aggregation_invalid",
        _graph(_FORK, _statistics(input="left", on_success="left_done"), _ARMS[1], _union(), _AFTER, schema=_AMOUNT),
        _graph(_statistics(on_success="totals"), _FORK | {"input": "totals"}, *_ARMS, _union(), _AFTER, schema=_AMOUNT),
        "Move the aggregation upstream of the fork that feeds the row_union",
    ),
    _case(
        "row_union_on_success_must_be_connection",
        _graph(_FORK, *_ARMS, _union(on_success="main")),
        _union_graph(),
        "Set row_union.on_success to a connection consumed by a downstream node, then route that node to the sink",
    ),
    _case(
        "row_union_on_success_dangling",
        _graph(_FORK, *_ARMS, _union()),
        _union_graph(),
        "Add a downstream processing node whose input equals row_union.on_success",
    ),
    _case(
        "row_union_schema_incompatible",
        _graph(
            _FORK,
            _ARMS[0] | {"options": {"schema": {"mode": "flexible", "fields": ["x: int"]}}},
            _ARMS[1] | {"options": {"schema": {"mode": "flexible", "fields": ["x: str"]}}},
            _union(),
            _AFTER,
            schema=_LEFT_UNION_FIELDS,
        ),
        _graph(
            _FORK,
            *(arm | {"options": {"schema": {"mode": "flexible", "fields": ["x: int"]}}} for arm in _ARMS),
            _union(),
            _AFTER,
            schema=_LEFT_UNION_FIELDS,
        ),
        "use a supported declaration matching the values",
    ),
    # --- aggregation ---
    _case(
        "aggregation_missing_plugin",
        _statistics_graph(plugin=None),
        _statistics_graph(),
        "Name the aggregation's plugin",
    ),
    _case("aggregation_output_mode_invalid", _statistics_graph(output_mode="each"), _statistics_graph(), "Set output_mode to 'transform'"),
    _case(
        "aggregation_expected_output_count_mode_invalid",
        _statistics_graph(output_mode="passthrough", expected_output_count=1),
        _statistics_graph(expected_output_count=1),
        "If transformed output is intended, choose output_mode='transform' and specify the expected count",
    ),
    _case(
        "aggregation_trigger_invalid",
        _statistics_graph(trigger={"count": 0}),
        _statistics_graph(trigger={"count": 5}),
        "trigger.count is a positive integer",
    ),
    _case(
        "aggregation_trigger_invalid",
        _statistics_graph(trigger={"condition": "row['amount'] > 5"}),
        _statistics_graph(trigger={"condition": "row['batch_count'] >= 5"}),
        "trigger.condition is a Boolean expression over row['batch_count'] and row['batch_age_seconds']",
        name="condition",
    ),
    _case(
        "aggregation_trigger_invalid",
        _statistics_graph(trigger={"timeout_seconds": 0}),
        _statistics_graph(trigger={"timeout_seconds": 60}),
        "trigger.timeout_seconds is a positive number",
        name="timeout",
    ),
    _case(
        "batch_transform_misplaced",
        _graph(_step("stats", "rows", "main", plugin="batch_stats", options=_statistics()["options"]), schema=_AMOUNT),
        _statistics_graph(),
        "node_type='aggregation' with explicit on_error",
    ),
    _case(
        "batch_required_fields_invalid",
        _statistics_graph(options=_statistics()["options"] | {"required_input_fields": ["amount"]}),
        _statistics_graph(options={"value_field": "amount", "schema": {"mode": "observed", "required_fields": ["amount"]}}),
        "Remove required_input_fields from the rejected node's options",
        "schema.required_fields",
    ),
    _case(
        "batch_value_field_not_numeric",
        _statistics_graph(plugin="batch_distribution_profile", options={"value_field": "text", "schema": {"mode": "observed"}}),
        _statistics_graph(plugin="batch_distribution_profile", options={"value_field": "amount", "schema": {"mode": "observed"}}),
        "Point value_field at a numeric field",
    ),
    # --- collector ---
    _case("collector_missing_scope", _collector_graph(scope_name=None), _collector_graph(), "Set scope_name (the scope identifier)"),
    _case("collector_scope_policy_invalid", _collector_graph(scope_policy="most"), _collector_graph(), "Set scope_policy to 'require_all'"),
    _case(
        "scope_opener_unknown", _collector_graph(scope_opener="missing"), _collector_graph(), "Set scope_opener to the multi-row transform"
    ),
    _case(
        "scope_opener_not_multi_row",
        _graph(_step("copy", "rows", "copied"), _EXPLODE | {"input": "copied"}, _collector(scope_opener="copy"), schema=_CONTENT),
        _graph(_step("copy", "rows", "copied"), _EXPLODE | {"input": "copied"}, _collector(), schema=_CONTENT),
        "Set scope_opener to an expanding transform",
    ),
    _case(
        "collector_has_trigger_invalid",
        _collector_graph(trigger={"count": 2}),
        _collector_graph(),
        "Remove the trigger field from the collector node",
    ),
    _case("collector_has_on_error_invalid", _collector_graph(on_error="discard"), _collector_graph(), "Remove on_error from the collector"),
    _case(
        "collector_missing_plugin",
        _collector_graph(plugin=None),
        _collector_graph(),
        "Set plugin on the collector node to a batch-aware transform",
    ),
    _case(
        "collector_plugin_not_batch_aware",
        _collector_graph(plugin="passthrough", options={"schema": {"mode": "observed"}}),
        _collector_graph(),
        "Set plugin to a batch-aware transform",
    ),
    _case("collector_config_invalid", _collector_graph(policy="require_all"), _collector_graph(), "Re-emit the collector with only"),
    _case(
        "collector_on_success_dangling",
        _collector_graph(on_success="nowhere"),
        _collector_graph(),
        "Set the collector's on_success to a declared sink name",
    ),
    _case(
        "scope_name_invalid",
        _collector_graph(scope_name="1 lines"),
        _collector_graph(),
        "Set scope_name to a name of 1-38 characters",
    ),
    _case(
        "node_scope_fields_unsupported",
        _graph(_step("copy", "rows", "main", scope_name="lines_scope")),
        _LINEAR,
        "Remove the scope_* fields from this node",
    ),
    # --- queue ---
    _case(
        "queue_config_invalid",
        _graph({"id": "buffer", "node_type": "queue", "input": "rows"}, _step("copy", "buffer", "main")),
        _graph({"id": "buffer", "node_type": "queue", "input": "buffer"}, _step("copy", "buffer", "main"), on_success="buffer"),
        "Re-emit the queue with id == input",
        "point each producer's on_success at the queue id",
    ),
    _case(
        "queue_no_consumer",
        _graph({"id": "buffer", "node_type": "queue", "input": "buffer"}, on_success="buffer"),
        _graph({"id": "buffer", "node_type": "queue", "input": "buffer"}, _step("copy", "buffer", "main"), on_success="buffer"),
        "Give one downstream node input='<queue id>'",
    ),
    # --- fields and schemas ---
    _case(
        "sink_contract_violation",
        _forwarding(source=False, relay=False),
        _forwarding(source=True, relay=False),
        "Trace a missing field back through forwarding nodes to the node or source that creates it",
        "declare the field as required in fields",
        name="forwarded",
    ),
    _case(
        "schema_contract_violation",
        _forwarding(source=False, relay=True),
        _forwarding(source=True, relay=True),
        "Trace a missing field back through forwarding nodes to the node or source that creates it",
        "declare the field as required in fields",
        name="forwarded",
    ),
    _case(
        "sink_locked_extras",
        _edit(_edit(_LINEAR, _source_schema(_AMOUNT)), _output_options(schema={"mode": "fixed", "fields": ["text: str"]})),
        _edit(_edit(_LINEAR, _source_schema(_AMOUNT)), _output_options(schema={"mode": "flexible", "fields": ["text: str"]})),
        "relax the sink schema (mode: flexible)",
    ),
    _case(
        "locked_input_extras",
        _graph(_step("copy", "rows", "main", options={"schema": {"mode": "fixed", "fields": ["text: str"]}}), schema=_AMOUNT),
        _graph(_step("copy", "rows", "main", options={"schema": {"mode": "flexible", "fields": ["text: str"]}}), schema=_AMOUNT),
        "relax the consumer schema (mode: flexible)",
    ),
    _case(
        "transform_contract_violation",
        _graph(
            _step(
                "compute",
                "rows",
                "main",
                plugin="line_explode",
                options={"source_field": "text", "output_field": "amount", "schema": {"mode": "observed"}},
            ),
            schema=_AMOUNT,
        ),
        _graph(
            _step(
                "compute",
                "rows",
                "main",
                plugin="line_explode",
                options={"source_field": "text", "output_field": "line_text", "schema": {"mode": "observed"}},
            ),
            schema=_AMOUNT,
        ),
        "rename this transform's output to a name the row does not already carry",
    ),
    _case(
        "coalesce_union_type_incompatible",
        _graph(
            _FORK,
            _ARMS[0] | {"options": {"schema": {"mode": "flexible", "fields": ["x: int"]}}},
            _ARMS[1] | {"options": {"schema": {"mode": "flexible", "fields": ["x: str"]}}},
            _coalesce(input="left_done", branches={"left": "left_done", "right": "right_done"}, merge="union"),
            schema=_LEFT_UNION_FIELDS,
        ),
        _graph(
            _FORK,
            *(arm | {"options": {"schema": {"mode": "flexible", "fields": ["x: int"]}}} for arm in _ARMS),
            _coalesce(input="left_done", branches={"left": "left_done", "right": "right_done"}, merge="union"),
            schema=_LEFT_UNION_FIELDS,
        ),
        "with matching types or distinct field names",
    ),
    _case(
        "coalesce_schema_mode_mixed",
        _graph(
            _FORK,
            _ARMS[0] | {"options": {"schema": {"mode": "flexible", "fields": ["x: int"]}}},
            _ARMS[1],
            _coalesce(input="left_done", branches={"left": "left_done", "right": "right_done"}, merge="union"),
            schema=_LEFT_UNION_FIELDS,
        ),
        _graph(
            _FORK,
            *(arm | {"options": {"schema": {"mode": "flexible", "fields": ["x: int"]}}} for arm in _ARMS),
            _coalesce(input="left_done", branches={"left": "left_done", "right": "right_done"}, merge="union"),
            schema=_LEFT_UNION_FIELDS,
        ),
        "Declare compatible fields on every branch's last node (mode: flexible)",
    ),
    _case(
        "source_data_contract_required",
        _edit(_LINEAR, _source_schema({"mode": "observed", "guaranteed_fields": ["text"]})),
        _edit(_LINEAR, _source_schema({"mode": "flexible", "fields": ["text: str"]})),
        "declare a runtime-enforced schema with mode 'flexible'",
    ),
    # --- plugin options and sinks ---
    _case(
        "plugin_options_invalid",
        _graph(_step("copy", "rows", "main", options={"schema": {"mode": "observed"}, "bogus": 1})),
        _LINEAR,
        "fix only the offending options, and re-emit",
    ),
    _case(
        "file_sink_write_policy_invalid",
        _edit(_LINEAR, _drop_output_option("collision_policy")),
        _edit(_LINEAR, _output_options(mode="write", collision_policy="auto_increment")),
        "Set options.mode='write' with collision_policy 'auto_increment'",
    ),
    _case(
        "sink_path_policy_invalid",
        _edit(_LINEAR, _output_options(path="/etc/out.jsonl")),
        _LINEAR,
        "Use a relative destination under outputs/",
    ),
    # --- prompts and reviews ---
    _case(
        "llm_system_prompt_missing",
        _llm(lambda options: options.pop("system_prompt")),
        _llm(),
        "set options.system_prompt",
    ),
    _case(
        "llm_user_prompt_missing",
        _llm(lambda options: (options.pop("prompt_template"), options["queries"][0].pop("template")), queries=True),
        _llm(queries=True),
        "set options.prompt_template (or the named queries' template)",
        stored=True,
    ),
    _case(
        "prompt_template_unbound_variables",
        _llm(_set(prompt_template="Classify {{ text }}")),
        _llm(),
        "Rewrite each bare name as '{{ row.<name> }}'",
        name="single",
        stored=True,
    ),
    _case(
        "prompt_template_unbound_variables",
        _llm(_set_query(input_fields={"body": "text"}, template="Classify {{ body }}"), queries=True),
        _llm(_set_query(input_fields={"body": "text"}, template="Classify {{ row.body }}"), queries=True),
        "Rewrite each bare name as '{{ row.<name> }}'",
        "In a query's template, <name> is a key of that query's input_fields",
        name="aliased_query",
        stored=True,
    ),
    _case(
        "query_template_unbound_row_fields",
        _llm(_set_query(template="Classify {{ row.body }}"), queries=True),
        _llm(_set_query(input_fields={"body": "text"}, template="Classify {{ row.body }}"), queries=True),
        "Bind each missing name in that query's input_fields",
        stored=True,
    ),
    _case(
        "prompt_template_undeclared_row_fields",
        _llm(_set(prompt_template="Classify {{ row.txet }}")),
        _llm(),
        "Rewrite each reference to a field the node already declares",
        stored=True,
    ),
    _case(
        "query_input_columns_undeclared",
        _llm(_set_query(input_fields={"text": "txet"}), queries=True),
        _llm(queries=True),
        "at a column the node already declares",
        stored=True,
    ),
    _case(
        "vague_term_query_override",
        _tone(own_template=True),
        _tone(own_template=False),
        "Keep per-query templates off this node: remove any it has",
    ),
    _case(
        "vague_term_unwired",
        _tone(own_template=False, wired=False),
        _tone(own_template=False),
        "author prompt_template_parts as an ordered list of parts",
        name="wire",
    ),
    _case(
        "vague_term_unwired",
        _tone(own_template=False, wired=False),
        _llm(lambda options: options["queries"][0].pop("template"), queries=True),
        "Or drop the interpretation_requirements row and write the term as plain prose",
        name="drop",
    ),
    _case(
        "interpretation_review_contract_unsatisfied",
        _raw_html(review=False),
        _raw_html(review=True),
        "On the cleanup field_mapper node, add options.interpretation_requirements",
    ),
    _case(
        "interpretation_requirements_invalid",
        _llm(_set(interpretation_requirements=[_SHIELD_ROW | {"draft": ""}])),
        _llm(_set(interpretation_requirements=[_SHIELD_ROW])),
        "Correct the malformed entry and send it again: each entry is an object {kind, user_term, draft} with non-empty string values",
    ),
    # --- more shared names ---
    _case(
        "duplicate_connection_producer",
        _graph(_FORK, _ARMS[0] | {"on_success": "done"}, _ARMS[1] | {"on_success": "done"}, _step("after", "done", "main")),
        _graph(
            _FORK,
            *_ARMS,
            _coalesce(input="left_done", branches={"left": "left_done", "right": "right_done"}, on_success=None),
            _step("after", "merge", "main"),
        ),
        "To join a fork's branches, use a coalesce or row_union",
    ),
    _case(
        "duplicate_connection_producer",
        _edit(_graph(_step("copy", "rows", "main")), _second_source),
        _edit(_graph(_queue("rows"), _step("copy", "rows", "main")), _second_source),
        "add a queue whose id and input are both that name",
        name="independent",
    ),
    _case(
        "scope_name_duplicate",
        _two_scopes(second_scope="lines_scope"),
        _two_scopes(),
        "Give each collector its own unique scope_name",
    ),
    _case(
        "scope_opener_duplicate",
        _two_scopes(second_opener="explode"),
        _two_scopes(),
        "Point each collector's scope_opener at its own multi-row transform",
    ),
    _case(
        "web_scrape_http_identity_invalid",
        _edit(_raw_html(review=True), _contact("ops@example.com")),
        _raw_html(review=True),
        "Ask the operator for the deployment's abuse contact email",
    ),
    _case(
        "edge_field_type_incompatible",
        _edit(_LINEAR, lambda args: _typed_edge(args, "str")),
        _edit(_LINEAR, lambda args: _typed_edge(args, "int")),
        "Match the actual producer type",
    ),
    _case(
        "source_path_policy_invalid",
        _edit(_LINEAR, lambda args: args["source"]["options"].update(path="/etc/input.csv")),
        _LINEAR,
        "use a path inside the configured data root",
    ),
    _case(
        "connection_label_invalid",
        _edit(_graph(_step("copy", "bad name", "main")), _source(on_success="bad name")),
        _LINEAR,
        "Rename both ends of a connection together",
    ),
    _case(
        "row_union_downstream_group_invalid",
        _union_then_statistics({"count": 2}),
        _union_then_statistics({}),
        "use trigger: {} so only end_of_source flushes",
    ),
    _case(
        "row_union_nested_fork_invalid",
        _graph(
            _FORK,
            _gate("inner", "left", ["one", "two"]),
            _step("one_arm", "one", "left_done"),
            _step("two_arm", "two", "side"),
            _ARMS[1],
            _union(),
            _AFTER,
            outputs=("main", "side"),
        ),
        _graph(
            _gate("fan_out", "rows", ["union_rows", "two"]),
            _FORK | {"input": "union_rows"},
            *_ARMS,
            _union(),
            _AFTER,
            _step("two_arm", "two", "side"),
            outputs=("main", "side"),
        ),
        "fan-out outside all bound regions, before the row_union fork",
    ),
    _case(
        "aws_s3_endpoint_url_not_allowed",
        _edit(_LINEAR, _source(plugin="aws_s3", options={"bucket": "b", "key": "k", "endpoint_url": "https://s3.internal"})),
        _LINEAR,
        "Remove endpoint_url",
    ),
)

# ``rejected`` here is the repair with one taught step left out.
PARTIAL_REPAIRS: tuple[RepairCase, ...] = (
    _case(
        "fork_branch_multiple_barriers",
        _two_barriers(_own_forks, "left_a"),
        _two_barriers(_own_forks, "right_a"),
        "update every downstream reference to a branch you rename or move",
    ),
    _case(
        "sink_contract_violation",
        _forwarding(source=False, relay=True),
        _forwarding(source=True, relay=True),
        "Trace a missing field back through forwarding nodes to the node or source that creates it",
    ),
    _case(
        "gate_route_labels_mismatch",
        _graph(_route(condition="len(row['text'])", routes={"true": "main", "false": "main"})),
        _graph(_route(condition="len(row['text']) > 3")),
        "If the condition returns a number, compare it with the intended value",
    ),
)

# Reasons why a code has no case above. A new code needs a case; an entry here is a decision a reviewer can see.
_UNPROVEN_REASONS: Mapping[str, frozenset[str]] = {
    "Historical codes that nothing emits now.": frozenset(
        {
            "gate_condition_ignores_stated_threshold",
            "interpretation_review_draft_malformed",
        }
    ),
    "A whole proposal is refused under another code first; an edit tool or a saved graph can still produce these.": frozenset(
        {
            "aggregation_missing_on_error",
            "contract_config_invalid",
            "diff_baseline_unavailable",
            "no_source_configured",
            "pipeline_decision_unregistered",
            "row_union_name_invalid",
            "row_union_timeout_invalid",
            "transform_missing_on_error",
        }
    ),
    "Only an edit tool produces these.": frozenset(
        {
            "batch_dependency_refused",
            "edge_not_found",
            "edge_not_lowerable",
            "edge_route_conflict",
            "node_not_found",
            "node_routing_patch_invalid",
            "output_not_found",
            "queries_patch_omits_existing",
            "routing_only_edit_invalid",
            "server_owned_review_protected",
            "source_binding_locked",
            "source_not_found",
            "splice_derivation_conflict",
            "splice_ids_not_distinct",
            "splice_replay_conflict",
            "splice_topology_unsupported",
            "splice_validation_failed",
        }
    ),
    "Plugin availability, credentials and secrets: an operator or the user supplies the repair.": frozenset(
        {
            "credential_literal_forbidden",
            "credential_unavailable",
            "disallowed_secret_ref",
            "missing_secret_ref",
            "plugin_not_allowed_on_web",
            "plugin_not_enabled",
            "plugin_not_installed",
            "plugin_unavailable",
            "profile_unavailable",
            "secret_context_unavailable",
            "secret_target_required",
            "secret_target_unsupported",
            "unauthorized_secret_ref",
        }
    ),
    "Stored files: the repair needs a real session and its files.": frozenset(
        {
            "blob_quota_exceeded",
            "file_inject_content_not_uploaded",
            "inline_prompt_too_long",
            "inline_source_comparison_incomplete",
            "inline_source_content_conflict",
            "inline_source_csv_inspection_failed",
            "llm_authored_inline_blob_content",
            "provider_config_path_policy_invalid",
            "source_binding_context_unavailable",
            "source_blob_changed",
            "source_blob_duplicate",
            "source_blob_encoding_invalid",
            "source_blob_identity_invalid",
            "source_blob_plugin_required",
            "source_blob_review_required",
            "source_blob_unavailable",
            "source_file_review_required",
            "source_file_review_stale",
        }
    ),
    "Graph and field shapes not built here yet.": frozenset(
        {
            "collector_nested_output_invalid",
            "contract_probe_failed",
            "field_name_header_spelling",
            "field_name_lookup_unreachable",
            "on_error_closer_out_of_region",
            "query_generated_fields_required",
            "review_reconciliation_failed",
            "semantic_contract_violation",
            "transform_declared_output_not_guaranteed",
        }
    ),
    "Proven with real session files in test_source_rebind_fit.py.": frozenset(
        {
            "source_binding_ambiguous",
            "source_options_file_mismatch",
        }
    ),
    "The graph build of the run check produces it, not a proposal. Proven in test_shared_output_target.py.": frozenset(
        {
            "outputs_share_write_target",
        }
    ),
}
UNPROVEN: frozenset[str] = frozenset().union(*_UNPROVEN_REASONS.values())

# Registered codes that serve no repair text, with the reason none is taught here.
_WITHOUT_REPAIR_REASONS: Mapping[str, frozenset[str]] = {
    "Registered, but nothing emits it.": NON_EMITTING_REGISTERED_ERROR_CODES,
    "The graph checks emit it and serve no repair, also to a proposal. The repair text is still owed.": frozenset(
        {
            "coalesce_timeout_invalid",
            "contract_probe_deferred",
            "edge_route_mismatch",
            "failsink_chain",
            "failsink_ineligible_plugin",
            "failsink_self_reference",
            "failsink_unknown_output",
            "fork_branch_declared_by_multiple_gates",
            "gate_fork_route_without_fork_to",
            "gate_fork_to_empty",
            "gate_fork_to_without_fork_route",
            "gate_route_target_unknown",
            "gate_routes_empty",
            "node_timeout_unsupported",
            "pipeline_collection_cap_exceeded",
            "transform_missing_plugin",
            "transform_string_input_field_type_incompatible",
            "transform_unexpected_condition",
            "transform_unexpected_routes",
            "value_transform_result_type_incompatible",
            "web_scrape_auth_unavailable",
        }
    ),
    "Plugin policy and run checks: the message or the operator names the repair.": frozenset(
        {
            "aws_s3_source_profile_required",
            "empty_pipeline",
            "fabricated_secret",
            "llm_base_url_not_allowed",
            "llm_tracing_not_allowed",
            "missing_sink",
            "missing_source",
            "power_automate_origin_not_allowed",
            "profile_alias_used_as_bucket",
            "required_control_coverage",
            "required_control_unavailable",
            "resolved_pipeline_config_oversized",
            "runtime_plugin_instantiation_failed",
            "runtime_plugin_placement_invalid",
            "runtime_preflight_failed",
            "secret_ref_outside_credential_option",
            "secret_ref_unaccounted",
            "secret_ref_unaddressable",
            "source_data_contract_analysis_limit_exceeded",
            "state_shape_materialization",
            "web_fetch_private_network_not_allowed",
            "web_fetch_resource_config_invalid",
            "web_fetch_resource_limit_exceeded",
            "web_scrape_private_network_not_allowed",
        }
    ),
    "Preview diagnostics carry their own suggested repair or state a fact.": frozenset(
        {
            "aggregation_numeric_value_field_type_mismatch_against_source_schema",
            "csv_duplicate_headers",
            "csv_fixed_schema_omits_observed_columns",
            "csv_source_blob_header_mismatch",
            "csv_source_field_resolution_error",
            "declared_input_type_mismatch_against_source_schema",
            "gate_expression_preview_memory_exhaustion",
            "gate_expression_type_mismatch_against_source_schema",
            "gate_expression_unbounded_string_amplification",
            "runtime_preflight_not_run",
            "source_inspection_failed",
        }
    ),
    "An edit, file, review or import call was refused; its message carries the detail.": frozenset(
        {
            "blob_bound_delete",
            "blob_bound_update",
            "blob_content_size_limit",
            "credential_material_rejected",
            "duplicate_component_identity",
            "edit_too_large",
            "edited_text_too_large",
            "empty_old",
            "hash_mismatch_inline_blob_content",
            "import_prompt_file_unverified",
            "import_prompt_files_missing",
            "inline_blob_field_path_invalid",
            "inline_blob_id_invalid",
            "inline_blob_missing",
            "inline_blob_not_ready",
            "inline_blob_not_text",
            "inline_blob_session_required",
            "inspection_response_too_large",
            "interpretation_review_blocked",
            "interpretation_review_drift",
            "interpretation_review_orphaned",
            "interpretation_review_pending",
            "interpretation_slot",
            "invalid_metadata_name",
            "invalid_target_text",
            "invalid_utf8",
            "malformed_inline_blob_content",
            "missing_inline_blob_content",
            "not_ready_inline_blob_content",
            "oversized_inline_blob_content",
            "part_invalid",
            "part_not_found",
            "prompt_file_too_large",
            "prompt_template_parts_required",
            "round_trip_unavailable",
            "source_still_referenced",
            "substring_not_found",
            "substring_not_unique",
            "target_changed",
            "unsupported_target",
        }
    ),
    "The call, turn or stored record failed, not the pipeline it describes.": frozenset(
        {
            "advisor_signoff_blocked",
            "approval_batch_not_atomic",
            "approval_proposal_pending",
            "argument_canonicalization_failed",
            "argument_error",
            "canonical_schema",
            "canonicalization",
            "credential_material",
            "discovery_only",
            "duplicate_resolved_interpretation",
            "inspect_after_uncheckpointed_mutation",
            "invalid_arguments",
            "invalid_wire_envelope",
            "missing_required_path",
            "model_validation",
            "prompt_budget",
            "proof_repair_exhausted",
            "proposal_blob_reference_malformed",
            "proposal_resource_unavailable",
            "proposal_tool_not_eligible",
            "rate_cap_per_session_day",
            "rate_cap_per_term",
            "schema_bound",
            "schema_shape",
            "schema_validation",
            "semantic_rule",
            "terminal_call_not_alone",
            "tool_not_offered",
            "validation_error",
            "wire_envelope",
            "wire_json_bounds",
            "wire_json_invalid",
            "wire_not_object",
        }
    ),
}
WITHOUT_REPAIR: frozenset[str] = frozenset().union(*_WITHOUT_REPAIR_REASONS.values())
