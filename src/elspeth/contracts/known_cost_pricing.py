"""The inputs a known per-row cost is computed from: its pricing identity and its token counter.

Neither is served. The identity names a model and provider, and the counter
holds a counting function; the wire carries only the typed basis, price
source and priced field in ``elspeth.contracts.plugin_cost``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from elspeth.contracts.plugin_cost import CostBasis


@dataclass(frozen=True, slots=True)
class KnownCostCounter:
    """How a known per-row cost counts tokens, and the basis that count is recorded on.

    ``count`` returns the tokens in a text, counted as ordinary text (a
    special-token string is not a control token). ``basis`` names the encoding
    ``count`` uses, so the recorded basis is always the one the count was made with.
    """

    count: Callable[[str], int]
    basis: CostBasis


@dataclass(frozen=True, slots=True)
class KnownCostPricingIdentity:
    """A display-only pricing identity as LiteLLM's own provider resolution reads it.

    ``model`` and ``provider`` are passed to LiteLLM unchanged (``provider`` is
    its ``custom_llm_provider`` hint, or ``None``). ``resolved_model`` is the
    model name LiteLLM's resolution leaves once the provider is removed, and
    ``catalogued`` says whether that resolution reaches a catalogue entry that
    LiteLLM admits for the resolved provider. ``looked_up`` is ``False`` when
    the price is deliberately not looked up, because LiteLLM would contact the
    provider or sign in to it to find it; such an identity is never
    ``catalogued``, so its token counts are shown without a price.
    """

    model: str
    provider: str | None
    resolved_model: str
    catalogued: bool
    looked_up: bool

    def __post_init__(self) -> None:
        if self.catalogued and not self.looked_up:
            raise ValueError("an identity whose price is not looked up is never catalogued")
