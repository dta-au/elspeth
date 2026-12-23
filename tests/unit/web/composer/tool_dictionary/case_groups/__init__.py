"""One module per group of like tools, so that two groups can be worked on without touching the same lines."""

from __future__ import annotations

from tests.unit.web.composer.tool_dictionary.case_groups.async_session_tools import GROUP as ASYNC_SESSION_TOOLS
from tests.unit.web.composer.tool_dictionary.case_groups.base import CaseGroup, CaseKey
from tests.unit.web.composer.tool_dictionary.case_groups.catalogue_reads import GROUP as CATALOGUE_READS
from tests.unit.web.composer.tool_dictionary.case_groups.draft_reads import GROUP as DRAFT_READS
from tests.unit.web.composer.tool_dictionary.case_groups.file_changes import GROUP as FILE_CHANGES
from tests.unit.web.composer.tool_dictionary.case_groups.file_reads import GROUP as FILE_READS
from tests.unit.web.composer.tool_dictionary.case_groups.graph_edits import GROUP as GRAPH_EDITS
from tests.unit.web.composer.tool_dictionary.case_groups.mcp_session_tools import GROUP as MCP_SESSION_TOOLS
from tests.unit.web.composer.tool_dictionary.case_groups.pipeline_controls import GROUP as PIPELINE_CONTROLS
from tests.unit.web.composer.tool_dictionary.case_groups.secret_tools import GROUP as SECRET_TOOLS

GROUPS: tuple[CaseGroup, ...] = (
    CATALOGUE_READS,
    DRAFT_READS,
    FILE_READS,
    SECRET_TOOLS,
    GRAPH_EDITS,
    PIPELINE_CONTROLS,
    FILE_CHANGES,
    ASYNC_SESSION_TOOLS,
    MCP_SESSION_TOOLS,
)
INPUTS: dict[CaseKey, str] = {key: value for group in GROUPS for key, value in group.inputs.items()}
VARIANTS: dict[CaseKey, tuple[str, ...]] = {key: value for group in GROUPS for key, value in group.variants.items()}
