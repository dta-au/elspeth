"""The built-in hashing embedder: determinism, normalisation, lexical overlap and config bounds."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from elspeth.plugins.infrastructure.clients.embedding import HashingEmbedder, HashingEmbeddingConfig


def _embedder(dimensions: int = 512) -> HashingEmbedder:
    return HashingEmbedder(HashingEmbeddingConfig(provider="hashing", dimensions=dimensions))


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


def test_vectors_are_deterministic_unit_length_and_sized() -> None:
    first = _embedder().embed("Refunds are paid within ten working days.")
    second = _embedder().embed("Refunds are paid within ten working days.")
    assert first is not None
    assert first == second
    assert len(first) == 512
    assert math.isclose(math.sqrt(sum(value * value for value in first)), 1.0, rel_tol=1e-12)


def test_known_vector_is_stable_across_releases() -> None:
    # Pins the algorithm: a stored collection is only searchable while this holds.
    # Values computed independently from BLAKE2b-64 of the UTF-8 words.
    vector = _embedder(512).embed("refund refund policy")
    assert vector is not None
    nonzero = {index: value for index, value in enumerate(vector) if value != 0.0}
    weight = 1.0 + math.log(2)
    norm = math.sqrt(weight * weight + 1.0)
    assert set(nonzero) == {473, 27}
    assert math.isclose(nonzero[473], weight / norm, rel_tol=1e-12)
    assert math.isclose(nonzero[27], -1.0 / norm, rel_tol=1e-12)


def test_case_normalisation_and_stop_words_do_not_change_the_vector() -> None:
    embedder = _embedder()
    assert embedder.embed("The REFUND policy") == embedder.embed("refund policy")


def test_shared_words_score_higher_than_unrelated_text() -> None:
    embedder = _embedder()
    query = embedder.embed("how long do refunds take")
    related = embedder.embed("Refunds take ten working days")
    unrelated = embedder.embed("Passwords must be rotated every quarter")
    assert query is not None and related is not None and unrelated is not None
    assert _cosine(query, related) > _cosine(query, unrelated)
    assert _cosine(query, related) > 0.3


@pytest.mark.parametrize("text", ["", "   ", "the and of", "!!! ???"])
def test_text_without_indexable_words_has_no_vector(text: str) -> None:
    assert _embedder().embed(text) is None


def test_fingerprint_distinguishes_dimensions() -> None:
    assert _embedder(512).fingerprint == _embedder(512).fingerprint
    assert _embedder(512).fingerprint != _embedder(256).fingerprint


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"provider": "hashing", "dimensions": 63}, id="too-small"),
        pytest.param({"provider": "hashing", "dimensions": 4097}, id="too-large"),
        pytest.param({"provider": "onnx"}, id="unknown-provider"),
        pytest.param({"dimensions": 512}, id="provider-required"),
        pytest.param({"provider": "hashing", "model": "x"}, id="unknown-option"),
    ],
)
def test_invalid_config_is_refused(options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        HashingEmbeddingConfig.model_validate(options)
