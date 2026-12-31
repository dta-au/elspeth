"""Tests for line_explode deaggregation transform."""

from __future__ import annotations

import pytest

from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.testing import make_field, make_pipeline_row
from tests.fixtures.factories import make_context

DYNAMIC_SCHEMA = {"mode": "observed"}


@pytest.fixture
def ctx() -> PluginContext:
    return make_context()


def test_line_explode_splits_string_into_indexed_rows(ctx: PluginContext) -> None:
    from elspeth.plugins.transforms.line_explode import LineExplode

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "html",
            "output_field": "html_line",
        }
    )

    result = transform.process(
        make_pipeline_row(
            {
                "source_url": "https://www.wardline.dev/",
                "html": "<html>\n<body>\n<h1>Wardline</h1>",
            }
        ),
        ctx,
    )

    assert result.status == "success"
    assert result.is_multi_row
    assert result.rows is not None
    assert [row.to_dict() for row in result.rows] == [
        {"source_url": "https://www.wardline.dev/", "html_line": "<html>", "line_index": 0},
        {"source_url": "https://www.wardline.dev/", "html_line": "<body>", "line_index": 1},
        {"source_url": "https://www.wardline.dev/", "html_line": "<h1>Wardline</h1>", "line_index": 2},
    ]


def test_line_explode_keeps_collision_guard(ctx: PluginContext) -> None:
    """Removing the literal input key cannot permit an output overwrite."""
    from elspeth.contracts.errors import PluginContractViolation
    from elspeth.plugins.transforms.line_explode import LineExplode

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "body_text",
            "output_field": "line",
            "include_index": False,
        }
    )
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(
            make_field("body_text", str, original_name="Body Text"),
            make_field("line", str, original_name="line"),
        ),
        locked=True,
    )

    assert transform.forwards_input_fields is True
    assert transform.removed_input_fields == frozenset({"body_text"})
    with pytest.raises(PluginContractViolation, match="would overwrite existing input fields"):
        transform.process(PipelineRow({"body_text": "one\ntwo", "line": "existing"}, contract), ctx)


def test_line_explode_does_not_read_an_original_header_alias(ctx: PluginContext) -> None:
    from elspeth.plugins.transforms.line_explode import LineExplode

    transform = LineExplode({"schema": DYNAMIC_SCHEMA, "source_field": "Body Text"})
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(make_field("body_text", str, original_name="Body Text"),),
        locked=True,
    )

    result = transform.process(PipelineRow({"body_text": "one\ntwo"}, contract), ctx)

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["error_type"] == "missing_field"
    assert result.retryable is False


def test_line_explode_preserves_empty_lines(ctx: PluginContext) -> None:
    from elspeth.plugins.transforms.line_explode import LineExplode

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "html",
            "output_field": "html_line",
        }
    )

    result = transform.process(make_pipeline_row({"html": "a\n\nb"}), ctx)

    assert result.rows is not None
    assert [row.to_dict()["html_line"] for row in result.rows] == ["a", "", "b"]
    assistance = LineExplode.get_agent_assistance()
    assert assistance is not None
    assert "blank lines are retained" in assistance.summary
    assert "non-empty line" not in assistance.summary


def test_line_explode_rejects_more_than_default_max_lines(ctx: PluginContext) -> None:
    from elspeth.plugins.transforms.line_explode import DEFAULT_MAX_LINES, LineExplode

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "html",
            "output_field": "html_line",
        }
    )
    source_value = "\n".join(str(i) for i in range(DEFAULT_MAX_LINES + 1))

    result = transform.process(make_pipeline_row({"html": source_value}), ctx)

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "too_many_lines"
    assert result.reason["field"] == "html"
    assert result.reason["line_count"] == DEFAULT_MAX_LINES + 1
    assert result.reason["max_lines"] == DEFAULT_MAX_LINES
    assert not result.retryable


def test_line_explode_rejects_aggregate_output_before_copying(ctx: PluginContext, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.plugins.transforms import line_explode as line_explode_module
    from elspeth.plugins.transforms.line_explode import LineExplode, LineExplodeConfig

    assert "max_output_bytes" in LineExplodeConfig.model_fields

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "html",
            "output_field": "html_line",
            "max_output_bytes": 200,
        }
    )

    def fail_if_called(value: object) -> object:
        pytest.fail(f"deepcopy must not run after the aggregate output limit is exceeded: {value!r}")

    monkeypatch.setattr(line_explode_module.copy, "deepcopy", fail_if_called)
    result = transform.process(make_pipeline_row({"html": "a\nb\nc", "retained": list(range(20))}), ctx)

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "output_too_large"
    assert result.reason["estimated_output_bytes"] > result.reason["max_output_bytes"]
    assert result.reason["max_output_bytes"] == 200
    assert result.reason["line_count"] == 3
    assert not result.retryable


@pytest.mark.parametrize(
    ("retained", "admitted"),
    [
        # ~3.4 MiB of canonical JSON either way; only the container-heavy
        # value multiplies memory, because deepcopy() copies every container
        # per line while sharing scalars. Canonical bytes alone admitted it,
        # and process() then peaked near 213 MiB under a 4 MiB cap.
        pytest.param("x" * 60_000, True, id="flat-string"),
        pytest.param([{} for _ in range(20_000)], False, id="20k-empty-dicts"),
    ],
)
def test_line_explode_output_estimate_charges_copied_containers(ctx: PluginContext, retained: object, admitted: bool) -> None:
    from elspeth.plugins.transforms.line_explode import LineExplode

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "text",
            "output_field": "line",
            "max_output_bytes": 4 * 1024 * 1024,
        }
    )
    result = transform.process(make_pipeline_row({"text": "\n".join(["a"] * 60), "retained": retained}), ctx)

    if admitted:
        assert result.status == "success"
    else:
        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "output_too_large"


def test_line_explode_can_omit_index(ctx: PluginContext) -> None:
    from elspeth.plugins.transforms.line_explode import LineExplode

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "html",
            "output_field": "html_line",
            "include_index": False,
        }
    )

    result = transform.process(make_pipeline_row({"html": "a\nb"}), ctx)

    assert result.rows is not None
    assert [row.to_dict() for row in result.rows] == [{"html_line": "a"}, {"html_line": "b"}]


def test_line_explode_output_contract_matches_declared_fields(ctx: PluginContext) -> None:
    from elspeth.plugins.transforms.line_explode import LineExplode

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "html",
            "output_field": "html_line",
        }
    )

    result = transform.process(make_pipeline_row({"html": "a\nb"}), ctx)

    assert result.rows is not None
    field_by_name = {field.normalized_name: field for field in result.rows[0].contract.fields}
    for field_name in ("html_line", "line_index"):
        assert field_by_name[field_name].required is True
        assert field_by_name[field_name].source == "declared"


def test_line_explode_empty_string_returns_error(ctx: PluginContext) -> None:
    from elspeth.plugins.transforms.line_explode import LineExplode

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "html",
            "output_field": "html_line",
        }
    )

    result = transform.process(make_pipeline_row({"html": ""}), ctx)

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "invalid_input"
    assert result.reason["field"] == "html"
    assert not result.retryable


def test_line_explode_routes_non_string_input_as_a_failed_row(ctx: PluginContext) -> None:
    """A non-string source_field is a row-level failure, routed via on_error.

    Re-pointed from asserting a TypeError crash (elspeth-5887fb7928): the row
    must fail ROUTABLY and be counted, not abort the run with the row
    uncounted. The value is deliberately NOT coerced with `str()` — that would
    invent a text reading and explode it into lines nobody supplied.
    """
    from elspeth.plugins.transforms.line_explode import LineExplode

    transform = LineExplode(
        {
            "schema": DYNAMIC_SCHEMA,
            "source_field": "html",
            "output_field": "html_line",
        }
    )

    result = transform.process(make_pipeline_row({"html": ["not", "a", "string"]}), ctx)

    assert result.status == "error"
    assert result.retryable is False
    assert result.reason["reason"] == "invalid_input"
    assert result.reason["error_type"] == "wrong_type"
    assert result.reason["field"] == "html"
    # PipelineRow deep-freezes lists to tuples, so the reported type is tuple.
    assert "must be a string, got tuple" in result.reason["error"]
    assert result.rows is None


def test_line_explode_is_discovered_by_plugin_manager() -> None:
    from elspeth.plugins.infrastructure.manager import PluginManager

    manager = PluginManager()
    manager.register_builtin_plugins()

    assert manager.get_transform_by_name("line_explode").name == "line_explode"


class TestLineExplodeInputSemanticRequirements:
    def _build(self, **opts):
        # LineExplodeConfig is a TransformDataConfig subclass — schema
        # is REQUIRED. Omission raises PluginConfigError → validator
        # silently skips → vacuous test. See web_scrape helper above
        # for the same pattern.
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        defaults = {
            "schema": {"mode": "flexible", "fields": ["content: str"]},
            "source_field": "content",
        }
        defaults.update(opts)
        return get_shared_plugin_manager().create_transform("line_explode", defaults)

    def test_default_source_field_requirement(self):
        """ADR-039: constrain framing only, accept unconstrained text, warn on abstention."""
        from elspeth.contracts.plugin_semantics import (
            TextFraming,
            UnknownSemanticPolicy,
        )

        plugin = self._build()
        reqs = plugin.input_semantic_requirements()
        assert len(reqs.fields) == 1
        req = reqs.fields[0]
        assert req.field_name == "content"
        # Deliberately unconstrained: splitlines() cares about line boundaries,
        # not about what the text means. Constraining content_kind blocked
        # nothing extra (every wrong producer conflicts on framing) and falsely
        # blocked JSONL, which is JSON_STRUCTURED + NEWLINE_FRAMED.
        assert req.accepted_content_kinds == frozenset()
        assert req.accepted_text_framings == frozenset(
            {
                TextFraming.NEWLINE_FRAMED,
                TextFraming.LINE_COMPATIBLE,
                TextFraming.UNCONSTRAINED,
            }
        )
        assert req.requirement_code == "line_explode.source_field.line_framed_text"
        # WARN, not FAIL: line_explode is a usefulness guard (compact text is a
        # one-row no-op), not a correctness one like TextSink (which discards
        # the row). FAIL blocked only producers that did not DECLARE, which is
        # what refused `llm -> line_explode` (elspeth-b6d9f04827).
        assert req.unknown_policy is UnknownSemanticPolicy.WARN
        assert req.configured_by == ("source_field",)

    def test_requirement_accepts_generative_text_but_still_rejects_compact(self):
        """The ADR-039 outcome table, against the REAL requirement object.

        A hand-built FieldSemanticRequirement would pass even if the plugin's
        own declaration regressed, so this drives the plugin.
        """
        from elspeth.contracts.plugin_semantics import (
            ContentKind,
            FieldSemanticFacts,
            SemanticOutcome,
            SemanticValueType,
            TextFraming,
            compare_semantic,
        )

        req = self._build().input_semantic_requirements().fields[0]

        def _facts(framing: TextFraming, kind: ContentKind = ContentKind.UNKNOWN) -> FieldSemanticFacts:
            return FieldSemanticFacts(
                field_name="content",
                content_kind=kind,
                text_framing=framing,
                value_type=SemanticValueType.STR,
                fact_code="t.content.gen",
            )

        # The generative producer (llm) — the composition g11 needed.
        assert compare_semantic(_facts(TextFraming.UNCONSTRAINED), req) is SemanticOutcome.SATISFIED
        # Genuinely-wrong producers stay blocked under the relaxed policy,
        # because CONFLICT short-circuits ahead of UNKNOWN. (No shipped
        # producer declares NOT_TEXT today — web_scrape's raw html claims
        # UNCONSTRAINED, elspeth-24c04df25f — so that arm pins the vocabulary
        # member, not a live composition.)
        assert compare_semantic(_facts(TextFraming.COMPACT, ContentKind.PLAIN_TEXT), req) is SemanticOutcome.CONFLICT
        assert compare_semantic(_facts(TextFraming.NOT_TEXT, ContentKind.HTML_RAW), req) is SemanticOutcome.CONFLICT
        # Line-bearing producers unchanged.
        assert compare_semantic(_facts(TextFraming.NEWLINE_FRAMED, ContentKind.PLAIN_TEXT), req) is SemanticOutcome.SATISFIED
        assert compare_semantic(_facts(TextFraming.LINE_COMPATIBLE, ContentKind.MARKDOWN), req) is SemanticOutcome.SATISFIED
        # JSONL: the case the dropped content_kind constraint falsely blocked.
        assert compare_semantic(_facts(TextFraming.NEWLINE_FRAMED, ContentKind.JSON_STRUCTURED), req) is SemanticOutcome.SATISFIED
        # A producer that declares nothing still abstains — WARN, not SATISFIED.
        assert compare_semantic(_facts(TextFraming.UNKNOWN), req) is SemanticOutcome.UNKNOWN

    def test_custom_source_field_changes_requirement_field_name(self):
        plugin = self._build(
            schema={"mode": "flexible", "fields": ["body: str"]},
            source_field="body",
        )
        req = plugin.input_semantic_requirements().fields[0]
        assert req.field_name == "body"


class TestLineExplodeOutputSemantics:
    """line_explode is the blessed repair for writing generated text to a file.

    Until it declared its own output, ``llm -> line_explode -> text`` resolved
    to UNKNOWN — the RECOMMENDED shape was indistinguishable from an undeclared
    one, and ``TextSink``'s requirement was satisfied by NOTHING in the whole
    registry. These pin the declaration and its complete blast radius.
    """

    def _build(self, **opts):
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        defaults = {
            "schema": {"mode": "flexible", "fields": ["content: str"]},
            "source_field": "content",
        }
        defaults.update(opts)
        return get_shared_plugin_manager().create_transform("line_explode", defaults)

    def test_declares_compact_string_on_the_output_field(self):
        from elspeth.contracts.plugin_semantics import (
            ContentKind,
            SemanticValueType,
            TextFraming,
        )

        decl = self._build().output_semantics()

        assert len(decl.fields) == 1
        facts = decl.fields[0]
        assert facts.field_name == "line", "the declaration must track the configured output_field"
        # COMPACT is mechanically true, not an estimate — see the property test
        # below, which asserts the claim against the real splitter.
        assert facts.text_framing is TextFraming.COMPACT
        # process() rejects a non-str source; a slice of a str is a str.
        assert facts.value_type is SemanticValueType.STR
        # Honest ABSTENTION: splitting changes where the boundaries are, never
        # what the text means, so one line of markdown is still markdown.
        # Claiming PLAIN_TEXT would manufacture false conflicts.
        assert facts.content_kind is ContentKind.UNKNOWN
        assert facts.fact_code == "line_explode.output_field.compact_line"
        assert facts.configured_by == ("output_field",)

    def test_declaration_tracks_a_renamed_output_field(self):
        decl = self._build(output_field="body_line").output_semantics()
        assert decl.fields[0].field_name == "body_line"

    def test_no_emitted_line_can_contain_a_line_boundary_character(self, ctx: PluginContext):
        """The COMPACT claim, verified against the real splitter rather than restated.

        ``_splitlines_bounded`` cuts at every ``\\r``, ``\\r\\n`` and every
        member of ``_LINE_BOUNDARY_CHARS`` and emits only the slices BETWEEN
        the cuts, so an emitted value cannot carry a boundary char of any kind
        — strictly stronger than the "no CR or LF" TextSink actually needs.
        """
        from elspeth.plugins.transforms.line_explode import (
            _LINE_BOUNDARY_CHARS,
            LineExplode,
        )

        forbidden = frozenset(_LINE_BOUNDARY_CHARS) | {"\r"}
        transform = LineExplode({"schema": DYNAMIC_SCHEMA, "source_field": "content"})

        result = transform.process(
            make_pipeline_row({"content": "a\nb\r\nc\rd\x85e\u2028f\vg\x1ch"}),
            ctx,
        )

        emitted = [row["line"] for row in result.rows]
        assert emitted, "the probe must actually produce rows or this asserts nothing"
        for line in emitted:
            assert not (forbidden & set(line)), f"COMPACT is a lie for {line!r}"

    def _outcome_against(self, consumer_requirement):
        from elspeth.contracts.plugin_semantics import compare_semantic

        return compare_semantic(self._build().output_semantics().fields[0], consumer_requirement)

    def _sink_requirement(self, plugin_name: str):
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        sink = get_shared_plugin_manager().create_sink(
            plugin_name,
            {
                "path": "outputs/o.txt",
                "field": "line",
                "schema": DYNAMIC_SCHEMA,
                "mode": "write",
                "collision_policy": "auto_increment",
            },
        )
        return sink.input_semantic_requirements().fields[0]

    def test_line_explode_into_text_sink_is_satisfied(self):
        """The win. TextSink requires COMPACT + STR and nothing else declared it."""
        from elspeth.contracts.plugin_semantics import SemanticOutcome

        assert self._outcome_against(self._sink_requirement("text")) is SemanticOutcome.SATISFIED

    def test_line_explode_into_document_sink_is_satisfied(self):
        from elspeth.contracts.plugin_semantics import SemanticOutcome

        assert self._outcome_against(self._sink_requirement("document")) is SemanticOutcome.SATISFIED

    def test_chained_line_explode_is_now_a_hard_conflict(self):
        """A NEW block, and a correct one: exploding an already-compact line is
        a provable no-op — one row holding the whole value. Same rule that
        already blocks web_scrape compact text into line_explode."""
        from elspeth.contracts.plugin_semantics import SemanticOutcome

        downstream = self._build(
            schema={"mode": "flexible", "fields": ["line: str"]},
            source_field="line",
            output_field="subline",
        )
        outcome = self._outcome_against(downstream.input_semantic_requirements().fields[0])
        assert outcome is SemanticOutcome.CONFLICT

    def test_line_explode_into_json_explode_is_now_a_hard_conflict(self):
        """The second NEW block, also correct: a text line is not a list, and
        json_explode returns a non-retryable error on a str rather than parsing it."""
        from elspeth.contracts.plugin_semantics import SemanticOutcome
        from elspeth.plugins.transforms.json_explode import _build_json_explode_input_requirements

        requirement = _build_json_explode_input_requirements(array_field="line").fields[0]
        assert self._outcome_against(requirement) is SemanticOutcome.CONFLICT

    def test_the_four_declared_consumers_are_the_whole_blast_radius(self):
        """Guard the enumeration the two blocks above are complete against.

        A fifth consumer declaring input_semantic_requirements() would take a
        verdict from this declaration that nobody has reasoned about. ADR-039
        §5 makes the same closed-enumeration argument for its own change.
        """
        from elspeth.plugins.infrastructure.base import BaseSink, BaseTransform
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        manager = get_shared_plugin_manager()
        declaring = {
            cls.name
            for cls in (*manager.get_transforms(), *manager.get_sinks(), *manager.get_sources())
            if "input_semantic_requirements" in vars(cls)
        }
        assert declaring == {"line_explode", "json_explode", "text", "document"}, (
            "the consumer roster changed; re-derive line_explode's blast radius before trusting these tests"
        )
        assert "input_semantic_requirements" in vars(BaseTransform)
        assert "input_semantic_requirements" in vars(BaseSink)


class TestLineExplodeAssistance:
    def test_returns_assistance_for_line_framed_requirement(self):
        from elspeth.plugins.transforms.line_explode import LineExplode

        a = LineExplode.get_agent_assistance(
            issue_code="line_explode.source_field.line_framed_text",
        )
        assert a is not None
        assert a.plugin_name == "line_explode"
        assert "splitlines" in a.summary or "line" in a.summary.lower()

    def test_returns_none_for_unknown_issue(self):
        from elspeth.plugins.transforms.line_explode import LineExplode

        assert LineExplode.get_agent_assistance(issue_code="nope") is None

    def test_assistance_does_not_leak_secret_options(self):
        """Sentinel test: configured option values must not bleed into assistance prose.

        get_agent_assistance() is a classmethod; the build-time options never
        flow into it. We construct a sentinel-laced plugin and assert both
        input_semantic_requirements() and get_agent_assistance() carry no raw
        sentinel — the only configured-leak surface is the configured_by
        tuple, which the contract limits to safe option NAMES.
        """
        from elspeth.contracts.plugin_assistance import (
            PluginAssistance,
            PluginAssistanceExample,
        )
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
        from elspeth.plugins.transforms.line_explode import LineExplode

        # Sentinel-shaped (still a valid identifier so config validators accept it).
        sentinel_field = "SENTINEL_LEAK_FIELD_credential_marker"

        plugin = get_shared_plugin_manager().create_transform(
            "line_explode",
            {
                "schema": {
                    "mode": "flexible",
                    "fields": [f"{sentinel_field}: str"],
                },
                "source_field": sentinel_field,
            },
        )

        # input_semantic_requirements echoes field_name (must) — that's the
        # configured contract. configured_by must NOT echo values, only
        # option NAMES (e.g. "source_field").
        reqs = plugin.input_semantic_requirements()
        for req in reqs.fields:
            # field_name legitimately echoes the configured field name; that
            # is the requirement's identity. configured_by must contain only
            # OPTION NAMES (not VALUES).
            for entry in req.configured_by:
                assert sentinel_field not in entry, (
                    f"configured_by entry {entry!r} leaks the source_field VALUE; configured_by must list option names only."
                )

        # get_agent_assistance is sentinel-free — it's a classmethod with no
        # access to instance config. Verify by scanning all prose fields.
        a = LineExplode.get_agent_assistance(
            issue_code="line_explode.source_field.line_framed_text",
        )
        assert a is not None
        assert isinstance(a, PluginAssistance)

        def _scan(text: str) -> None:
            assert sentinel_field not in text

        _scan(a.plugin_name)
        if a.issue_code is not None:
            _scan(a.issue_code)
        _scan(a.summary)
        for fix in a.suggested_fixes:
            _scan(fix)
        for hint in a.composer_hints:
            _scan(hint.text)
        for example in a.examples:
            assert isinstance(example, PluginAssistanceExample)
            _scan(example.title)
            for mapping_field in (example.before, example.after):
                if mapping_field is None:
                    continue
                for key, value in mapping_field.items():
                    _scan(str(key))
                    _scan(str(value))
