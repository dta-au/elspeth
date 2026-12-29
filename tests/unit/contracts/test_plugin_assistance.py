"""Tests for plugin assistance contract types — including deep-freeze guards."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, cast, get_type_hints

import pytest

from elspeth.contracts.plugin_assistance import (
    ComposerHint,
    PluginAssistance,
    PluginAssistanceExample,
)


class TestPluginAssistanceExampleFreeze:
    def test_title_is_required(self) -> None:
        kwargs: dict[str, Any] = {"before": None, "after": None}

        with pytest.raises(TypeError, match="missing 1 required positional argument: 'title'"):
            PluginAssistanceExample(**kwargs)

    def test_dict_fields_become_mapping_proxy(self) -> None:
        example = PluginAssistanceExample(
            title="t",
            before={"format": "text", "text_separator": " "},
            after={"format": "text", "text_separator": "\n"},
        )
        assert isinstance(example.before, MappingProxyType)
        assert isinstance(example.after, MappingProxyType)

    def test_none_fields_are_left_none(self) -> None:
        example = PluginAssistanceExample(title="t", before=None, after=None)
        assert example.before is None
        assert example.after is None

    def test_inner_mutation_is_blocked(self) -> None:
        original = {"format": "text"}
        example = PluginAssistanceExample(title="t", before=original)
        assert example.before is not None
        with pytest.raises(TypeError):
            example.before["format"] = "markdown"  # type: ignore[index]
        # And mutating the source dict does NOT affect the frozen field
        original["format"] = "markdown"
        assert example.before["format"] == "text"


class TestPluginAssistanceSecretHygiene:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("summary", "Fetch https://example.test/reference before configuring the plugin."),
            ("summary", "Provider failed with BadRequestError: inspect the named option."),
        ],
    )
    def test_package_owned_assistance_text_keeps_links_and_error_words(self, field: str, value: object) -> None:
        kwargs: dict[str, object] = {
            "plugin_name": "p",
            "issue_code": None,
            "summary": "Safe summary.",
        }
        kwargs[field] = value

        assistance = PluginAssistance(**kwargs)  # type: ignore[arg-type]

        assert assistance.summary == value

    def test_own_assistance_text_is_not_credential_scanned(self) -> None:
        assistance = PluginAssistance(
            plugin_name="p",
            issue_code=None,
            summary="The documentation calls this Authorization: Bearer authentication.",
        )

        assert assistance.summary.endswith("authentication.")

    def test_composer_hint_text_keeps_a_file_path(self) -> None:
        hint = ComposerHint("Read /var/private/input.csv and copy the headers.", frozenset())

        assert hint.text == "Read /var/private/input.csv and copy the headers."

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"before": {"headers": {"Accept": "application/json"}}},
            {"after": {"rows": [{"field": "example"}]}},
            {"before": {"prompt": "Classify the configured field."}},
        ],
    )
    def test_package_owned_example_mappings_keep_descriptive_keys(self, kwargs: dict[str, object]) -> None:
        example = PluginAssistanceExample(title="example", **kwargs)  # type: ignore[arg-type]

        assert example.before is not None or example.after is not None

    def test_safe_option_names_and_placeholder_templates_are_allowed(self) -> None:
        example = PluginAssistanceExample(
            title="Use a placeholder template",
            before={
                "prompt_template": "Summarize {{ row.content }}.",
                "api_key_secret": "openrouter",
                "required_input_fields": ["content"],
            },
            after={"response_field": "summary"},
        )
        assistance = PluginAssistance(
            plugin_name="llm",
            issue_code=None,
            summary="Call an LLM provider on each row and write the response into a field.",
            composer_hints=(ComposerHint("Use api_key_secret to name a configured secret; never paste a raw key.", frozenset()),),
            examples=(example,),
        )

        assert assistance.examples == (example,)


class TestPluginAssistanceFreeze:
    def test_examples_field_freezes_inner_dicts(self) -> None:
        example = PluginAssistanceExample(title="t", before={"k": "v"})
        assistance = PluginAssistance(
            plugin_name="web_scrape",
            issue_code="line_explode.source_field.line_framed_text",
            summary="Set text_separator to '\\n'.",
            suggested_fixes=("Set text_separator: '\\n'", "Or use format: markdown"),
            examples=(example,),
        )
        # Both examples and inner dicts are frozen.
        assert isinstance(assistance.examples, tuple)
        assert isinstance(assistance.examples[0].before, MappingProxyType)

    @pytest.mark.parametrize("missing_field", ["plugin_name", "issue_code", "summary"])
    def test_required_fields_have_no_defaults(self, missing_field: str) -> None:
        kwargs: dict[str, Any] = {
            "plugin_name": "p",
            "issue_code": None,
            "summary": "s",
        }
        del kwargs[missing_field]

        with pytest.raises(
            TypeError,
            match=rf"missing 1 required positional argument: '{missing_field}'",
        ):
            PluginAssistance(**kwargs)

    def test_optional_collection_fields_have_empty_defaults(self) -> None:
        assistance = PluginAssistance(
            plugin_name="p",
            issue_code=None,
            summary="s",
        )
        assert assistance.suggested_fixes == ()
        assert assistance.examples == ()
        assert assistance.composer_hints == ()

    def test_list_inputs_are_coerced_to_tuples(self) -> None:
        # Type annotations name tuples, but Python does not enforce that.
        # A caller passing a list must produce an immutable tuple field
        # rather than a live list reference back to caller-mutable state.
        suggested = ["fix-a", "fix-b"]
        examples = [PluginAssistanceExample(title="t")]
        annotated = ComposerHint("Read the source.", frozenset({"inspect_source"}))
        hints = [annotated]
        assistance = PluginAssistance(
            plugin_name="p",
            issue_code=None,
            summary="s",
            suggested_fixes=suggested,  # type: ignore[arg-type]
            examples=examples,  # type: ignore[arg-type]
            composer_hints=hints,
        )
        assert isinstance(assistance.suggested_fixes, tuple)
        assert isinstance(assistance.examples, tuple)
        assert assistance.composer_hints == (annotated,)
        # Mutating the original list MUST NOT affect the frozen field.
        suggested.append("fix-c")
        hints.clear()
        assert "fix-c" not in assistance.suggested_fixes
        assert assistance.composer_hints == (annotated,)

    def test_constructor_accepts_a_tuple_of_composer_hints(self) -> None:
        hint = ComposerHint("Read the source.", frozenset({"inspect_source"}))
        assert PluginAssistance("p", None, "Summary", composer_hints=(hint,)).composer_hints == (hint,)

    def test_constructor_refuses_a_plain_string_hint(self) -> None:
        with pytest.raises(TypeError, match="must contain only ComposerHint"):
            PluginAssistance("p", None, "Summary", composer_hints=cast(Any, ("plain text",)))

    def test_stored_composer_hints_have_the_normalized_type(self) -> None:
        assert get_type_hints(PluginAssistance)["composer_hints"] == tuple[ComposerHint, ...]

    def test_constructor_refuses_an_invalid_composer_hint_entry(self) -> None:
        kwargs: dict[str, Any] = {"composer_hints": (False,)}
        with pytest.raises(TypeError, match="must contain only ComposerHint"):
            PluginAssistance("p", None, "Summary", **kwargs)
