"""Tests for ReferenceJoin — behavioral unit tests.

The load-time assertions here carry most of the weight. ``reference_join``
resolves its whole table at construction, so almost everything that can be
wrong with a configuration is detectable before a single row moves; a test that
only exercised ``process`` would leave that guarantee unasserted.
"""

import json
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from elspeth.core.template_materialization import TemplateOptionMaterializer
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.transforms import reference_join
from elspeth.plugins.transforms.reference_join import ReferenceJoin
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_source_context

if TYPE_CHECKING:
    from elspeth.contracts.plugin_context import PluginContext

OBSERVED = {"mode": "observed"}

PRODUCTS_CSV = "sku,description,price\nhats,A fine hat,2.00\ncoats,A warm coat,40.00\n"

PRODUCTS_JSON = json.dumps(
    [
        {"sku": "hats", "description": "A fine hat", "tax": {"rate": 0.1, "code": "STD"}},
        {"sku": "coats", "description": "A warm coat", "tax": {"rate": 0.2, "code": "STD"}},
        {"sku": "socks", "description": "Plain socks"},
    ]
)


def build(**overrides: Any) -> ReferenceJoin:
    options: dict[str, Any] = {
        "schema": OBSERVED,
        "reference_content": PRODUCTS_CSV,
        "reference_format": "csv",
        "key_field": "product",
        "reference_key_name": "sku",
        "output": {"product_description": "ref['description']"},
    }
    options.update(overrides)
    return ReferenceJoin(options)


@pytest.fixture
def ctx() -> "PluginContext":
    return make_source_context()


class TestJoinSemantics:
    @pytest.mark.parametrize(
        ("reference_format", "reference_content", "expected_value", "expected_type"),
        [
            ("csv", "category,response_sla_hours\nbilling,24\n", "24", "str"),
            ("json", '[{"category":"billing","response_sla_hours":24}]', 24, "int"),
        ],
    )
    def test_numeric_reference_cells_require_truthful_consumer_and_repair_guidance(
        self,
        ctx: "PluginContext",
        tmp_path: Path,
        reference_format: str,
        reference_content: str,
        expected_value: str | int,
        expected_type: str,
    ) -> None:
        from elspeth.plugins.sinks.csv_sink import CSVSink
        from elspeth.plugins.transforms.type_coerce import TypeCoerce
        from elspeth.web.composer.skills import load_skill

        transform = build(
            reference_format=reference_format,
            reference_content=reference_content,
            key_field="category",
            reference_key_name="category",
            output={"response_sla_hours": "ref['response_sla_hours']"},
        )
        result = transform.process(make_pipeline_row({"category": "billing"}), ctx)
        assert result.row is not None
        assert result.row["response_sla_hours"] == expected_value
        assert _declared_output_field(transform, "response_sla_hours").field_type == expected_type
        sink = CSVSink(
            {
                "path": str(tmp_path / "output.csv"),
                "schema": {"mode": "fixed", "fields": ["category: str", "response_sla_hours: int"]},
            }
        )
        if reference_format == "csv":
            with pytest.raises(ValidationError, match="int_type"):
                sink.input_schema.model_validate(result.row.to_dict())
            conversion = TypeCoerce(
                {
                    "schema": {"mode": "flexible", "fields": ["response_sla_hours: str"]},
                    "conversions": [{"field": "response_sla_hours", "to": "int"}],
                }
            )
            converted = conversion.process(result.row, ctx)
            assert converted.row is not None
            assert converted.row["response_sla_hours"] == 24
            sink.input_schema.model_validate(converted.row.to_dict())
        else:
            sink.input_schema.model_validate(result.row.to_dict())

        assistance = ReferenceJoin.get_agent_assistance()
        assert assistance is not None
        hints = " ".join(hint.text for hint in assistance.composer_hints)
        assert "CSV cells remain strings" in hints
        assert "JSON numbers retain numeric types" in hints
        assert "type_coerce" in hints
        assert "field_mapper" in hints
        assert "arriving str" in hints
        assert "Never replace a supplied CSV" in hints
        skill = load_skill("pipeline_composer")
        repair = next(line for line in skill.splitlines() if line.startswith("| Joined or enriched field"))
        assert "get_plugin_schema" in repair
        assert "get_plugin_assistance" in repair
        assert "Preserve supplied reference data" in repair
        assert "explicit conversion before the consumer" in repair

    def test_composer_assistance_wires_an_existing_upload(self) -> None:
        assistance = ReferenceJoin.get_agent_assistance()
        assert assistance is not None
        hints = " ".join(hint.text for hint in assistance.composer_hints)
        assert "list_blobs" in hints
        assert "get_blob_metadata" in hints
        assert "node:<node_id>.options.reference_content" in hints
        assert "create_blob only for table bytes you create" in hints
        assert "reference_format explicitly" in hints

    def test_rejects_reference_index_cartesian_product_above_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(reference_join, "MAX_REFERENCE_INDEX_CELLS", 3)

        with pytest.raises(PluginConfigError, match=r"2 entries and 2 output fields.*4 values; the limit is 3"):
            build(output={"description": "ref['description']", "price": "ref['price']"})

    @pytest.mark.parametrize(
        "expression",
        [
            "ref['description'] * 1000000",
            "ref['description'] % ref['price']",
            "ref['description'] + ref['price']",
        ],
    )
    def test_rejects_text_amplifying_output_expressions_before_evaluation(self, expression: str) -> None:
        with pytest.raises(PluginConfigError, match="can amplify text"):
            build(output={"description": expression})

    def test_rejects_aggregate_materialized_output_above_byte_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(reference_join, "MAX_REFERENCE_INDEX_BYTES", 20)

        with pytest.raises(PluginConfigError, match="20-byte materialized index limit"):
            build(output={"first": "upper(ref['description'])", "second": "upper(ref['description'])"})

    def test_rejects_repeated_large_values_inside_container_before_serialization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(reference_join, "MAX_REFERENCE_INDEX_BYTES", 20)

        with pytest.raises(PluginConfigError, match="20-byte materialized index limit"):
            build(output={"copies": "[ref['description'], ref['description']]"})

    @pytest.mark.parametrize(
        "expression",
        [
            "[upper(ref['description']), upper(ref['description'])]",
            "len([upper(ref['description']), upper(ref['description'])])",
        ],
    )
    def test_rejects_eager_string_copies_inside_container(self, expression: str) -> None:
        with pytest.raises(PluginConfigError, match="eager container construction"):
            build(output={"copies": expression})

    def test_rejects_invalid_builtin_arity_before_argument_evaluation(self) -> None:
        with pytest.raises(PluginConfigError, match="requires 1 arguments"):
            build(output={"copies": "len(upper(ref['description']), upper(ref['description']))"})

    @pytest.mark.parametrize(
        "expression",
        [
            "len(strip(upper(ref['description']), strip(lower(ref['description']))))",
            "len({strip(ref['description'], 'a'), strip(ref['description'], 'ab')})",
        ],
    )
    def test_rejects_repeated_string_copying_calls_without_a_list_literal(self, expression: str) -> None:
        with pytest.raises(PluginConfigError, match="repeated string-copying calls"):
            build(output={"copies": expression})

    def test_csv_flat_hit_adds_named_field(self, ctx: "PluginContext") -> None:
        transform = build()
        result = transform.process(make_pipeline_row({"order_id": "a", "product": "hats"}), ctx)

        assert result.status == "success"
        assert result.row is not None
        assert result.row["product_description"] == "A fine hat"
        # The join enriches; it never drops the fields it arrived with.
        assert result.row["order_id"] == "a"
        assert result.row["product"] == "hats"

    def test_json_nested_hit_resolves_a_subscript_path(self, ctx: "PluginContext") -> None:
        transform = build(
            reference_content=PRODUCTS_JSON,
            reference_format="json",
            output={"tax_rate": "ref['tax']['rate']"},
        )
        result = transform.process(make_pipeline_row({"product": "coats"}), ctx)

        assert result.status == "success"
        assert result.row is not None
        assert result.row["tax_rate"] == 0.2

    def test_multiple_outputs_from_one_match(self, ctx: "PluginContext") -> None:
        transform = build(output={"desc": "ref['description']", "list_price": "ref['price']"})
        result = transform.process(make_pipeline_row({"product": "coats"}), ctx)

        assert result.status == "success"
        assert result.row is not None
        assert result.row["desc"] == "A warm coat"
        assert result.row["list_price"] == "40.00"

    def test_declared_output_fields_are_the_output_map_keys(self) -> None:
        transform = build(output={"desc": "ref['description']", "list_price": "ref['price']"})
        assert transform.declared_output_fields == frozenset({"desc", "list_price"})

    def test_numeric_reference_key_matches_a_string_row_value(self, ctx: "PluginContext") -> None:
        """A CSV source gives "42"; a JSON table may hold 42. They must join."""
        transform = build(
            reference_content=json.dumps([{"sku": 42, "description": "Answer"}]),
            reference_format="json",
            output={"desc": "ref['description']"},
        )
        result = transform.process(make_pipeline_row({"product": "42"}), ctx)

        assert result.status == "success"
        assert result.row is not None
        assert result.row["desc"] == "Answer"


class TestMissPolicy:
    """A key miss and an unresolvable path are governed by ONE policy.

    Both branches are asserted for every mode, because the two cases take
    different routes through ``process`` and a policy that covered only the
    first would still look correct from the outside.
    """

    def test_key_miss_fails_the_row_by_default(self, ctx: "PluginContext") -> None:
        transform = build()
        result = transform.process(make_pipeline_row({"product": "gloves"}), ctx)

        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "reference_miss"
        assert result.reason["unresolved_fields"] == ["product_description"]
        # The join key is row data: named by field, never by value.
        assert result.reason["field"] == "product"
        assert "gloves" not in repr(result.reason)

    def test_key_miss_writes_null(self, ctx: "PluginContext") -> None:
        transform = build(on_miss="null")
        result = transform.process(make_pipeline_row({"product": "gloves"}), ctx)

        assert result.status == "success"
        assert result.row is not None
        assert result.row["product_description"] is None

    def test_key_miss_writes_the_default(self, ctx: "PluginContext") -> None:
        transform = build(on_miss="default", default_values={"product_description": "Unknown product"})
        result = transform.process(make_pipeline_row({"product": "gloves"}), ctx)

        assert result.status == "success"
        assert result.row is not None
        assert result.row["product_description"] == "Unknown product"

    def test_unresolved_path_in_a_matched_entry_fails_the_row(self, ctx: "PluginContext") -> None:
        transform = build(
            reference_content=PRODUCTS_JSON,
            reference_format="json",
            output={"tax_rate": "ref['tax']['rate']"},
        )
        # "socks" matches, but carries no tax member.
        result = transform.process(make_pipeline_row({"product": "socks"}), ctx)

        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["reason"] == "reference_miss"
        assert result.reason["unresolved_fields"] == ["tax_rate"]
        assert "did not resolve" in result.reason["error"]
        assert "socks" not in repr(result.reason)

    def test_unresolved_path_nulls_only_that_field(self, ctx: "PluginContext") -> None:
        transform = build(
            reference_content=PRODUCTS_JSON,
            reference_format="json",
            on_miss="null",
            output={"desc": "ref['description']", "tax_rate": "ref['tax']['rate']"},
        )
        result = transform.process(make_pipeline_row({"product": "socks"}), ctx)

        assert result.status == "success"
        assert result.row is not None
        assert result.row["tax_rate"] is None
        # The sibling output still resolved, so nulling must not be all-or-nothing.
        assert result.row["desc"] == "Plain socks"

    def test_unresolved_path_takes_the_default(self, ctx: "PluginContext") -> None:
        transform = build(
            reference_content=PRODUCTS_JSON,
            reference_format="json",
            on_miss="default",
            output={"desc": "ref['description']", "tax_rate": "ref['tax']['rate']"},
            default_values={"desc": "?", "tax_rate": 0.0},
        )
        result = transform.process(make_pipeline_row({"product": "socks"}), ctx)

        assert result.status == "success"
        assert result.row is not None
        assert result.row["tax_rate"] == 0.0
        assert result.row["desc"] == "Plain socks"

    def test_missing_join_column_is_a_row_error_not_a_crash(self, ctx: "PluginContext") -> None:
        transform = build()
        result = transform.process(make_pipeline_row({"order_id": "a"}), ctx)

        assert result.status == "error"
        assert result.reason is not None
        assert result.reason["field"] == "product"


class TestLoadTimeRejection:
    def test_duplicate_csv_header_is_refused_before_a_value_is_overwritten(self) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content="sku,description,description\nhats,First,Last\n")

        assert "duplicate CSV header" in str(exc.value)
        assert "'description'" in str(exc.value)

    @pytest.mark.parametrize(
        "table",
        [
            '[{"sku":"hats","description":"First","description":"Last"}]',
            '[{"sku":"hats","description":"Fine","tax":{"rate":1,"rate":2}}]',
        ],
    )
    def test_duplicate_json_object_member_is_refused_even_when_nested(self, table: str) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content=table, reference_format="json")

        assert "duplicate JSON object member" in str(exc.value)

    def test_distinct_case_sensitive_reference_names_remain_distinct(self, ctx: "PluginContext") -> None:
        transform = build(reference_content="sku,description,Description\nhats,Lower,Upper\n")

        result = transform.process(make_pipeline_row({"product": "hats"}), ctx)
        assert result.row is not None
        assert result.row["product_description"] == "Lower"

    def test_duplicate_reference_keys_are_refused(self) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content="sku,description\nhats,One\nhats,Two\n")

        message = str(exc.value)
        assert "duplicate reference key" in message
        assert "'hats'" in message
        # The positions are the actionable half — say WHICH entries collided.
        assert "0" in message and "1" in message

    def test_key_field_naming_an_output_field_is_refused(self) -> None:
        """The live invariant gate mutates key_field this way and requires refusal."""
        with pytest.raises(PluginConfigError) as exc:
            build(key_field="product_description")

        assert "key_field" in str(exc.value)

    def test_empty_output_map_is_refused(self) -> None:
        with pytest.raises(PluginConfigError):
            build(output={})

    def test_default_values_naming_an_unknown_field_is_refused(self) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(on_miss="default", default_values={"product_description": "x", "typo_field": "y"})

        assert "typo_field" in str(exc.value)

    def test_on_miss_default_without_a_default_is_refused(self) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(on_miss="default")

        assert "product_description" in str(exc.value)

    def test_unparseable_json_is_refused_at_load(self) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content="{not json", reference_format="json")

        assert "not valid JSON" in str(exc.value)

    def test_a_top_level_json_object_is_refused(self) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content=json.dumps({"hats": {"description": "A fine hat"}}), reference_format="json")

        assert "array of objects" in str(exc.value)

    def test_a_missing_reference_key_column_is_refused(self) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content="code,description\nhats,A fine hat\n")

        assert "sku" in str(exc.value)

    def test_a_path_matching_no_entry_at_all_is_refused(self) -> None:
        """Sparse data resolves somewhere; a typo resolves nowhere."""
        with pytest.raises(PluginConfigError) as exc:
            build(output={"desc": "ref['descriptoin']"})

        assert "resolved against none" in str(exc.value)

    def test_an_invalid_expression_names_the_output_field(self) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(output={"desc": "__import__('os').system('x')"})

        assert "desc" in str(exc.value)

    @pytest.mark.parametrize(
        "expression",
        ["{ref['description'], ref['sku']}", "ref['description'] or {1}", "[{ref['sku']}]"],
    )
    def test_an_expression_that_can_store_a_set_is_refused(self, expression: str) -> None:
        """A set has no canonical order: the joined value would differ between processes (elspeth-5887fb7928)."""
        with pytest.raises(PluginConfigError) as exc:
            build(output={"tags": expression})

        assert "output field 'tags'" in str(exc.value)
        assert "can produce a set, which has no canonical order" in str(exc.value)

    def test_a_set_literal_consumed_by_a_membership_test_builds(self) -> None:
        transform = build(output={"is_hat": "ref['sku'] in {'hats', 'caps'}"})

        assert transform is not None

    def test_an_expression_addressing_row_is_refused(self) -> None:
        """Only the matched entry is in scope; 'row' is not a second grammar."""
        with pytest.raises(PluginConfigError):
            build(output={"desc": "row['description']"})


class TestDeliveryPathsAgree:
    """The CLI file path and the web inline-content path must be indistinguishable.

    This is the regression test for the type mismatch the design exists to
    avoid: the loader used to be able to hand this option a PARSED value while
    blob substitution hands it a STRING.
    """

    def test_materialized_file_and_inline_string_produce_identical_rows(self, tmp_path: Path, ctx: "PluginContext") -> None:
        settings_path = tmp_path / "settings.yaml"
        settings_path.write_text("transforms: []\n", encoding="utf-8")
        (tmp_path / "products.csv").write_text(PRODUCTS_CSV, encoding="utf-8")

        materialized = TemplateOptionMaterializer(settings_path).materialize_options(
            {
                "schema": OBSERVED,
                "reference_file": "products.csv",
                "reference_format": "csv",
                "key_field": "product",
                "reference_key_name": "sku",
                "output": {"product_description": "ref['description']"},
            }
        )

        # The loader must hand over TEXT, exactly as blob substitution does.
        assert isinstance(materialized["reference_content"], str)
        assert materialized["reference_source"] == "products.csv"
        assert "reference_file" not in materialized

        row = {"order_id": "a", "product": "hats"}
        from_file = ReferenceJoin(materialized).process(make_pipeline_row(row), ctx)
        from_inline = build().process(make_pipeline_row(row), ctx)

        assert from_file.status == from_inline.status == "success"
        assert from_file.row is not None and from_inline.row is not None
        assert from_file.row.to_dict() == from_inline.row.to_dict()

    def test_a_reference_file_outside_the_config_directory_is_blocked(self, tmp_path: Path) -> None:
        from elspeth.core.template_materialization import TemplateFileError

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "settings.yaml").write_text("transforms: []\n", encoding="utf-8")
        (tmp_path / "outside.csv").write_text(PRODUCTS_CSV, encoding="utf-8")

        with pytest.raises(TemplateFileError) as exc:
            TemplateOptionMaterializer(config_dir / "settings.yaml").materialize_options({"reference_file": "../outside.csv"})

        assert "traversal" in str(exc.value)

    def test_the_web_loader_refuses_reference_file_and_says_what_to_inline(self) -> None:
        """Registration is what closes web/paths.py's key-name allowlist hole."""
        with pytest.raises(ValueError) as exc:
            TemplateOptionMaterializer.reject_file_backed_options(
                {"transforms": [{"name": "enrich", "options": {"reference_file": "products.csv"}}]}
            )

        message = str(exc.value)
        assert "reference_file" in message
        # The remediation list is derived from the registry, so our key is in it.
        assert "reference_content" in message


class TestTheTableIsWholeOrItIsRefused:
    """Every defect below used to LOAD, then misbehave one row at a time.

    The unifying rule: a reference table that cannot answer a lookup honestly is
    a configuration error, and configuration errors are reported at load. The
    alternative each of these had before is worse than a crash — a value that
    reads as resolved, or a miss on every row that on_miss then papers over.
    """

    def test_a_short_csv_row_is_refused_rather_than_joining_as_a_null(self) -> None:
        """csv.DictReader pads a short row with restval; the pad must not become data.

        This is the sentinel's whole reason for existing, defeated one layer
        earlier: a None written by restval is an ordinary value, so it resolves,
        and on_miss: fail — the strictest policy there is — never sees it.
        """
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content="sku,description,price\nhats,A fine hat\n", on_miss="fail")

        message = str(exc.value)
        assert "data row 1" in message
        assert "price" in message

    def test_an_empty_trailing_cell_is_a_value_not_a_short_row(self) -> None:
        """The refusal above must not swallow the ordinary case it sits next to.

        An empty cell reads as "" and is data the table chose to leave blank; a
        MISSING cell reads as None and is a row that ran out. Refusing the first
        would reject most real exports.
        """
        transform = build(reference_content="sku,description\nhats,\n", output={"d": "ref['description']"})

        result = transform.process(make_pipeline_row({"product": "hats"}), make_source_context())

        assert result.status == "success"
        assert result.row is not None
        assert result.row.to_dict()["d"] == ""

    def test_surplus_cells_are_refused_and_name_the_orphan_value(self) -> None:
        """DictReader buckets extra cells under restkey, where no expression can read them."""
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content="sku,description\nhats,A fine hat,extra\n")

        assert "belongs to no column" in str(exc.value)

    def test_surplus_cells_are_refused_before_the_missing_key_column_is_sorted(self) -> None:
        """Regression: this raised a bare TypeError out of config validation.

        With the key column absent AND a surplus cell, the 'available keys'
        diagnostic sorted a dict keyed by {str, ..., None}, so the author got
        `'<' not supported between NoneType and str` where a written message
        was already waiting.
        """
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content="code,description\nhats,A fine hat,extra\n")

        assert "belongs to no column" in str(exc.value)

    @pytest.mark.parametrize(
        ("label", "content", "reference_format"),
        [
            ("csv header with no data rows", "sku,description\n", "csv"),
            ("json empty array", "[]", "json"),
        ],
    )
    def test_an_empty_table_is_refused_like_any_other_empty_container(self, label: str, content: str, reference_format: str) -> None:
        """A blank file already refused; these two did not. The inconsistency was the tell.

        An empty table cannot answer any lookup, so every row misses: under the
        default on_miss: fail the run yields nothing, and under null it silently
        nulls the enrichment for the whole run.
        """
        del label
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content=content, reference_format=reference_format, output={"d": "ref['description']"})

        assert "no entries" in str(exc.value)

    def test_a_broken_expression_is_refused_rather_than_becoming_a_miss(self) -> None:
        """Sparse data and a broken expression are different facts.

        Both used to arrive as _UNRESOLVED, and on_miss cannot tell them apart —
        so a division by zero on one entry was indistinguishable from a table
        that legitimately omits that path, which is what the examples teach
        operators to expect.
        """
        table = json.dumps([{"sku": "hats", "n": 1, "q": 2}, {"sku": "coats", "n": 1, "q": 0}])
        with pytest.raises(PluginConfigError) as exc:
            build(reference_content=table, reference_format="json", output={"p": "ref['n'] / ref['q']"})

        message = str(exc.value)
        assert "broken expression" in message
        assert "'coats'" in message

    def test_a_sparse_entry_is_still_governed_by_on_miss(self) -> None:
        """The other side of the discrimination above: absence stays a miss."""
        table = json.dumps([{"sku": "hats", "description": "A fine hat"}, {"sku": "coats"}])
        transform = build(reference_content=table, reference_format="json", output={"d": "ref['description']"}, on_miss="null")
        ctx_local = make_source_context()

        result = transform.process(make_pipeline_row({"product": "coats"}), ctx_local)

        assert result.status == "success"
        assert result.row is not None
        assert result.row.to_dict()["d"] is None

    def test_percent_format_expression_is_refused_before_sparse_evaluation(self) -> None:
        """Formatting can allocate before the retained-byte gate, so load refuses it."""
        table = json.dumps([{"sku": "hats", "attrs": {"description": "A fine hat"}}, {"sku": "coats", "attrs": {}}])
        with pytest.raises(PluginConfigError, match="can amplify text"):
            build(
                reference_content=table,
                reference_format="json",
                output={"d": "'%(description)s' % ref['attrs']"},
                on_miss="null",
            )


class TestANullIsAValueAndAMissIsNot:
    """The sentinel's stated purpose, which nothing asserted.

    ``_UNRESOLVED`` exists because ``None`` is a legitimate value a reference
    table may hold. No fixture in this file carried a table-authored null, so
    replacing ``_UNRESOLVED = object()`` with ``_UNRESOLVED = None`` left the
    whole suite green — the design's central distinction was documented and
    unverified.
    """

    def test_a_table_authored_null_is_a_hit_under_the_strictest_miss_policy(self) -> None:
        table = json.dumps([{"sku": "hats", "description": None}])
        transform = build(reference_content=table, reference_format="json", output={"d": "ref['description']"}, on_miss="fail")
        ctx_local = make_source_context()

        result = transform.process(make_pipeline_row({"product": "hats"}), ctx_local)

        assert result.status == "success", "a JSON null is a value the table holds, not a failure to resolve"
        assert result.row is not None
        assert result.row.to_dict()["d"] is None
        assert result.success_reason is not None
        assert result.success_reason["metadata"]["matched"] is True
        # The discriminator: a null that RESOLVED leaves this list empty, where
        # a path that did not fit would name the field.
        assert result.success_reason["metadata"]["unresolved_fields"] == []

    def test_an_absent_path_and_an_authored_null_are_told_apart_in_one_table(self) -> None:
        """Same field, same run: one entry holds null, the other omits the key."""
        table = json.dumps([{"sku": "hats", "description": None}, {"sku": "coats"}])
        transform = build(reference_content=table, reference_format="json", output={"d": "ref['description']"}, on_miss="null")
        ctx_local = make_source_context()

        authored_null = transform.process(make_pipeline_row({"product": "hats"}), ctx_local)
        absent_path = transform.process(make_pipeline_row({"product": "coats"}), ctx_local)

        assert authored_null.success_reason is not None
        assert absent_path.success_reason is not None
        # Both rows carry d=None. Only the audit trail distinguishes them, which
        # is exactly what the sentinel buys.
        assert authored_null.row is not None and authored_null.row.to_dict()["d"] is None
        assert absent_path.row is not None and absent_path.row.to_dict()["d"] is None
        assert authored_null.success_reason["metadata"]["unresolved_fields"] == []
        assert absent_path.success_reason["metadata"]["unresolved_fields"] == ["d"]


class TestJoinKeySpelling:
    def test_an_integral_float_joins_against_an_integer_key(self) -> None:
        """A JSON source or an upstream numeric transform can carry 42.0 for 42.

        Spelling those differently missed the join silently: under on_miss: fail
        it quarantined correct data, and under null it nulled it.
        """
        table = json.dumps([{"sku": 42, "description": "A fine hat"}])
        transform = build(reference_content=table, reference_format="json", output={"d": "ref['description']"}, on_miss="fail")
        ctx_local = make_source_context()

        for spelling in (42, "42", 42.0):
            result = transform.process(make_pipeline_row({"product": spelling}), ctx_local)
            assert result.status == "success", f"{spelling!r} should reach the same entry as 42"

    def test_a_non_integral_float_keeps_its_own_spelling(self) -> None:
        table = json.dumps([{"sku": 7.5, "description": "Half a hat"}])
        transform = build(reference_content=table, reference_format="json", output={"d": "ref['description']"}, on_miss="fail")
        ctx_local = make_source_context()

        assert transform.process(make_pipeline_row({"product": 7.5}), ctx_local).status == "success"
        assert transform.process(make_pipeline_row({"product": "7.5"}), ctx_local).status == "success"

    def test_a_bom_does_not_hide_the_key_column(self) -> None:
        """An Excel-exported CSV keeps the BOM inside its first header name.

        The refusal it produced named ['description', '﻿sku'] — which in a
        terminal reads as though 'sku' is present and was rejected anyway.
        """
        transform = build(reference_content="﻿sku,description\nhats,A fine hat\n", output={"d": "ref['description']"})
        ctx_local = make_source_context()

        result = transform.process(make_pipeline_row({"product": "hats"}), ctx_local)

        assert result.status == "success"
        assert result.row is not None
        assert result.row.to_dict()["d"] == "A fine hat"


def _declared_output_field(transform: ReferenceJoin, name: str) -> Any:
    config = transform._output_schema_config
    assert config is not None and config.fields is not None
    return {field.name: field for field in config.fields}[name]


class TestJoinedOutputFieldTypes:
    """The resolved index knows every value the join can emit (elspeth-cd5cb844bc).

    The whole table is resolved at config load, so under ``on_miss: fail`` the
    set of values a field can carry is CLOSED — the declared type derives from
    it instead of erasing to ``any``. ``default`` unifies that set with the
    configured default; ``null`` retains the known hit type and makes the field
    nullable, because any row may miss and take a ``None``.
    """

    def test_a_csv_table_under_fail_derives_str(self) -> None:
        """csv.DictReader yields str for every cell, so a csv join is str."""
        transform = build(on_miss="fail")
        field = _declared_output_field(transform, "product_description")
        assert field.field_type == "str"
        assert field.required is True
        assert field.nullable is False, "no value in the closed emitted set is None"

    def test_a_json_table_under_fail_derives_the_value_type(self) -> None:
        """Sparse entries fail the row under fail, so they do not widen the type."""
        transform = build(
            reference_content=PRODUCTS_JSON,
            reference_format="json",
            output={"tax_rate": "ref['tax']['rate']"},
            on_miss="fail",
        )
        field = _declared_output_field(transform, "tax_rate")
        assert field.field_type == "float"

    def test_a_bool_value_derives_bool_not_int(self) -> None:
        table = json.dumps([{"sku": "hats", "in_stock": True}, {"sku": "coats", "in_stock": False}])
        transform = build(reference_content=table, reference_format="json", output={"stocked": "ref['in_stock']"})
        assert _declared_output_field(transform, "stocked").field_type == "bool"

    def test_mixed_types_across_entries_abstain_to_any(self) -> None:
        table = json.dumps([{"sku": "hats", "code": 1}, {"sku": "coats", "code": "X"}])
        transform = build(reference_content=table, reference_format="json", output={"code": "ref['code']"})
        assert _declared_output_field(transform, "code").field_type == "any"

        for product in ("hats", "coats"):
            result = transform.process(make_pipeline_row({"product": product}), make_source_context())
            assert result.row is not None
            validated = transform.output_schema.model_validate(result.row.to_dict(), strict=True)
            assert validated.code == result.row["code"]

    def test_a_structured_value_abstains_to_any(self) -> None:
        transform = build(
            reference_content=PRODUCTS_JSON,
            reference_format="json",
            output={"tax": "ref['tax']"},
            on_miss="null",
        )
        assert _declared_output_field(transform, "tax").field_type == "any"

    def test_a_table_authored_null_under_fail_makes_the_field_nullable(self) -> None:
        table = json.dumps([{"sku": "hats", "note": "fine"}, {"sku": "coats", "note": None}])
        transform = build(reference_content=table, reference_format="json", output={"note": "ref['note']"})
        field = _declared_output_field(transform, "note")
        assert field.field_type == "str", "the type comes from the non-null values"
        assert field.nullable is True, "the table holds a null this join will emit"

        result = transform.process(make_pipeline_row({"product": "coats"}), make_source_context())
        assert result.row is not None
        validated = transform.output_schema.model_validate(result.row.to_dict(), strict=True)
        assert validated.note is None
        with pytest.raises(ValidationError):
            transform.output_schema.model_validate({"product": "coats"}, strict=True)

    def test_on_miss_null_keeps_known_hit_type_and_validates_hits_and_misses(self) -> None:
        transform = build(on_miss="null")
        field = _declared_output_field(transform, "product_description")
        assert field.field_type == "str"
        assert field.required is True
        assert field.nullable is True

        for product, expected in (("hats", "A fine hat"), ("gloves", None)):
            result = transform.process(make_pipeline_row({"product": product}), make_source_context())
            assert result.row is not None
            validated = transform.output_schema.model_validate(result.row.to_dict(), strict=True)
            assert validated.product_description == expected

    def test_on_miss_default_unifies_with_a_matching_default(self) -> None:
        transform = build(on_miss="default", default_values={"product_description": "n/a"})
        field = _declared_output_field(transform, "product_description")
        assert field.field_type == "str"
        assert field.nullable is False

    def test_on_miss_default_with_a_foreign_typed_default_abstains(self) -> None:
        """A key miss is always possible, so the default's type joins the set."""
        transform = build(on_miss="default", default_values={"product_description": 0})
        assert _declared_output_field(transform, "product_description").field_type == "any"

    def test_on_miss_default_with_a_null_default_is_nullable(self) -> None:
        transform = build(on_miss="default", default_values={"product_description": None})
        field = _declared_output_field(transform, "product_description")
        assert field.field_type == "str"
        assert field.nullable is True

    def test_emitted_row_contract_carries_the_derived_type(self) -> None:
        """ADR-014: the contract on the emitted row states str, not object."""
        transform = build()
        result = transform.process(make_pipeline_row({"product": "hats"}), make_source_context())
        assert result.row is not None and result.row.contract is not None
        field = {f.normalized_name: f for f in result.row.contract.fields}["product_description"]
        assert field.python_type is str
        assert field.source == "declared"

    def test_an_entry_that_cannot_emit_contributes_no_value(self) -> None:
        """Under fail, one unresolved field fails the WHOLE row (``process``).

        So "coats" — whose ``b`` does not resolve — emits nothing at all, and
        its ``a`` of None is not a value this join can ever write. Counting it
        would declare ``a`` nullable and then refuse a true non-nullable
        declaration, which is the closed set being read too wide.
        """
        table = json.dumps([{"sku": "hats", "a": "x", "b": "y"}, {"sku": "coats", "a": None}])
        transform = build(reference_content=table, reference_format="json", output={"a": "ref['a']", "b": "ref['b']"})
        field = _declared_output_field(transform, "a")
        assert field.field_type == "str"
        assert field.nullable is False, "the only entry that can emit carries no null"

    def test_under_default_a_partially_sparse_entry_still_counts(self) -> None:
        """That entry DOES emit here — the unresolved field takes the default."""
        table = json.dumps([{"sku": "hats", "a": "x", "b": "y"}, {"sku": "coats", "a": None}])
        transform = build(
            reference_content=table,
            reference_format="json",
            output={"a": "ref['a']", "b": "ref['b']"},
            on_miss="default",
            default_values={"a": "n/a", "b": "n/a"},
        )
        field = _declared_output_field(transform, "a")
        assert field.field_type == "str"
        assert field.nullable is True, "the coats row emits, carrying its authored null"

    def test_a_table_where_no_entry_resolves_every_field_abstains(self) -> None:
        """Each field resolves somewhere, so the table loads — but no row emits.

        Every key leaves some output field unresolved, so under fail every row
        fails and the emitted set is genuinely empty. ``any`` is the honest
        reading of an empty set; it is vacuous rather than wrong.
        """
        table = json.dumps([{"sku": "hats", "a": 1}, {"sku": "coats", "b": 2}])
        transform = build(reference_content=table, reference_format="json", output={"a": "ref['a']", "b": "ref['b']"})
        for name in ("a", "b"):
            field = _declared_output_field(transform, name)
            assert field.field_type == "any"
            assert field.nullable is False

    def test_live_session_shape_a_downstream_str_declaration_is_green(self) -> None:
        """Session 891b7b1e: category→response_sla_hours over csv under fail.

        The producer must declare str, and the DAG authority that a downstream
        ``response_sla_hours: str`` consumer triggers must find no mismatch.
        The str assertion carries the weight — ``any`` also returns None from
        the authority, but as an abstention, which is the foreclosure this
        ticket removes.
        """
        from elspeth.contracts.data import resolved_guarantee_type_mismatch

        transform = build(
            reference_content="category,response_sla_hours\nbilling,24\nsupport,8\n",
            key_field="category",
            reference_key_name="category",
            output={"response_sla_hours": "ref['response_sla_hours']"},
            on_miss="fail",
        )
        field = _declared_output_field(transform, "response_sla_hours")
        assert field.field_type == "str"
        assert resolved_guarantee_type_mismatch(field.field_type, str) is None


class TestAuthorDeclarationsOnJoinedFields:
    """An author's own declaration is honored when true and refused when false.

    Before elspeth-cd5cb844bc the schema builder overwrote every declared
    joined field with ``any`` — the planner's TRUE ``response_sla_hours: str``
    was forced wrong, and validation then steered the declaration downstream
    as type erasure.
    """

    def test_a_compatible_declaration_survives(self) -> None:
        transform = build(schema={"mode": "flexible", "fields": ["product_description: str"]})
        field = _declared_output_field(transform, "product_description")
        assert field.field_type == "str", "the author's declaration must not be clobbered to any"

    def test_a_declared_wider_nullable_is_honored(self) -> None:
        transform = build(
            schema={
                "mode": "flexible",
                "fields": [{"name": "product_description", "field_type": "str", "nullable": True}],
            }
        )
        field = _declared_output_field(transform, "product_description")
        assert field.field_type == "str"
        assert field.nullable is True, "an author may declare wider than the derivation proves"

    def test_an_authored_any_is_an_abstention_and_survives(self) -> None:
        transform = build(schema={"mode": "flexible", "fields": ["product_description: any"]})
        assert _declared_output_field(transform, "product_description").field_type == "any"

    def test_a_concrete_declaration_against_known_heterogeneous_values_is_refused(self) -> None:
        table = json.dumps([{"sku": "hats", "code": 1}, {"sku": "coats", "code": "X"}])
        with pytest.raises(PluginConfigError) as exc:
            build(
                reference_content=table,
                reference_format="json",
                output={"code": "ref['code']"},
                schema={"mode": "flexible", "fields": ["code: str"]},
            )
        assert "code" in str(exc.value)

    def test_a_concrete_declaration_against_known_unrepresentable_values_is_refused(self) -> None:
        table = json.dumps([{"sku": "hats", "payload": {"code": 1}}, {"sku": "coats", "payload": ["X"]}])
        with pytest.raises(PluginConfigError) as exc:
            build(
                reference_content=table,
                reference_format="json",
                output={"payload": "ref['payload']"},
                schema={"mode": "flexible", "fields": ["payload: str"]},
            )
        assert "payload" in str(exc.value)

    def test_a_concrete_declaration_survives_closed_vacuous_evidence(self) -> None:
        table = json.dumps([{"sku": "hats", "a": 1}, {"sku": "coats", "b": 2}])
        transform = build(
            reference_content=table,
            reference_format="json",
            output={"a": "ref['a']", "b": "ref['b']"},
            schema={"mode": "flexible", "fields": ["a: str"]},
        )
        assert _declared_output_field(transform, "a").field_type == "str"

    def test_a_non_join_field_keeps_its_declaration_either_way(self) -> None:
        transform = build(schema={"mode": "flexible", "fields": ["order_id: int"]})
        assert _declared_output_field(transform, "order_id").field_type == "int"

    def test_an_incompatible_declaration_is_refused_at_load(self) -> None:
        with pytest.raises(PluginConfigError) as exc:
            build(schema={"mode": "flexible", "fields": ["product_description: int"]})
        message = str(exc.value)
        assert "product_description" in message
        assert "int" in message and "str" in message

    def test_a_never_null_declaration_under_on_miss_null_is_refused(self) -> None:
        """on_miss: null writes None on any miss; a non-nullable claim is false."""
        with pytest.raises(PluginConfigError) as exc:
            build(on_miss="null", schema={"mode": "flexible", "fields": ["product_description: str"]})
        assert "nullable" in str(exc.value)

    def test_a_never_null_declaration_against_a_table_authored_null_is_refused(self) -> None:
        table = json.dumps([{"sku": "hats", "note": "fine"}, {"sku": "coats", "note": None}])
        with pytest.raises(PluginConfigError) as exc:
            build(
                reference_content=table,
                reference_format="json",
                output={"note": "ref['note']"},
                schema={"mode": "flexible", "fields": ["note: str"]},
            )
        assert "nullable" in str(exc.value)

    def test_a_true_non_nullable_declaration_survives_a_partially_sparse_entry(self) -> None:
        """The refusal must fire on a false claim only, never on a true one."""
        table = json.dumps([{"sku": "hats", "a": "x", "b": "y"}, {"sku": "coats", "a": None}])
        transform = build(
            reference_content=table,
            reference_format="json",
            output={"a": "ref['a']", "b": "ref['b']"},
            schema={"mode": "flexible", "fields": ["a: str"]},
        )
        field = _declared_output_field(transform, "a")
        assert field.field_type == "str"
        assert field.nullable is False

    def test_an_optional_joined_field_would_not_survive_its_own_round_trip(self) -> None:
        """Why the refusal below is a contradiction and not a house rule.

        The join names every output field in ``guaranteed_fields``. Honoring
        ``required: false`` would therefore build an output config that
        ``from_dict`` rejects — and because the output config is CONSTRUCTED
        DIRECTLY, that rejection would not surface until something replayed it.
        Asserted here against the real types rather than left as a claim in a
        docstring, so the refusal's justification fails if it ever stops being
        true.
        """
        from elspeth.contracts.schema import FieldDefinition, SchemaConfig, declare_missing_guaranteed_fields

        optional_joined = (FieldDefinition(name="d", field_type="str", required=False, nullable=False),)
        guaranteed = ("d",)
        built = SchemaConfig(
            mode="flexible",
            fields=declare_missing_guaranteed_fields(optional_joined, guaranteed),
            guaranteed_fields=guaranteed,
        )
        with pytest.raises(ValueError, match="contains optional fields not guaranteed"):
            SchemaConfig.from_dict(built.to_dict())

    def test_an_optional_declaration_on_a_joined_field_is_refused(self) -> None:
        """The join writes every output field on every row it emits, and names
        them all in ``guaranteed_fields``, so ``required: false`` is refutable.

        Refusing says so instead of silently rewriting it — the same doctrine
        the type and nullable checks follow. The contradiction it avoids is
        pinned by the round-trip test above.
        """
        with pytest.raises(PluginConfigError) as exc:
            build(
                schema={
                    "mode": "flexible",
                    "fields": [{"name": "product_description", "type": "str", "required": False, "nullable": False}],
                }
            )
        message = str(exc.value)
        assert "product_description" in message
        assert "guarantee" in message

    def test_a_required_declaration_on_a_joined_field_is_accepted(self) -> None:
        transform = build(
            schema={
                "mode": "flexible",
                "fields": [{"name": "product_description", "type": "str", "required": True, "nullable": False}],
            }
        )
        assert _declared_output_field(transform, "product_description").required is True

    def test_an_optional_declaration_on_a_non_joined_field_is_untouched(self) -> None:
        """Only the fields this transform creates carry the guarantee."""
        transform = build(
            schema={"mode": "flexible", "fields": [{"name": "order_id", "type": "str", "required": False, "nullable": False}]}
        )
        assert _declared_output_field(transform, "order_id").required is False


NESTED_JSON = json.dumps([{"sku": "hats", "tax": {"rate": 0.1, "codes": ["STD", "EU"]}}])


class TestReferenceIndexImmutability:
    """The resolved table is deep-frozen at load and stays unreachable from rows.

    No thaw happens at emission: PipelineRow deep-freezes row data itself and
    thaws only in ``to_dict``, so a frozen nested reference value is already the
    row's native representation, and nothing a consumer does to a thawed export
    can reach the shared index.
    """

    def test_index_entries_are_deep_frozen_at_load(self) -> None:
        transform = build(reference_content=NESTED_JSON, reference_format="json", output={"tax": "ref['tax']"})
        entries = transform._index.entries
        assert type(entries) is MappingProxyType
        assert type(entries["hats"]) is MappingProxyType
        assert type(entries["hats"]["tax"]) is MappingProxyType
        assert type(entries["hats"]["tax"]["codes"]) is tuple
        tax: Any = entries["hats"]["tax"]
        with pytest.raises(TypeError):
            tax["rate"] = 9

    def test_nested_value_reaches_the_row_frozen_and_exports_as_plain_containers(self, ctx: "PluginContext") -> None:
        transform = build(reference_content=NESTED_JSON, reference_format="json", output={"tax": "ref['tax']"})
        first = transform.process(make_pipeline_row({"product": "hats"}), ctx)
        assert first.status == "success"
        assert first.row is not None
        # In the row the value is frozen, like every nested row value.
        assert type(first.row["tax"]) is MappingProxyType
        assert first.row["tax"] == {"rate": 0.1, "codes": ("STD", "EU")}
        # The export is plain dict/list, and mutating it reaches neither the
        # index nor the next row.
        exported = first.row.to_dict()["tax"]
        assert type(exported) is dict
        assert type(exported["codes"]) is list
        assert exported == {"rate": 0.1, "codes": ["STD", "EU"]}
        exported["codes"].append("MUTATED")
        exported["rate"] = 9
        second = transform.process(make_pipeline_row({"product": "hats"}), ctx)
        assert second.row is not None
        assert second.row.to_dict()["tax"] == {"rate": 0.1, "codes": ["STD", "EU"]}
        assert transform._index.entries["hats"]["tax"]["rate"] == 0.1
