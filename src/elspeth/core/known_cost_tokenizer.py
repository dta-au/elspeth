"""Offline token counts for display-only known-cost facts.

The rank files are located without importing LiteLLM. Loading by their explicit
local paths avoids both tiktoken's network loader and LiteLLM's process-wide
TIKTOKEN_CACHE_DIR side effect. Callers receive only a ``KnownCostCounter``;
the tiktoken encoding itself stays in this module.
"""

from __future__ import annotations

import base64
import hashlib
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path

import tiktoken
from tiktoken.model import encoding_name_for_model

from elspeth.contracts.known_cost_pricing import KnownCostCounter
from elspeth.contracts.plugin_cost import CostBasis

_RANK_FILES = {
    "cl100k_base": ("9b5ad71b2ce5302211f9c61530b329a4922fc6a4", "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"),
    "o200k_base": ("fb374d419588a4632f3f557e76b4b70aebbca790", "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"),
}

_CL_PATTERN = r"""'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+| ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s"""
_O_PATTERN = "|".join(
    (
        r"""[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]*[\p{Ll}\p{Lm}\p{Lo}\p{M}]+(?i:'s|'t|'re|'ve|'m|'ll|'d)?""",
        r"""[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]+[\p{Ll}\p{Lm}\p{Lo}\p{M}]*(?i:'s|'t|'re|'ve|'m|'ll|'d)?""",
        r"""\p{N}{1,3}""",
        r""" ?[^\s\p{L}\p{N}]+[\r\n/]*""",
        r"""\s*[\r\n]+""",
        r"""\s+(?!\S)""",
        r"""\s+""",
    )
)


def bundled_rank_path(name: str) -> Path:
    """Resolve a pinned LiteLLM rank file without importing the package."""
    if name not in _RANK_FILES:
        raise ValueError("Unsupported known-cost token encoding")
    spec = find_spec("litellm")
    if spec is None or spec.submodule_search_locations is None:
        raise FileNotFoundError("LiteLLM tokenizer files are unavailable")
    package_dir = Path(next(iter(spec.submodule_search_locations)))
    return package_dir / "litellm_core_utils" / "tokenizers" / _RANK_FILES[name][0]


@lru_cache(maxsize=2)
def load_bundled_encoding(name: str) -> tiktoken.Encoding:
    """Load only the two supported encodings from explicit local rank paths."""
    path = bundled_rank_path(name)
    contents = path.read_bytes()
    if hashlib.sha256(contents).hexdigest() != _RANK_FILES[name][1]:
        raise ValueError("Bundled tokenizer rank file hash mismatch")
    ranks: dict[bytes, int] = {}
    for line in contents.splitlines():
        if line:
            token, rank = line.split()
            ranks[base64.b64decode(token, validate=True)] = int(rank)
    if name == "cl100k_base":
        special = {
            "<|endoftext|>": 100257,
            "<|fim_prefix|>": 100258,
            "<|fim_middle|>": 100259,
            "<|fim_suffix|>": 100260,
            "<|endofprompt|>": 100276,
        }
        pattern = _CL_PATTERN
    else:
        special = {"<|endoftext|>": 199999, "<|endofprompt|>": 200018}
        pattern = _O_PATTERN
    return tiktoken.Encoding(name=name, pat_str=pattern, mergeable_ranks=ranks, special_tokens=special)


def _counter(encoding: tiktoken.Encoding, basis: CostBasis) -> KnownCostCounter:
    """A counter over ``encoding``, recorded on ``basis``; the encoding never leaves this module."""

    def count(text: str) -> int:
        # Text is counted as ordinary text: a special-token string authored in
        # a prompt is not a control token for the count.
        return len(encoding.encode_ordinary(text))

    return KnownCostCounter(count=count, basis=basis)


def known_cost_counter(tokenizer_model: str | None) -> KnownCostCounter:
    """The counter for a model, chosen by tiktoken's own model map.

    ``None`` (a route whose model setting is not a model identity), a name
    the map does not hold, and a name it maps to an encoding that is not
    bundled here (tiktoken also knows o200k_harmony, p50k_base and others)
    all count with the agreed stand-in, cl100k_base, recorded as a proxy so
    a count is never presented as the model's own.
    ``tokenizer_model`` is a name as LiteLLM's provider resolution leaves it;
    this module never edits a model string. The encoding is loaded here, not
    on first count.
    """
    if tokenizer_model is None:
        return _counter(load_bundled_encoding("cl100k_base"), CostBasis.STATIC_TEXT_PROXY_ENCODING)
    try:
        name = encoding_name_for_model(tokenizer_model)
    except KeyError:
        # tiktoken reports an unmapped model only by KeyError.
        return _counter(load_bundled_encoding("cl100k_base"), CostBasis.STATIC_TEXT_PROXY_ENCODING)
    if name not in _RANK_FILES:
        # A configured model whose own encoding is not bundled: an ordinary
        # model setting, so it is counted by proxy, never refused.
        return _counter(load_bundled_encoding("cl100k_base"), CostBasis.STATIC_TEXT_PROXY_ENCODING)
    return _counter(load_bundled_encoding(name), CostBasis.STATIC_TEXT_MODEL_ENCODING)
