"""Known row cost is an optional plugin fact, not a runtime charge."""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import os
import socket
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

import litellm
import pytest
from litellm.litellm_core_utils.get_llm_provider_logic import get_llm_provider as library_get_llm_provider
from tiktoken.model import encoding_name_for_model

import elspeth
from elspeth.contracts.known_cost_pricing import KnownCostCounter, KnownCostPricingIdentity
from elspeth.contracts.plugin_cost import (
    NO_KNOWN_COST,
    CostBasis,
    CostCertainty,
    CostNote,
    CostPricedField,
    CostPriceSource,
    CostScope,
    CostUnit,
    CostUnpricedReason,
    KnownCostCall,
    KnownRowCost,
    NoKnownCost,
)
from elspeth.core import known_cost_tokenizer
from elspeth.core.known_cost_tokenizer import bundled_rank_path, known_cost_counter, load_bundled_encoding
from elspeth.core.llm_pricing import (
    KnownInputPricingError,
    calculate_missing_provider_cost,
    known_uncached_input_cost,
    resolve_known_cost_identity,
    resolve_tokenizer_model,
)
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.transforms.llm import transform as llm_module
from elspeth.plugins.transforms.llm.known_cost import StaticPromptParts, static_prompt_parts
from elspeth.plugins.transforms.llm.multi_query import ResponseFormat
from elspeth.plugins.transforms.llm.templates import PromptTemplate
from elspeth.plugins.transforms.llm.transform import LLMTransform
from elspeth.plugins.transforms.llm.validation import build_structured_response_directive
from tests.helpers.litellm_sign_in import SIGN_IN_PROVIDERS, install_sign_in_spy

_BEDROCK_HAIKU = "bedrock/anthropic.claude-3-haiku-20240307-v1:0"


def _llm(**overrides: Any) -> LLMTransform:
    config: dict[str, Any] = {
        "provider": "openrouter",
        "api_key": "test-key",
        "model": "openai/gpt-5",
        "prompt_template": "Answer {{ row.x }}",
        "schema": {"mode": "observed"},
        "required_input_fields": ["x"],
    }
    config.update(overrides)
    return LLMTransform(config)


def _bedrock(**overrides: Any) -> LLMTransform:
    config: dict[str, Any] = {
        "provider": "bedrock",
        "model": _BEDROCK_HAIKU,
        "region_name": "us-east-1",
        "prompt_template": "Classify this text.",
        "schema": {"mode": "observed"},
        "required_input_fields": [],
    }
    config.update(overrides)
    return LLMTransform(config)


@pytest.fixture
def fresh_encodings() -> Iterator[None]:
    """The rank loader caches per process; start and end each test empty."""
    load_bundled_encoding.cache_clear()
    yield
    load_bundled_encoding.cache_clear()


def test_contract_is_frozen_and_absence_is_distinct() -> None:
    assert type(NO_KNOWN_COST) is NoKnownCost
    assert bool(NO_KNOWN_COST)
    zero: object = 0
    assert zero != NO_KNOWN_COST
    cost = _row_cost(certainty=CostCertainty.EXACT, basis=CostBasis.STATIC_TEXT_MODEL_ENCODING)
    absent: object = NO_KNOWN_COST
    assert cost != absent
    with pytest.raises(FrozenInstanceError):
        cost.__setattr__("priced", False)
    with pytest.raises((FrozenInstanceError, TypeError)):
        NO_KNOWN_COST.__setattr__("extra", 1)
    assert BaseTransform.known_row_cost(_llm()) is NO_KNOWN_COST


def _row_cost(**overrides: Any) -> KnownRowCost:
    fields: dict[str, Any] = {
        "certainty": CostCertainty.PLUS_ROW_DATA,
        "basis": CostBasis.STATIC_TEXT_PROXY_ENCODING,
        "price_source": CostPriceSource.PRICE_CATALOGUE,
        "priced_field": CostPricedField.MODEL_SETTING,
        "scope": CostScope.INPUT_ONLY,
        "calls": (KnownCostCall("one", 0, CostUnit.INPUT_TOKENS, 0.0),),
        "per_row_quantity": 0,
        "per_row_cost_usd": 0.0,
        "priced": True,
        "unpriced_reason": None,
        "caveats": (),
    }
    fields.update(overrides)
    return KnownRowCost(**fields)


_UNPRICED: dict[str, Any] = {
    "price_source": CostPriceSource.NONE,
    "priced_field": CostPricedField.NONE,
    "priced": False,
    "per_row_cost_usd": None,
}


def test_contract_refuses_an_exact_figure_on_a_proxy_basis() -> None:
    """Any transform's declaration is checked: EXACT needs a basis that counts exactly."""
    assert _row_cost(certainty=CostCertainty.EXACT, basis=CostBasis.STATIC_TEXT_MODEL_ENCODING).certainty is CostCertainty.EXACT
    assert _row_cost(certainty=CostCertainty.FIXED_TEXT).basis is CostBasis.STATIC_TEXT_PROXY_ENCODING
    with pytest.raises(ValueError, match="exact known cost needs a basis"):
        _row_cost(certainty=CostCertainty.EXACT, basis=CostBasis.STATIC_TEXT_PROXY_ENCODING)


def test_contract_ties_price_source_to_priced() -> None:
    unpriced = _row_cost(**_UNPRICED, unpriced_reason=CostUnpricedReason.MODEL_NOT_LISTED)
    assert unpriced.priced is False
    with pytest.raises(ValueError, match="price source"):
        _row_cost(price_source=CostPriceSource.NONE)
    with pytest.raises(ValueError, match="price source"):
        _row_cost(priced=False, per_row_cost_usd=None)
    with pytest.raises(ValueError, match="priced field"):
        _row_cost(priced_field=CostPricedField.NONE)
    with pytest.raises(ValueError, match="priced field"):
        _row_cost(price_source=CostPriceSource.NONE, priced=False, per_row_cost_usd=None)
    with pytest.raises(ValueError, match="per-row price"):
        _row_cost(per_row_cost_usd=None)


@pytest.mark.parametrize("reason", list(CostUnpricedReason))
def test_contract_ties_the_unpriced_reason_to_priced(reason: CostUnpricedReason) -> None:
    """An unpriced cost always says why, and a priced one never carries a reason."""
    assert _row_cost(**_UNPRICED, unpriced_reason=reason).unpriced_reason is reason
    assert _row_cost().unpriced_reason is None
    with pytest.raises(ValueError, match="unpriced reason exactly when"):
        _row_cost(**_UNPRICED)
    with pytest.raises(ValueError, match="unpriced reason exactly when"):
        _row_cost(unpriced_reason=reason)


def test_a_non_llm_transform_can_declare_a_known_cost() -> None:
    """The interface is general: any BaseTransform overrides the default with typed facts."""
    from elspeth.contracts.enums import Determinism
    from elspeth.plugins.transforms.passthrough import PassThrough

    declared = _row_cost(certainty=CostCertainty.FIXED_TEXT)

    class _DeclaringPassThrough(PassThrough):
        determinism = Determinism.DETERMINISTIC

        def known_row_cost(self) -> KnownRowCost:
            return declared

    plugin = _DeclaringPassThrough({"schema": {"mode": "observed"}})
    assert plugin.known_row_cost() is declared
    assert PassThrough({"schema": {"mode": "observed"}}).known_row_cost() is NO_KNOWN_COST


# READ 7c's twelve controlled shapes. Under the allowlist rule a construct the
# count cannot resolve exactly is ROUGH, which moves the conditional expression
# and the local ``row`` binding from READ's reading (YELLOW, GREEN) to ROUGH.
# An if block of admitted content has a highest fixed text; its test is not
# emitted, so a lookup read only in the test does not make it ROUGH.
@pytest.mark.parametrize(
    ("template", "certainty"),
    [
        pytest.param("literal only", CostCertainty.EXACT, id="literal"),
        pytest.param("{{ row.x }}", CostCertainty.PLUS_ROW_DATA, id="row-injection"),
        pytest.param("{{ lookup.x }}", CostCertainty.ROUGH, id="lookup-only"),
        pytest.param("{% if row.x %}yes{% endif %}", CostCertainty.HIGHEST_FIXED, id="if-on-row"),
        pytest.param("{% for x in row.items %}x{% endfor %}", CostCertainty.ROUGH, id="for-over-row"),
        pytest.param("{% set x = row.a %}{% if x %}yes{% endif %}", CostCertainty.ROUGH, id="alias-via-set"),
        pytest.param("{% if lookup.x %}yes{% endif %}", CostCertainty.HIGHEST_FIXED, id="if-on-lookup"),
        pytest.param("{% if row.x %}{{ lookup.y }}{% endif %}", CostCertainty.ROUGH, id="lookup-emitted-in-branch"),
        pytest.param("{% if row.x %}{% for i in [1] %}x{% endfor %}{% endif %}", CostCertainty.ROUGH, id="loop-inside-branch"),
        pytest.param("{% for x in [1,2,3] %}x{% endfor %}", CostCertainty.ROUGH, id="for-over-literal"),
        pytest.param("{% set row = 'fixed' %}{{ row }}", CostCertainty.ROUGH, id="local-row-binding"),
        pytest.param("{% macro m(x) %}{{ x }}{% endmacro %}{{ m(row.x) }}", CostCertainty.ROUGH, id="macro"),
        pytest.param("{{ 'a' if row.b else 'c' }}", CostCertainty.ROUGH, id="conditional-expression"),
        pytest.param("{{ row.x | upper }}", CostCertainty.PLUS_ROW_DATA, id="filter-on-row"),
        pytest.param("Fixed {{ row['x'] }} text", CostCertainty.PLUS_ROW_DATA, id="row-subscript"),
    ],
)
def test_scope_aware_template_classification(template: str, certainty: CostCertainty) -> None:
    # The template shape tests count one token per character (``len``), so a
    # branch's token count is its length; the real encodings are tested below.
    parts = static_prompt_parts(template, count_tokens=len)
    assert parts.certainty is certainty
    assert (parts.highest_text is None) is (certainty is CostCertainty.ROUGH)


# One case per construct the count does not resolve exactly. Each degrades the
# call to ROUGH with the typed note: no maximum exists and only the floor, the
# top-level literal text, is counted.
@pytest.mark.parametrize(
    ("template", "counted"),
    [
        pytest.param("A{% set x = 'LONG' %}{% set x %}{% endset %}{{ x }}B", "AB", id="assignment-block-reassignment"),
        pytest.param("A{% set x = 'LONG' %}{% if row.flag %}{% set x = '' %}{% endif %}{{ x }}B", "AB", id="conditional-reassignment"),
        pytest.param("A{% set x = 'LONG' %}{% set x, y = 'b', 'c' %}{{ x }}B", "AB", id="tuple-reassignment"),
        pytest.param("A{% set x = 'LONG' %}{{ x }}B", "AB", id="single-literal-assignment"),
        pytest.param("A{% with y = 'LONG' %}{{ y }}{% endwith %}B", "AB", id="with-block"),
        pytest.param("A{{ 'LONG' | upper }}B", "AB", id="constant-filter"),
        pytest.param("A{{ 123 }}B", "AB", id="numeric-constant"),
        pytest.param("A{{ 'LONG' }}B", "AB", id="string-constant"),
        pytest.param("A{{ row.get('x', 'LONG') }}B", "AB", id="call-with-default"),
        pytest.param("A{{ row.x ~ 'LONG' }}B", "AB", id="concatenation"),
        pytest.param("A{{ row.x | replace('a', 'LONG') }}B", "AB", id="filter-with-arguments"),
        pytest.param("A{{ 'LONG' if row.b else '' }}B", "AB", id="conditional-expression"),
        pytest.param("A{% for i in [1, 2] %}LONG{% endfor %}B", "AB", id="loop-over-literal"),
        pytest.param("A{% macro m() %}LONG{% endmacro %}{{ m() }}B", "AB", id="macro"),
        pytest.param("A{% filter upper %}LONG{% endfilter %}B", "AB", id="filter-block"),
        pytest.param("A{% call m() %}LONG{% endcall %}B", "AB", id="call-block"),
        pytest.param("A{% include 'other' %}B", "AB", id="include"),
        pytest.param("A{% import 'other' as other %}B", "AB", id="import"),
        pytest.param("{% extends 'base' %}LONG{% block body %}LONG{% endblock %}", "", id="extends-replaces-top-level"),
        pytest.param("A{% if row.a %}LONG{% endif %}{% for i in [1] %}x{% endfor %}B", "AB", id="loop-beside-if"),
        pytest.param("A{% if row.a %}LONG{% set y = 1 %}{% endif %}B", "AB", id="assignment-inside-if"),
        pytest.param("A{% if row.a %}{{ 'LONG' }}{% endif %}B", "AB", id="constant-inside-if"),
    ],
)
def test_unresolved_constructs_degrade_to_rough_and_are_not_counted(template: str, counted: str) -> None:
    parts = static_prompt_parts(template, count_tokens=len)
    assert parts.certainty is CostCertainty.ROUGH
    assert CostNote.VARIABLE_TEXT_NOT_COUNTED in parts.caveats
    assert parts.highest_text is None
    assert parts.floor_text == counted


def _is_subsequence(needle: str, haystack: str) -> bool:
    remaining = iter(haystack)
    return all(character in remaining for character in needle)


# Rendered by the runtime renderer the LLM transform uses, on a truthy row and
# an empty one. The counted text must never claim more than is always sent.
@pytest.mark.parametrize(
    "template",
    [
        pytest.param("Fixed instructions only.", id="literal"),
        pytest.param("Classify: {{ row.x }} now", id="row-value"),
        pytest.param("Classify: {{ row.x | upper }}", id="row-filter"),
        pytest.param("A{% set x = 'a long fixed sentence' %}{% set x %}{% endset %}{{ x }}B", id="assignment-block-reassignment"),
        pytest.param(
            "A{% set x = 'a long fixed sentence' %}{% if row.flag %}{% set x = '' %}{% endif %}{{ x }}B", id="conditional-reassignment"
        ),
        pytest.param("A{% set x = 'a long fixed sentence' %}{% set x, y = '', 'c' %}{{ x }}B", id="tuple-reassignment"),
        pytest.param("A{{ 'long fixed' if row.flag else '' }}B", id="conditional-expression"),
        pytest.param("A{{ 'fixed' | upper }}B", id="constant-filter"),
        pytest.param("A{% for i in [1, 2] %}loop{% endfor %}B", id="loop"),
        pytest.param("A{% with y = 'w' %}{{ y }}{% endwith %}B", id="with-block"),
        pytest.param("A{% if row.flag %}if{% endif %}{% for i in [1] %}loop{% endfor %}B", id="loop-beside-if"),
    ],
)
def test_counted_text_never_exceeds_rendered_text(template: str) -> None:
    parts = static_prompt_parts(template, count_tokens=len)
    assert parts.certainty is not CostCertainty.HIGHEST_FIXED
    renderer = PromptTemplate(template)
    for row in ({"x": "value", "flag": True}, {"x": "", "flag": False}):
        rendered = renderer.render(row)
        if parts.certainty is CostCertainty.EXACT:
            assert rendered == parts.highest_text == parts.floor_text
        else:
            assert _is_subsequence(parts.floor_text, rendered), (parts.floor_text, rendered)


# Every if-shape the maximum admits, rendered by the runtime renderer on every
# combination of the flags its tests read, with every emitted row value empty
# so only fixed text remains. The counted text must equal the longest render.
@pytest.mark.parametrize(
    "template",
    [
        pytest.param("Always {% if row.a %}sometimes{% endif %} end", id="if-without-else"),
        pytest.param("A{% if row.a %}one{% elif row.b %}three three{% else %}two{% endif %}B", id="if-elif-else"),
        pytest.param("A{% if row.a %}a much longer first branch{% elif row.b %}mid{% endif %}B", id="if-elif-no-else"),
        pytest.param("S{% if row.a %}x{% if row.b %}nested and long{% else %}n{% endif %}y{% else %}zz{% endif %}E", id="nested"),
        pytest.param("Q{% if row.a %}[{{ row.x }}] long branch{% else %}{{ row.x | upper }}{% endif %}.", id="row-value-in-branch"),
        pytest.param("Top\n{%- if row.a -%}\n  trimmed body  \n{%- endif -%}\nEnd", id="whitespace-control"),
        pytest.param("Line1\n{% if row.a %}\nbody text\n{% else %}\nb\n{% endif %}\nLine2", id="newline-after-tag"),
        pytest.param("{% if row.a %}AAAA{% endif %}-{% if row.b %}BB{% else %}B{% endif %}", id="sequential-independent"),
        pytest.param("A{% if row.a and not row.b %}cond{% endif %}B", id="compound-test"),
        pytest.param("A{# comment #}{% if row.a %}{% raw %}{{ raw }}{% endraw %}{% endif %}B", id="comment-and-raw"),
    ],
)
def test_if_maximum_equals_the_longest_rendered_version(template: str) -> None:
    parts = static_prompt_parts(template, count_tokens=len)
    assert parts.certainty is CostCertainty.HIGHEST_FIXED
    assert CostNote.VARIABLE_TEXT_NOT_COUNTED not in parts.caveats
    renderer = PromptTemplate(template)
    rendered = [renderer.render({"a": a, "b": b, "x": ""}) for a, b in itertools.product((True, False), repeat=2)]
    longest = max(rendered, key=len)
    assert parts.highest_text == longest
    # The floor is the text outside the blocks, which every version sends.
    assert all(_is_subsequence(parts.floor_text, version) for version in rendered)


def test_branch_maximum_is_never_below_any_version_of_correlated_blocks() -> None:
    """Separate blocks are maximised independently, so the figure is never below a real version."""
    template = "{% if row.a %}XXXX{% endif %}{% if not row.a %}YYYY{% endif %}"
    parts = static_prompt_parts(template, count_tokens=len)
    renderer = PromptTemplate(template)
    versions = [renderer.render({"a": a}) for a in (True, False)]
    assert parts.highest_text == "XXXXYYYY"
    assert all(len(parts.highest_text) >= len(version) for version in versions)


def test_branch_counts_the_longest_version_and_floor_keeps_outside_text() -> None:
    parts = static_prompt_parts("Always {% if row.x %}sometimes{% endif %} end", count_tokens=len)
    assert parts.highest_text == "Always sometimes end"
    assert parts.floor_text == "Always  end"
    assert parts.certainty is CostCertainty.HIGHEST_FIXED
    # The test reads a row value but emits none, so no row data is added.
    assert parts.caveats == ()
    emitting = static_prompt_parts("A{% if row.x %}{{ row.y }}{% endif %}", count_tokens=len)
    assert emitting.certainty is CostCertainty.HIGHEST_FIXED
    assert emitting.caveats == (CostNote.ROW_DATA_SUBSTITUTED,)


def test_local_row_binding_is_not_row_data() -> None:
    """READ 7c's control: a template-bound ``row`` never reads the context row."""
    parts = static_prompt_parts("{% set row = 'fixed' %}{{ row }}", count_tokens=len)
    assert parts.floor_text == ""
    assert parts.certainty is CostCertainty.ROUGH
    assert CostNote.ROW_DATA_SUBSTITUTED not in parts.caveats


def _character_counter(tokenizer_model: str | None) -> KnownCostCounter:
    """One token per character, recorded as the model's own encoding, for a routed model name.

    A route that passes no model name keeps the real proxy counter.
    """
    if tokenizer_model is None:
        return known_cost_counter(None)
    return KnownCostCounter(count=len, basis=CostBasis.STATIC_TEXT_MODEL_ENCODING)


# Counted differently by the two bundled encodings, so a count names the encoding that made it.
_DISCRIMINATING = "Größenordnung über Straßen"


def _encoding_of(counter: KnownCostCounter) -> str:
    """The bundled encoding whose count of a discriminating text the counter reproduces."""
    counts = {name: len(load_bundled_encoding(name).encode_ordinary(_DISCRIMINATING)) for name in ("cl100k_base", "o200k_base")}
    assert counts["cl100k_base"] != counts["o200k_base"]
    (name,) = [name for name, count in counts.items() if count == counter.count(_DISCRIMINATING)]
    return name


def test_single_and_multi_query_price_each_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_module, "known_cost_counter", _character_counter)
    priced_quantities: list[int] = []

    def tiered_price(identity: KnownCostPricingIdentity, *, prompt_tokens: int) -> float:
        assert (identity.model, identity.provider) == ("openai/gpt-5", "openrouter")
        priced_quantities.append(prompt_tokens)
        return prompt_tokens * (2.0 if prompt_tokens > 10 else 1.0)

    monkeypatch.setattr(llm_module, "known_uncached_input_cost", tiered_price)
    single = _llm(system_prompt="system").known_row_cost()
    assert len(single.calls) == 1
    assert single.per_row_quantity == sum(priced_quantities)
    assert single.per_row_cost_usd == sum(call.cost_usd for call in single.calls if call.cost_usd is not None)
    priced_quantities.clear()
    multi = _llm(
        prompt_template="Fixed {{ row.x }}",
        queries={
            "first": {"input_fields": {"x": "x"}},
            "second": {"input_fields": {"x": "x"}},
        },
    ).known_row_cost()
    assert len(multi.calls) == 2
    assert priced_quantities == [call.quantity for call in multi.calls]
    assert multi.per_row_cost_usd == sum(priced_quantities)
    assert multi.per_row_cost_usd != sum(priced_quantities) * (2.0 if sum(priced_quantities) > 10 else 1.0)


def test_unpriced_image_and_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_module, "known_cost_counter", _character_counter)
    monkeypatch.setattr(llm_module, "known_uncached_input_cost", lambda _identity, **_kwargs: None)
    unpriced = _llm(pricing_model="unknown/known-cost-probe").known_row_cost()
    assert not unpriced.priced
    assert unpriced.per_row_cost_usd is None
    assert all(call.cost_usd is None for call in unpriced.calls)
    lookup = _llm(prompt_template="{{ lookup.value }}", required_input_fields=[], lookup={"value": "a"}).known_row_cost()
    assert lookup.certainty is CostCertainty.ROUGH
    assert CostNote.LOOKUP_VALUES_NOT_COUNTED in lookup.caveats
    # The image rule is applied from the validated config, regardless of text.
    image = _llm(image_inputs=[{"field": "picture", "format": "png"}]).known_row_cost()
    assert image.certainty is CostCertainty.ROUGH
    assert CostNote.IMAGES_SENT in image.caveats


def test_unpriced_catalog_identity_is_not_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_module, "known_cost_counter", _character_counter)
    cost = _llm(pricing_model="unknown/known-cost-probe").known_row_cost()
    assert cost.priced is False
    assert cost.per_row_cost_usd is None
    assert cost.price_source is CostPriceSource.NONE


def _one_query(template: str) -> dict[str, object]:
    return {"input_fields": {"x": "x"}, "template": template}


def test_a_maximum_call_and_a_plain_call_sum_as_a_highest_fixed_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_module, "known_cost_counter", _character_counter)
    cost = _llm(
        prompt_template="unused",
        queries={"first": _one_query("A{% if row.x %}LONGER{% else %}S{% endif %}B"), "second": _one_query("Plain {{ row.x }}")},
    ).known_row_cost()
    assert cost.certainty is CostCertainty.HIGHEST_FIXED
    assert [call.quantity for call in cost.calls] == [len("ALONGERB"), len("Plain ")]
    assert CostNote.VARIABLE_TEXT_NOT_COUNTED not in cost.caveats


@pytest.mark.parametrize(
    ("other", "images"),
    [
        pytest.param("A{% for i in [1] %}LOOP{% endfor %}B", False, id="loop-in-another-call"),
        pytest.param("Plain {{ row.x }}", True, id="images"),
    ],
)
def test_a_floor_anywhere_makes_every_call_count_its_floor(other: str, images: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """A maximum summed with a floor is neither, so the whole row is a floor and no call counts a branch."""
    monkeypatch.setattr(llm_module, "known_cost_counter", _character_counter)
    extra: dict[str, Any] = {"image_inputs": [{"field": "picture", "format": "png"}]} if images else {}
    cost = _llm(
        prompt_template="unused",
        queries={"first": _one_query("A{% if row.x %}LONGER{% else %}S{% endif %}B"), "second": _one_query(other)},
        **extra,
    ).known_row_cost()
    assert cost.certainty is CostCertainty.ROUGH
    assert cost.calls[0].quantity == len("AB")
    assert CostNote.VARIABLE_TEXT_NOT_COUNTED in cost.caveats


_LOOP_BESIDE_IF = "C{% if row.x %}LONG{% endif %}{% for i in [1] %}x{% endfor %}D"


@pytest.mark.parametrize(
    "queries",
    [
        pytest.param(None, id="one-call"),
        pytest.param(
            {"first": _one_query("A{% if row.x %}LONGER{% else %}S{% endif %}B"), "second": _one_query(_LOOP_BESIDE_IF)},
            id="beside-a-branching-call",
        ),
    ],
)
def test_a_loop_beside_an_if_makes_the_row_rough_and_every_call_count_its_floor(
    queries: dict[str, dict[str, object]] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loop next to an if has no maximum: the row is a floor, and no call counts a branch."""
    monkeypatch.setattr(llm_module, "known_cost_counter", _character_counter)
    if queries is None:
        cost = _llm(prompt_template=_LOOP_BESIDE_IF).known_row_cost()
        templates = [_LOOP_BESIDE_IF]
    else:
        cost = _llm(prompt_template="unused", queries=queries).known_row_cost()
        templates = [cast(str, query["template"]) for query in queries.values()]
    assert cost.certainty is CostCertainty.ROUGH
    floors = [static_prompt_parts(template, count_tokens=len).floor_text for template in templates]
    assert floors[-1] == "CD"
    assert [call.quantity for call in cost.calls] == [len(floor) for floor in floors]


def test_static_parts_have_no_maximum_exactly_when_rough() -> None:
    with pytest.raises(ValueError, match="no maximum exactly when"):
        StaticPromptParts(floor_text="A", highest_text=None, certainty=CostCertainty.HIGHEST_FIXED, caveats=())
    with pytest.raises(ValueError, match="no maximum exactly when"):
        StaticPromptParts(floor_text="A", highest_text="A", certainty=CostCertainty.ROUGH, caveats=())
    assert StaticPromptParts(floor_text="A", highest_text=None, certainty=CostCertainty.ROUGH, caveats=()).highest_text is None


def test_branch_is_chosen_by_token_count_not_character_length(fresh_encodings: None) -> None:
    """The branch with more tokens is counted, even when another branch has more characters."""
    proxy = load_bundled_encoding("cl100k_base")
    more_characters, more_tokens = " the the the the the the", "1a2b3c4d5e"
    # Precondition, measured with the encoding the call is counted with.
    assert len(more_characters) > len(more_tokens)
    assert len(proxy.encode_ordinary(more_characters)) < len(proxy.encode_ordinary(more_tokens))
    template = "Classify:{% if row.x %}" + more_characters + "{% else %}" + more_tokens + "{% endif %}."
    cost = _bedrock(prompt_template=template, required_input_fields=["x"]).known_row_cost()
    assert cost.basis is CostBasis.STATIC_TEXT_PROXY_ENCODING
    assert cost.certainty is CostCertainty.HIGHEST_FIXED
    counted, not_counted = f"Classify:{more_tokens}.", f"Classify:{more_characters}."
    assert len(proxy.encode_ordinary(counted)) != len(proxy.encode_ordinary(not_counted))
    assert [call.quantity for call in cost.calls] == [len(proxy.encode_ordinary(counted))]


def test_azure_deployment_needs_explicit_pricing_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_module, "known_cost_counter", _character_counter)
    priced: list[str] = []

    def price(identity: KnownCostPricingIdentity, *, prompt_tokens: int) -> float:
        priced.append(identity.model)
        return float(prompt_tokens)

    monkeypatch.setattr(llm_module, "known_uncached_input_cost", price)
    azure = {
        "provider": "azure",
        "deployment_name": "gpt-5",
        "model": "gpt-5",
        "endpoint": "https://example.openai.azure.com/",
    }
    unpriced = _llm(**azure).known_row_cost()
    assert unpriced.priced is False
    assert unpriced.per_row_cost_usd is None
    assert priced == []
    explicit = _llm(**azure, pricing_model="azure/gpt-5").known_row_cost()
    assert explicit.priced is True
    assert priced == ["azure/gpt-5"]


@pytest.mark.parametrize(
    ("config", "priced_field"),
    [
        pytest.param({}, CostPricedField.MODEL_SETTING, id="bedrock-model-setting"),
        pytest.param({"pricing_model": "azure/gpt-4o"}, CostPricedField.PRICING_MODEL_OVERRIDE, id="pricing-model-override"),
        pytest.param({"model": "bedrock/anthropic.claude-not-a-model-v9:0"}, CostPricedField.NONE, id="unpriced"),
    ],
)
def test_priced_field_names_which_configured_field_was_priced(config: dict[str, Any], priced_field: CostPricedField) -> None:
    """The typed basis says which field was priced, never its value."""
    cost = _bedrock(**config).known_row_cost()
    assert cost.priced_field is priced_field
    assert cost.priced is (priced_field is not CostPricedField.NONE)
    assert cost.priced_field in set(CostPricedField)


def test_bedrock_prefixed_identity_uses_litellm_resolution() -> None:
    """LiteLLM's own resolution prices a prefixed Bedrock id; an unmapped alias stays unpriced."""
    bare = "anthropic.claude-3-haiku-20240307-v1:0"
    assert _BEDROCK_HAIKU not in litellm.model_cost  # the raw catalogue holds only the bare key
    rate = litellm.model_cost[bare]["input_cost_per_token"]
    identity = resolve_known_cost_identity(model=_BEDROCK_HAIKU, provider="bedrock")
    assert identity.catalogued is True
    assert identity.resolved_model == bare
    assert known_uncached_input_cost(identity, prompt_tokens=1000) == pytest.approx(1000 * rate)
    alias = resolve_known_cost_identity(model="bedrock/au.primary-profile", provider="bedrock")
    assert alias.catalogued is False
    assert known_uncached_input_cost(alias, prompt_tokens=1000) is None
    no_provider = resolve_known_cost_identity(model="unknown/known-cost-probe", provider=None)
    assert no_provider.catalogued is False
    cost = _bedrock().known_row_cost()
    assert cost.priced is True
    assert cost.per_row_cost_usd == pytest.approx(cost.per_row_quantity * rate)


def test_routed_vendor_id_uses_the_vendor_models_own_encoding(monkeypatch: pytest.MonkeyPatch, fresh_encodings: None) -> None:
    """A routed id such as openai/gpt-5 is tokenized as gpt-5, which LiteLLM's resolution names, not as unmapped."""
    identity = resolve_known_cost_identity(model="openai/gpt-5", provider="openrouter")
    assert identity.resolved_model == "openai/gpt-5"
    assert resolve_tokenizer_model(model="openai/gpt-5", provider="openrouter") == "gpt-5"
    chosen: list[tuple[str, CostBasis]] = []
    real_counter = llm_module.known_cost_counter

    def recording(tokenizer_model: str | None) -> KnownCostCounter:
        counter = real_counter(tokenizer_model)
        chosen.append((_encoding_of(counter), counter.basis))
        return counter

    monkeypatch.setattr(llm_module, "known_cost_counter", recording)
    _llm().known_row_cost()
    assert chosen == [("o200k_base", CostBasis.STATIC_TEXT_MODEL_ENCODING)]


_STATIC = {"prompt_template": "Classify this text.", "required_input_fields": []}
_AZURE_GPT_4O = {"provider": "azure", "deployment_name": "gpt-4o", "model": "gpt-4o", "endpoint": "https://example.openai.azure.com/"}
_GATEWAY_GPT_4O = {"provider": "gateway", "model": "gpt-4o", "endpoint": "https://gateway.example/v1"}


@pytest.mark.parametrize(
    "config",
    [pytest.param(_AZURE_GPT_4O, id="azure-deployment-name"), pytest.param(_GATEWAY_GPT_4O, id="gateway-alias")],
)
def test_deployment_names_and_gateway_aliases_are_always_counted_by_proxy(
    config: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fresh_encodings: None
) -> None:
    """A name tiktoken would map is still not a model identity on these routes, so the count is never exact."""
    # Control: tiktoken does map the configured name to an encoding of its own.
    assert known_cost_counter(config["model"]).basis is CostBasis.STATIC_TEXT_MODEL_ENCODING
    # Positive control: the same name as a routed model identity is exact.
    assert _llm(**_STATIC, model="openai/gpt-4o").known_row_cost().certainty is CostCertainty.EXACT
    read: list[str | None] = []

    def recording(tokenizer_model: str | None) -> KnownCostCounter:
        read.append(tokenizer_model)
        return known_cost_counter(tokenizer_model)

    monkeypatch.setattr(llm_module, "known_cost_counter", recording)
    cost = _llm(**_STATIC, **config).known_row_cost()
    assert cost.certainty is CostCertainty.FIXED_TEXT
    assert cost.basis is CostBasis.STATIC_TEXT_PROXY_ENCODING
    # Counted with the stand-in, and the model setting is never passed to choose an encoding.
    assert read == [None]
    assert cost.per_row_quantity == len(load_bundled_encoding("cl100k_base").encode_ordinary("Classify this text."))
    with_row = _llm(**config, prompt_template="Classify {{ row.x }}", required_input_fields=["x"]).known_row_cost()
    assert with_row.certainty is CostCertainty.PLUS_ROW_DATA
    assert with_row.basis is CostBasis.STATIC_TEXT_PROXY_ENCODING


# Every unpriced path: an override that is not listed, a routed model that is
# not listed, and a route whose model setting is not a pricing identity.
@pytest.mark.parametrize(
    ("config", "reason"),
    [
        pytest.param({"pricing_model": "unknown/known-cost-probe"}, CostUnpricedReason.OVERRIDE_NOT_LISTED, id="override-not-listed"),
        pytest.param(
            {"provider": "bedrock", "model": "bedrock/anthropic.claude-not-a-model-v9:0", "pricing_model": "unknown/known-cost-probe"},
            CostUnpricedReason.OVERRIDE_NOT_LISTED,
            id="bedrock-override-not-listed",
        ),
        pytest.param({"model": "acme/not-a-model"}, CostUnpricedReason.MODEL_NOT_LISTED, id="openrouter-model-not-listed"),
        pytest.param(
            {"provider": "bedrock", "model": "bedrock/anthropic.claude-not-a-model-v9:0"},
            CostUnpricedReason.MODEL_NOT_LISTED,
            id="bedrock-model-not-listed",
        ),
        pytest.param(_AZURE_GPT_4O, CostUnpricedReason.MODEL_NOT_LISTED, id="azure-without-override"),
        pytest.param(_GATEWAY_GPT_4O, CostUnpricedReason.MODEL_NOT_LISTED, id="gateway-without-override"),
    ],
)
def test_unpriced_reason_names_which_configured_field_has_no_listed_price(config: dict[str, Any], reason: CostUnpricedReason) -> None:
    build = _bedrock if config.get("provider") == "bedrock" else _llm
    cost = build(**_STATIC, **config).known_row_cost()
    assert cost.priced is False
    assert cost.unpriced_reason is reason
    # Control: a listed model is priced and carries no reason.
    assert _llm(**_STATIC, model="openai/gpt-4o").known_row_cost().unpriced_reason is None


# One case per route kind whose model setting is a model identity. A static
# prompt is EXACT only when the routed model's own encoding counts it; any
# stand-in encoding caps it at FIXED_TEXT. The tokenizer follows the routed
# model, never an operator pricing identity, so a Bedrock route priced as an
# OpenAI model is still counted by proxy.
@pytest.mark.parametrize(
    ("config", "encoding", "certainty", "basis"),
    [
        pytest.param(
            {"model": "openai/gpt-4o"},
            "o200k_base",
            CostCertainty.EXACT,
            CostBasis.STATIC_TEXT_MODEL_ENCODING,
            id="openrouter-vendor-prefixed",
        ),
        pytest.param(
            {"provider": "bedrock", "model": "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0", "region_name": "us-east-1"},
            "cl100k_base",
            CostCertainty.FIXED_TEXT,
            CostBasis.STATIC_TEXT_PROXY_ENCODING,
            id="bedrock-claude-prefixed",
        ),
        pytest.param(
            {"provider": "bedrock", "model": "bedrock/us.anthropic.claude-3-5-haiku-20241022-v1:0", "region_name": "us-east-1"},
            "cl100k_base",
            CostCertainty.FIXED_TEXT,
            CostBasis.STATIC_TEXT_PROXY_ENCODING,
            id="bedrock-claude-cross-region",
        ),
        pytest.param(
            {"provider": "bedrock", "model": "bedrock/au.primary-profile", "pricing_model": "azure/gpt-4o", "region_name": "us-east-1"},
            "cl100k_base",
            CostCertainty.FIXED_TEXT,
            CostBasis.STATIC_TEXT_PROXY_ENCODING,
            id="bedrock-priced-as-openai",
        ),
        pytest.param(
            {"model": "acme/not-a-model"}, "cl100k_base", CostCertainty.FIXED_TEXT, CostBasis.STATIC_TEXT_PROXY_ENCODING, id="unknown-model"
        ),
    ],
)
def test_certainty_is_capped_by_the_tokenizer_basis(
    config: dict[str, Any],
    encoding: str,
    certainty: CostCertainty,
    basis: CostBasis,
    monkeypatch: pytest.MonkeyPatch,
    fresh_encodings: None,
) -> None:
    chosen: list[str] = []
    real_counter = llm_module.known_cost_counter

    def recording(tokenizer_model: str | None) -> KnownCostCounter:
        result = real_counter(tokenizer_model)
        chosen.append(_encoding_of(result))
        return result

    monkeypatch.setattr(llm_module, "known_cost_counter", recording)
    build = _bedrock if config.get("provider") == "bedrock" else _llm
    cost = build(**_STATIC, **config).known_row_cost()
    assert chosen == [encoding]
    assert cost.certainty is certainty
    assert cost.basis is basis
    # Row data keeps its own level on any basis; it is never exact either way.
    with_row = build(**config, prompt_template="Classify {{ row.x }}", required_input_fields=["x"]).known_row_cost()
    assert with_row.certainty is CostCertainty.PLUS_ROW_DATA
    assert with_row.basis is basis


def test_bare_bedrock_claude_id_is_a_proxy_encoding(fresh_encodings: None) -> None:
    """The third id form, a bare Bedrock id, resolves to no model tiktoken maps."""
    bare = "anthropic.claude-3-5-haiku-20241022-v1:0"
    chosen = known_cost_counter(resolve_tokenizer_model(model=bare, provider="bedrock"))
    assert chosen.basis is CostBasis.STATIC_TEXT_PROXY_ENCODING
    assert _encoding_of(chosen) == "cl100k_base"
    own = known_cost_counter(resolve_tokenizer_model(model="gpt-4o", provider=None))
    assert own.basis is CostBasis.STATIC_TEXT_MODEL_ENCODING
    assert _encoding_of(own) == "o200k_base"


@pytest.mark.parametrize(
    ("tokenizer_model", "basis"),
    [
        pytest.param("gpt-4o", CostBasis.STATIC_TEXT_MODEL_ENCODING, id="mapped"),
        pytest.param("unknown-model", CostBasis.STATIC_TEXT_PROXY_ENCODING, id="unmapped"),
        pytest.param(None, CostBasis.STATIC_TEXT_PROXY_ENCODING, id="no-model"),
    ],
)
def test_counter_basis_follows_tiktokens_model_map(tokenizer_model: str | None, basis: CostBasis, fresh_encodings: None) -> None:
    """A name tiktoken's own map holds counts with the model's encoding; an unmapped name and no name count by proxy."""
    # Control: the map names gpt-4o's encoding and does not hold the unmapped name.
    assert encoding_name_for_model("gpt-4o") == "o200k_base"
    with pytest.raises(KeyError):
        encoding_name_for_model("unknown-model")
    assert known_cost_counter(tokenizer_model).basis is basis


@pytest.mark.parametrize(
    "tokenizer_model",
    [pytest.param("gpt-4o", id="mapped"), pytest.param("unknown-model", id="unmapped"), pytest.param(None, id="no-model")],
)
def test_recorded_basis_names_the_encoding_that_produced_the_count(tokenizer_model: str | None, fresh_encodings: None) -> None:
    """The basis records how the count was made, so it names the encoding whose count the counter returns."""
    assert encoding_name_for_model("gpt-4o") == "o200k_base"
    model_count = len(load_bundled_encoding("o200k_base").encode_ordinary(_DISCRIMINATING))
    proxy_count = len(load_bundled_encoding("cl100k_base").encode_ordinary(_DISCRIMINATING))
    # Precondition: on this text the model's own encoding and the stand-in disagree.
    assert model_count != proxy_count
    produced_by = {model_count: CostBasis.STATIC_TEXT_MODEL_ENCODING, proxy_count: CostBasis.STATIC_TEXT_PROXY_ENCODING}
    counter = known_cost_counter(tokenizer_model)
    counted = counter.count(_DISCRIMINATING)
    assert counted in produced_by
    assert counter.basis is produced_by[counted]


@pytest.mark.parametrize(
    ("model", "catalogue_key"),
    [
        pytest.param("anthropic.claude-3-5-haiku-20241022-v1:0", "anthropic.claude-3-5-haiku-20241022-v1:0", id="bare"),
        pytest.param("us.anthropic.claude-3-5-haiku-20241022-v1:0", "us.anthropic.claude-3-5-haiku-20241022-v1:0", id="cross-region"),
        pytest.param("bedrock/anthropic.claude-3-5-haiku-20241022-v1:0", "anthropic.claude-3-5-haiku-20241022-v1:0", id="bedrock-prefixed"),
        # The current large-deployment model. Its entries are bedrock_converse
        # ones, which LiteLLM's provider match admits for the bedrock route.
        pytest.param("anthropic.claude-opus-4-8", "anthropic.claude-opus-4-8", id="opus-4-8-bare"),
        pytest.param("us.anthropic.claude-opus-4-8", "us.anthropic.claude-opus-4-8", id="opus-4-8-regional"),
        pytest.param("global.anthropic.claude-opus-4-8", "global.anthropic.claude-opus-4-8", id="opus-4-8-global"),
        pytest.param("bedrock/us.anthropic.claude-opus-4-8", "us.anthropic.claude-opus-4-8", id="opus-4-8-bedrock-prefixed"),
    ],
)
def test_bedrock_claude_id_forms_are_priced_from_the_packaged_map(model: str, catalogue_key: str) -> None:
    # The suite loads LiteLLM's packaged map, never a fetched one.
    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"
    rate = litellm.model_cost[catalogue_key]["input_cost_per_token"]
    identity = resolve_known_cost_identity(model=model, provider="bedrock")
    assert identity.catalogued is True
    assert known_uncached_input_cost(identity, prompt_tokens=1000) == pytest.approx(1000 * rate)


@pytest.mark.parametrize(
    "model",
    [
        pytest.param("anthropic.claude-not-a-model-v9:0", id="unknown"),
        # Forms of a real model that the packaged map does not hold.
        pytest.param("apac.anthropic.claude-opus-4-8", id="opus-4-8-unlisted-region"),
        pytest.param("anthropic.claude-opus-4-8-v1:0", id="opus-4-8-versioned-suffix"),
    ],
)
def test_unlisted_bedrock_claude_id_is_unpriced(model: str) -> None:
    assert model not in litellm.model_cost
    identity = resolve_known_cost_identity(model=model, provider="bedrock")
    assert identity.catalogued is False
    assert known_uncached_input_cost(identity, prompt_tokens=1000) is None


def test_unknown_bedrock_claude_route_is_unpriced() -> None:
    cost = _bedrock(model="bedrock/anthropic.claude-not-a-model-v9:0").known_row_cost()
    assert cost.priced is False
    assert cost.price_source is CostPriceSource.NONE
    assert cost.per_row_cost_usd is None


def test_bare_model_on_openrouter_is_unpriced_as_litellm_resolves_it() -> None:
    """``gpt-4o`` names an OpenAI catalogue entry; LiteLLM's own lookup admits no OpenRouter entry for it."""
    assert litellm.model_cost["gpt-4o"]["litellm_provider"] == "openai"
    with pytest.raises(Exception, match="isn't mapped"):
        # LiteLLM's own model-info resolution, the agreement control.
        litellm.get_model_info(model="gpt-4o", custom_llm_provider="openrouter")
    bare = resolve_known_cost_identity(model="gpt-4o", provider="openrouter")
    assert bare.catalogued is False
    assert known_uncached_input_cost(bare, prompt_tokens=1000) is None
    assert _llm(**_STATIC, model="gpt-4o").known_row_cost().priced is False
    # The vendor-prefixed form is OpenRouter's own entry, and is priced.
    routed = resolve_known_cost_identity(model="openai/gpt-4o", provider="openrouter")
    assert routed.catalogued is True
    rate = litellm.model_cost["openrouter/openai/gpt-4o"]["input_cost_per_token"]
    assert known_uncached_input_cost(routed, prompt_tokens=1000) == pytest.approx(1000 * rate)


@pytest.mark.parametrize("failing", ["get_model_info", "cost_per_token"])
def test_pricing_failure_is_not_an_absent_price(failing: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("pricing fault")

    identity = resolve_known_cost_identity(model=_BEDROCK_HAIKU, provider="bedrock")
    monkeypatch.setattr(litellm, failing, broken)
    with pytest.raises(KnownInputPricingError):
        known_uncached_input_cost(identity, prompt_tokens=1000)
    # The transform never turns a failure into an absent price; the route
    # collector makes it that node's own price-unavailable state.
    with pytest.raises(KnownInputPricingError):
        _bedrock().known_row_cost()


@pytest.mark.parametrize(
    ("response_format", "suffixed"),
    [(ResponseFormat.STANDARD, True), (ResponseFormat.STRUCTURED, False)],
)
def test_standard_response_suffix_is_counted_per_call(response_format: ResponseFormat, suffixed: bool, fresh_encodings: None) -> None:
    output_fields = [{"suffix": "label", "type": "string"}]
    template = "Classify this text."
    system = "You are careful."
    single = _bedrock(system_prompt=system, output_fields=output_fields, response_format=response_format.value).known_row_cost()
    # Multi-query requires a binding per query; the static template never
    # reads it, so the text sent is the same fixed text as the single prompt.
    multi = _bedrock(
        system_prompt=system,
        required_input_fields=["x"],
        queries={
            "first": {"input_fields": {"x": "x"}, "output_fields": output_fields, "response_format": response_format.value},
            "second": {"input_fields": {"x": "x"}, "output_fields": output_fields, "response_format": response_format.value},
        },
        prompt_template=template,
    ).known_row_cost()
    plain = _bedrock(system_prompt=system).known_row_cost()
    counter = known_cost_counter("anthropic.claude-3-haiku-20240307-v1:0")
    rendered = PromptTemplate(template).render({})

    def runtime_tokens(schema_name: str) -> int:
        constraint, provider_prompt = build_structured_response_directive(
            schema_name=schema_name,
            output_fields=tuple(single_config_fields),
            response_format=response_format,
            prompt=rendered,
        )
        assert constraint is not None
        return counter.count(system) + counter.count(provider_prompt)

    single_config_fields = _bedrock(output_fields=output_fields)._config.output_fields or ()
    # Fixed text on a Bedrock route: known exactly, counted by proxy.
    assert single.certainty is CostCertainty.FIXED_TEXT
    assert [call.quantity for call in single.calls] == [runtime_tokens("single_output")]
    assert [call.quantity for call in multi.calls] == [runtime_tokens("first_output"), runtime_tokens("second_output")]
    assert (single.per_row_quantity > plain.per_row_quantity) is suffixed
    assert (CostNote.SCHEMA_PARAMETER_NOT_COUNTED in single.caveats) is not suffixed


def test_authored_special_token_text_is_counted_as_text(fresh_encodings: None) -> None:
    authored = "Stop at <|endoftext|> please."
    plain = "Stop at  please."
    with_token = _bedrock(prompt_template=authored).known_row_cost()
    without_token = _bedrock(prompt_template=plain).known_row_cost()
    proxy = load_bundled_encoding("cl100k_base")
    # As text, the string is several tokens; as a control token it would be one.
    text_tokens = len(proxy.encode_ordinary(authored)) - len(proxy.encode_ordinary(plain))
    assert text_tokens > 1
    assert with_token.per_row_quantity - without_token.per_row_quantity == text_tokens


@pytest.mark.parametrize(
    ("name", "digest"),
    [
        ("cl100k_base", "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"),
        ("o200k_base", "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"),
    ],
)
def test_bundled_tokenizer_file_is_pinned(name: str, digest: str) -> None:
    assert hashlib.sha256(bundled_rank_path(name).read_bytes()).hexdigest() == digest


def test_corrupt_rank_file_is_rejected_by_content_hash(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fresh_encodings: None) -> None:
    """A readable, parseable rank file with one changed rank is refused by its content hash."""
    original = bundled_rank_path("cl100k_base").read_bytes().splitlines()
    token, rank = original[0].split()
    other_token, other_rank = original[1].split()
    assert base64.b64decode(token, validate=True) != base64.b64decode(other_token, validate=True)
    corrupt = tmp_path / "cl100k_base"
    corrupt.write_bytes(b"\n".join([token + b" " + other_rank, other_token + b" " + rank, *original[2:]]) + b"\n")
    monkeypatch.setattr(known_cost_tokenizer, "bundled_rank_path", lambda _name: corrupt)
    with pytest.raises(ValueError, match="hash mismatch"):
        load_bundled_encoding("cl100k_base")


def test_tokenizer_loads_offline_without_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fresh_encodings: None) -> None:
    attempts: list[str] = []

    def denied(*_args: object, **_kwargs: object) -> None:
        attempts.append("network")
        raise OSError("offline test guard")

    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    with pytest.raises(OSError, match="offline test guard"):
        socket.create_connection(("192.0.2.1", 443))
    assert attempts == ["network"]
    attempts.clear()
    gpt_4o = known_cost_counter("gpt-4o")
    assert (_encoding_of(gpt_4o), gpt_4o.basis) == ("o200k_base", CostBasis.STATIC_TEXT_MODEL_ENCODING)
    # An unmapped model is counted with the stand-in, recorded as a proxy.
    unmapped = known_cost_counter("unknown-model")
    assert (_encoding_of(unmapped), unmapped.basis) == ("cl100k_base", CostBasis.STATIC_TEXT_PROXY_ENCODING)
    assert gpt_4o.count("Hello")
    assert attempts == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("encoding", ["p50k_base", "o200k_harmony", "r50k_base", "gpt2"])
def test_a_model_mapped_to_an_unbundled_encoding_is_counted_by_proxy(
    monkeypatch: pytest.MonkeyPatch, fresh_encodings: None, encoding: str
) -> None:
    monkeypatch.setattr(known_cost_tokenizer, "encoding_name_for_model", lambda _model: encoding)
    counter = known_cost_counter("model")
    assert counter.basis is CostBasis.STATIC_TEXT_PROXY_ENCODING
    assert counter.count("hello world") == known_cost_counter(None).count("hello world")


@pytest.mark.parametrize(
    ("model", "basis"),
    [
        # tiktoken maps gpt-oss-* to o200k_harmony, which is not bundled.
        pytest.param("openai/gpt-oss-120b", CostBasis.STATIC_TEXT_PROXY_ENCODING, id="gpt-oss-proxy"),
        # Control: a model whose own encoding is bundled.
        pytest.param("openai/gpt-4o", CostBasis.STATIC_TEXT_MODEL_ENCODING, id="gpt-4o-own"),
    ],
)
def test_a_real_openrouter_model_name_gets_a_counter(model: str, basis: CostBasis) -> None:
    assert known_cost_counter(resolve_tokenizer_model(model=model, provider="openrouter")).basis is basis


@pytest.fixture
def sign_in_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    return install_sign_in_spy(monkeypatch)


def _catalogue_priced(provider: str) -> list[str]:
    return sorted(
        key
        for key, entry in litellm.model_cost.items()
        if key.startswith(f"{provider}/") and isinstance(entry, dict) and entry.get("input_cost_per_token")
    )


def test_the_library_names_the_sign_in_providers() -> None:
    # Controls for the parametrisations below: an empty set would pass
    # vacuously, and the runtime case can only reach the calculator's own
    # provider resolution through a catalogue-priced name.
    assert {"chatgpt", "github_copilot"} <= set(SIGN_IN_PROVIDERS)
    assert any(_catalogue_priced(provider) for provider in SIGN_IN_PROVIDERS)


def test_the_sign_in_spy_catches_a_resolution(sign_in_spy: list[str]) -> None:
    # Control for the spy itself: an unguarded resolution is recorded and refused.
    with pytest.raises(AssertionError, match="sign-in provider"):
        litellm.get_llm_provider(model="chatgpt/gpt-5")
    assert sign_in_spy == ["None:chatgpt/gpt-5"]


def test_the_sign_in_spy_records_a_sign_in_it_does_not_intercept(sign_in_spy: list[str]) -> None:
    # Control for the backstop: the resolver function itself, which LiteLLM's
    # own modules (litellm.utils) import and call, bypasses the spy, and
    # LiteLLM rewraps the refusal as BadRequestError, which a caller can
    # swallow. The sign-in itself is still recorded.
    assert library_get_llm_provider is not litellm.get_llm_provider
    with pytest.raises(litellm.exceptions.BadRequestError):
        library_get_llm_provider(model="chatgpt/gpt-5")
    assert sign_in_spy == ["(device flow)"]


@pytest.mark.parametrize("sign_in", SIGN_IN_PROVIDERS)
def test_a_sign_in_provider_is_never_resolved_on_the_cost_path(sign_in: str, sign_in_spy: list[str]) -> None:
    model = f"{sign_in}/gpt-5"
    for identity in (
        resolve_known_cost_identity(model=model, provider=None),
        resolve_known_cost_identity(model="gpt-5", provider=sign_in),
    ):
        assert identity.looked_up is False
        assert identity.catalogued is False
        assert known_uncached_input_cost(identity, prompt_tokens=100) is None
    assert resolve_tokenizer_model(model=model, provider=None) == model
    assert resolve_tokenizer_model(model="gpt-5", provider=sign_in) == "gpt-5"
    # Routed through OpenRouter the first resolution is ordinary; the vendor
    # prefix it leaves would sign in, so it is counted by proxy.
    routed = _llm(model=model).known_row_cost()
    assert isinstance(routed, KnownRowCost)
    assert routed.basis is CostBasis.STATIC_TEXT_PROXY_ENCODING
    # As a pricing override its price is not looked up and its tokens are shown.
    overridden = _llm(pricing_model=model).known_row_cost()
    assert isinstance(overridden, KnownRowCost)
    assert overridden.unpriced_reason is CostUnpricedReason.OVERRIDE_PRICE_NOT_LOOKED_UP
    assert sign_in_spy == []


@pytest.mark.parametrize("sign_in", SIGN_IN_PROVIDERS)
def test_a_sign_in_pricing_model_is_never_resolved_by_runtime_cost_recovery(sign_in: str, sign_in_spy: list[str]) -> None:
    # A catalogue-priced sign-in name where one exists, so only the guard
    # stands between the calculator and the provider sign-in; otherwise a
    # plain name of that provider. The calculator's exceptions are caught, so
    # the spy list, not a raise, is the evidence.
    priced = _catalogue_priced(sign_in)
    model = priced[0] if priced else f"{sign_in}/gpt-5"
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert calculate_missing_provider_cost(usage, pricing_model=model) == (None, "not_available")
    assert sign_in_spy == []


def test_a_provider_queried_for_model_info_is_never_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    # A catalogued Lemonade model: LiteLLM's model-info lookup would ask the
    # provider's server, so the price is not looked up on either cost path.
    # The runtime calculator catches every exception, so the evidence is the
    # recorded lookups, not a raise.
    model = next(key for key in sorted(litellm.model_cost) if key.startswith("lemonade/"))
    lookups: list[str] = []

    def no_lookup(model: str, **_kwargs: object) -> object:
        lookups.append(model)
        raise AssertionError("model info was looked up")

    monkeypatch.setattr(litellm, "get_model_info", no_lookup)
    identity = resolve_known_cost_identity(model=model, provider=None)
    assert identity.looked_up is False
    assert identity.catalogued is False
    assert known_uncached_input_cost(identity, prompt_tokens=100) is None
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert calculate_missing_provider_cost(usage, pricing_model=model) == (None, "not_available")
    assert lookups == []


def _first_key(prefix: str) -> str:
    keys: list[str] = sorted(litellm.model_cost)
    return next(key for key in keys if key.startswith(prefix))


# Listed names whose price is deliberately not looked up: one for each reason
# (a model-info query to the provider's server, a provider sign-in).
_NOT_LOOKED_UP_KEYS = (
    _first_key("lemonade/"),
    _first_key("ollama/"),
    next(key for provider in SIGN_IN_PROVIDERS for key in _catalogue_priced(provider)),
)


@pytest.mark.parametrize("model", _NOT_LOOKED_UP_KEYS)
def test_a_price_not_looked_up_still_shows_the_token_counts(model: str, sign_in_spy: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    # The name IS in the price list, so the card must not say it is not listed,
    # and the node's token counts are known whether or not it is priced. A
    # raise here would become the node's price-unavailable state, which hides them.
    assert model in litellm.model_cost
    lookups: list[str] = []

    def no_lookup(model: str, **_kwargs: object) -> object:
        lookups.append(model)
        raise AssertionError("model info was looked up")

    monkeypatch.setattr(litellm, "get_model_info", no_lookup)
    cost = _llm(pricing_model=model).known_row_cost()
    assert isinstance(cost, KnownRowCost)
    assert cost.per_row_quantity > 0
    assert all(call.quantity > 0 for call in cost.calls)
    assert cost.priced is False
    assert cost.per_row_cost_usd is None
    assert cost.price_source is CostPriceSource.NONE
    # The override is already set, so its reason never asks for it.
    assert cost.unpriced_reason is CostUnpricedReason.OVERRIDE_PRICE_NOT_LOOKED_UP
    assert lookups == []
    assert sign_in_spy == []


def test_a_model_setting_whose_price_is_not_looked_up_names_the_model_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without an override, the reason is the model setting's, whose copy may
    # name the pricing_model remedy. The routes priced from the model setting
    # pass their own provider (see the test below), so this branch is driven
    # by an identity whose price is not looked up.
    not_looked_up = KnownCostPricingIdentity(
        model="openai/gpt-5", provider="openrouter", resolved_model="openai/gpt-5", catalogued=False, looked_up=False
    )
    monkeypatch.setattr(llm_module, "resolve_known_cost_identity", lambda **_kwargs: not_looked_up)
    cost = _llm().known_row_cost()
    assert isinstance(cost, KnownRowCost)
    assert cost.priced is False
    assert cost.unpriced_reason is CostUnpricedReason.PRICE_NOT_LOOKED_UP


@pytest.mark.parametrize("route", ["openrouter", "bedrock"])
@pytest.mark.parametrize("model", _NOT_LOOKED_UP_KEYS)
def test_a_routed_model_setting_is_always_looked_up(route: str, model: str, sign_in_spy: list[str]) -> None:
    # A route priced from the model setting passes itself as the provider, and
    # LiteLLM's resolution keeps an explicit provider, so neither guard fires:
    # a price is not looked up only for a pricing_model override.
    assert resolve_known_cost_identity(model=model, provider=route).looked_up is True
    assert sign_in_spy == []


def test_a_listed_but_unpriceable_override_keeps_its_listed_reason() -> None:
    # Control for the reason above: an ordinary override with no price keeps
    # its own reason, so the new reason is not applied to every unpriced figure.
    cost = _llm(pricing_model="unknown/known-cost-probe").known_row_cost()
    assert isinstance(cost, KnownRowCost)
    assert cost.unpriced_reason is CostUnpricedReason.OVERRIDE_NOT_LISTED


@pytest.mark.parametrize("value", [None, 7, b"openrouter"])
def test_a_resolved_provider_that_is_not_a_string_raises(value: object, monkeypatch: pytest.MonkeyPatch) -> None:
    # LiteLLM's resolver returns its provider as a string or raises; any other
    # value breaks its contract and is never priced around.
    monkeypatch.setattr(litellm, "get_llm_provider", lambda model, custom_llm_provider=None, **_kw: (model, value, None, None))
    with pytest.raises(TypeError, match="not str"):
        resolve_known_cost_identity(model="openai/gpt-4o", provider=None)
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    with pytest.raises(TypeError, match="not str"):
        calculate_missing_provider_cost(usage, pricing_model="openai/gpt-4o")


def test_an_identity_not_looked_up_is_never_catalogued() -> None:
    with pytest.raises(ValueError, match="never catalogued"):
        KnownCostPricingIdentity(model="m", provider=None, resolved_model="m", catalogued=True, looked_up=False)


_COLD_CHILD = r"""
import json, socket, sys
attempts = []

def denied(*args, **kwargs):
    attempts.append(repr(args[:2]))
    raise OSError("offline guard")

socket.socket.connect = denied
socket.socket.connect_ex = denied
socket.create_connection = denied
socket.getaddrinfo = denied
try:
    socket.create_connection(("192.0.2.1", 443))
except OSError:
    pass
control = list(attempts)
attempts.clear()

import elspeth
from elspeth.core.known_cost_tokenizer import load_bundled_encoding
from elspeth.plugins.transforms.llm.transform import LLMTransform

base = {"prompt_template": "Classify {{ row.text }}", "schema": {"mode": "observed"}, "required_input_fields": ["text"]}
claude = LLMTransform({**base, "provider": "bedrock", "model": sys.argv[1], "region_name": "us-east-1"}).known_row_cost()
o200k = LLMTransform({**base, "provider": "openrouter", "api_key": "test-key", "model": "openai/gpt-4o"}).known_row_cost()
print(json.dumps({
    "elspeth": elspeth.__file__,
    "control": control,
    "attempts": attempts,
    "priced": [claude.priced, o200k.priced],
    "encodings_loaded": load_bundled_encoding.cache_info().currsize,
}))
"""


def test_cold_import_and_cost_collection_are_offline(tmp_path: Path) -> None:
    """A fresh interpreter guarded before any project import makes no network attempt."""
    cache = tmp_path / "tiktoken-cache"
    cache.mkdir()
    env = {key: value for key, value in os.environ.items() if key not in ("CUSTOM_TIKTOKEN_CACHE_DIR", "LITELLM_LOCAL_MODEL_COST_MAP")}
    env["TIKTOKEN_CACHE_DIR"] = str(cache)
    child = subprocess.run(
        [sys.executable, "-c", _COLD_CHILD, _BEDROCK_HAIKU],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    report = json.loads(child.stdout.strip().splitlines()[-1])
    assert report["elspeth"] == elspeth.__file__
    assert len(report["control"]) == 1
    assert report["attempts"] == []
    assert report["priced"] == [True, True]
    assert report["encodings_loaded"] == 2
    assert list(cache.iterdir()) == []


_OFFLINE_GATE_CHILD = r"""
import json, socket, sys
attempts = []
current = ["(import)"]

def denied(*args, **kwargs):
    attempts.append(current[0])
    raise OSError("offline guard")

socket.socket.connect = denied
socket.socket.connect_ex = denied
socket.create_connection = denied
socket.getaddrinfo = denied
try:
    socket.create_connection(("192.0.2.1", 443))
except OSError:
    pass
control = list(attempts)
attempts.clear()

from elspeth.core.llm_pricing import (
    KnownInputPricingError,
    calculate_missing_provider_cost,
    known_uncached_input_cost,
    resolve_known_cost_identity,
)
from elspeth.plugins.transforms.llm.transform import _MODEL_IDENTITY_ROUTES

import litellm

def no_sign_in(*args, **kwargs):
    attempts.append(current[0] + " (sign-in)")
    raise AssertionError("a provider sign-in started")

litellm.ChatGPTConfig._get_openai_compatible_provider_info = no_sign_in
litellm.GithubCopilotConfig._get_openai_compatible_provider_info = no_sign_in

# Control: a sign-in reached by the real resolver is recorded although
# LiteLLM rewraps the refusal and this caller swallows it.
current[0] = "(sign-in control)"
try:
    litellm.get_llm_provider(model="chatgpt/gpt-5")
except litellm.exceptions.BadRequestError:
    pass
sign_in_control = list(attempts)
attempts.clear()

names =set(litellm.model_cost) | {f"{provider.value}/x" for provider in litellm.provider_list}
usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
for name in sorted(names):
    for provider in (None, *sorted(_MODEL_IDENTITY_ROUTES)):
        current[0] = f"known-cost {provider}:{name}"
        try:
            identity = resolve_known_cost_identity(model=name, provider=provider)
            known_uncached_input_cost(identity, prompt_tokens=100)
        except KnownInputPricingError:
            pass
    current[0] = f"runtime {name}"
    calculate_missing_provider_cost(usage, pricing_model=name)
print(json.dumps({"control": control, "sign_in_control": sign_in_control, "names": len(names), "attempts": attempts[:20], "attempt_count": len(attempts)}))
"""


def test_no_model_name_or_provider_makes_the_cost_paths_open_a_connection(tmp_path: Path) -> None:
    """Class gate: the display-only and runtime cost paths are offline for every name LiteLLM knows.

    It drives every catalogue key and a synthetic name for every provider
    LiteLLM lists (dynamic-info providers mostly have no catalogue entry), in a
    cold interpreter so no cached lookup hides a query, with connections
    refused. A provider whose model-info lookup queries its server fails
    here. A sign-in started by any path is recorded too, even when LiteLLM
    rewraps the refusal and a caller swallows it.

    The provider list is read from ``litellm.provider_list`` at test time, so a
    LiteLLM upgrade that adds a provider is covered automatically. A list that
    shrinks or comes back empty would let the gate pass vacuously, so the
    control below requires at least 100 providers (155 in LiteLLM 1.102.2).
    """
    assert len(litellm.provider_list) >= 100, len(litellm.provider_list)
    env = {key: value for key, value in os.environ.items() if key != "LITELLM_LOCAL_MODEL_COST_MAP"}
    env["TIKTOKEN_CACHE_DIR"] = str(tmp_path)
    child = subprocess.run(
        [sys.executable, "-c", _OFFLINE_GATE_CHILD],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert child.returncode == 0, child.stderr[-4000:]
    report = json.loads(child.stdout.strip().splitlines()[-1])
    assert report["control"] == ["(import)"]
    assert report["sign_in_control"] == ["(sign-in control) (sign-in)"]
    assert report["names"] > len(litellm.provider_list)
    assert report["attempts"] == [], report["attempt_count"]
