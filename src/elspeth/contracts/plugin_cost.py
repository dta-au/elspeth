"""Optional, display-only per-row cost facts declared by plugin instances.

A transform states what one input row costs and how it knows: the certainty
of the figure, the basis it was obtained on, where its price came from, and
its caveats. Every field is a typed value; nothing here carries free text, a
model name or a pricing identity.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class CostCertainty(StrEnum):
    """What the per-row figure is.

    ``EXACT`` is the whole prompt text, counted exactly (a response schema
    sent beside it is a caveat, not part of the count). ``FIXED_TEXT`` is the same
    fixed text counted on a basis that is not exact, so it is never shown as
    exact. ``PLUS_ROW_DATA`` is the fixed part with row data added on top.
    ``HIGHEST_FIXED`` is the fixed text of the longest version of a prompt
    that varies, which row data can still exceed. ``ROUGH`` is a floor: only
    the text that is always sent.
    """

    EXACT = "exact"
    FIXED_TEXT = "fixed_text"
    PLUS_ROW_DATA = "plus_row_data"
    HIGHEST_FIXED = "highest_fixed"
    ROUGH = "rough"


class CostBasis(StrEnum):
    """How the quantity was obtained."""

    # The prompt's fixed text, tokenized with the model's own encoding.
    STATIC_TEXT_MODEL_ENCODING = "static_text_model_encoding"
    # The prompt's fixed text, tokenized with a stand-in encoding because the
    # model's own is not available offline.
    STATIC_TEXT_PROXY_ENCODING = "static_text_proxy_encoding"


# Only a basis that counts exactly can support an EXACT figure.
EXACT_COUNT_BASES = frozenset({CostBasis.STATIC_TEXT_MODEL_ENCODING})


class CostPriceSource(StrEnum):
    """Where the per-row price came from."""

    PRICE_CATALOGUE = "price_catalogue"
    NONE = "none"


class CostPricedField(StrEnum):
    """Which of the step's configured fields was priced; never the value itself."""

    MODEL_SETTING = "model_setting"
    PRICING_MODEL_OVERRIDE = "pricing_model_override"
    NONE = "none"


class CostUnpricedReason(StrEnum):
    """Why an unpriced known cost has no price; never the configured value itself."""

    # The step's model setting has no price in the price list.
    MODEL_NOT_LISTED = "model_not_listed"
    # The step's pricing_model override is set but has no price in the price list.
    OVERRIDE_NOT_LISTED = "override_not_listed"
    # The step's model setting is priced, but its price is deliberately not
    # looked up: the price library would contact the provider, or sign in to
    # it, to find it.
    PRICE_NOT_LOOKED_UP = "price_not_looked_up"
    # The same, for the step's pricing_model override, which is already set.
    OVERRIDE_PRICE_NOT_LOOKED_UP = "override_price_not_looked_up"


class CostScope(StrEnum):
    INPUT_ONLY = "input_only"
    WHOLE_OPERATION = "whole_operation"


class CostNote(StrEnum):
    """A caveat on a known cost."""

    ROW_DATA_SUBSTITUTED = "row_data_substituted"
    # Text the count cannot resolve exactly (a branch, loop, assignment, macro
    # or computed expression) is left out, so the figure is a floor.
    VARIABLE_TEXT_NOT_COUNTED = "variable_text_not_counted"
    IMAGES_SENT = "images_sent"
    LOOKUP_VALUES_NOT_COUNTED = "lookup_values_not_counted"
    SCHEMA_PARAMETER_NOT_COUNTED = "schema_parameter_not_counted"
    QUANTITY_APPROXIMATE = "quantity_approximate"


class CostUnit(StrEnum):
    INPUT_TOKENS = "input_tokens"


@dataclass(frozen=True, slots=True)
class KnownCostCall:
    name: str
    quantity: int
    unit: CostUnit
    cost_usd: float | None


@dataclass(frozen=True, slots=True)
class KnownRowCost:
    """One row's known cost, and how the transform knows it."""

    certainty: CostCertainty
    basis: CostBasis
    price_source: CostPriceSource
    priced_field: CostPricedField
    scope: CostScope
    calls: tuple[KnownCostCall, ...]
    per_row_quantity: int
    per_row_cost_usd: float | None
    priced: bool
    unpriced_reason: CostUnpricedReason | None
    caveats: tuple[CostNote, ...]

    def __post_init__(self) -> None:
        if self.certainty is CostCertainty.EXACT and self.basis not in EXACT_COUNT_BASES:
            raise ValueError("An exact known cost needs a basis that counts exactly")
        if self.priced == (self.price_source is CostPriceSource.NONE):
            raise ValueError("A known cost is priced exactly when it names a price source")
        if self.priced == (self.priced_field is CostPricedField.NONE):
            raise ValueError("A known cost is priced exactly when it names the priced field")
        if self.priced == (self.per_row_cost_usd is None):
            raise ValueError("A priced known cost carries a per-row price, and an unpriced one does not")
        if self.priced == (self.unpriced_reason is not None):
            raise ValueError("A known cost names an unpriced reason exactly when it is not priced")


@dataclass(frozen=True, slots=True)
class NoKnownCost:
    """Distinct from an actual zero-quantity or zero-dollar operation."""


NO_KNOWN_COST = NoKnownCost()
