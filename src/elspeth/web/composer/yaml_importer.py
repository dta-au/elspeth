"""Runtime YAML to composer-state import helpers.

This is the reverse of the subset emitted by ``yaml_generator`` for hard-mode
replay. It reconstructs the declarative routing fields needed by validate and
execute; editor-only UI edges are intentionally left empty.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from math import isfinite
from typing import Any, Literal, cast

import yaml
from pydantic import JsonValue
from rfc8785 import CanonicalizationError, IntegerDomainError

from elspeth.contracts.blobs_inline import is_headless_blob_ref_fragment
from elspeth.contracts.enums import OutputMode
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.config import MAX_IN_MEMORY_PIPELINE_YAML_DEPTH
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    NodeType,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.tools import _options_with_default_llm_reviews

# Share explicit failure-choice validation with Composer authoring tools;
# importing YAML must not manufacture a policy the author did not choose.
from elspeth.web.composer.tools._common import (
    MAX_IMPORT_ERROR_CHARS,
    FailureRouteChoiceError,
    ResolvedFailureRoute,
    SuppliedFailureRoute,
    resolve_failure_route_choice,
    scrape_header_refusal,
)
from elspeth.web.composer.tools.blobs import _structured_prompt_template_refusal

MAX_RUNTIME_YAML_IMPORT_CHARS = 524_288
# A longer whole number is refused before anything writes it: Python writes at most 4,300 digits. A shorter one
# that a saved pipeline cannot hold is refused later, with the name of its field.
_MAX_READABLE_INTEGER_BITS = 14_000
_UNREADABLE_VALUE = (
    "YAML parse failed: a date, time or number in the document cannot be read, for example a date that does not exist "
    "or a number with thousands of digits. Correct it, or put it in quotes if it is text"
)
_UNSUPPORTED_COALESCE_FIELDS = frozenset(
    {
        "union_collision_policy",
        "quorum_count",
        "select_branch",
    }
)
# Importer-owned classification of every current runtime envelope field. These
# sets name fields the parser actually consumes; they are deliberately NOT
# derived from ``model_fields`` because doing so would authorize a newly added
# runtime field before the importer had code to preserve it. The helper below
# intersects this classification with the live runtime models, so deletions are
# also fail-closed. Plugin-owned ``options`` values remain open, while their
# mapping keys must obey the JSON persistence contract below.
_CONSUMED_RUNTIME_FIELDS_BY_SECTION: dict[str, frozenset[str]] = {
    "aggregations": frozenset(
        {"name", "plugin", "input", "on_success", "on_error", "trigger", "output_mode", "expected_output_count", "options"}
    ),
    "coalesce": frozenset({"name", "branches", "policy", "merge", "timeout_seconds", "on_success"}),
    "gates": frozenset({"name", "input", "condition", "routes", "on_error", "fork_to"}),
    "row_unions": frozenset({"name", "branches", "on_success", "timeout_seconds"}),
    "sinks": frozenset({"plugin", "options", "on_write_failure"}),
    "sources": frozenset({"plugin", "on_success", "options"}),
    "transforms": frozenset({"name", "plugin", "input", "on_success", "on_error", "options"}),
}
_DECLINED_RUNTIME_FIELDS_BY_SECTION: dict[str, frozenset[str]] = {
    "coalesce": _UNSUPPORTED_COALESCE_FIELDS,
}
_COLLECTOR_FIELDS = frozenset({"name", "plugin", "input", "on_success", "options"})
_SCOPE_FIELDS = frozenset({"name", "opener", "closer", "policy"})
# Recognised top-level pipeline sections. A parsed document that is a
# mapping but shares none of these keys is not a pipeline export at all
# (see the guard in composition_state_from_runtime_yaml).
#
_PIPELINE_SECTION_KEYS = frozenset(
    {"sources", "transforms", "gates", "row_unions", "aggregations", "coalesce", "queues", "sinks", "collectors", "scopes"}
)

# Sections that are DELIBERATELY dropped, with the ratified decision that says
# so. This is not the same act as declining to support a section: the composer's
# own export already omits ``landscape`` on purpose — "URL comes from
# WebSettings.get_landscape_url() at execution time (security fix S1)",
# yaml_generator.py:392 — so an imported document's audit URL must NOT survive
# into composer state, and refusing the document instead would make 81 of the 94
# shipped example YAMLs unimportable. A false reject there is worse than the
# silent drop this change exists to remove.
#
# Membership here requires a decision to point at. An entry whose justification
# is only "the importer happens not to read it" belongs below, not here.
_INTENTIONALLY_DROPPED_SECTIONS: dict[str, str] = {
    "landscape": "the audit URL comes from the deployment at execution time (yaml_generator.py:392, security fix S1)",
}

# ``payload_store`` is dropped only while it holds nothing but these keys, by the
# same decision as ``landscape``: the deployment supplies both at execution time
# (``WebSettings.get_payload_store_path``, read by ``ExecutionServiceImpl`` when a
# run starts), so a file's folder must never reach the server. A payload folder
# belongs to one audit database, so each of the 105 shipped example configs names
# its own; refusing the section would make all of them unimportable, including
# the 66 that import without it. The deployment's store is a filesystem one, so a
# ``backend`` of another value states a wish that the drop would lose, as does any
# other key, such as ``retention_days`` or ``shared``: the import is refused and
# names it.
_DEPLOYMENT_PAYLOAD_STORE_KEYS = frozenset({"backend", "base_path"})

# Top-level sections the composer cannot import, including runtime-modelled
# sections plus the explicitly invalid singular source and metadata surfaces.
# ``CompositionState`` carries sources, nodes, edges and outputs and has no
# field any of these could land in (its dataclass fields are nodes/edges/
# outputs/metadata/version/sources), so importing them would mean
# inventing state the composer cannot round-trip — which is how they came to be
# dropped in the first place.
#
# Declining is legitimate. Declining SILENTLY is not: a shipped example
# (a retrieval query pipeline, since removed) lost its
# ``commencement_gates`` — an admission control gating the run on a non-empty
# corpus — and the import reported success (elspeth-9482eda744). This mapping
# turns each drop into a named refusal, extending the ruling on
# elspeth-6421ffa028 ("parse it, or reject the document naming the unsupported
# section — never drop it") from the one section that ticket covered to every
# section the settings model defines.
_DECLINED_SECTION_REASONS: dict[str, str] = {
    "checkpoint": "run-execution settings are not part of a composition",
    "collection_probes": "dependency preflight is a run concern, not a pipeline topology",
    "commencement_gates": "run-admission control is not part of a composition",
    "concurrency": "run-execution settings are not part of a composition",
    "default_llm_profile": "LLM profile selection is deployment configuration",
    "depends_on": "cross-pipeline dependencies are a run concern",
    "llm_profiles": "LLM profiles are deployment configuration, not pipeline topology",
    "metadata": "runtime pipeline YAML cannot represent Composer metadata on export",
    "max_bound_region_depth": "run-execution settings are not part of a composition",
    "max_expand_group_width": "run-execution settings are not part of a composition",
    "rate_limit": "run-execution settings are not part of a composition",
    "replay_from": "replay selection is a run invocation concern",
    "retry": "run-execution settings are not part of a composition",
    "run_mode": "run mode is a run invocation concern",
    "source": "the singular source surface was deleted by ADR-025; use named sources",
    "telemetry": "telemetry is deployment configuration",
}


@trust_boundary(
    tier=3,
    source="operator-supplied runtime pipeline YAML document (untrusted import payload)",
    source_param="doc",
    suppresses=("R1", "R5"),
    invariant=(
        "raises RuntimeYamlImportError naming every top-level key the composer neither imports nor "
        "intentionally drops, and every payload_store key the deployment does not supply; "
        "a section is never dropped silently"
    ),
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_reject_unimportable_sections_refuses_a_declined_section_by_name",
    test_fingerprint="4da1ef30fbf924dacfe63db077385076afcef93cca41512cb1b555d88026ab0d",
)
def _reject_unimportable_sections(doc: Mapping[Any, object]) -> None:
    """Refuse every top-level key the composer cannot faithfully classify.

    DERIVED from ``ElspethSettings.model_fields``, never restated: the previous
    hand-written subset silently discarded the fifteen sections outside it, and
    adding the missing names by hand would have rebuilt the same defect for the
    sixteenth. Keys outside the settings model are typos or foreign sections and
    need the same fail-closed treatment. A section this module has no opinion
    about is a hard error rather than a quiet drop, so either kind of new key
    arrives as a refusal naming itself until someone classifies it.
    """
    from elspeth.core.config import ElspethSettings

    keys = tuple(key for key in doc if key != "payload_store")  # Classified by its own keys below.
    non_string = sorted(f"{key!r} ({type(key).__name__})" for key in keys if not isinstance(key, str))
    string_keys = tuple(key for key in keys if isinstance(key, str))
    modelled = frozenset(ElspethSettings.model_fields)
    unknown = sorted(
        key
        for key in string_keys
        if key not in modelled
        and key not in _PIPELINE_SECTION_KEYS
        and key not in _INTENTIONALLY_DROPPED_SECTIONS
        and key not in _DECLINED_SECTION_REASONS
    )
    declined = sorted(
        key
        for key in string_keys
        if key in _DECLINED_SECTION_REASONS
        or (key in modelled and key not in _PIPELINE_SECTION_KEYS and key not in _INTENTIONALLY_DROPPED_SECTIONS)
    )
    conflicts = []
    if "source" in string_keys and "sources" in string_keys:
        conflicts.append("conflicting keys ['source', 'sources']")

    parts = []
    if non_string:
        parts.append(f"non-string keys {non_string}")
    if unknown:
        parts.append(f"unknown keys {unknown}")
    if declined:
        details = "; ".join(
            f"{section} ({_DECLINED_SECTION_REASONS.get(section, 'not supported by the composer')})" for section in declined
        )
        parts.append(f"unsupported sections [{details}]")
    if "payload_store" in doc:
        payload_store = doc["payload_store"]
        if not isinstance(payload_store, Mapping):
            parts.append("payload_store is not a mapping")
        else:
            lost = ", ".join(
                sorted(
                    repr(key)
                    for key, value in payload_store.items()
                    if key not in _DEPLOYMENT_PAYLOAD_STORE_KEYS or (key == "backend" and value != "filesystem")
                )
            )
            if lost:
                parts.append(
                    f"payload_store keys [{lost}] (only base_path and the filesystem backend, "
                    "which the deployment supplies, can be left out)"
                )
    parts.extend(conflicts)
    if not parts:
        return
    raise RuntimeYamlImportError(
        f"pipeline YAML contains top-level content the composer cannot import: {'; '.join(parts)}. "
        "Importing would silently discard or override it."
    )


class RuntimeYamlImportError(ValueError):
    """Raised when runtime YAML cannot be represented as composer state."""

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        # The start says where and the end says why; names and keys between them have no length limit.
        super().__init__(message if len(message) <= MAX_IMPORT_ERROR_CHARS else f"{message[:1_000]} ... {message[-900:]}")
        self.error_code = error_code


class FailureRouteImportError(RuntimeYamlImportError):
    """A field-only correction safe to show at the library boundary."""


class ScrapeHeaderImportError(RuntimeYamlImportError):
    """Header correction advice that can also be shown to a library reader."""


class _DuplicateYamlKeyError(yaml.YAMLError):
    """Raised before construction can overwrite a repeated mapping key."""

    def __init__(self, key: object, line: int) -> None:
        super().__init__(f"duplicate YAML mapping key {key!r} at line {line}")


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys at every mapping depth."""

    def construct_mapping(self, node: yaml.nodes.MappingNode, deep: bool = False) -> dict[Any, Any]:
        # A tag can put any node here, as in ``!!set [a]``.
        if type(node) is not yaml.nodes.MappingNode:
            raise yaml.constructor.ConstructorError(None, None, "expected a mapping node", node.start_mark)
        self.flatten_mapping(node)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)  # type: ignore[no-untyped-call]
            try:
                repeated = key in mapping
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                ) from exc
            if repeated:
                raise _DuplicateYamlKeyError(key, key_node.start_mark.line + 1)
            mapping[key] = self.construct_object(value_node, deep=deep)  # type: ignore[no-untyped-call]
        return mapping

    def construct_yaml_str(self, node: yaml.nodes.ScalarNode) -> str:
        # YAML reads a character written as two escapes, as JSON writes an emoji, as two halves. Join them as JSON does.
        text = self.construct_scalar(node)
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")

    def construct_yaml_timestamp(self, node: yaml.nodes.ScalarNode) -> date:
        # PyYAML also takes a mapping with the key ``=`` for the value of a scalar, and only this constructor then fails on it.
        if type(node) is not yaml.nodes.ScalarNode:
            raise yaml.constructor.ConstructorError(None, None, "expected a scalar node for a date or time", node.start_mark)
        return super().construct_yaml_timestamp(node)


_UniqueKeySafeLoader.add_constructor("tag:yaml.org,2002:str", _UniqueKeySafeLoader.construct_yaml_str)
_UniqueKeySafeLoader.add_constructor("tag:yaml.org,2002:timestamp", _UniqueKeySafeLoader.construct_yaml_timestamp)


@trust_boundary(
    tier=3,
    source="operator-supplied runtime pipeline YAML text (untrusted import payload)",
    source_param="pipeline_yaml",
    suppresses=("R5",),
    invariant="raises yaml.composer.ComposerError on any alias event; never rewrites or drops one",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_reject_yaml_aliases_rejects_alias_event",
    test_fingerprint="0dcac1a023fede17e0e5ce4cc511d5310cb619f6b3e67196c8c964231f1907bd",
)
def _reject_yaml_aliases(pipeline_yaml: str) -> None:
    """Reject YAML anchors/aliases before safe construction.

    Neither the eval-replay harness nor the composer's own export
    (:func:`elspeth.web.composer.yaml_generator.generate_public_yaml`) ever
    emits anchors — each field is written out in full on every dump. PyYAML's
    anchor/alias machinery lets an alias reuse an already-composed node by
    object identity rather than re-parsing it, so a document well under
    ``MAX_RUNTIME_YAML_IMPORT_CHARS`` can compose into a logical structure
    many orders of magnitude larger once something downstream (``dict()``
    copies, ``state.to_dict()``, JSON persistence) walks every reference
    instead of sharing it — a "billion laughs"-style amplification the
    character cap does not bound. Rejecting aliases outright removes the
    amplification vector for user-pasted YAML with no loss of legitimate
    functionality.
    """
    for event in yaml.parse(pipeline_yaml):
        if isinstance(event, yaml.events.AliasEvent):
            raise yaml.composer.ComposerError(
                None,
                None,
                "aliases are not permitted in pipeline YAML imports",
                event.start_mark,
            )


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML value (untrusted import payload)",
    source_param="value",
    suppresses=("R5",),
    invariant="raises RuntimeYamlImportError unless the value is a mapping",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_require_mapping_rejects_non_mapping_value",
    test_fingerprint="0a4c7a1f3e60423beb80f88cfb3b1049518ae908efee57f276d68a40e24c1fc0",
)
def _require_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return cast(Mapping[str, Any], value)
    raise RuntimeYamlImportError(f"{path} must be a mapping, got {type(value).__name__}")


def _optional_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    return _require_mapping(value, path)


@trust_boundary(
    tier=3,
    source="operator-supplied YAML option values before JSON persistence",
    source_param="value",
    suppresses=("R5",),
    invariant=(
        "raises RuntimeYamlImportError for non-string mapping keys and for any value other than str, int, "
        "finite float, bool, None, a non-string non-bytes sequence or a mapping, at every nested depth, "
        "and for any nested value that is a widened blob marker stripped of its blob_ref"
    ),
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_reject_non_string_mapping_keys_rejects_non_json_keys_and_values",
    test_fingerprint="b84a5347dde33aa8ea4f9808c1a87070a8b56f2497489b2b83cea4ce47b65bfd",
)
def _reject_non_string_mapping_keys(value: object, path: str) -> None:
    """Admit only JSON values: str-keyed mappings, sequences and JSON scalars.

    SafeLoader also builds ``date``/``datetime`` (unquoted timestamps),
    ``bytes`` (``!!binary``), ``set`` (``!!set``) and non-finite floats
    (``.nan``/``.inf``). None of them survives JSON persistence faithfully:
    the first four fail at the composition-state INSERT and a NaN persists as
    non-standard JSON that reads back as null. Messages name the dotted path
    and the type only, never the value.

    A nested widened blob marker whose ``blob_ref`` is missing is refused too:
    it names no file, so admitting it would persist an option value that can
    never resolve and fails later as an unrelated type error. Only nested
    values are checked, never the options mapping itself.
    """
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise RuntimeYamlImportError(f"{path} contains non-string mapping key {key!r}")
            _reject_headless_blob_marker(item, f"{path}.{key}")
            _reject_non_string_mapping_keys(item, f"{path}.{key}")
        return
    if isinstance(value, (bytes, bytearray)):
        raise RuntimeYamlImportError(f"{path} must be a JSON value, got {type(value).__name__}")
    if isinstance(value, Sequence) and not isinstance(value, str):
        for index, item in enumerate(value):
            _reject_headless_blob_marker(item, f"{path}[{index}]")
            _reject_non_string_mapping_keys(item, f"{path}[{index}]")
        return
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float) and isfinite(value):
        return
    raise RuntimeYamlImportError(f"{path} must be a JSON value, got {type(value).__name__}")


def _reject_too_deep_or_too_long(document: object) -> None:
    """Refuse nesting that no run and no export reads, and whole numbers that Python does not write.

    Level by level and without recursion, so the check itself has no depth limit.
    """
    level = [document]
    for _depth in range(MAX_IN_MEMORY_PIPELINE_YAML_DEPTH):
        below: list[object] = []
        for value in level:
            if type(value) is dict:
                below.extend(value)
                below.extend(value.values())
            elif type(value) is list or type(value) is tuple or type(value) is set:
                below.extend(value)
            elif type(value) is int and value.bit_length() > _MAX_READABLE_INTEGER_BITS:
                raise RuntimeYamlImportError(_UNREADABLE_VALUE)
        if not below:
            return
        level = below
    raise RuntimeYamlImportError(f"YAML nesting depth exceeds the {MAX_IN_MEMORY_PIPELINE_YAML_DEPTH} level limit")


def _reject_headless_blob_marker(value: object, path: str) -> None:
    if is_headless_blob_ref_fragment(value):
        raise RuntimeYamlImportError(
            f"{path} is an uploaded-file marker whose file reference was removed (a custody-redacted export); "
            "re-attach the file in this session instead of importing the marker"
        )


def _reject_values_without_canonical_form(state: CompositionState) -> None:
    """Refuse a pipeline that canonical JSON cannot write, and name the value.

    Every turn on a stored pipeline hashes it in canonical form, which has no
    whole number beyond 2**53 - 1 and no text with a lone surrogate. The check
    runs on the finished state, so it covers every stored value; the search
    asks the same authority about each value alone.

    It looks at the pipeline as the session store reads it back. YAML reads a
    character that is written as two escapes, as JSON writes an emoji, as two
    halves, and the store's JSON joins them again.
    """
    document = json.loads(json.dumps(state.to_dict()))
    try:
        canonical_json(document)
    except (CanonicalizationError, UnicodeEncodeError) as exc:
        # A mapping key with a lone surrogate fails while the keys are sorted, before the encoder looks at it.
        parts = [
            *((f"sources.{name}", source) for name, source in document["sources"].items()),
            *((f"step {node['id']}", node) for node in document["nodes"]),
            *((f"sinks.{output['name']}", output) for output in document["outputs"]),
        ]
        for path, part in parts:
            _reject_first_value_without_canonical_form(part, path)
        raise RuntimeYamlImportError("The pipeline contains a number or text that cannot be stored exactly") from exc


def _reject_first_value_without_canonical_form(value: JsonValue, path: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_first_value_without_canonical_form(key, f"{path}: the name {key}")
            _reject_first_value_without_canonical_form(item, f"{path}.{key}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _reject_first_value_without_canonical_form(item, f"{path}[{index}]")
        return
    try:
        canonical_json(value)
    except IntegerDomainError as exc:
        raise RuntimeYamlImportError(
            f"{_sendable(path)} is a whole number beyond \u00b19007199254740991, which cannot be stored exactly. "
            "If the option takes text, put the number in quotes; otherwise use a smaller number"
        ) from exc
    except CanonicalizationError as exc:
        raise RuntimeYamlImportError(f"{_sendable(path)} is not valid Unicode text (it contains half of a surrogate pair)") from exc


def _sendable(path: str) -> str:
    """A name in the path may itself hold the character that no answer can carry."""
    return path.encode("utf-8", "backslashreplace").decode("utf-8")


def _json_mapping(value: Any, path: str) -> Mapping[str, Any]:
    """Copy a mapping after proving every nested key and value is a JSON value."""
    mapping = dict(_optional_mapping(value, path))
    _reject_non_string_mapping_keys(mapping, path)
    return mapping


def _reject_unknown_runtime_fields(
    entry: Mapping[Any, Any],
    *,
    section_name: str,
    path: str,
    compatibility_fields: frozenset[str] = frozenset(),
) -> None:
    """Enforce the runtime model's closed structural vocabulary.

    Plugin ``options`` remain deliberately open; this guard applies only to
    the runtime-owned envelope around them. Compatibility fields are named at
    each call site so an importer-only spelling cannot become accidental
    authority.
    """
    from elspeth.core.config import (
        AggregationSettings,
        CoalesceSettings,
        GateSettings,
        RowUnionSettings,
        SinkSettings,
        SourceSettings,
        TransformSettings,
    )

    fields_by_section: dict[str, frozenset[str]] = {
        "aggregations": frozenset(AggregationSettings.model_fields),
        "coalesce": frozenset(CoalesceSettings.model_fields),
        "gates": frozenset(GateSettings.model_fields),
        "row_unions": frozenset(RowUnionSettings.model_fields),
        "sinks": frozenset(SinkSettings.model_fields),
        "sources": frozenset(SourceSettings.model_fields),
        "transforms": frozenset(TransformSettings.model_fields),
    }
    model_fields = fields_by_section[section_name]
    classified_model_fields = _CONSUMED_RUNTIME_FIELDS_BY_SECTION[section_name] | _DECLINED_RUNTIME_FIELDS_BY_SECTION.get(
        section_name, frozenset()
    )
    entry_fields = set(entry)
    unknown = entry_fields - model_fields - compatibility_fields
    unclassified_modelled = (entry_fields & model_fields) - classified_model_fields
    rejected = sorted(unknown | unclassified_modelled, key=lambda field: (type(field).__name__, repr(field)))
    if not rejected:
        return
    raise RuntimeYamlImportError(f"{path} contains unknown or inapplicable field(s): {rejected}")


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML value (untrusted import payload)",
    source_param="value",
    suppresses=("R5",),
    invariant="raises RuntimeYamlImportError unless the value is a non-string sequence",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_require_sequence_rejects_string_value",
    test_fingerprint="8d25f3187d9000818fbfef8dd47b2cf8734935e33273b27331cb89bcf54a79bb",
)
def _require_sequence(value: Any, path: str) -> Sequence[Any]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return value
    raise RuntimeYamlImportError(f"{path} must be a list, got {type(value).__name__}")


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML entry mapping (untrusted import payload)",
    source_param="entry",
    suppresses=("R1", "R5"),
    invariant="raises RuntimeYamlImportError unless the key holds a non-empty string",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_require_str_rejects_non_string_value",
    test_fingerprint="94159e1bc6a7e13e0eeb7e72912b0a3fa036bf3091793e61c1893ab75b61722f",
)
def _require_str(entry: Mapping[str, Any], key: str, path: str) -> str:
    value = entry.get(key)
    if isinstance(value, str) and value:
        return value
    raise RuntimeYamlImportError(f"{path}.{key} must be a non-empty string")


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML ordinary failure-choice entry (untrusted import payload)",
    source_param="entry",
    suppresses=("R1", "R5"),
    invariant="raises RuntimeYamlImportError on missing/null/non-string/blank or padded failure choices and returns an explicit route unchanged without echoing values",
    test_ref="tests/unit/web/composer/test_explicit_failure_choices.py::test_ordinary_yaml_failure_choice_is_nonblank_private_safe",
    test_fingerprint="20e3814a5e27953ca786324614f3b1e80d2aed326e8e79a3dd1e726b2b0d6d42",
)
def _require_ordinary_failure_choice(
    entry: Mapping[str, Any],
    *,
    field: Literal["on_error", "on_write_failure"],
    location: Literal["transforms.item", "aggregations.item", "gates.item", "sinks.item"],
) -> str:
    """Admit an explicit ordinary route without echoing authored identifiers."""
    if location == "gates.item":
        message = "gates.item.on_error requires a sink name to keep rows the gate cannot route or 'discard' to send them to no output."
    else:
        message = f"{location}.{field} requires an explicit non-empty failure choice: 'discard' or an eligible named route"
    value = entry.get(field)
    if type(value) is not str:
        raise RuntimeYamlImportError(message)
    try:
        return resolve_failure_route_choice(SuppliedFailureRoute(value), field=field).value
    except FailureRouteChoiceError as exc:
        if value.strip():
            raise FailureRouteImportError(f"{location}.{exc}") from exc
        raise RuntimeYamlImportError(message) from exc


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML entry mapping (untrusted import payload)",
    source_param="entry",
    suppresses=("R1", "R5"),
    invariant="raises RuntimeYamlImportError unless the key is absent (None) or holds a string",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_optional_str_rejects_non_string_value",
    test_fingerprint="efdd2f5514efb13c1b614ffeb6fca26d5274f397eefd6e8f3c20ae11f47615c8",
)
def _optional_str(entry: Mapping[str, Any], key: str) -> str | None:
    value = entry.get(key)
    if value is None:
        return None
    if isinstance(value, str):
        return value
    raise RuntimeYamlImportError(f"{key} must be a string when provided")


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML entry mapping (untrusted import payload)",
    source_param="entry",
    suppresses=("R1", "R5"),
    invariant="raises RuntimeYamlImportError unless the key holds a string with non-whitespace content; returns it stripped",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_require_nonblank_str_rejects_whitespace_only_value",
    test_fingerprint="055b2f713425686dd80563642a6275630c63e51298621f99834b134a1a2c9cfd",
)
def _require_nonblank_str(entry: Mapping[str, Any], key: str, path: str) -> str:
    value = entry.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise RuntimeYamlImportError(f"{path}.{key} must be a non-empty string")


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML node entry mapping (untrusted import payload)",
    source_param="entry",
    suppresses=("R1", "R5"),
    invariant=(
        "raises RuntimeYamlImportError unless timeout_seconds is absent or a finite positive non-boolean number; an absent key yields None"
    ),
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_finite_positive_timeout_rejects_non_numeric_value",
    test_fingerprint="149c502e31fb45e2a4e74d429862cd6774d49829f670f0207d6e700dfca61a78",
)
def _finite_positive_timeout(entry: Mapping[str, Any], path: str) -> float | None:
    value = entry.get("timeout_seconds")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuntimeYamlImportError(f"{path}.timeout_seconds must be a finite positive number")
    try:
        normalized = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise RuntimeYamlImportError(f"{path}.timeout_seconds must be a finite positive number") from exc
    if not isfinite(normalized) or normalized <= 0:
        raise RuntimeYamlImportError(f"{path}.timeout_seconds must be a finite positive number")
    return normalized


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML route label value (untrusted import payload)",
    source_param="value",
    suppresses=("R5",),
    invariant="raises RuntimeYamlImportError unless the value is True, False, or a non-empty string",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_route_label_rejects_empty_label",
    test_fingerprint="369da61cce315dbb305231a7e98fe86cf3d97e22c7ba20ae935c886fa9d10bbf",
)
def _route_label(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str) and value:
        return value
    raise RuntimeYamlImportError("route labels must be non-empty strings")


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML routes mapping (untrusted import payload)",
    source_param="value",
    suppresses=("R5",),
    invariant="raises RuntimeYamlImportError unless every value is a non-empty string under a valid route-label key",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_string_mapping_rejects_non_string_value",
    test_fingerprint="28d2245ae29c56cdebda0c15b7e9e7829c06e421b245e3af3d2c615d8fdee3b7",
)
def _string_mapping(value: Any, path: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_key, raw_value in _require_mapping(value, path).items():
        if not isinstance(raw_value, str) or not raw_value:
            raise RuntimeYamlImportError(f"{path}.{raw_key} must be a non-empty string")
        normalized_key = _route_label(raw_key)
        if normalized_key in result:
            raise RuntimeYamlImportError(f"{path} contains duplicate normalized key {normalized_key!r}")
        result[normalized_key] = raw_value
    return result


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML string-list value (untrusted import payload)",
    source_param="value",
    suppresses=("R5",),
    invariant="raises RuntimeYamlImportError unless every sequence item is a non-empty string",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_string_tuple_rejects_non_string_item",
    test_fingerprint="7fc7ae9cd28d6965855e6def717c73be9fd3d864268145cc49fba31cf5a63234",
)
def _string_tuple(value: Any, path: str) -> tuple[str, ...]:
    items = []
    for index, item in enumerate(_require_sequence(value, path)):
        if not isinstance(item, str) or not item:
            raise RuntimeYamlImportError(f"{path}[{index}] must be a non-empty string")
        items.append(item)
    return tuple(items)


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML row_union branches value (untrusted import payload)",
    source_param="value",
    suppresses=("R1", "R5"),
    invariant=("raises RuntimeYamlImportError unless the value is a mapping or list carrying at least two unique non-blank branch strings"),
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_row_union_branches_rejects_non_string_branch_entry",
    test_fingerprint="477860b5416edc3b66c4b071a63e2a1b9e778da629bd02716144f1544f16f3df",
)
def _row_union_branches(value: Any, path: str) -> dict[str, str] | tuple[str, ...]:
    if isinstance(value, Mapping):
        result: dict[str, str] = {}
        for raw_name, raw_connection in value.items():
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise RuntimeYamlImportError(f"{path} keys must be non-empty strings")
            if not isinstance(raw_connection, str) or not raw_connection.strip():
                raise RuntimeYamlImportError(f"{path}.{raw_name} must be a non-empty string")
            name = raw_name.strip()
            if name in result:
                raise RuntimeYamlImportError(f"{path} must contain at least two unique branches")
            result[name] = raw_connection.strip()
        branches: dict[str, str] | tuple[str, ...] = result
    else:
        raw_branches = _require_sequence(value, path)
        branch_items: list[str] = []
        for index, raw_branch in enumerate(raw_branches):
            if not isinstance(raw_branch, str) or not raw_branch.strip():
                raise RuntimeYamlImportError(f"{path}[{index}] must be a non-empty string")
            branch_items.append(raw_branch.strip())
        branches = tuple(branch_items)

    branch_names = tuple(branches) if isinstance(branches, Mapping) else branches
    if len(branch_names) < 2 or len(set(branch_names)) != len(branch_names):
        raise RuntimeYamlImportError(f"{path} must contain at least two unique branches")
    return branches


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML source entry (untrusted import payload)",
    source_param="entry",
    suppresses=("R1", "R5"),
    invariant=(
        "raises RuntimeYamlImportError on non-mapping entries, unknown structural fields, missing "
        "plugin/on_success, inline blob_ref, conflicting canonical validation-failure spellings, "
        "or missing/null/empty/non-string on_validation_failure; never invents a route"
    ),
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_source_from_runtime_entry_rejects_non_mapping_entry",
    test_fingerprint="464ba44200f35d34d3eed43f62f4a50595385f53a9879dde0a9bd1e898dc8bae",
)
def _source_from_runtime_entry(source_name: str, entry: Any) -> SourceSpec:
    path = f"sources.{source_name}"
    source = _require_mapping(entry, path)
    _reject_unknown_runtime_fields(
        source,
        section_name="sources",
        path=path,
        compatibility_fields=frozenset({"on_validation_failure"}),
    )
    options = dict(_json_mapping(source.get("options"), f"{path}.options"))
    if "blob_ref" in options:
        raise RuntimeYamlImportError(f"{path}.options.blob_ref must be supplied via source_blob_ids")
    routes: list[ResolvedFailureRoute] = []
    for spelling in (source, options):
        if "on_validation_failure" not in spelling:
            continue
        value = spelling["on_validation_failure"]
        if type(value) is not str:
            raise RuntimeYamlImportError("sources.item.on_validation_failure requires an explicit non-empty string")
        try:
            routes.append(resolve_failure_route_choice(SuppliedFailureRoute(value), field="on_validation_failure"))
        except FailureRouteChoiceError as exc:
            raise FailureRouteImportError(f"sources.item: {exc}") from exc
    if not routes:
        raise RuntimeYamlImportError("sources.item.on_validation_failure requires an explicit non-empty string")
    if len(routes) == 2 and routes[0] != routes[1]:
        raise RuntimeYamlImportError("sources.item contains conflicting on_validation_failure values at the entry and options levels")
    on_validation_failure = routes[0].value
    options.pop("on_validation_failure", None)
    return SourceSpec(
        plugin=_require_str(source, "plugin", f"sources.{source_name}"),
        on_success=_require_str(source, "on_success", f"sources.{source_name}"),
        options=options,
        on_validation_failure=on_validation_failure,
    )


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML node section (untrusted import payload)",
    source_param="section",
    suppresses=("R1", "R5"),
    invariant=(
        "raises RuntimeYamlImportError on non-sequence sections, non-mapping entries, fields outside "
        "the exact per-node runtime vocabulary, and missing or mistyped required node fields"
    ),
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_nodes_from_runtime_list_rejects_non_sequence_section",
    test_fingerprint="7c2c5adda9b620f4628b42f0ece20f0b6c403e3fad0890a22ba38dacc86b0a3d",
)
def _nodes_from_runtime_list(section: Any, section_name: str, node_type: NodeType) -> list[NodeSpec]:
    if section is None:
        return []
    nodes: list[NodeSpec] = []
    for index, raw_entry in enumerate(_require_sequence(section, section_name)):
        path = f"{section_name}[{index}]"
        entry = _require_mapping(raw_entry, path)
        if node_type == "gate":
            _reject_unknown_runtime_fields(entry, section_name="gates", path=path)
            routes = entry.get("routes")
            fork_to = entry.get("fork_to")
            nodes.append(
                NodeSpec(
                    id=_require_str(entry, "name", path),
                    node_type=node_type,
                    plugin=None,
                    input=_require_str(entry, "input", path),
                    on_success=None,
                    on_error=_require_ordinary_failure_choice(entry, field="on_error", location="gates.item"),
                    options={},
                    condition=_require_str(entry, "condition", path),
                    routes=_string_mapping(routes, f"{path}.routes") if routes is not None else None,
                    fork_to=_string_tuple(fork_to, f"{path}.fork_to") if fork_to is not None else None,
                    branches=None,
                    policy=None,
                    merge=None,
                )
            )
            continue
        if node_type == "coalesce":
            _reject_unknown_runtime_fields(
                entry,
                section_name="coalesce",
                path=path,
                compatibility_fields=frozenset({"input"}),
            )
            unsupported = sorted(_UNSUPPORTED_COALESCE_FIELDS & entry.keys())
            if unsupported:
                raise RuntimeYamlImportError(
                    f"{path} uses unsupported coalesce field(s) that composer state cannot preserve: {unsupported}"
                )
            branches = entry.get("branches")
            branch_spec: tuple[str, ...] | dict[str, str] | None
            if isinstance(branches, Mapping):
                branch_spec = _string_mapping(branches, f"{path}.branches")
            elif branches is None:
                branch_spec = None
            else:
                branch_spec = _string_tuple(branches, f"{path}.branches")
            if branch_spec is None or len(branch_spec) < 2:
                raise RuntimeYamlImportError(f"{path}.branches must contain at least two input connections")
            # Runtime coalesces consume ``branches``. NodeSpec.input is not an
            # additional connection, but its required placeholder uses the
            # first arriving branch by convention. dict is the concrete type
            # _string_mapping constructs, so this is owned-union dispatch on
            # the parsed value, not a shape re-check of external data.
            first_branch_input = next(iter(branch_spec.values())) if type(branch_spec) is dict else next(iter(branch_spec))
            if "input" in entry:
                coalesce_input = _require_str(entry, "input", path)
                if coalesce_input != first_branch_input:
                    raise RuntimeYamlImportError(f"{path}.input must match its first branch input {first_branch_input!r}")
            else:
                coalesce_input = first_branch_input
            nodes.append(
                NodeSpec(
                    id=_require_str(entry, "name", path),
                    node_type=node_type,
                    plugin=None,
                    input=coalesce_input,
                    on_success=_optional_str(entry, "on_success"),
                    on_error=None,
                    options={},
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=branch_spec,
                    policy=_require_str(entry, "policy", path),
                    merge=_require_str(entry, "merge", path),
                    timeout_seconds=_finite_positive_timeout(entry, path),
                )
            )
            continue
        if node_type == "row_union":
            _reject_unknown_runtime_fields(
                entry,
                section_name="row_unions",
                path=path,
                compatibility_fields=frozenset({"input"}),
            )
            branch_spec = _row_union_branches(entry.get("branches"), f"{path}.branches")
            first_branch_input = next(iter(branch_spec.values())) if isinstance(branch_spec, Mapping) else branch_spec[0]
            if "input" in entry:
                row_union_input = _require_nonblank_str(entry, "input", path)
                if row_union_input != first_branch_input:
                    raise RuntimeYamlImportError(f"{path}.input must match its first branch input {first_branch_input!r}")
            else:
                row_union_input = first_branch_input
            nodes.append(
                NodeSpec(
                    id=_require_nonblank_str(entry, "name", path),
                    node_type=node_type,
                    plugin=None,
                    input=row_union_input,
                    on_success=_require_nonblank_str(entry, "on_success", path),
                    on_error=None,
                    options={},
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=branch_spec,
                    policy=None,
                    merge=None,
                    timeout_seconds=_finite_positive_timeout(entry, path),
                )
            )
            continue
        runtime_section_name = "aggregations" if node_type == "aggregation" else "transforms"
        _reject_unknown_runtime_fields(entry, section_name=runtime_section_name, path=path)
        options = _json_mapping(entry.get("options"), f"{path}.options")
        expected_output_count = entry.get("expected_output_count")
        if expected_output_count is not None and (not isinstance(expected_output_count, int) or isinstance(expected_output_count, bool)):
            raise RuntimeYamlImportError(f"{path}.expected_output_count must be an integer when provided")
        output_mode = _optional_str(entry, "output_mode")
        if node_type == "aggregation" and (output_mode is None or output_mode in OutputMode):
            mode = OutputMode.TRANSFORM if output_mode is None else OutputMode(output_mode)
            count_error = mode.expected_output_count_error(expected_output_count)
            if count_error is not None:
                raise RuntimeYamlImportError(f"{path}.expected_output_count: {count_error}")
        nodes.append(
            NodeSpec(
                id=_require_str(entry, "name", path),
                node_type=node_type,
                plugin=_require_str(entry, "plugin", path),
                input=_require_str(entry, "input", path),
                on_success=_optional_str(entry, "on_success") if node_type == "aggregation" else _require_str(entry, "on_success", path),
                on_error=_require_ordinary_failure_choice(
                    entry, field="on_error", location="aggregations.item" if node_type == "aggregation" else "transforms.item"
                ),
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
                trigger=_json_mapping(entry.get("trigger"), f"{path}.trigger") if entry.get("trigger") is not None else None,
                output_mode=output_mode,
                expected_output_count=expected_output_count,
            )
        )
    return nodes


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML collectors: section (untrusted import payload)",
    source_param="collectors_section",
    suppresses=("R1", "R5"),
    invariant=(
        "raises RuntimeYamlImportError on non-sequence sections, non-mapping entries, unknown fields, "
        "or malformed collector fields; an absent options key becomes an empty options dict on the owned NodeSpec"
    ),
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_collector_nodes_rejects_non_sequence_collectors_section",
    test_fingerprint="532d66389e446a09d84600c76b14ee44a2a136b866e0395d3289704efefce1a9",
)
def _collector_nodes_from_runtime_lists(collectors_section: Any, scopes_section: Any) -> list[NodeSpec]:
    """Fold ``collectors:`` and ``scopes:`` into collector NodeSpecs.

    A collector NodeSpec carries its scope binding directly
    (``scope_name``/``scope_opener``/``scope_policy``,
    barrier-scopes spec §3), so each ``scopes:`` entry locates its closer's
    NodeSpec and populates those fields. A scope whose closer matches no
    collector is a reference error here — the composer state has nowhere to
    carry it. Duplicate collector names are deliberately NOT rejected here:
    every other node section imports duplicates verbatim and Stage 1 reports
    ``duplicate_node_id``; the scope fold attaches to the first match so the
    duplicate survives for validate() to reject.
    """
    if collectors_section is None and scopes_section is None:
        return []
    collector_nodes: list[NodeSpec] = []
    if collectors_section is not None:
        for index, raw_entry in enumerate(_require_sequence(collectors_section, "collectors")):
            path = f"collectors[{index}]"
            entry = _require_mapping(raw_entry, path)
            if "on_error" in entry:
                collector_name = _require_nonblank_str(entry, "name", path)
                raise RuntimeYamlImportError(
                    f"{path} collector '{collector_name}' does not accept on_error. Collector failures are "
                    "whole-group verdicts settled through scope policy and nesting. Remove on_error."
                )
            unknown = sorted(set(entry) - _COLLECTOR_FIELDS, key=lambda field: (type(field).__name__, repr(field)))
            if unknown:
                raise RuntimeYamlImportError(f"{path} contains unknown or inapplicable field(s): {unknown}")
            collector_nodes.append(
                NodeSpec(
                    id=_require_nonblank_str(entry, "name", path),
                    node_type="collector",
                    plugin=_require_str(entry, "plugin", path),
                    input=_require_str(entry, "input", path),
                    on_success=_require_str(entry, "on_success", path),
                    on_error=None,
                    options=_json_mapping(entry.get("options"), f"{path}.options"),
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                )
            )
    if scopes_section is not None:
        for index, raw_entry in enumerate(_require_sequence(scopes_section, "scopes")):
            path = f"scopes[{index}]"
            entry = _require_mapping(raw_entry, path)
            unknown = sorted(set(entry) - _SCOPE_FIELDS, key=lambda field: (type(field).__name__, repr(field)))
            if unknown:
                raise RuntimeYamlImportError(f"{path} contains unknown or inapplicable field(s): {unknown}")
            closer = _require_nonblank_str(entry, "closer", path)
            matches = [position for position, node in enumerate(collector_nodes) if node.id == closer]
            if not matches:
                raise RuntimeYamlImportError(f"{path}.closer '{closer}' must name a collectors: entry")
            position = matches[0]
            if collector_nodes[position].scope_name is not None:
                raise RuntimeYamlImportError(f"{path}.closer '{closer}' is already bound — one scope per closer")
            collector_nodes[position] = replace(
                collector_nodes[position],
                scope_name=_require_nonblank_str(entry, "name", path),
                scope_opener=_require_nonblank_str(entry, "opener", path),
                scope_policy=_require_nonblank_str(entry, "policy", path),
            )
    return collector_nodes


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML sinks mapping (untrusted import payload)",
    source_param="sinks",
    suppresses=("R1", "R5"),
    invariant=(
        "raises RuntimeYamlImportError on non-mapping sinks, non-string sink names, unknown structural "
        "fields, and missing plugin/on_write_failure fields"
    ),
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_outputs_from_runtime_sinks_rejects_non_mapping_sinks",
    test_fingerprint="b44ac151ec41c1923352de32ff62370b062c753adf1edd1a973c46aa3bef64a7",
)
def _outputs_from_runtime_sinks(sinks: Any) -> tuple[OutputSpec, ...]:
    if sinks is None:
        return ()
    outputs = []
    for sink_name, raw_entry in _require_mapping(sinks, "sinks").items():
        if not isinstance(sink_name, str) or not sink_name:
            raise RuntimeYamlImportError("sinks keys must be non-empty strings")
        path = f"sinks.{sink_name}"
        entry = _require_mapping(raw_entry, path)
        _reject_unknown_runtime_fields(entry, section_name="sinks", path=path)
        outputs.append(
            OutputSpec(
                name=sink_name,
                plugin=_require_str(entry, "plugin", path),
                options=_json_mapping(entry.get("options"), f"{path}.options"),
                on_write_failure=_require_ordinary_failure_choice(entry, field="on_write_failure", location="sinks.item"),
            )
        )
    return tuple(outputs)


@trust_boundary(
    tier=3,
    source="web-authored pipeline YAML queues mapping (untrusted import payload)",
    source_param="section",
    suppresses=("R1", "R5"),
    invariant=(
        "raises RuntimeYamlImportError on non-mapping queues, non-string queue names, non-mapping "
        "entries, unknown fields, and non-string descriptions; None yields an empty list"
    ),
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_queues_from_runtime_mapping_rejects_non_mapping_section",
    test_fingerprint="383050875a3cf5ec556350735ecea390f4eb154ff6c03758f82cdd41978f7282",
)
def _queues_from_runtime_mapping(section: object) -> list[NodeSpec]:
    """Parse a runtime ``queues`` mapping into canonical structural queue NodeSpecs.

    Each entry ``<name>: {}`` or ``<name>: {description: <str>}`` becomes the
    canonical queue shape (id == input == name, plugin=None, on_success=None,
    description-only options) that ``queue_node_contract_error`` validates
    (elspeth-a5b86149d4). Unknown fields and non-string descriptions are rejected
    with a path-specific error rather than silently dropped.
    """
    if section is None:
        return []
    queues = _require_mapping(section, "queues")
    result: list[NodeSpec] = []
    for raw_name, raw_entry in queues.items():
        if not isinstance(raw_name, str) or not raw_name:
            raise RuntimeYamlImportError("queues keys must be non-empty strings")
        path = f"queues.{raw_name}"
        entry = _require_mapping(raw_entry, path)
        unknown = sorted(set(entry) - {"description"}, key=lambda field: (type(field).__name__, repr(field)))
        if unknown:
            raise RuntimeYamlImportError(f"{path} contains unknown field(s): {unknown}")
        description = entry.get("description")
        if description is not None and not isinstance(description, str):
            raise RuntimeYamlImportError(f"{path}.description must be a string")
        options = {} if description is None else {"description": description}
        result.append(
            NodeSpec(
                id=raw_name,
                node_type="queue",
                plugin=None,
                input=raw_name,
                on_success=None,
                on_error=None,
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
                trigger=None,
                output_mode=None,
                expected_output_count=None,
            )
        )
    return result


@trust_boundary(
    tier=3,
    source="operator-supplied runtime pipeline YAML import request",
    source_param="pipeline_yaml",
    suppresses=("R1", "R5"),
    invariant="raises RuntimeYamlImportError on malformed or unsupported YAML; never coerces non-mapping roots",
    test_ref="tests/unit/web/composer/test_yaml_importer.py::test_composition_state_from_runtime_yaml_rejects_non_mapping_root",
    test_fingerprint="31da4d90277422f518daf165ce0e90aeeed106c3333a39447a848982aeedc795",
)
def composition_state_from_runtime_yaml(pipeline_yaml: str, *, version: int = 1) -> CompositionState:
    """Build a composer state from runtime pipeline YAML."""
    if len(pipeline_yaml) > MAX_RUNTIME_YAML_IMPORT_CHARS:
        raise RuntimeYamlImportError(f"pipeline YAML exceeds the {MAX_RUNTIME_YAML_IMPORT_CHARS} character import limit")
    try:
        _reject_yaml_aliases(pipeline_yaml)
        # Explicit Loader= is intentional: _UniqueKeySafeLoader subclasses
        # SafeLoader and only tightens mapping construction.
        parsed = yaml.load(pipeline_yaml, Loader=_UniqueKeySafeLoader)
    except _DuplicateYamlKeyError as exc:
        raise RuntimeYamlImportError(str(exc)) from exc
    except (yaml.YAMLError, RecursionError) as exc:
        # RecursionError: a deeply (but not textually large) nested mapping
        # chain -- e.g. ~500 levels of ``a:\n  a:\n    a:\n ...`` fits well
        # under the character cap above but exhausts CPython's default
        # recursion limit inside PyYAML's pure-Python composer/constructor.
        # ``_UniqueKeySafeLoader`` uses PyYAML's safe constructors, so this is a
        # plain, catchable parser/constructor failure rather than arbitrary
        # object construction.
        raise RuntimeYamlImportError(f"YAML parse failed: {exc.__class__.__name__}") from exc
    except (ValueError, ArithmeticError, LookupError, AttributeError) as exc:
        # PyYAML builds dates, times, numbers and truth values with Python's own types and passes their errors on.
        raise RuntimeYamlImportError(_UNREADABLE_VALUE) from exc
    _reject_too_deep_or_too_long(parsed)
    doc = _require_mapping(parsed, "pipeline YAML")
    _reject_unimportable_sections(doc)
    if not _PIPELINE_SECTION_KEYS & doc.keys():
        # A pasted document can be syntactically valid YAML *and* a mapping
        # (so it clears _require_mapping above) while describing nothing
        # pipeline-shaped at all -- a grocery list, an unrelated config file,
        # `{}`. Without this gate that silently imports as an empty
        # CompositionState (no sources, no nodes, no outputs), which
        # save_composition_state then persists as the session's new current
        # version -- a silent destructive replace of whatever composition
        # was there before, with no error to signal anything went wrong.
        raise RuntimeYamlImportError(
            "pipeline YAML must define at least one pipeline section "
            "(sources, transforms, gates, row_unions, aggregations, coalesce, collectors, scopes, queues, or sinks)"
        )

    raw_sources = doc.get("sources")
    sources = {}
    for source_name, source_entry in _optional_mapping(raw_sources, "sources").items():
        if not isinstance(source_name, str) or not source_name:
            raise RuntimeYamlImportError("sources keys must be non-empty strings")
        sources[source_name] = _source_from_runtime_entry(source_name, source_entry)

    nodes = [
        *_nodes_from_runtime_list(doc.get("transforms"), "transforms", "transform"),
        *_nodes_from_runtime_list(doc.get("gates"), "gates", "gate"),
        *_nodes_from_runtime_list(doc.get("row_unions"), "row_unions", "row_union"),
        *_nodes_from_runtime_list(doc.get("aggregations"), "aggregations", "aggregation"),
        *_nodes_from_runtime_list(doc.get("coalesce"), "coalesce", "coalesce"),
        *_collector_nodes_from_runtime_lists(doc.get("collectors"), doc.get("scopes")),
        # Queues carry no plugin, so the review-stamp map below is a pure no-op
        # for them; they must nonetheless be present in ``nodes`` BEFORE that map
        # so an imported queue survives as a first-class node (elspeth-a5b86149d4).
        *_queues_from_runtime_mapping(doc.get("queues")),
    ]
    for node in nodes:
        header_error = scrape_header_refusal(node.id, node.plugin, node.options)
        if header_error is not None:
            raise ScrapeHeaderImportError(header_error, error_code="plugin_options_invalid")
        if node.plugin == "llm" and "prompt_template" in node.options:
            structured_error = _structured_prompt_template_refusal(
                node.id, node.options, {"prompt_template": node.options["prompt_template"]}
            )
            if structured_error is not None:
                raise RuntimeYamlImportError(structured_error, error_code="prompt_template_parts_required")
    # Imported states must honour the same stage-then-surface review contract
    # as every composer tool mutation (elspeth-ae5160c3cb): an LLM node whose
    # prompt_template/model carries no pending requirement is fail-closed at
    # the run gate (the requirement-None enumerator branch) while the
    # interpretation-event writer boundary refuses to surface a resolvable
    # card — an unrecoverable block. The auto-stagers are idempotent and
    # LLM-scoped no-ops elsewhere, so applying them to every node is safe;
    # hand-written requirement rows whose draft no longer matches the field
    # value are replaced with fresh pending ones (same semantics as the tool
    # path).
    nodes = [
        replace(node, options=dict(_options_with_default_llm_reviews(node_id=node.id, plugin=node.plugin, options=node.options)))
        for node in nodes
    ]

    state = CompositionState(
        sources=sources,
        nodes=tuple(nodes),
        edges=(),
        outputs=_outputs_from_runtime_sinks(doc.get("sinks")),
        metadata=PipelineMetadata(),
        version=version,
    )
    _reject_values_without_canonical_form(state)
    return state
