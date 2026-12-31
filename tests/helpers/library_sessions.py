"""A publishable Web draft whose input remains available to the recipient."""

import asyncio
from uuid import UUID

from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.plugin_policy.profiles import AWSS3SourceProfileSettings
from elspeth.web.sessions.graph_recovery import checkpoint_data
from tests.integration.web.conftest import _save_composition_state_with_compose_authority, _seed_session_without_state
from tests.unit.web._sync_asgi_client import SyncASGITestClient

LIBRARY_INPUT = AWSS3SourceProfileSettings(alias="example-inputs", bucket="example-inputs", prefix="incoming")


def seed_library_session(client: SyncASGITestClient, *, user_id: str) -> UUID:
    sid = _seed_session_without_state(client, user_id=user_id)
    app = client.app.state
    schema = {"mode": "observed"}
    options = {"profile": LIBRARY_INPUT.alias, "key": "input.csv", "format": "csv", "schema": schema}
    folder = app.settings.data_dir / "outputs" / str(sid)
    folder.mkdir(parents=True, exist_ok=True)
    state = CompositionState(
        source=SourceSpec("aws_s3", "src_out", options, "discard"),
        nodes=(
            NodeSpec(
                id="pass",
                node_type="transform",
                plugin="passthrough",
                input="src_out",
                on_success="out",
                on_error="discard",
                options={"schema": schema},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(OutputSpec("out", "csv", {"path": str(folder / "out.csv"), "schema": schema}, "discard"),),
        metadata=PipelineMetadata(name="Shared pipeline"),
        version=1,
    )
    asyncio.run(_save_composition_state_with_compose_authority(app.session_service, sid, checkpoint_data(state), provenance="session_seed"))
    return sid
