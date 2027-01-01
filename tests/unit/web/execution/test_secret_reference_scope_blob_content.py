"""File content is never resolved as a secret reference, whatever it says.

A sink option holds an uploaded text file (an inline-content blob reference) whose whole content is the
exact text ``${NAME}`` of a server secret in the user's inventory. The pipeline also wires one authorized
secret where the operator's rule allows it, so secret resolution runs for this validation.

The authorized secret is resolved (the positive control: resolution is on); the name written in the file
is not. Driven through ``validate_pipeline_for_trained_operator`` with an injected secret service that
records every name it is asked to resolve.
"""

from __future__ import annotations

import hashlib
import secrets as pysecrets
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import SecretBytes

from elspeth.contracts.blobs import BlobRecord
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.secrets import ResolvedSecret, SecretInventoryItem, SecretScope
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import COMPOSER_REQUEST_BYTES_PER_PROMPT_TOKEN, WebSettings
from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
from elspeth.web.secrets.service import ScopedSecretResolver
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy, SecretWiringRule
from tests.helpers.secret_audit import recorded_scoped_secret_accesses

_SESSION_ID = "0f0e0d0c-0b0a-4909-8807-060504030201"
_BLOB_ID = UUID("11111111-2222-4333-8444-555555555555")


class _RecordingSecrets(ScopedSecretResolver):
    def __init__(self) -> None:
        # The double carries its own values; preflight admits the resolver by its type.
        self._secret_recorder_factory = recorded_scoped_secret_accesses
        self.values = {"AUTH_KEY": f"authvalue{pysecrets.token_hex(8)}", "FILE_SECRET": f"filevalue{pysecrets.token_hex(8)}"}
        self.resolved: list[str] = []

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [
            SecretInventoryItem(name="AUTH_KEY", scope="user", available=True, reason=None),
            SecretInventoryItem(name="FILE_SECRET", scope="server", available=True, reason=None),
        ]

    def has_ref(self, user_id: str, name: str) -> bool:
        return name in self.values

    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        return name in self.values

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        self.resolved.append(name)
        if name not in self.values:
            return None
        return ResolvedSecret(name=name, value=self.values[name], scope="user" if name == "AUTH_KEY" else "server", fingerprint="a" * 64)


def _settings(data_dir: Path) -> WebSettings:
    return WebSettings(
        data_dir=data_dir,
        composer_max_composition_turns=10,
        composer_context_max_prompt_tokens=200_000,
        composer_planner_max_request_bytes=200_000 * COMPOSER_REQUEST_BYTES_PER_PROMPT_TOKEN,
        composer_max_discovery_turns=5,
        composer_timeout_seconds=30.0,
        composer_rate_limit_per_minute=60,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
    )


def _blob(content: bytes, storage: Path) -> BlobRecord:
    return BlobRecord(
        id=_BLOB_ID,
        session_id=UUID(_SESSION_ID),
        filename="note.txt",
        mime_type="text/plain",
        size_bytes=len(content),
        content_hash=hashlib.sha256(content).hexdigest(),
        storage_path=str(storage),
        created_at=datetime.now(UTC),
        created_by="user",
        source_description=None,
        status="ready",
        creation_modality=CreationModality.VERBATIM,
        created_from_message_id=None,
        creating_model_identifier=None,
        creating_model_version=None,
        creating_provider=None,
        creating_composer_skill_hash=None,
        creating_arguments_hash=None,
    )


@pytest.mark.parametrize("content", [b"${FILE_SECRET}", b"plain words"], ids=["whole-reference", "control-plain-text"])
def test_file_content_is_never_resolved_as_a_secret_reference(content: bytes, tmp_path: Path) -> None:
    data_dir = tmp_path.resolve()
    inputs = data_dir / "blobs" / _SESSION_ID
    outputs = data_dir / "outputs" / _SESSION_ID
    inputs.mkdir(parents=True)
    outputs.mkdir(parents=True)
    (inputs / "in.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    storage = data_dir / "blobstore" / "note.txt"
    storage.parent.mkdir(parents=True)
    storage.write_bytes(content)
    record = _blob(content, storage)
    marker = {"blob_ref": str(_BLOB_ID), "mode": "inline_content", "sha256": record.content_hash}
    gate = NodeSpec(
        id="split",
        node_type="gate",
        plugin=None,
        input="rows",
        on_success=None,
        on_error="discard",
        options={},
        condition="True",
        routes={"true": "a", "false": "b"},
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )
    state = CompositionState(
        source=SourceSpec(
            plugin="llm",
            on_success="rows",
            options={"path": str(inputs / "in.csv"), "schema": {"mode": "observed"}, "api_key": {"secret_ref": "AUTH_KEY"}},
            on_validation_failure="discard",
        ),
        nodes=(gate,),
        edges=(),
        outputs=(
            OutputSpec(
                name="a",
                plugin="json",
                options={"path": str(outputs / "a.json"), "schema": {"mode": "observed"}, "note": marker},
                on_write_failure="discard",
            ),
            OutputSpec(
                name="b",
                plugin="json",
                options={"path": str(outputs / "b.json"), "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )
    secrets = _RecordingSecrets()

    result = validate_pipeline_for_trained_operator(
        state,
        _settings(data_dir),
        yaml_generator,
        secret_service=secrets,
        secret_wiring_policy=SecretWiringPolicy(
            rules=(SecretWiringRule(secret="AUTH_KEY", component_type="source", plugin="llm", option_key="api_key"),)
        ),
        user_id="user-1",
        session_id=_SESSION_ID,
        blob_get_metadata=lambda blob_id: record if blob_id == _BLOB_ID else None,
        blob_get_content=lambda blob_id: (record, content),
    )

    assert next(check for check in result.checks if check.name == "blob_inline_refs").passed, "the file reference was read"
    assert "AUTH_KEY" in secrets.resolved, "control: resolution ran for the authorized secret"
    assert "FILE_SECRET" not in secrets.resolved
    assert secrets.values["FILE_SECRET"] not in result.model_dump_json()
