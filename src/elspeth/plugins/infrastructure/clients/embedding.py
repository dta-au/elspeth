"""Text embedding sources for the local vector-store plugins.

An embedding source is an explicit, required option with no default: the
index sink and the search transform must embed with the same source, and the
collection records which one built it (its fingerprint).

``hashing`` is deterministic, offline and has no dependencies, and it is
LEXICAL: two texts score as similar when they share words, not when they share
meaning. It is a feature-hashed bag of words: NFKC-normalised, case-folded word
tokens minus a short English stop-word list, each hashed with BLAKE2b to a
signed bucket, weighted by sublinear term frequency, and L2-normalised.

``openai_compatible`` calls an operator-configured ``POST {endpoint}/embeddings``
service (the OpenAI embeddings wire shape, which many local and hosted servers
implement). Every call is an audited external call through
``AuditedHTTPClient``, so replay and verify answer from the audit trail. The
response is Tier 3: it is checked for shape, length against the configured
dimensions, finite values and a non-zero norm before a vector leaves this
module, and any failure raises ``EmbeddingError``; there is no fallback.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal, NotRequired, TypedDict

import httpx
from pydantic import BaseModel, Field, field_validator

from elspeth.contracts.errors import PluginRetryableError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.json_parser import parse_json_bounded
from elspeth.core.url_validation import validate_credential_safe_https_url
from elspeth.plugins.infrastructure.clients.http import (
    AuditedHTTPClient,
    HTTPResponseBodyTooLargeError,
    HTTPResponseEncodingLimitError,
)

if TYPE_CHECKING:
    from elspeth.contracts.audit_protocols import CallRecorder
    from elspeth.contracts.call_mode import CallModeSession
    from elspeth.contracts.contexts import LimiterProtocol
    from elspeth.contracts.coordination import WorkerMembershipToken
    from elspeth.contracts.scheduler import TokenWorkItem
    from elspeth.plugins.infrastructure.clients.base import TelemetryEmitCallback

HASHING_EMBEDDER_ALGORITHM = "blake2b64-signed-sublinear-tf-v1"

_WORD = re.compile(r"\w+")
# Function words that would otherwise dominate every short query's vector.
_STOP_WORDS: frozenset[str] = frozenset(
    {"a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do", "does", "for", "from", "how", "in", "into", "is", "it"}
    | {"its", "of", "on", "or", "that", "the", "their", "there", "these", "this", "to", "was", "what", "when", "where"}
    | {"which", "who", "why", "will", "with"}
)


class HashingEmbeddingConfig(BaseModel):
    """Options for the built-in lexical hashing embedder."""

    model_config = {"frozen": True, "extra": "forbid"}

    provider: Literal["hashing"] = Field(description="Embedding source. 'hashing' is a built-in lexical (word-overlap) embedder.")
    dimensions: int = Field(default=512, ge=64, le=4096, description="Vector length. Larger values reduce hash collisions.")


@dataclass(frozen=True, slots=True)
class EmbeddingIdentity:
    """Which embedding built a vector: a collection stores it and every reader must match it.

    ``fingerprint`` is the comparison key; ``description`` names the source in
    refusals and holds operator configuration only (provider, model, size).
    """

    fingerprint: str
    dimensions: int
    description: str


def hashing_identity(config: HashingEmbeddingConfig) -> EmbeddingIdentity:
    return EmbeddingIdentity(
        fingerprint=stable_hash({"algorithm": HASHING_EMBEDDER_ALGORITHM, "dimensions": config.dimensions, "provider": config.provider}),
        dimensions=config.dimensions,
        description=f"hashing, {config.dimensions} dimensions",
    )


class HashingEmbedder:
    """Deterministic lexical embedder; see the module docstring."""

    def __init__(self, config: HashingEmbeddingConfig) -> None:
        self._dimensions = config.dimensions
        self.identity: EmbeddingIdentity = hashing_identity(config)
        # Identifies vectors this embedder produced: a collection built by a
        # different source or size must not be queried with this one.
        self.fingerprint: str = self.identity.fingerprint

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def embed(self, text: str) -> tuple[float, ...] | None:
        """Return the unit vector for ``text``, or None when it holds no indexable word."""
        words = [word for word in _WORD.findall(unicodedata.normalize("NFKC", text).casefold()) if word not in _STOP_WORDS]
        if not words:
            return None
        vector = [0.0] * self._dimensions
        for word, count in Counter(words).items():
            digest = int.from_bytes(hashlib.blake2b(word.encode("utf-8"), digest_size=8).digest(), "big")
            sign = -1.0 if digest >> 63 else 1.0
            vector[digest % self._dimensions] += sign * (1.0 + math.log(count))
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0.0:
            # Every word's signed weight cancelled in shared buckets.
            return None
        return tuple(value / norm for value in vector)


class _EmbeddingRequestBody(TypedDict):
    encoding_format: Literal["float"]
    input: list[str]
    model: str
    dimensions: NotRequired[int]


OPENAI_COMPATIBLE_EMBEDDINGS_PATH = "/embeddings"
# One embedding response holds one vector; this bounds what a misbehaving server can send.
_MAX_EMBEDDING_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_EMBEDDING_ENCODED_BYTES = 1024 * 1024
# One result holding one flat list nests three deep; leave room for provider envelopes.
_MAX_EMBEDDING_JSON_DEPTH = 16


class OpenAICompatibleEmbeddingConfig(BaseModel):
    """Options for an operator-configured OpenAI-compatible embeddings service.

    ``api_key`` carries the resolved value of an operator secret reference
    (``${VAR}`` in YAML), resolved before the plugin is built, as for the LLM
    transform's providers.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    provider: Literal["openai_compatible"] = Field(description="Embedding source: an OpenAI-compatible embeddings service.")
    endpoint: str = Field(description="Service base URL; requests go to {endpoint}/embeddings. HTTPS, or http to a loopback host.")
    model: str = Field(min_length=1, max_length=200, description="Embedding model name sent to the service.")
    dimensions: int = Field(ge=1, le=8192, description="Vector length the model returns; every response is checked against it.")
    api_key: str | None = Field(default=None, repr=False, description="Bearer key, from an operator secret reference.")
    send_dimensions: bool = Field(default=False, description="Send 'dimensions' in the request (for models that can shorten vectors).")
    request_timeout: float = Field(default=30.0, gt=0, le=300, description="Seconds allowed for one embedding call.")
    max_input_chars: int = Field(default=8000, ge=1, le=100_000, description="Longest text sent; longer text fails instead of being cut.")

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        validated = validate_credential_safe_https_url(value, field_name="endpoint", allow_http_loopback=True)
        if "?" in validated or "#" in validated:
            raise ValueError("endpoint must not contain a query string or fragment")
        return validated.rstrip("/")


class OpenAICompatibleVectorsConfig(BaseModel):
    """Declares that rows carry vectors from an OpenAI-compatible model (the index sink's embedding option).

    The sink makes no call: the ``embedding`` transform produced the vectors.
    This names the model and size so the collection records which embedding
    built it, and every vector is checked against ``dimensions``.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    provider: Literal["openai_compatible"] = Field(description="Rows carry vectors from an OpenAI-compatible embeddings service.")
    model: str = Field(min_length=1, max_length=200, description="The embedding model that produced the row vectors.")
    dimensions: int = Field(ge=1, le=8192, description="Vector length; every row vector is checked against it.")


EmbeddingConfig = Annotated[HashingEmbeddingConfig | OpenAICompatibleEmbeddingConfig, Field(discriminator="provider")]
# The index sink's option: it embeds with hashing itself, or stores the row vectors a named model produced.
IndexEmbeddingConfig = Annotated[HashingEmbeddingConfig | OpenAICompatibleVectorsConfig, Field(discriminator="provider")]


class EmbeddingError(PluginRetryableError):
    """An embedding that could not be produced; ``retryable`` says whether a retry can help. Never quotes the text."""

    def __init__(self, message: str, *, retryable: bool, status_code: int | None = None) -> None:
        super().__init__(message, retryable=retryable, status_code=status_code)


def openai_compatible_identity(config: OpenAICompatibleEmbeddingConfig | OpenAICompatibleVectorsConfig) -> EmbeddingIdentity:
    """The identity of vectors from this model and size. The endpoint and key are deliberately not part of it,
    so the embedding transform, the index sink and the search transform agree whenever they name the same model."""
    return EmbeddingIdentity(
        fingerprint=stable_hash({"dimensions": config.dimensions, "model": config.model, "provider": config.provider}),
        dimensions=config.dimensions,
        description=f"openai_compatible model {config.model!r}, {config.dimensions} dimensions",
    )


def index_embedding_identity(config: HashingEmbeddingConfig | OpenAICompatibleVectorsConfig) -> EmbeddingIdentity:
    if isinstance(config, HashingEmbeddingConfig):
        return hashing_identity(config)
    return openai_compatible_identity(config)


class OpenAICompatibleEmbedder:
    """Embeds one text per audited call to an OpenAI-compatible embeddings service."""

    def __init__(
        self,
        config: OpenAICompatibleEmbeddingConfig,
        *,
        execution: CallRecorder,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        limiter: LimiterProtocol | None,
        call_mode_session: CallModeSession | None,
    ) -> None:
        self._config = config
        self._execution = execution
        self._run_id = run_id
        self._telemetry_emit = telemetry_emit
        self._limiter = limiter
        self._call_mode_session = call_mode_session
        self.identity: EmbeddingIdentity = openai_compatible_identity(config)
        self.fingerprint: str = self.identity.fingerprint

    @property
    def dimensions(self) -> int:
        return self._config.dimensions

    def embed(
        self,
        text: str,
        *,
        state_id: str,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
    ) -> tuple[float, ...] | None:
        """The vector for ``text`` (None for blank text, with no call made); raises EmbeddingError."""
        if not text.strip():
            return None
        if len(text) > self._config.max_input_chars:
            raise EmbeddingError(
                f"text is longer than the configured max_input_chars ({self._config.max_input_chars}); it is not cut", retryable=False
            )
        body: _EmbeddingRequestBody = {"encoding_format": "float", "input": [text], "model": self._config.model}
        if self._config.send_dimensions:
            body["dimensions"] = self._config.dimensions
        headers = {} if self._config.api_key is None else {"Authorization": f"Bearer {self._config.api_key}"}
        client = AuditedHTTPClient(
            execution=self._execution,
            state_id=state_id,
            run_id=self._run_id,
            telemetry_emit=self._telemetry_emit,
            timeout=self._config.request_timeout,
            base_url=self._config.endpoint,
            headers=headers,
            limiter=self._limiter,
            member_token=member_token,
            work_item=work_item,
            max_response_body_bytes=_MAX_EMBEDDING_RESPONSE_BYTES,
            max_encoded_response_bytes=_MAX_EMBEDDING_ENCODED_BYTES,
            call_mode_session=self._call_mode_session,
        )
        try:
            try:
                response = client.post(OPENAI_COMPATIBLE_EMBEDDINGS_PATH, json=body)
            except (HTTPResponseBodyTooLargeError, HTTPResponseEncodingLimitError) as exc:
                raise EmbeddingError("the embedding response exceeded its size limit", retryable=False) from exc
            except httpx.TimeoutException as exc:
                raise EmbeddingError("the embedding call timed out", retryable=True) from exc
            except httpx.HTTPError as exc:
                raise EmbeddingError(f"the embedding call failed ({type(exc).__name__})", retryable=True) from exc
        finally:
            client.close()
        return self._parse(response)

    def _parse(self, response: httpx.Response) -> tuple[float, ...]:
        """Tier-3 boundary: admit exactly one finite, non-zero vector of the configured length."""
        status = response.status_code
        if 300 <= status < 400:
            # Never followed: AuditedHTTPClient.post sends through the client that
            # deadline_bound_client builds with follow_redirects=False, so the
            # bearer key goes to the configured endpoint only. A redirect is a
            # refusal, not a retry.
            raise EmbeddingError(
                f"the embedding service answered a redirect (HTTP {status}); redirects are not followed",
                retryable=False,
                status_code=status,
            )
        if status != 200:
            raise EmbeddingError(
                f"the embedding service answered HTTP {status}", retryable=status == 429 or status >= 500, status_code=status
            )
        # Strict parse: unique keys and finite numbers, so NaN, Infinity and
        # 1e999 are refused here rather than becoming floats.
        payload, parse_error = parse_json_bounded(response.text, max_depth=_MAX_EMBEDDING_JSON_DEPTH)
        if parse_error is not None:
            raise EmbeddingError("the embedding response is not valid JSON", retryable=False)
        if type(payload) is not dict or "data" not in payload or type(payload["data"]) is not list or len(payload["data"]) != 1:
            raise EmbeddingError("the embedding response does not hold exactly one result", retryable=False)
        item = payload["data"][0]
        if type(item) is not dict or "embedding" not in item or type(item["embedding"]) is not list:
            raise EmbeddingError("the embedding result has no vector", retryable=False)
        if "index" in item and item["index"] != 0:
            raise EmbeddingError("the embedding result is for another input", retryable=False)
        raw = item["embedding"]
        if len(raw) != self._config.dimensions:
            raise EmbeddingError(
                f"the embedding has {len(raw)} values; the configuration expects {self._config.dimensions}", retryable=False
            )
        vector: list[float] = []
        for value in raw:
            if type(value) is not float and type(value) is not int:
                raise EmbeddingError("the embedding holds a non-numeric value", retryable=False)
            try:
                # An integer literal too large for a float is the one non-finite
                # value the strict parse admits.
                vector.append(float(value))
            except OverflowError as exc:
                raise EmbeddingError("the embedding holds a non-finite value", retryable=False) from exc
        if not any(vector):
            raise EmbeddingError("the embedding is the zero vector", retryable=False)
        return tuple(vector)
