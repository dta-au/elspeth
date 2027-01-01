"""Arguments and entry paths for the live reference cases."""

from __future__ import annotations

from tests.unit.web.composer.tool_dictionary.case_groups.base import CaseGroup, CaseKey
from tests.unit.web.composer.tool_dictionary.case_groups.catalogue_reads import GROUP as CATALOGUE_READS
from tests.unit.web.composer.tool_dictionary.case_groups.draft_reads import GROUP as DRAFT_READS
from tests.unit.web.composer.tool_dictionary.case_groups.graph_edits import GROUP as GRAPH_EDITS

GROUPS: tuple[CaseGroup, ...] = (CATALOGUE_READS, DRAFT_READS, GRAPH_EDITS)
INPUTS: dict[CaseKey, str] = {key: value for group in GROUPS for key, value in group.inputs.items()}
VARIANTS: dict[CaseKey, tuple[str, ...]] = {key: value for group in GROUPS for key, value in group.variants.items()}
