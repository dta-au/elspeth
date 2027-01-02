from __future__ import annotations

import hashlib
import inspect
import json
import subprocess
import sys
from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path
from string import Template
from types import MappingProxyType
from typing import Any, cast, get_args
from urllib.parse import unquote, urlsplit

import pytest
import yaml
from markdown_it import MarkdownIt
from pydantic import BaseModel, ValidationError

import tests.fixtures.dag_scenario_corpus.harness as corpus_harness
import tests.fixtures.dag_scenario_corpus.loader as loader_module
import tests.fixtures.dag_scenario_corpus.schema as corpus_schema
from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import Determinism, PipelineRow, PluginSchema, RunStatus
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.core.dag import ExecutionGraph
from elspeth.engine.orchestrator import landscape_registration
from elspeth.engine.orchestrator.preflight import (
    assemble_and_validate_pipeline_config,
    execution_sinks_for_runtime,
)
from elspeth.plugins.infrastructure import manager as manager_module
from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config
from tests.fixtures.dag_scenario_corpus.harness import compute_fixture_sha256, render_settings, semantic_runtime_projection
from tests.fixtures.dag_scenario_corpus.loader import (
    DEFAULT_MANIFEST_PATH,
    REPOSITORY_ROOT,
    iter_harness_cases,
    load_manifest,
    resolve_fixture_path,
)
from tests.fixtures.dag_scenario_corpus.plugins import (
    CorpusAlwaysErrorTransform,
    CorpusAlwaysFailSink,
    CorpusBranchLossTransform,
    CorpusEOFBatchSumTransform,
    CorpusFailOnceEOFBatchTransform,
    CorpusInputSchema,
    CorpusOutputSchema,
    CorpusRetryOnceTransform,
    install_corpus_plugin_manager,
)
from tests.fixtures.dag_scenario_corpus.schema import (
    EXPECTED_DIMENSIONS,
    EXPECTED_SCENARIOS,
    AggregationEOFRecoveryEvidence,
    AuditEvidence,
    AuditRecordCount,
    BuildExpectation,
    CellStatus,
    ConfigEvidence,
    Dimension,
    EvidenceCell,
    EvidenceKind,
    EvidenceReference,
    ExpansionChildEnqueueRecoveryEvidence,
    GraphEvidence,
    GraphNodeTypeCount,
    HarnessCaseSpec,
    ParallelSinkFinalizationRecoveryEvidence,
    PendingSinkRedriveRecoveryEvidence,
    RecoveryEvidence,
    RecoveryKind,
    RunExpectation,
    RuntimeEvidence,
    ScenarioManifest,
    ScenarioRunEvidence,
    ScenarioSpec,
    SemanticRunExpectation,
    SinkBoundaryEffectProjection,
    SinkBoundaryRecoveryEvidence,
    SinkBoundaryWorkProjection,
    Stage,
    SummaryRunExpectation,
    Workflow,
)
from tests.helpers.child_environment import child_environment

EXPECTED_DIMENSION_VALUES = (
    "config",
    "build",
    "contracts",
    "runtime",
    "audit",
    "recovery",
    "concurrency",
    "freeform",
    "round_trip",
    "scale",
)

EXPECTED_SCENARIO_VALUES = (
    ("linear", "Linear source → transform → sink"),
    ("multiple-independent-sources", "Multiple independent sources"),
    ("multi-source-queue-fan-in", "Multi-source queue fan-in"),
    ("conditional-routing", "Conditional routing, including missing and error destinations"),
    ("fork-multiple-terminals-partial-failure", "Fork to multiple terminals with partial failure"),
    ("fork-coalesce-policies", "Fork and coalesce across every completion policy and merge strategy"),
    ("sequential-nested-fork-coalesce", "Sequential or nested forks and coalesces"),
    ("parallel-coalesces", "Parallel coalesces"),
    ("aggregation-immutable-batch", "Aggregation, batch closure, and immutable membership"),
    ("row-expansion-parent-child-recovery", "Row expansion with parent/child identity and recovery"),
    ("row-union-interleave", "Row union or interleave, whether supported or consistently rejected"),
    ("retry-quarantine-discard-routed-errors", "Retry, quarantine, discard, and routed error handling"),
    ("sink-write-pending-redrive", "Sink write and pending-sink redrive"),
    ("checkpoint-deterministic-resume", "Checkpoint and deterministic resume"),
    (
        "multi-worker-lease-reclaim-late-completion",
        "Multi-worker execution, lease expiry, reclaim, and late completion",
    ),
)

EXPECTED_STATUS_MATRIX = {
    "linear": ("pass", "pass", "pass", "pass", "pass", "pass", "unknown", "pass", "partial", "partial"),
    "multiple-independent-sources": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "unknown",
        "pass",
        "partial",
        "unknown",
    ),
    "multi-source-queue-fan-in": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "unknown",
        "pass",
        "partial",
        "unknown",
    ),
    "conditional-routing": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "unknown",
        "pass",
        "partial",
        "unknown",
    ),
    "fork-multiple-terminals-partial-failure": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "unknown",
        "pass",
        "unknown",
        "unknown",
    ),
    "fork-coalesce-policies": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "partial",
        "partial",
        "pass",
        "partial",
        "unknown",
    ),
    "sequential-nested-fork-coalesce": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "partial",
        "unknown",
        "pass",
        "unknown",
        "unknown",
    ),
    "parallel-coalesces": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "partial",
        "unknown",
        "pass",
        "unknown",
        "unknown",
    ),
    "aggregation-immutable-batch": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "unknown",
        "pass",
        "unknown",
        "unknown",
    ),
    "row-expansion-parent-child-recovery": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "partial",
        "pass",
        "unknown",
        "unknown",
    ),
    "row-union-interleave": (
        "pass",
        "pass",
        "pass",
        "pass",
        "partial",
        "pass",
        "unknown",
        "pass",
        "partial",
        "unknown",
    ),
    "retry-quarantine-discard-routed-errors": (
        "pass",
        "pass",
        "partial",
        "partial",
        "partial",
        "pass",
        "unknown",
        "pass",
        "partial",
        "unknown",
    ),
    "sink-write-pending-redrive": (
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "pass",
        "partial",
        "pass",
        "partial",
        "unknown",
    ),
    "checkpoint-deterministic-resume": (
        "pass",
        "pass",
        "partial",
        "pass",
        "pass",
        "partial",
        "unknown",
        "not_applicable",
        "not_applicable",
        "unknown",
    ),
    "multi-worker-lease-reclaim-late-completion": (
        "not_applicable",
        "pass",
        "partial",
        "partial",
        "partial",
        "partial",
        "partial",
        "not_applicable",
        "not_applicable",
        "unknown",
    ),
}


def test_corpus_harness_threads_and_projects_row_union_barriers() -> None:
    build_source = inspect.getsource(corpus_harness.build_scenario)
    projection_source = inspect.getsource(corpus_harness._stable_projection)

    assert "row_union_settings=" in build_source
    assert 'startswith(("coalesce:", "row_union:"))' in projection_source


def test_row_union_two_variant_ab_semantic_case_is_registered() -> None:
    manifest = load_manifest()
    scenario = next(scenario for scenario in manifest.scenarios if scenario.id == "row-union-interleave")

    assert tuple(case.id for case in scenario.cases) == (
        "two-variant-ab",
        "two-variant-ab-reopen-resume",
    )
    case = scenario.cases[0]
    assert case.workflow == "run"
    assert case.fixture == "row-union-interleave/two-variant-ab.yaml"
    assert case.input_fixtures == {"primary": "row-union-interleave/input.csv"}
    assert case.output_artifacts["output"].filename == "output.jsonl"
    assert isinstance(case.expected, SemanticRunExpectation)


EXPECTED_ASSESSMENT_LOCATORS = {
    "core-builder-schema-plural-sources": (
        "tests/unit/core/dag/test_builder_validation.py",
        "tests/unit/core/dag/test_graph_validation.py",
        "tests/unit/core/test_dag_schema_propagation.py",
        "tests/unit/core/test_multi_source_foundation.py::test_plural_sources_are_canonical_and_stable_named",
        "tests/unit/core/test_multi_source_foundation.py::test_legacy_singular_source_yaml_is_rejected",
        "tests/unit/core/test_multi_source_foundation.py::test_settings_round_trip_plural_only",
        "tests/unit/core/test_multi_source_foundation.py::test_explicit_named_sources_keep_source_name_in_identity_and_audit_config",
        "tests/unit/core/test_multi_source_foundation.py::test_plugin_bundle_instantiates_named_sources_via_production_path",
        "tests/unit/core/test_multi_source_foundation.py::test_from_plugin_instances_builds_declared_queue_fan_in_via_production_path",
        "tests/unit/core/test_multi_source_foundation.py::test_pipeline_config_assembly_preserves_named_sources",
        "tests/unit/core/test_multi_source_foundation.py::test_graph_allows_multiple_source_roots_when_reachable",
        "tests/unit/core/test_multi_source_foundation.py::test_graph_rejects_fan_in_without_queue",
    ),
    "yaml-importer-generator": (
        "tests/unit/web/composer/test_yaml_importer.py",
        "tests/unit/web/composer/test_yaml_generator.py",
    ),
    "composer-runtime-agreement": (
        "tests/integration/pipeline/test_composer_runtime_agreement.py::TestComposerRuntimeAgreement::test_both_reject_missing_required_field",
        "tests/integration/pipeline/test_composer_runtime_agreement.py::TestComposerRuntimeAgreement::test_both_reject_aggregation_nested_required_input_fields_without_upstream_guarantee",
        "tests/integration/pipeline/test_composer_runtime_agreement.py::TestComposerRuntimeAgreement::test_both_reject_direct_fork_to_sink_required_field_mismatch",
        "tests/integration/pipeline/test_composer_runtime_agreement.py::TestComposerRuntimeAgreement::test_both_accept_pass_through_downstream_of_coalesce",
        "tests/integration/pipeline/test_composer_runtime_agreement.py::TestComposerRuntimeAgreement::test_both_reject_mixed_coalesce_branch_schemas",
        "tests/integration/pipeline/test_composer_runtime_agreement.py::TestComposerRuntimeAgreement::test_both_accept_aggregation_with_input_fields_and_required_fields",
        "tests/integration/pipeline/test_composer_runtime_agreement.py::TestComposerRuntimeGateRouteParityAgreement",
        "tests/integration/pipeline/test_composer_runtime_agreement.py::TestComposerRuntimeQueueAgreement",
    ),
    "cardinality-identity": (
        "tests/unit/engine/test_batch_token_identity.py",
        "tests/unit/core/landscape/repository_integration/test_recorder_tokens.py::TestAtomicTokenOperations::test_expand_token_records_parent_expanded_outcome",
        "tests/unit/core/landscape/repository_integration/test_recorder_tokens.py::TestAtomicTokenOperations::test_expand_token_stores_expected_count_contract",
        "tests/unit/engine/test_processor.py::TestTransformModeOutcomeOrdering::test_cardinality_mismatch_does_not_record_parent_terminal_outcome",
        "tests/unit/engine/test_processor.py::TestTransformModeOutcomeOrdering::test_expand_token_failure_does_not_record_parent_terminal_outcome",
        "tests/unit/engine/test_processor.py::TestProcessRowMultiRowOutput",
        "tests/property/audit/test_fork_join_balance.py::TestForkRecoveryInvariant::test_expand_token_persists_per_child_payload",
        "tests/integration/core/test_batch_membership_contention.py",
        "tests/unit/core/landscape/repository_integration/test_recorder_tokens.py::TestAtomicTokenOperations::test_expand_token_records_batch_parent_outcome_atomically",
        "tests/testcontainer/core/test_token_outcome_atomicity_postgres.py::test_postgres_batch_expansion_claims_batch_once_under_contention",
        "tests/unit/core/landscape/test_token_recording.py::TestExpandToken::test_batch_expansion_claim_is_scoped_to_batch_not_selected_parent",
    ),
    "runtime-disposition-drains": (
        "tests/unit/engine/test_scheduler_drain_characterization.py::test_sink_bound_result_parks_pending_sink_with_fenced_owner_and_tags_result",
        "tests/unit/engine/test_scheduler_drain_characterization.py::test_claimed_token_failure_marks_failed_with_fence",
        "tests/unit/engine/test_scheduler_drain_characterization.py::test_non_sink_terminal_uses_membership_derived_from_leader",
        "tests/unit/engine/test_processor.py::TestDurableSchedulerResumeDrain::test_aggregation_buffering_leaves_scheduler_work_blocked",
    ),
    "focused-crash-restart": (
        "tests/unit/core/landscape/test_scheduler_lease_recovery_races.py",
        "tests/unit/core/landscape/test_scheduler_repository_complete_barrier.py::test_complete_barrier_crash_atomicity",
        "tests/integration/pipeline/test_aggregation_recovery.py::TestFlushOutputJournalDurability::test_timeout_flush_output_is_journal_durable_before_sink_write",
        "tests/integration/pipeline/test_aggregation_recovery.py::TestFailedFlushReconcile::test_failed_flush_crash_between_terminal_write_and_release_resumes",
        "tests/integration/pipeline/test_sink_effect_recovery.py::test_fresh_pipeline_executor_reuses_interrupted_open_state_and_publishes_once",
        "tests/integration/pipeline/test_sink_effect_recovery.py::test_redrive_after_crash_before_reservation_recovers",
        "tests/unit/engine/test_processor.py::TestDurableSchedulerResumeDrain::test_pending_sink_resume_repairs_already_outcomed_row_without_reemitting_sink",
        "tests/unit/engine/test_processor.py::TestDurableSchedulerResumeDrain::test_recovers_expired_lease_then_drains_without_source_replay",
        "tests/e2e/recovery/test_concurrent_resume.py::TestMidClaimCrashResume::test_ts02_source_completion_gap_reconciles_once_before_plugin_execution",
    ),
    "direct-contention-fencing": (
        "tests/integration/engine/test_two_process_scheduler_contention.py",
        "tests/integration/engine/test_multi_source_chaos.py::test_lease_expiry_mid_transform_peer_reclaim_bumps_attempt_and_fences_stale_owner",
        "tests/e2e/recovery/test_suspended_winner_fences.py",
        "tests/unit/engine/test_scheduler_drain_characterization.py::test_immediate_enqueue_uses_registered_membership_for_explicit_and_derived_owner",
        "tests/unit/engine/test_scheduler_drain_characterization.py::test_immediate_enqueue_requires_member_and_has_no_legacy_production_references",
    ),
    "conditional-routing-destination-negatives": (
        "tests/integration/core/dag/test_dag_scenario_production_path.py::test_b1_conditional_routing_rejects_missing_boolean_gate_destination",
        "tests/integration/core/dag/test_dag_scenario_production_path.py::test_b1_conditional_routing_rejects_invalid_gate_destination_during_production_build",
    ),
    "coalesce-policy-merge-contract-matrix": (
        "tests/integration/core/dag/test_dag_scenario_production_path.py::test_b2_coalesce_full_matrix_declares_exact_contracts",
    ),
    "coalesce-union-policy-identity": (
        "tests/unit/core/test_dag.py"
        "::TestCoalesceNodes::test_union_collision_policy_binds_coalesce_config_and_identity_with_default_compatibility",
    ),
    "sequential-nested-second-merge-schema-negative": (
        "tests/integration/core/dag/test_dag_scenario_production_path.py::test_b2_sequential_nested_rejects_incompatible_second_merge_schema",
    ),
    "parallel-coalesces-branch-ownership-negative": (
        "tests/integration/core/dag/test_dag_scenario_production_path.py::test_b2_parallel_coalesces_reject_cross_claimed_branch",
    ),
    "composed-coalesces-exact-contracts": (
        "tests/integration/core/dag/test_dag_scenario_production_path.py::test_b2_composed_coalesces_execute_exact_semantic_production_oracles",
    ),
    "composed-coalesces-repeat-run-boundary": (
        "tests/integration/core/dag/test_dag_scenario_production_path.py::test_b2_composed_coalesces_repeat_run_semantic_boundary",
    ),
    "composed-coalesces-canonical-identity": (
        "tests/integration/core/dag/test_dag_scenario_production_path.py::test_b2_composed_coalesces_raw_identity_converges_across_equivalent_runs",
    ),
    "b3-stateful-runtime-exact-contracts": (
        "tests/integration/core/dag/test_dag_scenario_production_path.py::test_b3_stateful_runtime_cases_pin_exact_contracts",
    ),
    "row-union-two-variant-ab-production-contract": (
        "tests/integration/core/dag/test_dag_scenario_production_path.py"
        "::test_row_union_two_variant_ab_preserves_complete_declared_groups_and_statistics",
    ),
    "composer-row-union-authoring-parity": (
        "tests/integration/web/composer/parity/test_fixture_matrix.py::test_freeform_derives_isomorphic_committed_graph",
    ),
}

EXPECTED_ASSESSMENT_EVIDENCE = tuple(
    (
        evidence_group if index == 1 else f"{evidence_group}-{index:02}",
        locator,
    )
    for evidence_group, locators in EXPECTED_ASSESSMENT_LOCATORS.items()
    for index, locator in enumerate(locators, start=1)
)
# Rotated 2026-08-11 for elspeth-7e556decc9: one executable recovery evidence
# reference was added for retry-success-reopen-resume; existing references are
# unchanged and preserve their declaration order.
# Rotated again for elspeth-3875f3b381: one executable row-union recovery
# reference was added; all 111 prior references are unchanged.
# 2026-08-23 parallel-coalesces migrated for ruling 23 (spec §7 rule 2, whole-roster
# fork closure): the old topology (one fork closing at TWO sibling coalesces)
# is a build-time rejection. Rewritten per RC-3's ratified text (protocols
# plan §RC-3) as topology B — an outer pure-fan-out fork opening two disjoint
# depth-1 regions (spec decision 6: an unbound fork adds no depth, so this is
# NOT the "nested depth-2" RC-3's own prose mislabeled it, corrected here),
# each an independent whole-roster fork closing at its own require-all
# coalesce with its own sink — enabled by the E2 fix (a fork branch may feed
# an ordinary downstream consumer). Only the harness-parallel-coalesces-two-
# parallel-require-all and harness-parallel-coalesces-resume-after-left-finalize
# claim texts and this registry hash moved; the recovery case's own fault
# semantics (first sink finalizes, second held, idempotent resume) are
# UNCHANGED — only its graph-shape assertions (node/edge/token/parent counts)
# were updated to the new topology's real observed values. A/B: old manifest
# verified against pre-migration HEAD b5b92c2b5 (WS2 Task 6 BASE); new
# manifest verified against this commit's harness run (real observed
# projection_sha256/counts captured via the corpus harness, never hand-computed).
# Current scheduler authority test names; scenario and runtime oracle bytes are unchanged.
# Rotated 2026-09-27 (elspeth-5887fb7928 G1 E7, union_collision_policy: fail;
# lane ruling option B): only the harness-fork-coalesce-policies-union-
# collision-fail claim moved — the case now proves a routed data-dependent
# collision (every consumed token failed union_field_collision, collision
# record on each FAILED hold, FAILED run, export unavailable by policy)
# instead of pinning the abort-at-row-1 CoalesceCollisionError.
# Merged 2026-09-28 with release e1a2ef001 (its own evidence-registry move);
# digest re-captured from the merged tree.
EXPECTED_EVIDENCE_REGISTRY_SHA256 = "ce864e47072455449fc0498e7f0d5e39bf7f0fe25dd4e54681f780013ef34354"
# Digests the FULL case content, so it moves whenever a pinned expected
# projection does — including a plugin ``source_file_hash`` refresh reaching the
# corpus manifest. Rotated 2026-08-05 for the json_explode PH3 refresh
# (elspeth-7a2c9a24c3): the manifest's expected node record carries that hash.
# Rotated again 2026-08-05 for the value_transform PH3 refresh
# (elspeth-d6eeb3a71d). Rotated again 2026-08-06 for the value_transform PH3
# refresh from the alias-aware read-analysis fix (elspeth-f605f0a94e): only the
# three value_transform ``source_file_hash`` tokens on the union-collision-fail
# node records changed (the csv/json source_file_hashes on the same line were
# byte-identical that time). Rotated again 2026-08-06 for the csv/json source
# PH3 refresh from the declared-field reachability fix (elspeth-3664e213c4):
# only the 15 csv and 1 json ``source_file_hash`` tokens in the manifest
# changed (token-normalized old/new manifests diff empty). Rotated again
# 2026-08-06 for the value_transform PH3 refresh from the composer-hints
# capability correction (elspeth-18bcf7dd09): only the three value_transform
# ``source_file_hash`` tokens on the union-collision-fail node records changed.
# Rotated again 2026-08-06 when the csv/json composer-hint text was shortened
# to the 280-char assistance cap (same reachability fix, second hash refresh),
# together with the checkpoint-deterministic-resume case's derived
# ``resumed_full_projection_sha256`` pin, which digests the full durable
# history and therefore moves whenever a node record's ``source_file_hash``
# does. Rotated again 2026-08-06 for the value_transform PH3 refresh from the
# A3 case-folding hint re-target (elspeth-38dffd9bec): only the three
# value_transform ``source_file_hash`` tokens on the union-collision-fail node
# records changed (token-normalized old/new manifests byte-identical), then
# once more within the same slice when the new hints were shortened to the
# 280-char assistance cap (same three tokens, same byte-identical
# normalization check).
# Rotated again 2026-08-06 for the type_coerce conversions-shape composer-hint
# fix (elspeth-697f455a1d), which co-landed the PH3 refreshes the
# elspeth-97487736ca commit (6394b11b0) had left stale on field_mapper and
# value_transform: only the three value_transform ``source_file_hash`` tokens
# on the union-collision-fail node records changed (token-normalized old/new
# manifests diff empty; type_coerce and field_mapper are not pinned in the
# manifest).
# Verified mechanical
# each time: a field-by-field diff of the live durable projection against the
# frozen expectation showed every other field equal — schema_fields and
# schema_mode are unchanged, so no audit projection material moved.
# Rotated again 2026-08-07 for the json_explode comment correction: editing that
# plugin file changed its ``source_file_hash``, which the manifest pins verbatim
# inside one node record's audit material. Exactly ONE token moved
# (sha256:28c5145404eee89e -> sha256:b1bcb40d6a2e5a02), asserted to be a single
# occurrence before the rewrite; line_explode gained an output_semantics() in the
# same change but is not pinned in the manifest, so nothing else moved. Verified
# mechanical by A/B: reverting that one token restores the previous digest
# exactly, so no audit projection material other than the hash changed.
# Rotated 2026-08-08 for elspeth-74b795208f (branch-loss reasons became bounded
# category tokens): the six fork-coalesce-policies *-lost-c semantic
# ``projection_sha256`` values moved because each merge context's
# ``branches_lost.path_c`` changed from
# "quarantined:{'reason': 'invalid_input', 'error': 'injected DAG corpus
# branch loss'}" to the bare "quarantined" token. Verified mechanical by A/B:
# swapping ONLY that value back to the old string inside each live semantic
# projection reproduces every prior declared digest byte-exactly, so no other
# projection material moved (each old digest asserted to be a single manifest
# occurrence before the rewrite).
# Rotated again 2026-08-08 for elspeth-15c72686f2 (the field-forwarding
# declaration that closes the extras-firewall gap): the four declaring plugins
# were edited, so PH3 refreshed their ``source_file_hash`` values, and exactly
# one of them — json_explode — is pinned in the manifest. Exactly ONE token
# moved (sha256:b1bcb40d6a2e5a02 -> sha256:18ea1830f04c3af8), asserted to be a
# single occurrence before the rewrite; line_explode, field_mapper and
# batch_outlier_annotator changed hash too but appear nowhere in the manifest
# (each asserted absent). Verified mechanical by a field-by-field diff of the
# live durable projection against the frozen expectation: the ONLY differing
# field in the whole projection was that one token inside the
# ``node|transform:explode_items`` audit material — rows, tokens, node_states,
# expansions, sink_effects and every other record compared equal, so no audit
# projection material moved. The declarations are build-time only and are read
# by no runtime path, which is why nothing else could move.
# Rotated 2026-08-11 for elspeth-7e556decc9: one summary recovery declaration
# reuses the pinned retry fixture and input bytes; all 47 prior case declarations
# are unchanged.
# Rotated again for elspeth-3875f3b381: one summary row-union recovery
# declaration reuses the pinned two-variant fixture; all 48 prior declarations
# are unchanged.
# Rotated 2026-08-13 with the aggregation result receipts protocol (142e8e8bf):
# exactly one manifest field moved — checkpoint-deterministic-resume /
# reopen-resume's resumed_full_projection_sha256 — after the receipts protocol
# changed the resumed flush's durable completion writes. The
# terminal-equivalence oracle passes before the byte pin and the digest
# reproduced across runs; every other declaration is byte-identical.
# Rotated 2026-08-22 for the unified-lineage WS1b flip, ruling 27 (row_union
# release pops the FORK frame — possibly non-innermost, e.g. a fork branch
# with a mid-branch expand — rather than requiring it be the literal
# innermost frame; RowUnionExecutor._pop_released_group and the new
# contracts.identity.pop_fork_frame). The row-union-interleave oracle_freeze
# snapshot (the one scenario ruling 27 is sanctioned to touch) regenerated
# byte-identical to what was stored — its REGENERATED_WS1 invariant_subset
# does not observe the popped frame's position — so no oracle_freeze file
# moved and no ruling-27 line needed manifest adjudication.
# Rotated again, same date, for decision D3 (group_records/group_losses enter
# the portable+durable export surface at this flip) and the tri-field
# retirement (TokenExportRecord drops branch_name/fork_group_id/
# expand_group_id for lineage_path). A/B-verified via a standalone regen
# probe across all 25 affected run-workflow cases plus the one
# recovery-workflow SummaryRunExpectation case (checkpoint-deterministic-
# resume/reopen-resume): every RunExpectation.projection field other than
# audit_records (rows/tokens/node_states/routes/terminal_dispositions/
# scheduler_work/batches/expansions/validation_errors/transform_errors) and
# every SemanticRunExpectation.projection_sha256/projection_counts pin
# compared byte-identical old vs freshly-recomputed — zero stable-field
# drift. The only per-case deltas are: one new group_record entry appended to
# audit_record_counts (group_losses stayed empty — no losses recorded in any
# of these scenarios), and, for the 4 exact-kind cases whose full projection
# embeds the portable export manifest record, that record's own material
# record_count field growing by exactly the added group_record count (all
# four: 3/1/1/3 added -> record_count +3/+1/+1/+3, verified arithmetically).
# checkpoint-deterministic-resume/reopen-resume's resumed_full_projection_sha256
# moved for the same reason (durable history now includes the group_record
# rows); its own fresh-vs-resumed terminal-equivalence assertion passes
# before the hash comparison, and its oracle_freeze snapshot (FROZEN class,
# untouched, not the sanctioned row-union-interleave exception) now compares
# byte-identical to the live surface after only this manifest field moved —
# confirming the divergence was the stale pin, not a resume/replay defect.
# 2026-08-23 parallel-coalesces migrated for ruling 23 / E2 — see the dated
# note above EXPECTED_EVIDENCE_REGISTRY_SHA256 for the full A/B record. This
# registry hashes each case's full model_dump (including `expected`), so the
# hash moves here because the run case's expected projection (sink rows,
# sha256, counts) is now real observed data from the migrated topology —
# both cases keep their ids, workflow, and output_artifacts unchanged.
# Rotated 2026-08-24 for WS3 T1-T7 (the unified-lineage group-loss ledger,
# spec §6.2): the ten fork-coalesce-policies "-lost-c"/"-all-lost" cases
# (require-all-lost-c, quorum-{union,nested,select,impossible}-lost-c,
# best-effort-{union,nested,select}-lost-c, best-effort-all-lost,
# first-all-lost) now write a durable group_losses row per lost branch where
# the retired coalesce_branch_losses write never reached the exporter's
# audit_record_counts surface — WS3 Tasks 3/4 moved the disposition-layer
# write from the retired ledger onto the unified one, and the exporter
# started counting it as record_type='group_loss'. This is the manifest-count
# rotation the plan predicted for WS3 Task 5 Step 5's protocol, arriving
# early because Tasks 3/4 (not Task 5) are what actually moved the write.
# A/B-verified per case: ran each of the 10 cases standalone, diffed the full
# left-vs-right AuditRecordCount tuple (not just the failing assertion), and
# confirmed the ONLY delta in every case is the added group_loss entry — one
# per lost branch (count=1 for the eight single-branch-c-lost cases, count=3
# for the two all-branches-lost cases, matching each case's 3-branch fork).
# Every other audit_record_counts entry, every status/rows_processed/
# rows_succeeded/rows_failed field, and every projection_sha256/
# projection_counts pin compared byte-identical old vs observed — the
# earlier assertions in the same test function (status, row counts, sink
# outputs, projection) already passed before reaching the audit_record_counts
# comparison, confirming no other field moved. No case showed a status
# change, a row-count change, or a lost record type other than the
# retirement — a pure rotation, not behaviour drift.
# Rotated 2026-08-26 for elspeth-e6e552ce34: a PLUGIN PROVENANCE rotation, not
# a semantic one. csv_source.py gained observed_value_type and passthrough.py
# gained preserves_input_values, so each plugin's source_file_hash moved
# (csv 2b4b87f0eaca5602 -> ffb1e0e20cdf780d, passthrough 90f625f0d2cdbed3 ->
# 4465297d3b60b81e); both new values were recomputed from the live files with
# scripts/cicd/plugin_hash.py::compute_source_file_hash. The node audit record
# carries that byte, so the manifest's 17 literal source_file_hash pins and
# checkpoint-deterministic-resume/reopen-resume's resumed_full_projection_sha256
# went stale, and this registry (which hashes each case's full model_dump,
# `expected` included) moved with them. Confinement was proved POSITIVELY
# rather than by absence: an export of HEAD with ONLY the two declared hash
# bytes reverted — every other change in the series intact — ran
# tests/integration/core/dag + tests/unit/architecture at 859 passed / 1
# failed, that single failure being test_state_engine_catalog_contract::
# test_main_reports_unexpected_failures_without_traceback, which is equally red
# at the pre-series base b825ac4ad (243 passed / 0 failed on the dag suite
# there). So all 32 reds traced to the two provenance bytes and nothing
# structural moved: no count, disposition, terminal, error_hash, or
# projection_counts pin changed. No oracle_freeze snapshot moved either — that
# surface excludes audit_records, and no snapshot contains either hash — so
# this is a manifest byte correction, NOT a re-freeze, and needs no ruling of
# the kind META-39/META-41 required for locked-in-buggy oracle semantics.
# Rotated 2026-08-29 for the tier burn-down (elspeth-e66805647c): a PLUGIN
# PROVENANCE rotation, not a semantic one. json_sink.py replaced a dict.get()
# with a membership-form read, so its source_file_hash moved
# (d256471d62211308 -> 2629742182442969, recomputed with
# scripts/cicd/plugin_hash.py::compute_source_file_hash); the manifest's 15
# literal pins and reopen-resume's resumed_full_projection_sha256 were re-pinned
# first, then this digest. No oracle_freeze snapshot moved.
# Rotated 2026-08-30 for the composer-detail-level wave (elspeth-9cca900d41):
# a PLUGIN PROVENANCE rotation, not a semantic one. csv_source.py gained
# composer_tier json_schema_extra annotations on delimiter/encoding/skip_rows
# (a knob-schema/composer-surface change, no CSVSource behavior moved), so its
# source_file_hash moved (ffb1e0e20cdf780d -> 5e8324e0e8280e22, recomputed with
# scripts/cicd/plugin_hash.py::compute_source_file_hash); the manifest's 15
# literal pins were re-pinned first, then reopen-resume's
# resumed_full_projection_sha256 (339130f89f7e72d6f6276b98f62a945081eac3ea139dd04041e126a1f97c6a22
# -> 73c47a4d86c6606e80c405cdb0a7039921c60b255ced886ed5d390384b0822ee, captured
# from test_checkpoint_reopen_resume_has_exact_restart_evidence's own failure
# output), then this digest. No oracle_freeze snapshot moved.
# Rotated 2026-09-01 for the emitted-option env placeholder closure (0650c9c23):
# a PLUGIN PROVENANCE rotation, not a semantic one. json_source.py gained
# EmittedToOutput annotations alongside the other source and transform config
# models, so its declared source_file_hash moved (8d6f47c2385ecd86 ->
# 9f0b0a653e365a0b, recomputed with
# scripts/cicd/plugin_hash.py::compute_source_file_hash); the manifest pin was
# updated first, then this digest. No oracle_freeze snapshot moved.
# Rotated 2026-09-01 after 4a3657b7c: the json_explode plugin gained its
# forwarding/extras contract and collision guard, so its declared
# source_file_hash moved (8983dddbea054fe3 -> 36c7c718e2cee382, recomputed
# with scripts/cicd/plugin_hash.py::compute_source_file_hash). A structural
# comparison of the live json-explode-parent-child durable projection against
# the declared projection found exactly this one audit-record material byte as
# the difference. The manifest has one json_explode provenance pin and this
# run-workflow case has no resumed_full_projection_sha256. The oracle_freeze
# surface excludes audit_records, so no semantic snapshot moved; the manifest
# pin was updated first, then this full case-registry digest.
# Merged 2026-09-01: the two rotations above landed on separate branches and
# touch different plugins, so both provenance pins are live on the merged
# manifest and this digest covers both.
# Release 0.8.1: refresh only engine-owned node plugin_version audit metadata.
# Frozen semantic oracles and behavioral expectations are unchanged.
# JSON source provenance refresh: update its one exact audit-record hash pin
# after the plugin hash repair; behavioral and frozen semantic oracles stay fixed.
# VANguard's current auth exporter adds one public configuration record and
# one explicit omitted-auth coverage record to each exported run. Existing
# runtime counts and the separate frozen semantic snapshots remain unchanged.
# Full audit projections also bind the changed exporter settings and manifest
# record count; a controlled reversal reproduces every former material/hash.
# Rotated for the approval-artifact audit field rename: canonical call material
# now sorts approved_prompt_artifact_hash first. The terminal resume digest was
# measured through the production harness; semantic oracle snapshots did not move.
# Rotated 2026-09-21 when the never-written node schema-digest column left the
# Landscape and its always-null key left the exported node record: 52 literal
# null tokens on 29 manifest lines were removed (the old manifest with those
# tokens stripped is byte-identical to the new one apart from the resume digest).
# Node keys hash the semantic config only, so no ``@`` suffix moved. Then
# reopen-resume's resumed_full_projection_sha256 (6ede4243... -> 4947c833...,
# captured from the production harness's own failure output), then this digest.
# No oracle_freeze snapshot moved.
# Rotated 2026-09-23 (elspeth-5887fb7928, U2): a PLUGIN PROVENANCE rotation, not
# a semantic one. The input-free ValidationError renderer moved from
# plugins/sources/_safe_validation_errors.py to
# contracts/safe_validation_errors.py so the engine can call it, which changed
# one import line in each source plugin. csv_source's source_file_hash moved
# (5e8324e0e8280e22 -> d8a9c799bf5895c0, 15 manifest pins) and json_source's
# (0ecba5e947ba4010 -> 33fd5411565563bb, 1 pin), recomputed with
# scripts/cicd/plugin_hash.py::compute_source_file_hash; reverting those 16
# literals reproduces the prior manifest byte for byte. Then reopen-resume's
# resumed_full_projection_sha256 (4947c833... -> 188207f6..., captured from the
# production harness's own failure output), then this digest. No oracle_freeze
# snapshot moved.
# Persisted node execution order for replay admission changes only the 52
# sequence_in_pipeline values in exact node audit records and the dependent
# terminal-resume full-history hash; frozen runtime surfaces remain unchanged.
# 2026-09-25: audit-export-v3 rotates the recorded settings digest for the
# fourteen exact run cases and the checkpoint full-history digest. Recomputed
# through the corpus canonical projection helpers; changing only the export
# serialization version back to v2 reproduces every prior digest. No runtime
# rows, routes, outcomes, audit record counts, or semantic-runtime pins changed.
# CSV source teaching now names the required raw validation-failure route:
# its source hash rotates d8a9c799bf5895c0 -> 5d131927c2baea3a in 15 node
# records. Combined with v3 settings, the production reopen-resume harness
# measures full-history pin 9cc4101e...; v2 settings reproduce bd33669a...,
# while the prior CSV hash reproduces 4ec1e1ab.... Runtime semantics stay fixed.
# ValueTransform metadata/output declaration repair changes only its three
# source_file_hash tokens in union-collision-fail audit node records. The
# token-normalized manifest is byte-identical; runtime oracle data is unchanged.
# Rotated 2026-09-23 (elspeth-5887fb7928, E2): a SEMANTIC move ruled by the
# operator plus a plugin provenance rotation. The validation renderer became
# value-free and model-aware (safe_validation_error_text(exc, schema): a
# top-level name only when the validated schema declares it, pydantic-core type
# codes only, never msg), which changed each source plugin's call line.
# (1) Ruled text move in retry-quarantine-discard-routed-errors /
# source-quarantine-routed: validation_errors.error and node_states.error
# "1 validation error: id: Input should be a valid integer, unable to parse
# string as an integer [int_parsing]" -> "1 validation error: id: [int_parsing]",
# terminal error_hash 00616901a7f46051 -> 8a4095b278791181; its frozen oracle
# snapshot was rewritten for that one case only (the only oracle_freeze file
# that moved). (2) csv_source source_file_hash 5d131927c2baea3a ->
# 081b2eaaf545bb99 (15 manifest pins) and json_source 33fd5411565563bb ->
# 9773d7d4da8358a9 (1 pin), recomputed with
# scripts/cicd/plugin_hash.py::compute_source_file_hash on the tree rebased
# onto release/0.8.1 @ e991b35fb. The reopen-resume projection digest and this
# digest are re-derived once, on the final rebased tree (see the latest entry).
# Rotated 2026-09-24 (elspeth-5887fb7928, R3): a PLUGIN PROVENANCE rotation, not
# a semantic one. value_transform now types a nested result 'any' through the
# shared contract inference rule and rejects an expression that can store a
# set, so its source_file_hash moved (281e1dce4c33c4f4 -> b044c849faeb8da8 on
# the rebased tree, 3 manifest pins, all in
# fork-coalesce-policies/union-collision-fail), recomputed with
# scripts/cicd/plugin_hash.py::compute_source_file_hash; reverting those 3
# literals reproduces the prior manifest byte for byte. No resume digest moved
# and no oracle_freeze snapshot moved.
# Rotated 2026-09-24 (elspeth-5887fb7928, R3 fix round 1): a PLUGIN PROVENANCE
# rotation, not a semantic one. value_transform now pins a target its schema
# types (a row whose computed value is another type is a routed type_mismatch
# error instead of a run abort), so its source_file_hash moved
# (b044c849faeb8da8 -> e45fbb4c22b9900f on the rebased tree, the same 3
# manifest pins in fork-coalesce-policies/union-collision-fail, whose
# value_transforms are observed-mode and pin nothing), recomputed with
# scripts/cicd/plugin_hash.py::compute_source_file_hash; reverting those 3
# literals reproduces the prior manifest byte for byte. No resume digest moved
# and no oracle_freeze snapshot moved.
# Rotated 2026-09-24 (elspeth-5887fb7928, R6): a PLUGIN PROVENANCE rotation, not
# a semantic one. json_explode's docstrings and comments were corrected to the
# behaviour ac97b3265 shipped (a wrong-typed or empty array_field is a returned,
# routed error); its code is AST-identical once docstrings are neutralised. Its
# source_file_hash moved (36c7c718e2cee382 -> 8ad41f481a0a1400, the one manifest
# pin in the json-explode-parent-child case), recomputed with
# scripts/cicd/plugin_hash.py::compute_source_file_hash; reverting that literal
# reproduces the prior manifest byte for byte. No resume digest moved and no
# oracle_freeze snapshot moved.
# Rotated again 2026-09-24 (R6 follow-up): the same docstring correction was
# narrowed (a raised PluginContractViolation IS converted to a routed error;
# only TypeError/KeyError escape unconverted), so the hash moved again
# (8ad41f481a0a1400 -> fc4a2bcdd9d3fa2b, same single pin, same proofs).
# Rotated 2026-09-25 (elspeth-5887fb7928, S1a / ADR-050): a PLUGIN PROVENANCE
# rotation, not a semantic one. Transform outputs now DECLARE the contract of
# every created field before the first row (value_transform declares its
# targets any, json_explode its output_field any / item_index int, field_mapper
# its dotted targets any, blob_csv_expand its CSV columns str), so the four
# source_file_hashes moved: value_transform e45fbb4c22b9900f ->
# 89bb2afff7b49a6b on the rebased tree (the 3 manifest pins,
# fork-coalesce-policies/union-collision-fail) and json_explode
# fc4a2bcdd9d3fa2b -> 67ab862fbd369a2b (1 manifest pin,
# json-explode-parent-child); field_mapper e30482871023e9a6 -> d87d0325cdeb243f
# and blob_csv_expand f21d43dc7385e82e -> cf7fd4418a151e3a have no manifest pin.
# Recomputed with scripts/cicd/plugin_hash.py::compute_source_file_hash;
# reverting the literals reproduces the prior manifest byte for byte.
# Re-derived 2026-09-25 on fix/5887-rebased rebased onto release/0.8.1 @
# e991b35fb (the digests the entries above name were measured on the old base
# and are superseded here). Order: (1) every manifest source_file_hash literal
# equals its live, recomputed plugin pin (6 distinct hashes, 39 pins: csv
# 081b2eaaf545bb99 x15, json 9773d7d4da8358a9 x1, value_transform
# 89bb2afff7b49a6b x3, json_explode 67ab862fbd369a2b x1, and two untouched
# upstream pins); (2) reopen-resume's resumed_full_projection_sha256
# 9cc4101e... -> 0488ea94..., captured from the production harness's own
# failure output; setting only the csv and json source pins back to
# release/0.8.1's literals reproduces 9cc4101e... exactly, so the move is
# plugin provenance, not runtime semantics; (3) this digest. The only
# oracle_freeze snapshot that differs from release/0.8.1 is the ruled E2 move
# (retry-quarantine-discard-routed-errors/source-quarantine-routed, one line).
# Rotated 2026-09-25 (elspeth-5887fb7928, S1a fix round, review-S1a-r1 F1): a
# PLUGIN PROVENANCE rotation with no manifest pin. field_mapper stopped
# carrying a rename declared only by its target name, so its source_file_hash
# moved d87d0325cdeb243f -> e424629ddeb631e4 (recomputed with
# scripts/cicd/plugin_hash.py::compute_source_file_hash); no manifest literal,
# resume digest, registry digest or oracle_freeze snapshot moved.
# Rotated 2026-09-25 (elspeth-5887fb7928, S1a fix round 2, review-S1a-r2 F1):
# a PLUGIN PROVENANCE rotation with no manifest pin. field_mapper now carries
# an identity mapping by original header, so its source_file_hash moved
# e424629ddeb631e4 -> a45ae2bec03f6d88 (same tool); no manifest literal,
# resume digest, registry digest or oracle_freeze snapshot moved. The same
# round then un-carried a declared header literal on such a mapping:
# a45ae2bec03f6d88 -> df53a6bf11f5e647, likewise unpinned.
# Rotated 2026-09-26 (elspeth-5887fb7928, S6, review-R6 F1): a PLUGIN
# PROVENANCE rotation. json_explode's process() comment was narrowed to the
# module docstring's claim (a raised TypeError escapes; a raised
# PluginContractViolation is converted), comment-only, so its source_file_hash
# moved 67ab862fbd369a2b -> 26471026c209f7ef (the 1 manifest pin in
# json-explode-parent-child; same tool). The production-path and oracle-freeze
# files pass unchanged, so no resume digest and no oracle_freeze snapshot moved.
# Rotated 2026-09-26 (elspeth-5887fb7928, S7, review-S1a-r4 F2): a PLUGIN
# PROVENANCE rotation. passthrough now routes its emitted contract through the
# one declaration stamp (ADR-050 Decision 2), so its source_file_hash moved
# 4465297d3b60b81e -> f8c2fe03ad0bdf86 (the 2 manifest pins, plain and
# JSON-escaped, of its observed-mode node record; scripts/cicd/plugin_hash).
# Every corpus passthrough is observed-mode, where the stamp has nothing to
# stamp, so no count, terminal, projection, resume digest or oracle_freeze
# snapshot moved. truncate, keyword_filter and type_coerce moved too but no
# corpus case uses them.
# Rotated 2026-09-26 (elspeth-5887fb7928, field-name spelling rule): a PLUGIN
# PROVENANCE rotation. value_transform refuses a target that is a header
# spelling of another of its targets at config, so its source_file_hash moved
# 89bb2afff7b49a6b -> f645e8e83a012f3f (the 3 manifest pins, plain and
# JSON-escaped, in fork-coalesce-policies/union-collision-fail;
# scripts/cicd/plugin_hash). type_coerce b83875b8e25d513d -> d6cb511830dd8923
# (conversion fields are declared inputs) and dataverse 2b76d08ac316a480 ->
# aade9b9e9425a491 (field_mapping keys are read declarations) have no manifest
# pin. The production-path and oracle-freeze files pass unchanged, so no resume
# digest and no oracle_freeze snapshot moved.
# Rotated 2026-09-26 (elspeth-5887fb7928, field-name spelling rule): a PLUGIN
# PROVENANCE rotation with no manifest pin. field_mapper dropped the limb that
# un-carried a declared header literal on an identity mapping (the rule refuses
# that declaration as a read), so its source_file_hash moved df53a6bf11f5e647
# -> 7858d4b8d78e3a9e (same tool); no manifest literal, resume digest, registry
# digest or oracle_freeze snapshot moved.
# Rotated 2026-09-26 (elspeth-5887fb7928, field-name spelling rule, review): a
# PLUGIN PROVENANCE rotation with no manifest pin. field_mapper checks a rename
# target against the row it forwards where an original-header source leaves
# the executor unable to name the removal, so its source_file_hash moved
# 7858d4b8d78e3a9e -> b39aa95f4046c12c (same tool); no manifest literal, resume
# digest, registry digest or oracle_freeze snapshot moved.
# Rotated 2026-09-26 (elspeth-5887fb7928, S4 quarantine dilution): a PLUGIN
# PROVENANCE rotation with no manifest pin. batch_replicate's stale comment on
# how the batch pass-through check treats quarantined inputs moved into the
# engine (RowProcessor._cross_check_flush_output), comment-only, so its
# source_file_hash moved 3b2052704496be8f -> 7eae6b13382ca8db
# (scripts/cicd/plugin_hash); no manifest literal, resume digest, registry
# digest or oracle_freeze snapshot moved.
# Rotated 2026-09-27 (elspeth-5887fb7928, field-name spelling rule, review r2):
# a PLUGIN PROVENANCE rotation with no manifest pin. field_mapper classifies an
# identity mapping by an original header ({"Name": "Name"}) as the rename it
# is: its target is a created name, and a declared header literal is the
# target's declaration and is not carried (restoring the limb the 2026-09-26
# rotation above dropped on a false premise), so its source_file_hash moved
# b39aa95f4046c12c -> 45320b13b23f6e0b (scripts/cicd/plugin_hash); no manifest
# literal, resume digest, registry digest or oracle_freeze snapshot moved.
# Rotated 2026-09-27 (elspeth-5887fb7928 G2, certain union-merge type
# conflicts): a PLUGIN PROVENANCE rotation with no manifest pin. field_mapper
# declares its carried renames as a target -> source map
# (carried_output_sources, the authority carried_output_fields now derives
# from) so the build can follow a carried value's type upstream; its
# source_file_hash moved 45320b13b23f6e0b -> b96c5b5e88bcd1eb
# (scripts/cicd/plugin_hash); no manifest literal, resume digest, registry
# digest or oracle_freeze snapshot moved.
# Rotated 2026-09-27 (elspeth-5887fb7928 G1 E7, union_collision_policy: fail;
# lane ruling option B): fork-coalesce-policies/union-collision-fail was
# reshaped to a DATA-DEPENDENT collision (observed source, marker_a/b/c) —
# the certain-from-config shape is now refused at build — and its exact
# expectation re-captured through the corpus harness (never hand-computed):
# status failed, 3 tokens failed union_field_collision, every scheduler row
# terminal. The corpus's exception-expectation mechanism (expected_error /
# observed_error), whose only user pinned the abort, is deleted, so its nine
# `"expected_error": null` manifest literals dropped. Exactly one oracle_freeze
# snapshot moved (this case's), sanctioned by the same ruling.
# Rotated 2026-09-28 (elspeth-5887fb7928 B1, field_mapper `strict` retired): a
# PLUGIN PROVENANCE rotation with no manifest pin. field_mapper refuses the
# retired `strict` option and routes every missing mapping source, so its
# source_file_hash moved b96c5b5e88bcd1eb -> 4fed05d6f8252950
# (scripts/cicd/plugin_hash); no corpus case uses field_mapper, so no manifest
# literal, resume digest, registry digest or oracle_freeze snapshot moved.
# Rotated 2026-09-27 (elspeth-5887fb7928, field-name spelling rule, C1 fix
# round 1): a PLUGIN PROVENANCE rotation. csv_source publishes what it matches
# field_mapping keys against (headerless columns as written) on
# SourceProtocol.field_renames, so its source_file_hash moved
# 081b2eaaf545bb99 -> 040ed5b1c21f4dae (scripts/cicd/plugin_hash). Order: (1)
# the manifest's 15 csv literals; (2) reopen-resume's
# resumed_full_projection_sha256 0488ea94... -> 3c03ee77..., captured from
# test_checkpoint_reopen_resume_has_exact_restart_evidence's own failure
# output — setting only the csv pin (code and manifest) back to
# 081b2eaaf545bb99 reproduces 0488ea94... exactly, so the move is plugin
# provenance, not runtime semantics; (3) this digest. aws_s3
# (aaaf6619345f0665 -> b491b922f1b34cb4) and azure_blob (6bf3a35d44316f7b ->
# 719563e76907222d) moved too with no manifest pin. No oracle_freeze snapshot
# moved.
# Rotated 2026-09-27 (elspeth-5887fb7928, C3 value-free reasons, review r1 F1):
# a PLUGIN PROVENANCE rotation. value_transform records the evaluator's
# value-free ``kind`` as ``error_type`` in its failure reason, so its
# source_file_hash moved f645e8e83a012f3f -> de648209de2ccdd6
# (scripts/cicd/plugin_hash). Order: (1) the 3 manifest pins, plain and
# JSON-escaped, in fork-coalesce-policies/union-collision-fail; (2) this
# digest 5134cb96... -> 1908eb05... — with the new code and the OLD manifest
# pins this parity test passed and only the provenance-pin test failed, so the
# move is the pin literal alone. No union-collision-fail row hits an
# evaluation error; no resume digest and no oracle_freeze snapshot moved.
# The same round moved reference_join 46245d6f287224d6 -> 6aa4025393448c89 (it
# tells a sparse miss from a broken expression by the evaluator's ``kind``, the
# chained cause being gone) with no manifest pin; no digest moved.
# Rotated 2026-09-28 (elspeth-5887fb7928, C3 value-free reasons, review r3 +
# sink census): a PLUGIN PROVENANCE rotation. json_sink's encode/serialize
# diversion reasons carry the exception class, never the codec's text (which
# quotes the row's character), so its source_file_hash moved
# 2629742182442969 -> 9ef547005076060e (scripts/cicd/plugin_hash). Order:
# (1) the manifest's 15 literal pins; (2) reopen-resume's
# resumed_full_projection_sha256 3c03ee77... -> cab4aab8..., captured from
# test_checkpoint_reopen_resume_has_exact_restart_evidence's own failure
# output — with ONLY the json_sink pin (code and manifest) set back to
# 2629742182442969 the reopen/checkpoint production-path and oracle-freeze
# cases pass 23/23, so the move is the pin literal alone; (3) this digest
# 1908eb05... -> a3b8a299.... csv_sink cb4119567e0d1b1c, dataverse
# 934b0bdb38c02efa and azure_blob 0719093e3ea19a79 moved in the same round
# with no manifest pin. No oracle_freeze snapshot moved.
# Rotated 2026-09-28 (elspeth-5887fb7928 merge-1 integration of the codex
# branch onto the lane): the two rotation chains above ran on sibling branches;
# the manifest carries both sides' literals and this digest is re-captured from
# the merged tree (never hand-computed).
# Rotated 2026-09-27 (elspeth-5887fb7928, R2 declared-input miss): a PLUGIN
# PROVENANCE rotation. json_explode now declares array_field as an input
# (declared_input_fields), so its source_file_hash moved 26471026c209f7ef ->
# 1919e96964500441 (the 1 manifest pin in json-explode-parent-child;
# scripts/cicd/plugin_hash). No count, terminal, projection, resume digest or
# oracle_freeze snapshot moved (test_oracle_freeze + production-path files green).
# Rotated 2026-09-28 (elspeth-5887fb7928 merge-1 integration of the R2 branch):
# the R2 json_explode pin above joins the lane's chain; digest re-captured from
# the merged tree.
# Rotated 2026-09-28 (elspeth-5887fb7928, CSV inference width cap): a PLUGIN
# PROVENANCE rotation. csv_source refuses a header wider than the 1024-field
# inference cap at header read, so its source_file_hash moved
# 040ed5b1c21f4dae -> 678589d6b1a6bf62 (scripts/cicd/plugin_hash). Order: (1)
# the manifest's 15 csv literals; (2) reopen-resume's
# resumed_full_projection_sha256 cab4aab8... -> f57c9c95..., captured from
# test_checkpoint_reopen_resume_has_exact_restart_evidence's own failure
# output — setting only the csv pin (code and manifest) back to
# 040ed5b1c21f4dae with the new code reproduces cab4aab8... exactly, so the
# move is plugin provenance, not runtime semantics; (3) this digest, captured
# from this file's parity failure. No oracle_freeze snapshot moved.
# Rotated 2026-09-29 (elspeth-5887fb7928, QR source-quarantine resume): an
# AUDIT SHAPE rotation. A source-quarantined row is ingested with a born-parked
# PENDING_SINK work item (QR-1), so source-quarantine-routed's exact projection
# gains one scheduler_work entry (mark_pending_sink -> mark_pending_sink_terminal)
# and its export gains the 2 scheduler_event records (manifest record_count
# 27 -> 29). Order: (1) that case's expected block, captured from the harness's
# own run evidence (durable == portable); (2) this digest 7d9bebc6... ->
# 14a3a5cc..., captured from this file's parity failure. No oracle_freeze
# snapshot moved (test_oracle_freeze green: the frozen surface carries no
# scheduler_work or audit records).
# T1 expression typing: value_transform's three union-collision-fail
# provenance pins changed to 1a8ad03e147600d0. The case outcome is unchanged.
# S-02 source spelling: the csv/json plugin hashes and the reopen-resume
# projection changed with their source bytes. This registry digest is derived
# from the merged manifest through the canonical corpus loader.
# B3 runtime attribution: value_transform's three union-collision-fail pins
# moved with its source hash; the reopen-resume case does not use that plugin.
# Strict snapshot opt-in: csv/json source hashes moved; the exact projection
# pins retain their behavior and the checkpoint full-history hash was measured
# by the production harness. This digest comes from the canonical loader.
# Resource exhaustion fixes: JSONSource's manifest provenance token moved to
# 997ca99f1069c7e6. Reverting only that token reproduces the prior registry
# digest; no resume projection or frozen oracle changes are required.
# Release 0.8.2: only eight engine-owned plugin_version audit values moved.
# Reverting those values reproduces the previous manifest byte-for-byte;
# frozen semantic oracles, behavior, and the resume history pin are unchanged.
# 0.8.4 version cut: eight virtual-node engine version fields advance; every
# other manifest byte and case field is unchanged after version normalization.
# 0.8.5 version cut: the canonical loader confirms only those eight engine
# version fields changed; normalized case semantics and every other byte match.
# 0.8.6 version cut: the same eight runtime-derived fields advance; canonical
# cases and all other bytes match after engine-version-only normalization.
# 2026-10-20: d82dc0df8 refreshed three ValueTransform source_file_hash values
# in union-collision-fail. Canonical case comparison against 03594a269 confirms
# every other field is unchanged; restoring those values reproduces the old pin.
# 0.8.10 version cut: the same eight engine-owned plugin_version values advance
# (seven manifest lines). The canonical case JSON of the 0.8.9 manifest with
# only engine:0.8.9 -> engine:0.8.10 substituted is byte-identical to the new
# one, and this instrument reproduces the previous pin from the old manifest.
# 0.8.12 version cut: the same eight engine-owned plugin_version values advance
# (seven manifest lines). The canonical case JSON of the new manifest with only
# engine:0.8.12 -> engine:0.8.10 substituted reproduces the previous pin
# (3538b2de...), and eight engine:0.8.12 occurrences were counted in it.
# Shared config-content helpers: JSONSource's manifest provenance token moved
# to 0c356038d5722d0c when its non-finite-constant hook moved to
# plugins/infrastructure/config_content.py. That token is the manifest's only
# changed byte run; this digest was captured from this file's parity failure.
# Merge of the two changes above (0.8.12 version cut 3cb6bbb3... and the
# JSONSource token move 01ae33ed...): both byte runs change in one manifest,
# so neither parent's digest applies. Captured from this file's parity failure
# on the merged tree.
# 0.8.13 version cut on that merged tree: the same eight engine-owned
# plugin_version values advance (seven manifest lines), engine:0.8.12 ->
# engine:0.8.13. Captured from this file's parity failure (previous pin
# b3162f4d...).
# 0.8.14 version cut (Python 3.14 only): the same eight engine-owned
# plugin_version values advance (seven manifest lines), engine:0.8.13 ->
# engine:0.8.14. Captured from this file's parity failure (previous pin
# 3338f07b...); reverting the eight values reproduces that pin.
# Sweep finding #40 (20261111-plugins-review): JSONSource's structural
# quarantines now record the row they yield; its manifest provenance token
# moved 0c356038d5722d0c -> 204c8485e712dc75, the manifest's only changed byte
# run. Captured from this file's parity failure (previous pin d2879537...).
# Sweep finding #80 (20261111-plugins-review): CSVSource decodes line by line
# so decode errors name the exact line; its fifteen manifest provenance tokens
# moved 5a67572be967d4aa -> 94e4e14b6d89d7e1, and reopen-resume's
# resumed_full_projection_sha256 moved 86bda402... -> b8c16e2c..., measured by
# the production harness (test_dag_scenario_production_path). Captured from
# this file's parity failure (previous pin 0ce52bbb...).
# Sweep finding #103 (20261111-plugins-review): JSONSink refuses a JSONL
# append baseline without a trailing LF; its seventeen manifest provenance
# tokens moved 9ef547005076060e -> 0241bd4eb91ae378, and reopen-resume's
# resumed_full_projection_sha256 moved b8c16e2c... -> d9f57ba0..., measured by
# the production harness. Captured from this file's parity failure (previous
# pin 28a82fc8...).
# Deep-nesting follow-up (20261111-plugins-review #18/#68/#112/#138): JSONSource
# bounds nesting before decode; its manifest provenance token moved
# 204c8485e712dc75 -> 35519150141e19b9, the manifest's only changed byte run.
# Captured from this file's parity failure (previous pin b14d1da8...).
# Integrator follow-up (CSVSource refuses non-text codecs at config): its
# fifteen manifest provenance tokens moved 94e4e14b6d89d7e1 -> 4299e6110527265e,
# and reopen-resume's resumed_full_projection_sha256 moved d9f57ba0... ->
# 1bf3705a..., measured by the production harness. Captured from this file's
# parity failure on its own branch (previous pin 70bb6809...).
# Sweep finding #42 (20261111-plugins-review): JSONSource decodes JSONL with a
# byte-escaping error handler so one bad UTF-16/32 code unit stays on its line;
# its manifest provenance token moved 35519150141e19b9 -> 098f17f23ccb7c66,
# the manifest's only changed byte run. Captured from this file's parity
# failure on its own branch (previous pin 70bb6809...).
# Sweep finding #43 (20261111-plugins-review): JSONSource reads UTF-8 input as
# utf-8-sig so a leading BOM no longer quarantines the file; its manifest
# provenance token moved 098f17f23ccb7c66 -> c299bae1329a63c2, the manifest's
# only changed byte run. Captured from this file's parity failure (previous
# pin b88cee62...).
# Merged with the integrator follow-up: all of the above, re-captured from
# this file's parity failure on the merged tree.
# P4 batch/JSON sweep (20261111-plugins-review #105, #111): JSONSink drops its
# unreachable JSON-array append branch and JSONExplode gains index_field; their
# manifest provenance tokens moved 0241bd4eb91ae378 -> 6c9b64bb34350d2c
# (fifteen lines) and 1919e96964500441 -> bc435c1144336235 (one line), and
# reopen-resume's resumed_full_projection_sha256 moved 1bf3705a... ->
# b046c184..., measured by the production harness. Captured from this file's
# parity failure (previous pin 14d69b1c...).
# P5 io-validation (2026-11-16), which supersedes the release branch's own JSONSource
# quarantine byte-order fix (5e491effa, token c299bae1 -> 34cf4c72, pin f2af0f14...):
# both fix the same defect, and the merged JSONSource is io-validation's. CSVSource,
# JSONSink and JSONSource source hashes moved with the shared text-decoding authority and the byte-order port; manifest provenance
# tokens 4299e6110527265e -> 9ce7cf9e1d01b40a (fifteen lines), 6c9b64bb34350d2c ->
# 4c5c6d960228d88d (seventeen lines) and 47746b3fbe3b15a6 -> 7a8425cae4ef21bd (one line,
# json-explode-parent-child). reopen-resume (csv source, json sink) moved its
# resumed_full_projection_sha256 b046c184... -> 17235100..., measured by the production
# harness. Captured from this file's parity failure (previous pin 18037487...).
# 0.8.15 version cut: the same eight engine-owned plugin_version values
# advance (seven manifest lines), engine:0.8.14 -> engine:0.8.15. Captured
# from this file's parity failure (previous pin 0dfb70c2...).
# 0.8.16 version cut: the same eight engine-owned plugin_version values
# advance (seven manifest lines), engine:0.8.15 -> engine:0.8.16. Captured
# from this file's parity failure (previous pin 64bf28cb...).
# 0.8.17 version cut: the same eight engine-owned plugin_version values
# advance (seven manifest lines), engine:0.8.16 -> engine:0.8.17. Captured
# from this file's parity failure (previous pin bf74a436...); substituting
# engine:0.8.16 back into the canonical case JSON reproduces that pin.
# 0.8.18 version cut: the same eight engine-owned plugin_version values
# advance (seven manifest lines), engine:0.8.17 -> engine:0.8.18. Substituting
# engine:0.8.17 back into the canonical case JSON reproduces the previous pin.
# Engine version token: the same eight engine-owned plugin_version values now
# read engine:$ENGINE_VERSION, which the harness emits only when a recorded
# value equals engine:<installed elspeth version>, so later version changes
# leave the manifest and this pin unchanged. Captured from this file's parity
# failure (previous pin 759c63ad...).
# Source schema admission (2026-11-30): CSVSource and JSONSource publish a
# contract and field resolution only for a row every check accepted, so both
# source files changed. Seventeen registry leaves moved and nothing else:
# fifteen audit_records material strings carry the CSVSource provenance token
# (9ce7cf9e1d01b40a -> 371b7d169533bae2), one carries the JSONSource token
# (7a8425cae4ef21bd -> 881e89e539c6847b, json-explode-parent-child), and
# reopen-resume (csv source) moved its resumed_full_projection_sha256
# c26a3149... -> 863c15c9..., measured by the production harness. Putting those
# three values back reproduces the previous manifest byte for byte. Captured
# from this file's parity failure (previous pin 92ac778a...).
# CSV composer failure-route guidance: its source hash moves in fifteen audit
# material strings and in the reopen-resume full-history projection. The
# production harness reproduced the old pin with the old source hash and the
# new pin with the new source hash.
# CSV interpretation-review guidance: the same fifteen strings and the
# reopen-resume projection move again with the new source hash. Captured
# from this file's parity failure (previous pin ee38d6a7...).
# Composer hints as owned types (0.8.21): the CSV source hash moves in the
# same fifteen strings and the value_transform hash in three; the
# reopen-resume projection (271723c6... -> e6aa920f...) was measured by the
# production harness first, then this pin was captured from this file's
# parity failure on that manifest (previous pin c6db9aca...).
# 0.8.21 records audit-export-v4 and default_limiter_wait_seconds=null.
# Restoring v3 and omitting that field reproduces all fourteen prior exact
# settings hashes and the checkpoint history (e6aa920f... -> c3b61d32...).
# All fifteen frozen runtime projections match their original bytes.
# Typed composer hints changed six plugin source hashes across 39 node
# records. The production harness measured the new reopen-resume history
# (c3b61d32... -> ff0747a9...). Restoring those source hashes reproduces
# the previous history and every exact run projection.
# The CSV source digest appears in 15 node records and in the full history
# of checkpoint-deterministic-resume. The recorded transform reason changes
# four terminal error hashes. Restoring those four yields the prior registry.
# Resume keeps each output's configured mode (0.8.21): the JSON sink source
# digest moves in 15 node records and in the reopen-resume full-history
# projection (fbe295fc... -> 2d9412da...). Captured from this file's parity
# failure (previous pin ef409ba0...).
# One stream per output (2026-12-23): 14 stream records lose their role and are
# keyed "|stream", and the JSON sink source digest moves in its node records.
# The full history of the reopen-resume case (2d9412da... -> e354cd08...) was
# compared record by record with the previous tree: those are its only
# differences. Previous registry pin 0e65357a...
# The json_explode source digest appears once, in json-explode-parent-child.
# The JSON sink source digest moves again (2026-12-24): an output that gives no
# answer is asked again. It is the only difference in the full history of the
# reopen-resume case (e354cd08... -> c40ca56f...). Previous registry pin 1d7fea41...
# JSON source hint names snapshot_for_resume: its source digest moves in the one
# node record of json-explode-parent-child. Putting the old digest back
# reproduces the previous pin (00a50bb6...).
# Sinks declare their write target: the JSON sink source digest moves in the
# same node records and in the reopen-resume full-history projection
# (c40ca56f... -> 65776884..., measured by the production harness). Putting
# both back reproduces the previous pin (010f7661...).
# Sinks work out that target when the graph asks for it: the JSON sink source
# digest moves in the same node records and in the reopen-resume full-history
# projection (65776884... -> 94c5f274..., measured by the production harness).
# Nothing else in the registry changes. Previous registry pin 8bf279f3...
# Sources reject a row without a guaranteed field: the CSV source digest moves
# in fifteen node records, the JSON source digest in one, and both in the
# reopen-resume full history (94c5f274... -> 966d2c1e..., measured by the
# production harness). Nothing else in the registry changes. Previous registry
# pin 081ac647...
# The header of the JSON sink says what happens to a row of a wrong type: its
# digest moves in its node records and in the reopen-resume full history
# (966d2c1e... -> 7d9f0d6c..., measured by the production harness; with the
# former sink source the former digest holds). Nothing else in the registry
# changes. Previous registry pin a46248f2...
# Every gate names its on_error: 27 cases gain "on_error":"discard" in the
# recorded gate settings. The gate node keys, the settings digest of the run and
# the projection digests derived from them move; with those mapped back, every
# case equals its previous run. Previous registry pin 696da74e...
# The CSV source loses one row to a bad byte, not the file: its digest moves in
# fifteen node records and in the reopen-resume full history (7d9f0d6c... ->
# 1aa8f764..., measured by the production harness). With the former digest put
# back, the manifest differs in that history pin only. Previous registry pin
# 083880a0...
# The CSV and JSON sources say where they stopped reading: the CSV digest moves
# in fifteen node records, the JSON digest in one, and both in the reopen-resume
# full history (1aa8f764... -> f3067668..., measured by the production harness;
# with both former digests put back the former history holds). Nothing else in
# the registry changes. Previous registry pin fee1f86b...
# An output records the kind of its refusal: "output_rejected" joins the three
# failed states of the case whose one terminal fails. Four plugin digests move
# (JSON output, passthrough, value_transform, json_explode), and with them the
# reopen-resume full history (500cae10... -> 4d20c7a8..., measured by the
# production harness; with the four former digests put back the former history
# holds). Previous registry pin 7af53403...
# The repairs of the CSV and JSON sources and outputs move plugin digests only.
# With every plugin digest as before put back, the former reopen-resume history
# holds (4d20c7a8... -> 796537cf..., measured by the production harness).
# Previous registry pin 30e631c0...
# The JSON source of both halves of round 2 is one file again: its digest moves in
# one node record. Previous registry pins e0f57df2... and ead3205d...
# The JSON output refuses one row whose fields need the same key: its plugin
# digest moves in seventeen places, and with it the reopen-resume full history
# (bddb92f6... -> a8f8d27a..., measured by the production harness; with the former
# digest put back the former history holds). Previous registry pin 788700b5...
# The default call rate is 200 a minute: fourteen settings digests move, and with
# them the reopen-resume full history (a8f8d27a... -> 41447968..., measured by the
# production harness; with a default of 60 put back every former value holds).
# Previous registry pin 935370f7...
# The JSON source refuses repeated keys and the JSON output checks how a file
# ends: two plugin digests move, and with the output's the reopen-resume full
# history (41447968... -> b5415421..., measured by the production harness).
# Previous registry pin c29e26dd...
# The JSON output can be checked before a run starts: its plugin digest moves,
# and with it the reopen-resume full history (b5415421... -> 0ce64c06...,
# measured by the production harness; with the former digest the former value holds).
# Previous registry pin 5b89a677...
# Audit exports have format audit-export-v5, the default a run records in its settings: fourteen
# settings digests move, and with them the reopen-resume full history (0ce64c06... -> 6931271d...,
# measured by the production harness; with audit-export-v4 put back every former value holds).
# Previous registry pin 0b69c727...
EXPECTED_CASE_REGISTRY_SHA256 = "8279cdbf19768843d35f874f771b00ff54eb59f11ba99e85d4b8ab0a3fda51ff"
B2_COALESCE_POSITIVE_CASE_IDS = (
    "require-all-union",
    "require-all-nested",
    "require-all-select",
    "first-union",
    "first-nested",
    "first-select",
    "quorum-union-lost-c",
    "quorum-nested-lost-c",
    "quorum-select-lost-c",
    "best-effort-union-lost-c",
    "best-effort-nested-lost-c",
    "best-effort-select-lost-c",
)
B2_COALESCE_NEGATIVE_CASE_IDS = (
    "require-all-lost-c",
    "quorum-impossible-lost-c",
    "best-effort-all-lost",
    "first-all-lost",
    "union-collision-last-wins",
    "union-collision-first-wins",
    "union-collision-fail",
)
B2_COALESCE_CASE_IDS = B2_COALESCE_POSITIVE_CASE_IDS + B2_COALESCE_NEGATIVE_CASE_IDS
B2_COALESCE_REGISTERED_CASE_IDS = (
    *B2_COALESCE_POSITIVE_CASE_IDS[:2],
    "require-all-nested-reopen-after-coalesce",
    *B2_COALESCE_POSITIVE_CASE_IDS[2:],
    *B2_COALESCE_NEGATIVE_CASE_IDS,
)
EXPECTED_CASE_FIXTURE_SHA256 = {
    "linear:happy-path": "12adb2d878a143756243fb56138b50b1e86ab21c6b3f439c2c79dd037ddf96e4",
    "linear:reopen-after-source": "12adb2d878a143756243fb56138b50b1e86ab21c6b3f439c2c79dd037ddf96e4",
    "multiple-independent-sources:independent-roots": "10b5d812e415dddd67d088fc771da3d4623d75fc3d2e4041562a4e4ae02741c0",
    "multiple-independent-sources:independent-roots-reopen-resume": "10b5d812e415dddd67d088fc771da3d4623d75fc3d2e4041562a4e4ae02741c0",
    "multiple-independent-sources:two-source-parallel-regions": "604c414d337c612a1221cb06a044e46a107e40029172045adf472bad579ac303",
    "multi-source-queue-fan-in:queued-fan-in": "ccff919ce91062633679fcbe577194b4ce3c852a90c1f8f97622ac371b377c4e",
    "multi-source-queue-fan-in:queued-fan-in-reopen-resume": "ccff919ce91062633679fcbe577194b4ce3c852a90c1f8f97622ac371b377c4e",
    "conditional-routing:two-way-gate": "45a9f8760b4ff8742e07ed44f7b2ae77cb78225974742182c35b9a3ed01ad057",
    "conditional-routing:route-reopen-resume": "45a9f8760b4ff8742e07ed44f7b2ae77cb78225974742182c35b9a3ed01ad057",
    "conditional-routing:route-reopen-resume-second-sink": "45a9f8760b4ff8742e07ed44f7b2ae77cb78225974742182c35b9a3ed01ad057",
    "conditional-routing:error-route-and-discard": "29e5356bb94aabf45c5136b1f8085d40078ec28a283e742ff712802c6b97aef5",
    "fork-multiple-terminals-partial-failure:one-terminal-fails": "99ce3c55facdf10cb8cb642133bd44deaf71e1313cffcf8b760fd83c86b812b1",
    "fork-multiple-terminals-partial-failure:reopen-after-partial-terminal": "99ce3c55facdf10cb8cb642133bd44deaf71e1313cffcf8b760fd83c86b812b1",
    "fork-coalesce-policies:require-all-union": "9a2c3a8fbb3cb8eb425e5bc64f75eccf2cf75cbebf2c9e0a98156049cbe57c41",
    "fork-coalesce-policies:require-all-nested": "56be93ab1c6bf4e1d23300d432dd96b67baddba78a06203cbe31d09dcc57d6a4",
    "fork-coalesce-policies:require-all-nested-reopen-after-coalesce": "56be93ab1c6bf4e1d23300d432dd96b67baddba78a06203cbe31d09dcc57d6a4",
    "fork-coalesce-policies:require-all-select": "e2fa85a9cfa7b6d75f3c907bce0f80c2d142852869e56d90bd8416ab7b532d40",
    "fork-coalesce-policies:first-union": "f7fcfc363b73e15f3e4620deb14be05febb878c03fd2bf45b4300985964e9aad",
    "fork-coalesce-policies:first-nested": "5016b228065f4bedf7886c63981ad740f70d9aac2efdf0e7792d11f3ca9e09fc",
    "fork-coalesce-policies:first-select": "e3b228c9f18bf0b1d0b987c32a146b10649a43191f8c61f59cd3368105b479a4",
    "fork-coalesce-policies:quorum-union-lost-c": "60c25eaec6e58223fda9d1583c7a7f8ff4bda6766897e86af304a2611c89f1ce",
    "fork-coalesce-policies:quorum-nested-lost-c": "68f6c476632629d25f3a1a1f9dd83a2ed429ff67275a51a7a6781c100498b127",
    "fork-coalesce-policies:quorum-select-lost-c": "054bf71508c5dcbd53df3b5b54d9f15eda3d68ae28e0f6c2a3e9e394775a6407",
    "fork-coalesce-policies:best-effort-union-lost-c": "1f7a4ed54ca175c127458d7e6d02944b3583ff65946a19c10d182e97c015c283",
    "fork-coalesce-policies:best-effort-nested-lost-c": "d282a7c9bf45972a3cf018833d690f0d40fcd250b87567cd1dc636f6d3f5a81e",
    "fork-coalesce-policies:best-effort-select-lost-c": "ba81fa35336b713aa138c2a66b395de15a3c37ffcdc0e7f9d54cdc0193147692",
    "fork-coalesce-policies:require-all-lost-c": "c11ae7f3713cde4bac3f2a7d1ef697aaa0f01335c2f26277bc3e43f043468f4b",
    "fork-coalesce-policies:quorum-impossible-lost-c": "263fd95086d0868f66f27f32c48db66a9ccdfd3130c5434abd2459d44a447ee5",
    "fork-coalesce-policies:best-effort-all-lost": "e9b505e383140508ea2bfcdd7766d14e297af2fa2ad942b3cc1f94960f50b28f",
    "fork-coalesce-policies:first-all-lost": "206b0edbc127e9cf2ae00078e1114a3dbf921c55c9c4bda369cbd4a817f191ce",
    "fork-coalesce-policies:union-collision-last-wins": "eab66a9736c2c528a6a7970eb20495a437dd87c0f521bc7c01781460733ad7d3",
    "fork-coalesce-policies:union-collision-first-wins": "43b0773581a770edd999c5401669a4d6702aaf494a890ddd61f34854f7a071a0",
    "fork-coalesce-policies:union-collision-fail": "cacef8263fedc9af8dd05cbbfe00088c35ee8a1cd31df8bf791b3a6fc357f1f5",
    "sequential-nested-fork-coalesce:two-sequential-require-all": "cbd4b90f9ddc437c580c3b8c82e7cd6979518b30ab8d7739ce60fccfd87d11c3",
    "sequential-nested-fork-coalesce:reopen-terminal-publication": "cbd4b90f9ddc437c580c3b8c82e7cd6979518b30ab8d7739ce60fccfd87d11c3",
    "parallel-coalesces:two-parallel-require-all": "e9c7e997bd4fca45833213a45da6e0a42876d4eeb87f619780a205b67d3e7edb",
    "parallel-coalesces:resume-after-left-finalize": "e9c7e997bd4fca45833213a45da6e0a42876d4eeb87f619780a205b67d3e7edb",
    "aggregation-immutable-batch:eof-immutable-membership": "0a6a82b9fbe15356ccf0437bf34b72e3324b6884b8990752c05943e0179fb9cb",
    "aggregation-immutable-batch:resume-after-eof-flush-fault": "c72db99d6e9394db19beaa46770fbdd67ef86ae5b0364bf83094b01bd33945d8",
    "row-expansion-parent-child-recovery:json-explode-parent-child": "bf40f9a9fd913518566c36bd27a0530d6edaed40dde67b69642eabacc48716ed",
    "row-expansion-parent-child-recovery:resume-after-child-enqueue": "ebd85363be5af5e19acaa2af087ef5dddc10693fe7ac0674ff960d2d4f94a8e6",
    "row-union-interleave:two-variant-ab": "5761adea6a98cdb9f2e2e36656967c51ccc6a3ab6c7c2fb06bc7d905c2ac7721",
    "row-union-interleave:two-variant-ab-reopen-resume": "5761adea6a98cdb9f2e2e36656967c51ccc6a3ab6c7c2fb06bc7d905c2ac7721",
    "retry-quarantine-discard-routed-errors:retry-then-success": "add6f84b856bf06915c6275a005bfb4aef5ad50068f7c93038b6b7d99970ab90",
    "retry-quarantine-discard-routed-errors:source-quarantine-routed": "286d04abef045d70a846b65bfc348792ff6242aff237451f30050565d8e5e639",
    "retry-quarantine-discard-routed-errors:transform-discard": "fb4d0c91d4612e6dcb0d9903f097db8b3e50310386811ddaee15d1749de23948",
    "retry-quarantine-discard-routed-errors:transform-error-route": "af098c4a7b20248ec0cab2e77fd7b0a7f7afba6c20e71f1e2e2780b129edbfec",
    "retry-quarantine-discard-routed-errors:retry-success-reopen-resume": "add6f84b856bf06915c6275a005bfb4aef5ad50068f7c93038b6b7d99970ab90",
    "sink-write-pending-redrive:write-once": "e8344036a8baf85bba035264683e47f3502d17336db55bef5174c87d468577de",
    "sink-write-pending-redrive:pending-redrive-reopen": "e8344036a8baf85bba035264683e47f3502d17336db55bef5174c87d468577de",
    "checkpoint-deterministic-resume:reopen-resume": "ce62216ce20210600f1a9c20e362aaf299c7538e6c4d3bd0e97627563dc813e6",
}

EXPECTED_HARNESS_EVIDENCE = (
    (
        "harness-linear-happy-path",
        "linear:happy-path",
        ("config", "build", "runtime", "audit"),
    ),
    (
        "harness-linear-reopen-after-source",
        "linear:reopen-after-source",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-checkpoint-deterministic-resume-reopen-resume",
        "checkpoint-deterministic-resume:reopen-resume",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-multiple-independent-sources-independent-roots",
        "multiple-independent-sources:independent-roots",
        ("config", "build", "runtime", "audit"),
    ),
    (
        "harness-multiple-independent-sources-independent-roots-reopen-resume",
        "multiple-independent-sources:independent-roots-reopen-resume",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-multiple-independent-sources-two-source-parallel-regions",
        "multiple-independent-sources:two-source-parallel-regions",
        ("config", "build", "runtime"),
    ),
    (
        "harness-multi-source-queue-fan-in-queued-fan-in",
        "multi-source-queue-fan-in:queued-fan-in",
        ("config", "build", "runtime", "audit"),
    ),
    (
        "harness-multi-source-queue-fan-in-queued-fan-in-reopen-resume",
        "multi-source-queue-fan-in:queued-fan-in-reopen-resume",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-conditional-routing-two-way-gate",
        "conditional-routing:two-way-gate",
        ("config", "build", "runtime", "audit"),
    ),
    (
        "harness-conditional-routing-error-route-and-discard",
        "conditional-routing:error-route-and-discard",
        ("config", "build", "runtime", "audit"),
    ),
    (
        "harness-conditional-routing-route-reopen-resume",
        "conditional-routing:route-reopen-resume",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-conditional-routing-route-reopen-resume-second-sink",
        "conditional-routing:route-reopen-resume-second-sink",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-fork-multiple-terminals-partial-failure-one-terminal-fails",
        "fork-multiple-terminals-partial-failure:one-terminal-fails",
        ("config", "build", "runtime", "audit"),
    ),
    (
        "harness-fork-multiple-terminals-partial-failure-reopen-after-partial-terminal",
        "fork-multiple-terminals-partial-failure:reopen-after-partial-terminal",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    *(
        (
            f"harness-fork-coalesce-policies-{case_id}",
            f"fork-coalesce-policies:{case_id}",
            (
                ("config", "build", "runtime", "audit", "recovery")
                if case_id == "require-all-nested-reopen-after-coalesce"
                else (("config", "build", "runtime", "audit") if case_id == "union-collision-fail" else ("config", "build", "runtime"))
            ),
        )
        for case_id in B2_COALESCE_REGISTERED_CASE_IDS
    ),
    (
        "harness-sequential-nested-fork-coalesce-two-sequential-require-all",
        "sequential-nested-fork-coalesce:two-sequential-require-all",
        ("config", "build", "runtime"),
    ),
    (
        "harness-sequential-nested-fork-coalesce-reopen-terminal-publication",
        "sequential-nested-fork-coalesce:reopen-terminal-publication",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-parallel-coalesces-two-parallel-require-all",
        "parallel-coalesces:two-parallel-require-all",
        ("config", "build", "runtime"),
    ),
    (
        "harness-parallel-coalesces-resume-after-left-finalize",
        "parallel-coalesces:resume-after-left-finalize",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-aggregation-immutable-batch-eof-immutable-membership",
        "aggregation-immutable-batch:eof-immutable-membership",
        ("config", "build", "runtime", "audit"),
    ),
    (
        "harness-aggregation-immutable-batch-resume-after-eof-flush-fault",
        "aggregation-immutable-batch:resume-after-eof-flush-fault",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-row-expansion-parent-child-recovery-json-explode-parent-child",
        "row-expansion-parent-child-recovery:json-explode-parent-child",
        ("config", "build", "runtime", "audit"),
    ),
    (
        "harness-row-expansion-parent-child-recovery-resume-after-child-enqueue",
        "row-expansion-parent-child-recovery:resume-after-child-enqueue",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-row-union-interleave-two-variant-ab",
        "row-union-interleave:two-variant-ab",
        ("config", "build", "runtime"),
    ),
    (
        "harness-row-union-interleave-two-variant-ab-reopen-resume",
        "row-union-interleave:two-variant-ab-reopen-resume",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    *(
        (
            f"harness-retry-quarantine-discard-routed-errors-{case_id}",
            f"retry-quarantine-discard-routed-errors:{case_id}",
            ("config", "build", "runtime", "audit"),
        )
        for case_id in ("retry-then-success", "source-quarantine-routed", "transform-discard", "transform-error-route")
    ),
    (
        "harness-retry-quarantine-discard-routed-errors-retry-success-reopen-resume",
        "retry-quarantine-discard-routed-errors:retry-success-reopen-resume",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
    (
        "harness-sink-write-pending-redrive-write-once",
        "sink-write-pending-redrive:write-once",
        ("config", "build", "runtime", "audit"),
    ),
    (
        "harness-sink-write-pending-redrive-pending-redrive-reopen",
        "sink-write-pending-redrive:pending-redrive-reopen",
        ("config", "build", "runtime", "audit", "recovery"),
    ),
)

EXPECTED_INPUT_CSV = b"id,value\n1,10\n2,20\n3,30\n"
EXPECTED_ORDERS_CSV = b"id,value\n1,10\n2,20\n3,30\n"
EXPECTED_REFUNDS_CSV = b"id,value\n101,-5\n102,-10\n103,-15\n"
EXPECTED_SEQUENTIAL_COALESCE_YAML = b"""sources:
  primary:
    plugin: csv
    on_success: first_fork_input
    options:
      path: ${input_primary}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
concurrency:
  max_workers: 1
gates:
  - name: first_fork
    input: first_fork_input
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": output}
    fork_to: [branch_a1, branch_a2]
  - name: second_fork
    input: merge_a
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": output}
    fork_to: [branch_b1, branch_b2]
coalesce:
  - name: merge_a
    branches: {branch_a1: branch_a1, branch_a2: branch_a2}
    policy: require_all
    merge: nested
  - name: merge_b
    branches: {branch_b1: branch_b1, branch_b2: branch_b2}
    policy: require_all
    merge: nested
    on_success: output
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_output}
      format: jsonl
      schema: {mode: observed}
"""
EXPECTED_PARALLEL_COALESCE_YAML = b"""sources:
  primary:
    plugin: csv
    on_success: fork_input
    options:
      path: ${input_primary}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
concurrency:
  max_workers: 1
gates:
  - name: outer_fork
    input: fork_input
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": fork}
    fork_to: [left_path, right_path]
  - name: left_fork
    input: left_path
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": fork}
    fork_to: [left_a, left_b]
  - name: right_fork
    input: right_path
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": fork}
    fork_to: [right_a, right_b]
coalesce:
  - name: merge_left
    branches: {left_a: left_a, left_b: left_b}
    policy: require_all
    merge: nested
    on_success: left
  - name: merge_right
    branches: {right_a: right_a, right_b: right_b}
    policy: require_all
    merge: nested
    on_success: right
sinks:
  left:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_left}
      format: jsonl
      schema: {mode: observed}
  right:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_right}
      format: jsonl
      schema: {mode: observed}
"""

DAG_HUB_PATH = REPOSITORY_ROOT / "docs/architecture/dag/README.md"
CORPUS_README_PATH = REPOSITORY_ROOT / "docs/architecture/dag/scenario-corpus/README.md"
ASSESSMENT_FRAMEWORK_PATH = REPOSITORY_ROOT / "docs/architecture/dag/assessment-framework.md"
COMPLETENESS_CRITERIA_PATH = REPOSITORY_ROOT / "docs/architecture/dag/completeness-criteria.md"
DOCS_INDEX_PATH = REPOSITORY_ROOT / "docs/README.md"
LIVE_DAG_DOCUMENTS = (
    DAG_HUB_PATH,
    CORPUS_README_PATH,
    ASSESSMENT_FRAMEWORK_PATH,
    COMPLETENESS_CRITERIA_PATH,
    DOCS_INDEX_PATH,
)
EXPECTED_HAPPY_PATH_YAML = b"""sources:
  primary:
    plugin: csv
    on_success: inbound
    options:
      path: ${input_primary}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
queues: {inbound: {}}
transforms:
  - name: pass_rows
    plugin: passthrough
    input: inbound
    on_success: output
    on_error: discard
    options: {schema: {mode: observed}}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_output}
      format: jsonl
      schema: {mode: observed}
"""

EXPECTED_REOPEN_RESUME_YAML = b"""sources:
  primary:
    plugin: csv
    on_success: batch_in
    options:
      path: ${input_primary}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
aggregations:
  - name: eof_sum
    plugin: dag_corpus_fail_once_eof_batch
    input: batch_in
    on_success: output
    on_error: discard
    trigger: {count: 100}
    output_mode: transform
    options:
      schema: {mode: observed}
      fault_marker_path: ${fault_marker}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_output}
      format: jsonl
      schema: {mode: observed}
"""

EXPECTED_INDEPENDENT_ROOTS_YAML = b"""sources:
  orders:
    plugin: csv
    on_success: output
    options:
      path: ${input_orders}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
  refunds:
    plugin: csv
    on_success: output
    options:
      path: ${input_refunds}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_output}
      format: jsonl
      schema: {mode: observed}
"""

EXPECTED_QUEUED_FAN_IN_YAML = b"""sources:
  orders:
    plugin: csv
    on_success: inbound
    options:
      path: ${input_orders}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
  refunds:
    plugin: csv
    on_success: inbound
    options:
      path: ${input_refunds}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
queues: {inbound: {description: deterministic multi-source fan-in}}
transforms:
  - name: normalize_rows
    plugin: passthrough
    input: inbound
    on_success: output
    on_error: discard
    options: {schema: {mode: observed}}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_output}
      format: jsonl
      schema: {mode: observed}
"""

EXPECTED_TWO_WAY_GATE_YAML = b"""sources:
  primary:
    plugin: csv
    on_success: routing
    options:
      path: ${input_primary}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
gates:
  - name: route_by_value
    input: routing
    condition: "row['value'] >= 20"
    on_error: discard
    routes: {"true": accepted, "false": rejected}
sinks:
  accepted:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_accepted}
      format: jsonl
      schema: {mode: observed}
  rejected:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_rejected}
      format: jsonl
      schema: {mode: observed}
"""

EXPECTED_ERROR_ROUTE_AND_DISCARD_YAML = b"""sources:
  primary:
    plugin: csv
    on_success: routing
    options:
      path: ${input_primary}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
gates:
  - name: select_failure_policy
    input: routing
    condition: "row['value'] >= 20"
    on_error: discard
    routes: {"true": routed_error, "false": discard}
transforms:
  - name: fail_selected
    plugin: dag_corpus_always_error
    input: routed_error
    on_success: errors
    on_error: errors
    options:
      schema: {mode: observed}
sinks:
  errors:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_errors}
      format: jsonl
      schema: {mode: observed}
"""

EXPECTED_ONE_TERMINAL_FAILS_YAML = b"""sources:
  primary:
    plugin: csv
    on_success: fork_input
    options:
      path: ${input_primary}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
gates:
  - name: fork_terminals
    input: fork_input
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [failing, survivor]
sinks:
  failing:
    plugin: dag_corpus_always_fail_sink
    on_write_failure: discard
    options:
      path: ${output_failing}
      schema: {mode: observed}
  survivor:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_survivor}
      format: jsonl
      schema: {mode: observed}
"""


def _expected_coalesce_matrix_yaml(case_id: str) -> bytes:
    policy = next(
        value
        for prefix, value in (
            ("require-all-", "require_all"),
            ("first-", "first"),
            ("quorum-", "quorum"),
            ("best-effort-", "best_effort"),
        )
        if case_id.startswith(prefix)
    )
    merge = next(value for value in ("union", "nested", "select") if f"-{value}" in case_id)
    loses_path_c = case_id.endswith("-lost-c")
    policy_options = f"    policy: {policy}\n"
    if policy == "quorum":
        policy_options += "    quorum_count: 2\n"
    if policy == "best_effort":
        policy_options += "    timeout_seconds: 60\n"
    policy_options += f"    merge: {merge}\n"
    if merge == "select":
        policy_options += "    select_branch: path_a\n"

    template = """sources:
  primary:
    plugin: csv
    on_success: fork_input
    options:
      path: ${input_primary}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
gates:
  - name: fork_gate
    input: fork_input
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [path_a, path_c, path_b]
transforms:
  - name: mark_a
    plugin: value_transform
    input: path_a
    on_success: merge_a
    on_error: discard
    options:
      schema: {mode: observed}
      operations: [{target: branch_marker, expression: "'a'"}]
  - name: __PATH_C_NAME__
    plugin: __PATH_C_PLUGIN__
    input: path_c
    on_success: merge_c
    on_error: discard
    options:
      schema: {mode: observed}
__PATH_C_OPERATION__
  - name: mark_b
    plugin: value_transform
    input: path_b
    on_success: merge_b
    on_error: discard
    options:
      schema: {mode: observed}
      operations: [{target: branch_marker, expression: "'b'"}]
coalesce:
  - name: merge_paths
    branches: {path_a: merge_a, path_b: merge_b, path_c: merge_c}
__POLICY_OPTIONS__
    on_success: output
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_output}
      format: jsonl
      schema: {mode: observed}
"""
    return (
        template.replace("__PATH_C_NAME__", "lose_c" if loses_path_c else "mark_c")
        .replace("__PATH_C_PLUGIN__", "dag_corpus_branch_loss" if loses_path_c else "value_transform")
        .replace(
            "__PATH_C_OPERATION__\n",
            "" if loses_path_c else "      operations: [{target: branch_marker, expression: \"'c'\"}]\n",
        )
        .replace("__POLICY_OPTIONS__\n", policy_options)
        .encode()
    )


EXPECTED_COALESCE_MATRIX_YAMLS = {case_id: _expected_coalesce_matrix_yaml(case_id) for case_id in B2_COALESCE_POSITIVE_CASE_IDS}


def _expected_all_lost_coalesce_yaml(policy: str) -> bytes:
    policy_options = f"    policy: {policy}\n"
    if policy == "best_effort":
        policy_options += "    timeout_seconds: 60\n"
    policy_options += "    merge: nested\n"
    template = """sources:
  primary:
    plugin: csv
    on_success: fork_input
    options:
      path: ${input_primary}
      on_validation_failure: discard
      schema: {mode: fixed, fields: ["id: int", "value: int"]}
gates:
  - name: fork_gate
    input: fork_input
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [path_a, path_c, path_b]
transforms:
  - name: lose_a
    plugin: dag_corpus_always_error
    input: path_a
    on_success: merge_a
    on_error: discard
    options:
      schema: {mode: observed}
  - name: lose_c
    plugin: dag_corpus_always_error
    input: path_c
    on_success: merge_c
    on_error: discard
    options:
      schema: {mode: observed}
  - name: lose_b
    plugin: dag_corpus_always_error
    input: path_b
    on_success: merge_b
    on_error: discard
    options:
      schema: {mode: observed}
coalesce:
  - name: merge_paths
    branches: {path_a: merge_a, path_b: merge_b, path_c: merge_c}
__POLICY_OPTIONS__
    on_success: output
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: ${output_output}
      format: jsonl
      schema: {mode: observed}
"""
    return template.replace("__POLICY_OPTIONS__\n", policy_options).encode()


_EXPECTED_PARTIAL_LOSS_NESTED = _expected_coalesce_matrix_yaml("quorum-nested-lost-c")
_EXPECTED_COLLISION_UNION = _expected_coalesce_matrix_yaml("require-all-union")
EXPECTED_COALESCE_NEGATIVE_YAMLS = {
    "require-all-lost-c": _EXPECTED_PARTIAL_LOSS_NESTED.replace(
        b"    policy: quorum\n    quorum_count: 2\n",
        b"    policy: require_all\n",
    ),
    "quorum-impossible-lost-c": _EXPECTED_PARTIAL_LOSS_NESTED.replace(b"    quorum_count: 2\n", b"    quorum_count: 3\n"),
    "best-effort-all-lost": _expected_all_lost_coalesce_yaml("best_effort"),
    "first-all-lost": _expected_all_lost_coalesce_yaml("first"),
    "union-collision-last-wins": _EXPECTED_COLLISION_UNION.replace(
        b"    merge: union\n",
        b"    merge: union\n    union_collision_policy: last_wins\n",
    ),
    "union-collision-first-wins": _EXPECTED_COLLISION_UNION.replace(
        b"    merge: union\n",
        b"    merge: union\n    union_collision_policy: first_wins\n",
    ),
    # E7 (ruling 2026-09-27): the collision is DATA-DEPENDENT — an observed
    # source (nothing guaranteed) and a distinct marker per branch — so the
    # build cannot refuse it and every row's group routes union_field_collision.
    "union-collision-fail": _EXPECTED_COLLISION_UNION.replace(
        b"    merge: union\n",
        b"    merge: union\n    union_collision_policy: fail\n",
    )
    .replace(b'      schema: {mode: fixed, fields: ["id: int", "value: int"]}\n', b"      schema: {mode: observed}\n")
    .replace(b"target: branch_marker, expression: \"'a'\"", b"target: marker_a, expression: \"'a'\"")
    .replace(b"target: branch_marker, expression: \"'b'\"", b"target: marker_b, expression: \"'b'\"")
    .replace(b"target: branch_marker, expression: \"'c'\"", b"target: marker_c, expression: \"'c'\""),
}
EXPECTED_COALESCE_YAMLS = EXPECTED_COALESCE_MATRIX_YAMLS | EXPECTED_COALESCE_NEGATIVE_YAMLS


def _markdown_link_targets(path: Path) -> tuple[str, ...]:
    targets: list[str] = []
    # Textual is a runtime dependency and guarantees markdown-it-py. Parsing
    # CommonMark avoids silently missing reference links, images, or titles.
    for token in MarkdownIt("commonmark").parse(path.read_text(encoding="utf-8")):
        for child in token.children or ():
            attribute = "href" if child.type == "link_open" else "src" if child.type == "image" else None
            if attribute is not None:
                target = child.attrGet(attribute)
                if not isinstance(target, str):
                    raise AssertionError(f"CommonMark {child.type} token lacks a string {attribute}: {target!r}")
                targets.append(target)
    return tuple(targets)


def _repository_relative_link_targets(path: Path) -> tuple[str, ...]:
    relative_targets: list[str] = []
    for target in _markdown_link_targets(path):
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc or not parsed.path or parsed.path.startswith("/"):
            continue
        relative_targets.append(unquote(parsed.path))
    return tuple(relative_targets)


def _markdown_heading_fragments(path: Path) -> frozenset[str]:
    fragments: set[str] = set()
    occurrences: dict[str, int] = {}
    tokens = MarkdownIt("commonmark").parse(path.read_text(encoding="utf-8"))
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or index + 1 >= len(tokens):
            continue
        inline = tokens[index + 1]
        heading = "".join(child.content for child in inline.children or () if child.type in {"text", "code_inline"})
        normalized = "".join(character for character in heading.casefold() if character.isalnum() or character in " -_")
        base = "-".join(normalized.split())
        fragment = base
        while fragment in fragments:
            occurrence = occurrences.get(base, 0) + 1
            occurrences[base] = occurrence
            fragment = f"{base}-{occurrence}"
        fragments.add(fragment)
        occurrences.setdefault(fragment, 0)
    return frozenset(fragments)


def _missing_repository_relative_link_targets(path: Path) -> tuple[str, ...]:
    repository_root = REPOSITORY_ROOT.resolve()
    missing_targets: list[str] = []
    for target in _markdown_link_targets(path):
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc or parsed.path.startswith("/"):
            continue
        relative_path = unquote(parsed.path)
        resolved_target = (path.parent / relative_path).resolve() if relative_path else path.resolve()
        if not resolved_target.is_relative_to(repository_root) or not resolved_target.exists():
            missing_targets.append(relative_path)
            continue
        fragment = unquote(parsed.fragment)
        if fragment and resolved_target.suffix.casefold() == ".md" and fragment not in _markdown_heading_fragments(resolved_target):
            missing_targets.append(f"{relative_path}#{fragment}")
    return tuple(missing_targets)


@pytest.mark.parametrize(
    ("markdown", "expected_targets", "expected_relative_targets"),
    [
        ("[inline](relative.md#section)", ("relative.md#section",), ("relative.md",)),
        ("![image](images/diagram.png?raw=1)", ("images/diagram.png?raw=1",), ("images/diagram.png",)),
        ("[reference][ref]\n\n[ref]: reference.md 'title'", ("reference.md",), ("reference.md",)),
        ('[space](<dir/file name.md> "title")', ("dir/file%20name.md",), ("dir/file name.md",)),
        ("[external](https://example.test/docs)", ("https://example.test/docs",), ()),
        ("[anchor](#status-vocabulary)", ("#status-vocabulary",), ()),
        ("[root absolute](/docs/index.md)", ("/docs/index.md",), ()),
        ("[malformed](<unterminated.md)", (), ()),
    ],
    ids=("inline", "image-query", "reference", "angle-space-title", "external", "fragment", "absolute", "malformed"),
)
def test_markdown_link_target_parser_covers_supported_commonmark_forms(
    tmp_path: Path,
    markdown: str,
    expected_targets: tuple[str, ...],
    expected_relative_targets: tuple[str, ...],
) -> None:
    document = tmp_path / "document.md"
    document.write_text(markdown, encoding="utf-8")

    assert _markdown_link_targets(document) == expected_targets
    assert _repository_relative_link_targets(document) == expected_relative_targets


def test_existing_repository_relative_link_target_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository_root = tmp_path / "repository"
    document = repository_root / "docs/document.md"
    document.parent.mkdir(parents=True)
    (document.parent / "present.md").touch()
    document.write_text("[present](present.md)\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPOSITORY_ROOT", repository_root)

    assert _missing_repository_relative_link_targets(document) == ()


def test_missing_repository_relative_link_target_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository_root = tmp_path / "repository"
    document = repository_root / "docs/document.md"
    document.parent.mkdir(parents=True)
    document.write_text("[missing][target]\n\n[target]: missing.md\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPOSITORY_ROOT", repository_root)

    assert _missing_repository_relative_link_targets(document) == ("missing.md",)


def test_missing_repository_relative_markdown_fragment_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository_root = tmp_path / "repository"
    document = repository_root / "docs/document.md"
    document.parent.mkdir(parents=True)
    (document.parent / "present.md").write_text("# Present heading\n", encoding="utf-8")
    document.write_text("[missing heading](present.md#missing-heading)\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPOSITORY_ROOT", repository_root)

    assert _missing_repository_relative_link_targets(document) == ("present.md#missing-heading",)


def test_markdown_heading_fragments_allocate_interleaved_duplicate_collisions(tmp_path: Path) -> None:
    document = tmp_path / "document.md"
    document.write_text("# Foo\n\n# Foo\n\n# Foo-1\n\n# Foo\n\n# Foo-1\n", encoding="utf-8")

    assert _markdown_heading_fragments(document) == frozenset({"foo", "foo-1", "foo-1-1", "foo-2", "foo-1-2"})


def test_parent_traversal_to_existing_repository_target_is_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository_root = tmp_path / "repository"
    document = repository_root / "docs/nested/document.md"
    document.parent.mkdir(parents=True)
    (repository_root / "docs/present.md").touch()
    document.write_text("[present](../present.md)\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPOSITORY_ROOT", repository_root)

    assert _missing_repository_relative_link_targets(document) == ()


def test_parent_traversal_to_existing_target_outside_repository_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository_root = tmp_path / "repository"
    document = repository_root / "docs/document.md"
    document.parent.mkdir(parents=True)
    (tmp_path / "outside.md").touch()
    document.write_text("[outside](../../outside.md)\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPOSITORY_ROOT", repository_root)

    assert _missing_repository_relative_link_targets(document) == ("../../outside.md",)


def test_dag_hub_links_the_live_scenario_corpus_authorities() -> None:
    targets = _markdown_link_targets(DAG_HUB_PATH)
    content = DAG_HUB_PATH.read_text(encoding="utf-8")

    assert {
        "scenario-corpus/README.md",
        "scenario-corpus/v1/manifest.yaml",
        "../../../tests/unit/architecture/test_dag_scenario_corpus_contract.py",
    }.issubset(targets)
    assert "authoritative live" in content.lower()


def test_scenario_corpus_readme_links_manifest_and_criteria() -> None:
    targets = _markdown_link_targets(CORPUS_README_PATH)

    assert "v1/manifest.yaml" in targets
    assert "../completeness-criteria.md" in targets


@pytest.mark.parametrize("document", LIVE_DAG_DOCUMENTS)
def test_live_dag_documents_do_not_depend_on_dated_assessment_paths(document: Path) -> None:
    assert "assessments/2026-" not in document.read_text(encoding="utf-8")


def test_docs_index_links_the_live_dag_hub() -> None:
    assert "architecture/dag/README.md" in _markdown_link_targets(DOCS_INDEX_PATH)


@pytest.mark.parametrize("document", LIVE_DAG_DOCUMENTS)
def test_dag_corpus_document_repository_relative_links_resolve(document: Path) -> None:
    assert _missing_repository_relative_link_targets(document) == ()


def _reference(*, kind: EvidenceKind = "harness") -> EvidenceReference:
    return EvidenceReference(
        id="evidence-1",
        kind=kind,
        locator="tests/path.py::test_case",
        claim="Exercises the production path",
        stages=("runtime",),
    )


def _expectation() -> SummaryRunExpectation:
    return SummaryRunExpectation(
        kind="summary",
        status="completed",
        output_rows=1,
        required_audit_record_types=("run_started",),
    )


def _case() -> HarnessCaseSpec:
    return HarnessCaseSpec(
        id="happy-path",
        workflow="run",
        fixture="linear.yaml",
        input_fixtures={"primary": "linear.jsonl"},
        output_artifacts={"output": "output.jsonl"},
        expected=_expectation(),
    )


def test_recovery_workflow_requires_a_closed_recovery_kind() -> None:
    values = _case().model_dump(mode="json")
    values["workflow"] = "recovery"
    with pytest.raises(ValidationError, match="recovery workflow requires recovery_kind"):
        HarnessCaseSpec.model_validate(values)

    values["recovery_kind"] = "parallel_sink_finalization"
    assert HarnessCaseSpec.model_validate(values).recovery_kind == "parallel_sink_finalization"


def test_non_recovery_workflow_forbids_recovery_kind() -> None:
    values = _case().model_dump(mode="json")
    values["recovery_kind"] = "eof_aggregation"

    with pytest.raises(ValidationError, match="recovery_kind is valid only for the recovery workflow"):
        HarnessCaseSpec.model_validate(values)


def test_sink_boundary_recovery_requires_a_closed_production_fault_declaration() -> None:
    values = _case().model_dump(mode="json")
    values.update(
        workflow="recovery",
        recovery_kind="sink_boundary",
        recovery_fault={
            "kind": "sink_effect",
            "seam": "before_effect",
            "sink_name": "output",
            "occurrence": 1,
        },
    )

    case = HarnessCaseSpec.model_validate(values)

    assert case.recovery_fault is not None
    assert case.recovery_fault.model_dump(mode="json") == {
        "kind": "sink_effect",
        "seam": "before_effect",
        "sink_name": "output",
        "occurrence": 1,
    }
    assert get_args(corpus_schema.RecoveryFaultKind) == ("sink_effect",)
    assert get_args(corpus_schema.RecoveryFaultSeam) == ("before_effect",)

    missing = deepcopy(values)
    missing["recovery_fault"] = None
    with pytest.raises(ValidationError, match="sink-boundary recovery requires recovery_fault"):
        HarnessCaseSpec.model_validate(missing)

    wrong_workflow = deepcopy(values)
    wrong_workflow["recovery_kind"] = "pending_sink_redrive"
    with pytest.raises(ValidationError, match="recovery_fault is valid only for sink-boundary recovery"):
        HarnessCaseSpec.model_validate(wrong_workflow)

    for field, replacement in (
        ("kind", "checkpoint_eof"),
        ("seam", "eof_flush_before_transform_result"),
        ("occurrence", 2),
    ):
        invalid = deepcopy(values)
        cast(dict[str, object], invalid["recovery_fault"])[field] = replacement
        with pytest.raises(ValidationError):
            HarnessCaseSpec.model_validate(invalid)


def test_response_lost_oracle_rejects_jointly_corrupted_semantic_witness() -> None:
    corrupted_evidence = json.dumps(
        {"classification": "plausible_but_not_response_lost"},
        sort_keys=True,
        separators=(",", ":"),
    )
    corrupted_hash = hashlib.sha256(corrupted_evidence.encode()).hexdigest()
    request_hash = "1" * 64

    with pytest.raises(AssertionError, match="response-lost semantic evidence"):
        corpus_harness._validate_durable_sink_effect_attempt_call_material(
            effect_id="2" * 64,
            attempt={
                "_evidence_json": corrupted_evidence,
                "evidence_hash": corrupted_hash,
                "request_hash": request_hash,
                "state": "response_lost",
            },
            call={
                "error_json": corrupted_evidence,
                "request_hash": request_hash,
                "response_hash": None,
                "status": "error",
            },
        )


def test_generic_recovery_terminal_status_contract_accepts_completed_with_failures() -> None:
    corpus_harness._assert_expected_terminal_run_status(
        actual_status=RunStatus.COMPLETED_WITH_FAILURES,
        expected_status=RunStatus.COMPLETED_WITH_FAILURES,
    )

    with pytest.raises(AssertionError) as exc_info:
        corpus_harness._assert_expected_terminal_run_status(
            actual_status=RunStatus.COMPLETED,
            expected_status=RunStatus.COMPLETED_WITH_FAILURES,
        )
    assert str(exc_info.value) == (
        "DAG recovery corpus expected terminal run status 'completed_with_failures', but persisted <RunStatus.COMPLETED: 'completed'>"
    )


@pytest.mark.parametrize(
    ("mutation", "rejection_field"),
    (
        ("noncanonical-evidence", "response-lost semantic evidence"),
        ("call-status", "response-lost call.status"),
        ("response-hash", "response-lost call.response_hash"),
        ("error-json", "response-lost call.error_json"),
    ),
)
def test_response_lost_oracle_rejects_independent_material_drift(
    mutation: str,
    rejection_field: str,
) -> None:
    canonical_evidence = '{"classification":"response_lost"}'
    request_hash = "1" * 64
    attempt: dict[str, object] = {
        "_evidence_json": canonical_evidence,
        "evidence_hash": hashlib.sha256(canonical_evidence.encode()).hexdigest(),
        "request_hash": request_hash,
        "state": "response_lost",
    }
    call: dict[str, object] = {
        "error_json": canonical_evidence,
        "request_hash": request_hash,
        "response_hash": None,
        "status": "error",
    }
    if mutation == "noncanonical-evidence":
        noncanonical_evidence = '{ "classification": "response_lost" }'
        attempt["_evidence_json"] = noncanonical_evidence
        attempt["evidence_hash"] = hashlib.sha256(noncanonical_evidence.encode()).hexdigest()
        call["error_json"] = noncanonical_evidence
    elif mutation == "call-status":
        call["status"] = "success"
    elif mutation == "response-hash":
        call["response_hash"] = "3" * 64
    else:
        call["error_json"] = '{"classification":"different"}'

    with pytest.raises(AssertionError) as exc_info:
        corpus_harness._validate_durable_sink_effect_attempt_call_material(
            effect_id="2" * 64,
            attempt=attempt,
            call=call,
        )
    assert str(exc_info.value) == (
        f"DAG corpus durable sink_effect_attempt integrity: {rejection_field} differs from authoritative material"
    )


@pytest.mark.parametrize(
    ("location", "field", "value", "qualified_field"),
    (
        ("effect", "artifact_id", None, "effect.artifact_id"),
        ("effect", "effect_id", 17, "effect.effect_id"),
        ("effect", "sink_node_id", "", "effect.sink_node_id"),
        ("member", "effect_id", None, "member.effect_id"),
        ("member", "token_id", None, "member.token_id"),
        ("member", "row_id", None, "member.row_id"),
    ),
)
def test_sink_boundary_effect_projection_rejects_non_text_sql_identity(
    location: str,
    field: str,
    value: object,
    qualified_field: str,
) -> None:
    effects: list[dict[str, object]] = [
        {
            "effect_id": "effect-1",
            "sink_node_id": "sink-output",
            "artifact_id": "artifact-1",
            "state": "in_flight",
        }
    ]
    members: list[dict[str, object]] = [
        {
            "effect_id": "effect-1",
            "token_id": "token-1",
            "row_id": "row-1",
        }
    ]
    target = effects[0] if location == "effect" else members[0]
    target[field] = value

    with pytest.raises(AssertionError) as exc_info:
        corpus_harness._sink_boundary_effect_projection(
            tuple(effects),
            tuple(members),
            sink_names_by_node_id={"sink-output": "output"},
        )
    assert str(exc_info.value) == (f"sink-boundary recovery {qualified_field} must be non-empty SQL text, got {value!r}")


def _plural_binding_case_values() -> dict[str, object]:
    return {
        "id": "plural-bindings",
        "workflow": "build",
        "fixture": "multiple-independent-sources/independent-roots.yaml",
        "input_fixtures": {
            "orders": "multiple-independent-sources/orders.csv",
            "refunds": "multiple-independent-sources/refunds.csv",
        },
        "output_artifacts": {"output": "output.jsonl"},
        "expected": {
            "node_count": 3,
            "edge_count": 2,
            "node_type_counts": (
                {"node_type": "sink", "count": 1},
                {"node_type": "source", "count": 2},
            ),
            "edge_labels": ("on_success", "on_success"),
        },
    }


def test_plural_input_artifact_binding_is_sorted_immutable_and_exact() -> None:
    case = HarnessCaseSpec.model_validate(_plural_binding_case_values())

    assert tuple(case.input_fixtures.items()) == (
        ("orders", "multiple-independent-sources/orders.csv"),
        ("refunds", "multiple-independent-sources/refunds.csv"),
    )
    assert case.model_dump(mode="json")["input_fixtures"] == {
        "orders": "multiple-independent-sources/orders.csv",
        "refunds": "multiple-independent-sources/refunds.csv",
    }
    with pytest.raises(TypeError):
        case.input_fixtures["orders"] = "multiple-independent-sources/decoy.csv"  # type: ignore[index]


@pytest.mark.parametrize(
    ("input_fixtures", "message"),
    [
        ({}, "input_fixtures must not be empty"),
        (
            {
                "refunds": "multiple-independent-sources/refunds.csv",
                "orders": "multiple-independent-sources/orders.csv",
            },
            "input_fixtures must be sorted",
        ),
        (
            {
                "orders": "multiple-independent-sources/input.csv",
                "refunds": "multiple-independent-sources/input.csv",
            },
            "input_fixtures must use distinct fixture paths",
        ),
    ],
    ids=("empty", "unsorted", "duplicate-path"),
)
def test_plural_input_artifact_binding_rejects_inexact_mapping(
    input_fixtures: dict[str, str],
    message: str,
) -> None:
    values = _plural_binding_case_values()
    values["input_fixtures"] = input_fixtures

    with pytest.raises(ValidationError, match=message):
        HarnessCaseSpec.model_validate(values)


def test_per_sink_artifact_binding_is_sorted_immutable_and_exact() -> None:
    values = _plural_binding_case_values()
    values["output_artifacts"] = {"accepted": "accepted.jsonl", "rejected": "rejected.jsonl"}
    case = HarnessCaseSpec.model_validate(values)

    assert tuple(case.output_artifacts.items()) == (
        ("accepted", corpus_schema.OutputArtifactExpectation(filename="accepted.jsonl", presence="required")),
        ("rejected", corpus_schema.OutputArtifactExpectation(filename="rejected.jsonl", presence="required")),
    )
    assert case.model_dump(mode="json")["output_artifacts"] == {
        "accepted": {"filename": "accepted.jsonl", "presence": "required"},
        "rejected": {"filename": "rejected.jsonl", "presence": "required"},
    }
    with pytest.raises(TypeError):
        case.output_artifacts["accepted"] = "decoy.jsonl"  # type: ignore[index]


def test_per_sink_artifact_binding_normalizes_required_and_absent_expectations() -> None:
    values = _plural_binding_case_values()
    values["output_artifacts"] = {
        "absent": {"filename": "absent.jsonl", "presence": "absent"},
        "required": "required.jsonl",
    }

    case = HarnessCaseSpec.model_validate(values)

    assert case.output_artifacts["absent"].filename == "absent.jsonl"
    assert case.output_artifacts["absent"].presence == "absent"
    assert case.output_artifacts["required"].filename == "required.jsonl"
    assert case.output_artifacts["required"].presence == "required"
    assert case.model_dump(mode="json")["output_artifacts"] == {
        "absent": {"filename": "absent.jsonl", "presence": "absent"},
        "required": {"filename": "required.jsonl", "presence": "required"},
    }


@pytest.mark.parametrize(
    ("output_artifacts", "message"),
    [
        ({}, "output_artifacts must not be empty"),
        (
            {"rejected": "rejected.jsonl", "accepted": "accepted.jsonl"},
            "output_artifacts must be sorted",
        ),
        (
            {"accepted": "shared.jsonl", "rejected": "shared.jsonl"},
            "output_artifacts must use unique filenames",
        ),
        ({"output": "../output.jsonl"}, "safe relative leaf filename"),
        ({"output": "/tmp/output.jsonl"}, "safe relative leaf filename"),
        ({"output": "nested/output.jsonl"}, "safe relative leaf filename"),
    ],
    ids=("empty", "unsorted", "duplicate-filename", "traversal", "absolute", "nested"),
)
def test_per_sink_artifact_binding_rejects_inexact_mapping(
    output_artifacts: dict[str, str],
    message: str,
) -> None:
    values = _plural_binding_case_values()
    values["output_artifacts"] = output_artifacts

    with pytest.raises(ValidationError, match=message):
        HarnessCaseSpec.model_validate(values)


def _scenario(cell: EvidenceCell) -> ScenarioSpec:
    return ScenarioSpec(
        id="linear",
        ordinal=1,
        title="Linear source → transform → sink",
        cases=(_case(),),
        dimensions={"config": cell},
    )


def _manifest(*cells: EvidenceCell) -> ScenarioManifest:
    return ScenarioManifest(
        schema_version=2,
        criteria_ref="docs/reference/dag-completeness.md",
        evidence=(_reference(),),
        scenarios=tuple(_scenario(cell) for cell in cells),
    )


def _valid_runtime() -> RuntimeEvidence:
    return RuntimeEvidence(
        attempted=True,
        run_id="run-1",
        status="completed",
        rows_processed=1,
        rows_succeeded=1,
        rows_failed=0,
        output_rows=1,
    )


def _valid_audit() -> AuditEvidence:
    return AuditEvidence(
        attempted=True,
        total_records=1,
        record_counts=(AuditRecordCount(record_type="run_started", count=1),),
        source_operation_count=1,
    )


def _valid_recovery() -> RecoveryEvidence:
    return RecoveryEvidence(
        attempted=True,
        database_reopened=True,
        checkpoint_id="checkpoint-1",
        checkpoint_sequence=1,
        can_resume=True,
        source_replayed=False,
        checkpoint_removed=True,
    )


def _valid_sink_finalization_recovery() -> ParallelSinkFinalizationRecoveryEvidence:
    return ParallelSinkFinalizationRecoveryEvidence(
        fault_seam="after_finalize_before_response",
        fault_count=1,
        first_sink="left",
        second_sink="right",
        source_exhausted_before=True,
        completed_coalesces_before=2,
        first_sink_rows_before=3,
        first_effect_id_before="a" * 64,
        first_effect_id_after="a" * 64,
        first_artifact_id_before="b" * 64,
        first_artifact_id_after="b" * 64,
        first_attempt_ids_before=("attempt-a", "attempt-b", "attempt-c"),
        first_attempt_ids_after=("attempt-a", "attempt-b", "attempt-c"),
        first_effect_unchanged=True,
        first_artifact_unchanged=True,
        first_attempts_unchanged=True,
        first_sink_republished=False,
        second_effect_absent_before=True,
        second_artifact_absent_before=True,
        second_attempt_count_before=0,
        second_effect_id_after="c" * 64,
        second_artifact_id_after="d" * 64,
        second_attempt_ids_after=("attempt-d", "attempt-e", "attempt-f"),
        final_output_rows=6,
        durable_export_parity=True,
        held_barrier_proven=False,
    )


def _valid_pending_sink_redrive_recovery() -> PendingSinkRedriveRecoveryEvidence:
    return PendingSinkRedriveRecoveryEvidence(
        fault_seam="before_sink_effect_reservation",
        fault_count=1,
        source_exhausted_before=True,
        work_item_id_before="work-1",
        work_item_id_claimed="work-1",
        work_item_id_after="work-1",
        token_id_before="token-1",
        token_id_claimed="token-1",
        token_id_after="token-1",
        row_id_before="row-1",
        row_id_claimed="row-1",
        row_id_after="row-1",
        row_payload_hash_before="a" * 64,
        row_payload_hash_claimed="a" * 64,
        row_payload_hash_after="a" * 64,
        pending_sink_name_before="output",
        pending_sink_name_claimed="output",
        pending_sink_name_after="output",
        pending_outcome_before="success",
        pending_outcome_claimed="success",
        pending_outcome_after="success",
        pending_path_before="default_flow",
        pending_path_claimed="default_flow",
        pending_path_after="default_flow",
        pending_error_hash_before=None,
        pending_error_hash_claimed=None,
        pending_error_hash_after=None,
        pending_error_message_before=None,
        pending_error_message_claimed=None,
        pending_error_message_after=None,
        scheduler_attempt_before=1,
        scheduler_attempt_claimed=1,
        scheduler_attempt_after=1,
        lease_owner_before="worker-before",
        lease_cleared_before_reclaim=True,
        reclaimed_by_fresh_owner=True,
        reclaimed_lease_owner_after="worker-after",
        expired_lease_recovery_events=1,
        recover_event_work_item_id="work-1",
        recover_event_token_id="token-1",
        recover_event_from_status="leased",
        recover_event_to_status="pending_sink",
        recover_event_from_attempt=1,
        recover_event_to_attempt=1,
        recover_event_from_lease_owner="worker-before",
        recover_event_to_lease_owner=None,
        sink_effects_before=0,
        artifacts_before=0,
        sink_effects_after=1,
        sink_effect_members_after=1,
        sink_effect_attempts_after=3,
        artifacts_after=1,
        publications_after=1,
        effect_id_after="b" * 64,
        member_effect_id_after="b" * 64,
        attempt_effect_ids_after=("b" * 64,) * 3,
        artifact_id_after="c" * 64,
        artifact_effect_id_after="b" * 64,
        effect_attempt_ids_after=("attempt-a", "attempt-b", "attempt-c"),
        terminal_outcome="success",
        terminal_work_status="terminal",
        final_output_rows=1,
        durable_export_parity=True,
        provisional_until_deferred_platform_rebase=True,
    )


def _valid_sink_boundary_recovery() -> SinkBoundaryRecoveryEvidence:
    before_work = SinkBoundaryWorkProjection(
        work_item_id="work-1",
        token_id="token-1",
        row_id="row-1",
        row_payload_sha256="1" * 64,
        row_payload_state="live",
        row_payload_anchor_sha256=None,
        node_id="queue-1",
        attempt=1,
        status="pending_sink",
        pending_sink_name="output",
        pending_outcome="success",
        pending_path="default_flow",
        pending_error_hash=None,
        pending_error_message=None,
    )
    after_work = before_work.model_copy(
        update={
            "row_payload_sha256": "2" * 64,
            "row_payload_state": "purged",
            "row_payload_anchor_sha256": hashlib.sha256(before_work.token_id.encode()).hexdigest(),
            "status": "terminal",
        }
    )
    before_effect = SinkBoundaryEffectProjection(
        effect_id="4" * 64,
        sink_name="output",
        sink_node_id="sink-output",
        artifact_id="5" * 64,
        state="in_flight",
        member_token_ids=("token-1",),
        member_row_ids=("row-1",),
    )
    after_effect = before_effect.model_copy(update={"state": "finalized"})
    return SinkBoundaryRecoveryEvidence(
        fault={
            "kind": "sink_effect",
            "seam": "before_effect",
            "sink_name": "output",
            "occurrence": 1,
        },
        fault_count=1,
        initial_run_status="failed",
        source_names_exhausted_before=("primary",),
        checkpoint_topology_hash="6" * 64,
        fresh_topology_hash="6" * 64,
        lease_live_before_close=True,
        token_ids_before=("token-1",),
        token_ids_after=("token-1",),
        work_before=(before_work,),
        work_after=(after_work,),
        effects_before=(before_effect,),
        effects_after=(after_effect,),
        effect_count_before=1,
        effect_member_count_before=1,
        artifact_count_before=0,
        publication_count_before=0,
        effect_count_after=1,
        artifact_count_after=1,
        publication_count_after=1,
        resume_marker_count=1,
        resume_marker_event_type="leader_acquire",
        resume_marker_entry_point="resume",
        resume_marker_worker_id="resume-worker",
        resume_marker_leader_epoch=2,
        durable_identity_reused=True,
        durable_export_parity=True,
        provisional_until_deferred_platform_rebase=True,
    )


def _valid_aggregation_eof_recovery() -> AggregationEOFRecoveryEvidence:
    members = tuple({"ordinal": ordinal, "token_key": f"primary:{ordinal}#0"} for ordinal in range(3))
    return AggregationEOFRecoveryEvidence(
        fault_seam="eof_flush_before_transform_result",
        fault_count=1,
        source_exhausted_before=True,
        original_batch_id_before="batch-original",
        original_batch_id_after="batch-original",
        recovery_batch_id_after="batch-retry",
        member_token_ids_before=("token-0", "token-1", "token-2"),
        member_token_ids_after=("token-0", "token-1", "token-2"),
        original_batch_identity_preserved=True,
        member_identity_reused=True,
        membership_unchanged=True,
        result_token_absent_before=True,
        sink_effect_absent_before=True,
        final_batches=(
            {
                "key": "aggregation:eof_sum@stable|0",
                "aggregation_node_key": "aggregation:eof_sum@stable",
                "attempt": 0,
                "status": "failed",
                "trigger_type": "end_of_source",
                "trigger_reason": "source_exhausted",
                "members": members,
            },
            {
                "key": "aggregation:eof_sum@stable|1",
                "aggregation_node_key": "aggregation:eof_sum@stable",
                "attempt": 1,
                "status": "completed",
                "trigger_type": "end_of_source",
                "trigger_reason": "source_exhausted",
                "members": members,
            },
        ),
        final_output_rows=1,
        final_output_json='{"count":3,"value":60}',
        durable_export_parity=True,
        provisional_until_deferred_platform_rebase=True,
    )


def _valid_terminal_equivalence_projection() -> dict[str, object]:
    return {
        "rows": (
            {
                "key": "primary:0",
                "source_name": "primary",
                "source_row_index": 0,
                "ingest_sequence": 0,
                "source_data_hash": "a" * 64,
            },
        ),
        "tokens": (
            {
                "key": "primary:0#0",
                "row_key": "primary:0",
                "parent_set": (),
                "branch_name": None,
            },
        ),
        "terminal_node_states": (
            {
                "key": "primary:0#0|source:primary@stable|0",
                "token_key": "primary:0#0",
                "node_key": "source:primary@stable",
                "step_index": 0,
                "status": "completed",
                "context_after": None,
            },
        ),
        "routes": (),
        "terminal_dispositions": (
            {
                "key": "primary:0#0",
                "token_key": "primary:0#0",
                "outcome": "success",
                "path": "default_flow",
                "sink_name": "output",
                "error_hash": None,
            },
        ),
        "terminal_scheduler_work": (
            {
                "key": "primary:0#0|sink:output@stable",
                "token_key": "primary:0#0",
                "node_key": "sink:output@stable",
                "final_status": "terminal",
            },
        ),
        "sink_outputs": ({"sink_name": "output", "rows": ('{"count":3,"value":60}',)},),
        "rows_processed": 1,
        "rows_succeeded": 1,
        "rows_failed": 0,
        "output_rows": 1,
    }


def _valid_terminal_resume_idempotence() -> BaseModel:
    projection = _valid_terminal_equivalence_projection()
    return corpus_schema.TerminalResumeIdempotenceEvidence(
        fault_seam="eof_flush_before_transform_result",
        fault_count=1,
        source_exhausted_before=True,
        resumed_run_id="run-resumed",
        control_terminal_projection=projection,
        resumed_terminal_projection=projection,
        terminal_projection_equal=True,
        fresh_object_lifetimes=4,
        resumed_full_projection_sha256="b" * 64,
        second_resume_error_type="NonResumableRunError",
        second_resume_error_run_id="run-resumed",
        second_resume_error_reason="Run is terminal (status 'completed'); successful terminal runs are immutable",
        database_sha256_before="c" * 64,
        database_sha256_after="c" * 64,
        durable_records_sha256_before="d" * 64,
        durable_records_sha256_after="d" * 64,
        portable_export_sha256_before="e" * 64,
        portable_export_sha256_after="e" * 64,
        output_tree_sha256_before="f" * 64,
        output_tree_sha256_after="f" * 64,
        artifact_digests_before=({"path": "output.jsonl", "sha256": "1" * 64},),
        artifact_digests_after=({"path": "output.jsonl", "sha256": "1" * 64},),
        zero_mutation=True,
        provisional_until_deferred_platform_rebase=True,
    )


def _valid_expansion_child_enqueue_recovery() -> ExpansionChildEnqueueRecoveryEvidence:
    parent_token_ids = ("parent-0", "parent-1", "parent-2")
    child_token_ids = tuple(f"child-{ordinal}" for ordinal in range(6))
    parent_work_ids = ("parent-work-0", "parent-work-1", "parent-work-2")
    child_work_ids = tuple(f"child-work-{ordinal}" for ordinal in range(6))
    scheduler_work_ids = (*parent_work_ids, *child_work_ids)
    child_counts = (2, 1, 3)
    child_offset = 0
    expansions: list[dict[str, object]] = []
    for parent_ordinal, child_count in enumerate(child_counts):
        children = tuple(
            {"ordinal": child_ordinal, "token_key": f"primary:{parent_ordinal}#{child_ordinal + 1}"} for child_ordinal in range(child_count)
        )
        expansions.append(
            {
                "key": f"expand|primary:{parent_ordinal}#0",
                "parent_token_key": f"primary:{parent_ordinal}#0",
                "expected_child_count": child_count,
                "children": children,
            }
        )
        child_offset += child_count
    assert child_offset == len(child_token_ids)
    return ExpansionChildEnqueueRecoveryEvidence(
        fault_seam="after_source_exhausted_before_sink_flush",
        fault_count=1,
        source_exhausted_before=True,
        parent_token_ids_before=parent_token_ids,
        parent_token_ids_after=parent_token_ids,
        child_token_ids_before=child_token_ids,
        child_token_ids_after=child_token_ids,
        expand_group_ids_before=("group-0", "group-1", "group-2"),
        expand_group_ids_after=("group-0", "group-1", "group-2"),
        scheduler_work_ids_before=scheduler_work_ids,
        scheduler_work_ids_after=scheduler_work_ids,
        parent_scheduler_work_ids_before=parent_work_ids,
        parent_scheduler_work_ids_after=parent_work_ids,
        child_scheduler_work_ids_before=child_work_ids,
        child_scheduler_work_ids_after=child_work_ids,
        parent_identity_unchanged=True,
        child_identity_unchanged=True,
        group_identity_unchanged=True,
        scheduler_identity_unchanged=True,
        pending_children_before=6,
        sink_effect_absent_before=True,
        artifact_absent_before=True,
        final_expansions=tuple(expansions),
        final_output_rows=6,
        durable_export_parity=True,
        provisional_until_deferred_platform_rebase=True,
    )


def _exact_runtime_projection_values() -> dict[str, object]:
    return {
        "rows": (
            {
                "key": "primary:0",
                "source_name": "primary",
                "source_row_index": 0,
                "ingest_sequence": 0,
                "source_data_hash": "a" * 64,
            },
        ),
        "tokens": ({"key": "primary:0#0", "row_key": "primary:0", "parents": ()},),
        "node_states": (
            {
                "key": "primary:0#0|source:primary|0|0",
                "token_key": "primary:0#0",
                "node_key": "source:primary",
                "step_index": 0,
                "attempt": 0,
                "status": "completed",
            },
        ),
        "routes": (),
        "terminal_dispositions": (
            {
                "key": "primary:0#0",
                "token_key": "primary:0#0",
                "outcome": "success",
                "path": "default_flow",
                "sink_name": "output",
            },
        ),
        "scheduler_work": (
            {
                "key": "primary:0#0|queue:inbound|0",
                "token_key": "primary:0#0",
                "node_key": "queue:inbound",
                "transitions": ("enqueue:ready", "mark_terminal:terminal"),
                "final_status": "terminal",
            },
        ),
        "audit_records": (
            {
                "key": "run|run",
                "record_type": "run",
                "material": '{"status":"completed"}',
                "references": (),
            },
        ),
    }


def test_b3_batch_projection_requires_dense_immutable_member_ordinals() -> None:
    batch = corpus_schema.StableBatchProjection(
        key="aggregation:eof_sum@stable|0",
        aggregation_node_key="aggregation:eof_sum@stable",
        attempt=0,
        status="completed",
        trigger_type="end_of_source",
        trigger_reason="source_exhausted",
        members=(
            {"ordinal": 0, "token_key": "primary:0#0"},
            {"ordinal": 1, "token_key": "primary:1#0"},
            {"ordinal": 2, "token_key": "primary:2#0"},
        ),
    )

    assert tuple((member.ordinal, member.token_key) for member in batch.members) == (
        (0, "primary:0#0"),
        (1, "primary:1#0"),
        (2, "primary:2#0"),
    )
    with pytest.raises(ValidationError, match="batch member ordinals must be dense from zero"):
        corpus_schema.StableBatchProjection(
            key="aggregation:eof_sum@stable|0",
            aggregation_node_key="aggregation:eof_sum@stable",
            attempt=0,
            status="completed",
            trigger_type="end_of_source",
            trigger_reason="source_exhausted",
            members=(
                {"ordinal": 0, "token_key": "primary:0#0"},
                {"ordinal": 2, "token_key": "primary:1#0"},
            ),
        )


def test_b3_intermediate_outcome_projection_is_separate_from_terminal_disposition() -> None:
    outcome = corpus_schema.StableIntermediateOutcomeProjection(
        key="primary:0#0|buffered|00000000",
        token_key="primary:0#0",
        ordinal=0,
        path="buffered",
        batch_key="aggregation:eof_sum@stable|0",
    )

    assert outcome.path == "buffered"
    assert outcome.batch_key == "aggregation:eof_sum@stable|0"


def test_b3_expansion_projection_binds_dense_children_to_parent_and_expected_count() -> None:
    expansion = corpus_schema.StableExpansionProjection(
        key="expand|primary:0#0",
        parent_token_key="primary:0#0",
        expected_child_count=2,
        children=(
            {"ordinal": 0, "token_key": "primary:0#1"},
            {"ordinal": 1, "token_key": "primary:0#2"},
        ),
    )

    assert expansion.expected_child_count == len(expansion.children) == 2
    with pytest.raises(ValidationError, match="expansion children must exactly match expected_child_count"):
        expansion.model_copy(update={"expected_child_count": 3}, deep=True).__class__.model_validate(
            {**expansion.model_dump(mode="python"), "expected_child_count": 3}
        )


@pytest.mark.parametrize(
    ("model", "field"),
    (
        (corpus_schema.StableValidationErrorProjection, "row_data"),
        (corpus_schema.StableTransformErrorProjection, "error_details"),
    ),
)
def test_b3_error_projections_require_canonical_json(model: type[BaseModel], field: str) -> None:
    values: dict[str, object]
    if model is corpus_schema.StableValidationErrorProjection:
        values = {
            "key": "primary:0|source:primary@stable|0",
            "node_key": "source:primary@stable",
            "row_key": "primary:0",
            "row_hash": "a" * 64,
            "row_data": '{"id":"bad"}',
            "error": "Input should be a valid integer",
            "schema_mode": "fixed",
            "destination": "quarantine",
            "violation_type": "type_mismatch",
            "original_field_name": "id",
            "normalized_field_name": "id",
            "expected_type": "int",
            "actual_type": "str",
        }
    else:
        values = {
            "key": "primary:0#0|transform:fail@stable",
            "token_key": "primary:0#0",
            "transform_node_key": "transform:fail@stable",
            "row_hash": "b" * 64,
            "row_data": '{"id":1}',
            "error_details": '{"error":"boom","reason":"invalid_input"}',
            "destination": "discard",
        }
    parsed = model.model_validate(values)
    # Narrow to the concrete projection rather than resolving the field name
    # off the instance: both models are contract-owned, so the canonical-JSON
    # carrier is a real attribute on each (ADR-032).
    if isinstance(parsed, corpus_schema.StableValidationErrorProjection):
        canonical_json = parsed.row_data
    elif isinstance(parsed, corpus_schema.StableTransformErrorProjection):
        canonical_json = parsed.error_details
    else:
        raise AssertionError(f"unparametrised error projection model: {type(parsed).__name__}")
    assert canonical_json.startswith("{")
    values[field] = '{"z":1, "a":2}'
    with pytest.raises(ValidationError, match=f"{field} must use canonical JSON"):
        model.model_validate(values)


def test_b3_stable_projection_rejects_batch_and_expansion_cross_reference_drift() -> None:
    values = _exact_runtime_projection_values()
    values["batches"] = (
        {
            "key": "aggregation:eof_sum@stable|0",
            "aggregation_node_key": "aggregation:eof_sum@stable",
            "attempt": 0,
            "status": "completed",
            "trigger_type": "end_of_source",
            "trigger_reason": "source_exhausted",
            "members": ({"ordinal": 0, "token_key": "missing"},),
        },
    )

    with pytest.raises(ValidationError, match="batch members must reference projected tokens"):
        corpus_schema.StableRunProjection.model_validate(values)

    values = _exact_runtime_projection_values()
    values["intermediate_outcomes"] = (
        {
            "key": "primary:0#0|buffered|00000000",
            "token_key": "primary:0#0",
            "ordinal": 0,
            "path": "buffered",
            "batch_key": "aggregation:eof_sum@missing|0",
        },
    )

    with pytest.raises(ValidationError, match="intermediate outcomes must reference projected batches"):
        corpus_schema.StableRunProjection.model_validate(values)


def test_stable_projection_rejects_completed_batch_without_real_terminal_outcome() -> None:
    values = _exact_runtime_projection_values()
    values["terminal_dispositions"] = (
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "transient",
            "path": "batch_consumed",
            "sink_name": None,
        },
    )
    values["batches"] = (
        {
            "key": "aggregation:eof_sum@stable|0",
            "aggregation_node_key": "aggregation:eof_sum@stable",
            "attempt": 0,
            "status": "completed",
            "trigger_type": "end_of_source",
            "trigger_reason": "source_exhausted",
            "members": ({"ordinal": 0, "token_key": "primary:0#0"},),
        },
    )

    with pytest.raises(ValidationError, match="non-empty projection must contain a terminal success or failure outcome"):
        corpus_schema.StableRunProjection.model_validate(values)


def test_b3_scheduler_event_ordering_accepts_one_exact_reentered_status_chain() -> None:
    events: list[dict[str, Any]] = [
        {"event_type": "mark_pending_sink_terminal", "from_status": "leased", "to_status": "terminal"},
        {"event_type": "claim_pending_sink", "from_status": "pending_sink", "to_status": "leased"},
        {"event_type": "enqueue", "from_status": None, "to_status": "ready"},
        {"event_type": "mark_pending_sink", "from_status": "leased", "to_status": "pending_sink"},
        {"event_type": "claim_ready", "from_status": "ready", "to_status": "leased"},
    ]

    ordered = corpus_harness._ordered_scheduler_events(events, work_key="primary:0#2")

    assert tuple(event["event_type"] for event in ordered) == (
        "enqueue",
        "claim_ready",
        "mark_pending_sink",
        "claim_pending_sink",
        "mark_pending_sink_terminal",
    )


def test_b3_scheduler_event_ordering_rejects_two_complete_chains() -> None:
    events: list[dict[str, Any]] = [
        {"event_type": "enqueue", "from_status": None, "to_status": "ready"},
        {"event_type": "claim_ready:first", "from_status": "ready", "to_status": "leased"},
        {"event_type": "recover", "from_status": "leased", "to_status": "ready"},
        {"event_type": "claim_ready:second", "from_status": "ready", "to_status": "leased"},
        {"event_type": "terminal", "from_status": "leased", "to_status": "terminal"},
    ]

    with pytest.raises(AssertionError, match="exactly one complete transition chain"):
        corpus_harness._ordered_scheduler_events(events, work_key="ambiguous")


def test_b3_scheduler_event_ordering_rejects_an_unconsumed_stray_event() -> None:
    events: list[dict[str, Any]] = [
        {"event_type": "enqueue", "from_status": None, "to_status": "ready"},
        {"event_type": "terminal", "from_status": "ready", "to_status": "terminal"},
        {"event_type": "stray", "from_status": "blocked", "to_status": "terminal"},
    ]

    with pytest.raises(AssertionError, match="exactly one complete transition chain"):
        corpus_harness._ordered_scheduler_events(events, work_key="stray")


def test_b3_expansion_work_partition_rejects_swapped_parent_child_statuses() -> None:
    work_items = (
        ("work-parent", "parent", "pending_sink"),
        ("work-child", "child", "terminal"),
    )

    with pytest.raises(AssertionError, match="exact parent/child scheduler status partition"):
        corpus_harness._partition_expansion_work(
            work_items,
            parent_token_ids=("parent",),
            child_token_ids=("child",),
            parent_status="terminal",
            child_status="pending_sink",
        )


def test_b3_exact_counter_projection_counts_every_immutable_batch_member_row() -> None:
    values = _exact_run_expectation_values()
    values["rows_processed"] = 3
    projection = cast(dict[str, object], values["projection"])
    projection["rows"] = tuple(
        {
            "key": f"primary:{ordinal}",
            "source_name": "primary",
            "source_row_index": ordinal,
            "ingest_sequence": ordinal,
            "source_data_hash": chr(ord("a") + ordinal) * 64,
        }
        for ordinal in range(3)
    )
    projection["tokens"] = (
        {"key": "primary:0#0", "row_key": "primary:0", "parents": ()},
        {
            "key": "primary:0#1",
            "row_key": "primary:0",
            "parents": ({"ordinal": 0, "parent_key": "primary:0#0"},),
        },
        {"key": "primary:1#0", "row_key": "primary:1", "parents": ()},
        {"key": "primary:2#0", "row_key": "primary:2", "parents": ()},
    )
    projection["terminal_dispositions"] = (
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "transient",
            "path": "batch_consumed",
            "sink_name": None,
        },
        {
            "key": "primary:0#1",
            "token_key": "primary:0#1",
            "outcome": "success",
            "path": "default_flow",
            "sink_name": "output",
        },
        {
            "key": "primary:1#0",
            "token_key": "primary:1#0",
            "outcome": "transient",
            "path": "batch_consumed",
            "sink_name": None,
        },
        {
            "key": "primary:2#0",
            "token_key": "primary:2#0",
            "outcome": "transient",
            "path": "batch_consumed",
            "sink_name": None,
        },
    )
    projection["batches"] = (
        {
            "key": "aggregation:eof_sum@stable|0",
            "aggregation_node_key": "aggregation:eof_sum@stable",
            "attempt": 0,
            "status": "completed",
            "trigger_type": "end_of_source",
            "trigger_reason": "source_exhausted",
            "members": tuple({"ordinal": ordinal, "token_key": f"primary:{ordinal}#0"} for ordinal in range(3)),
        },
    )

    expectation = RunExpectation.model_validate(values)

    assert expectation.rows_processed == 3


def test_stable_token_projection_preserves_durable_parent_ordinal_sequence() -> None:
    token = corpus_schema.StableTokenProjection(
        key="primary:0#2",
        row_key="primary:0",
        parents=(
            {"ordinal": 1, "parent_key": "primary:0#1"},
            {"ordinal": 3, "parent_key": "primary:0#0"},
        ),
    )

    assert tuple((parent.ordinal, parent.parent_key) for parent in token.parents) == (
        (1, "primary:0#1"),
        (3, "primary:0#0"),
    )
    with pytest.raises(ValidationError, match="token parent keys must be unique"):
        corpus_schema.StableTokenProjection(
            key="primary:0#2",
            row_key="primary:0",
            parents=(
                {"ordinal": 0, "parent_key": "primary:0#0"},
                {"ordinal": 1, "parent_key": "primary:0#0"},
            ),
        )
    with pytest.raises(ValidationError, match="token parent ordinals must be unique"):
        corpus_schema.StableTokenProjection(
            key="primary:0#2",
            row_key="primary:0",
            parents=(
                {"ordinal": 1, "parent_key": "primary:0#0"},
                {"ordinal": 1, "parent_key": "primary:0#1"},
            ),
        )
    with pytest.raises(ValidationError, match="token parents must be sorted by durable ordinal"):
        corpus_schema.StableTokenProjection(
            key="primary:0#2",
            row_key="primary:0",
            parents=(
                {"ordinal": 3, "parent_key": "primary:0#0"},
                {"ordinal": 1, "parent_key": "primary:0#1"},
            ),
        )


def test_harness_preserves_sparse_durable_parent_ordinals_before_semantic_set_projection() -> None:
    token_keys = {"parent-a": "primary:0#1", "parent-b": "primary:0#0"}

    links = corpus_harness._ordered_parent_links(
        "merged-token",
        [(3, "parent-a"), (1, "parent-b")],
        token_keys,
    )

    assert tuple((link.ordinal, link.parent_key) for link in links) == (
        (1, "primary:0#0"),
        (3, "primary:0#1"),
    )
    assert tuple(sorted(link.parent_key for link in links)) == (
        "primary:0#0",
        "primary:0#1",
    )
    with pytest.raises(AssertionError, match="duplicate durable parent ordinals"):
        corpus_harness._ordered_parent_links(
            "merged-token",
            [(1, "parent-a"), (1, "parent-b")],
            token_keys,
        )


def test_harness_tokenizes_only_the_running_engine_plugin_version() -> None:
    assert corpus_harness.ENGINE_VERSION is landscape_registration.ENGINE_VERSION
    running = f"engine:{landscape_registration.ENGINE_VERSION}"

    assert corpus_harness._semantic_plugin_version(running) == "engine:$ENGINE_VERSION"
    for recorded in (
        f"{running}.1",
        f"{running} ",
        running.upper(),
        "engine:0.0.0-other",
        "engine:",
        "1.0.0",
        None,
    ):
        assert corpus_harness._semantic_plugin_version(recorded) == recorded


def test_semantic_runtime_token_projection_uses_an_explicit_parent_set() -> None:
    token = corpus_schema.SemanticTokenProjection(
        key="primary:0#2",
        row_key="primary:0",
        parent_set=("primary:0#0", "primary:0#1"),
    )

    assert token.parent_set == ("primary:0#0", "primary:0#1")
    with pytest.raises(ValidationError, match="semantic token parent_set must be unique and sorted"):
        corpus_schema.SemanticTokenProjection(
            key="primary:0#2",
            row_key="primary:0",
            parent_set=("primary:0#1", "primary:0#0"),
        )


def test_semantic_runtime_projection_rejects_unknown_disposition_token_with_closed_validation_error() -> None:
    values = _exact_runtime_projection_values()
    values.pop("audit_records")
    tokens = cast(tuple[dict[str, object], ...], values["tokens"])
    values["tokens"] = tuple(
        {
            "key": token["key"],
            "row_key": token["row_key"],
            "parent_set": tuple(parent["parent_key"] for parent in cast(tuple[dict[str, object], ...], token["parents"])),
        }
        for token in tokens
    )
    values["terminal_dispositions"] = (
        {
            "key": "missing",
            "token_key": "missing",
            "outcome": "success",
            "path": "default_flow",
            "sink_name": "output",
        },
    )

    with pytest.raises(ValidationError, match="semantic terminal dispositions must exactly cover tokens"):
        corpus_schema.SemanticRuntimeProjection.model_validate(values)


def test_semantic_runtime_projection_rejects_duplicate_dispositions_for_one_token() -> None:
    values = _exact_runtime_projection_values()
    values.pop("audit_records")
    tokens = cast(tuple[dict[str, object], ...], values["tokens"])
    values["tokens"] = tuple(
        {
            "key": token["key"],
            "row_key": token["row_key"],
            "parent_set": tuple(parent["parent_key"] for parent in cast(tuple[dict[str, object], ...], token["parents"])),
        }
        for token in tokens
    )
    values["terminal_dispositions"] = (
        {
            "key": "outcome-a",
            "token_key": "primary:0#0",
            "outcome": "success",
            "path": "default_flow",
            "sink_name": "output",
        },
        {
            "key": "outcome-b",
            "token_key": "primary:0#0",
            "outcome": "success",
            "path": "default_flow",
            "sink_name": "output",
        },
    )

    with pytest.raises(ValidationError, match="semantic terminal dispositions must exactly cover tokens one-to-one"):
        corpus_schema.SemanticRuntimeProjection.model_validate(values)


def _semantic_scenario_raw(raw: dict[str, object]) -> dict[str, object]:
    return next(scenario for scenario in _raw_scenarios(raw) if scenario["id"] == "sequential-nested-fork-coalesce")


@pytest.mark.parametrize("workflow", ("build", "recovery"))
def test_semantic_runtime_expectation_is_run_workflow_only(workflow: str) -> None:
    raw = valid_manifest_dict()
    scenario = _semantic_scenario_raw(raw)
    case = cast(list[dict[str, object]], scenario["cases"])[0]
    case["workflow"] = workflow

    with pytest.raises(ValidationError, match="semantic_runtime expectation is valid only for the run workflow"):
        corpus_schema.ScenarioManifest.model_validate(raw)


@pytest.mark.parametrize("dimension", ("audit", "recovery"))
def test_semantic_runtime_expectation_cannot_promote_audit_or_recovery_to_pass(dimension: str) -> None:
    raw = valid_manifest_dict()
    scenario = _semantic_scenario_raw(raw)
    dimensions = _raw_dimensions(scenario)
    dimensions[dimension] = {
        "status": "pass",
        "evidence": ["harness-sequential-nested-fork-coalesce-two-sequential-require-all"],
    }

    with pytest.raises(ValidationError, match=rf"semantic_runtime expectation cannot satisfy an? {dimension} pass"):
        corpus_schema.ScenarioManifest.model_validate(raw)


def test_semantic_runtime_case_does_not_block_separate_exact_audit_evidence() -> None:
    raw = valid_manifest_dict()
    scenario = _semantic_scenario_raw(raw)
    exact_case = deepcopy(cast(list[dict[str, object]], _raw_scenarios(raw)[0]["cases"])[0])
    exact_case["id"] = "exact-audit-control"
    cast(list[dict[str, object]], scenario["cases"]).append(exact_case)
    _raw_evidence(raw).append(
        {
            "id": "harness-sequential-exact-audit-control",
            "kind": "harness",
            "locator": "sequential-nested-fork-coalesce:exact-audit-control",
            "claim": "Separate exact case proves audit identity",
            "stages": ["config", "build", "runtime", "audit"],
        }
    )
    _raw_dimensions(scenario)["audit"] = {
        "status": "pass",
        "evidence": ["harness-sequential-exact-audit-control"],
    }

    manifest = corpus_schema.ScenarioManifest.model_validate(raw)

    assert manifest.scenarios[6].dimensions["audit"].status == "pass"


def test_semantic_runtime_harness_evidence_cannot_claim_audit_stage() -> None:
    raw = valid_manifest_dict()
    evidence = next(
        reference
        for reference in _raw_evidence(raw)
        if reference["locator"] == "sequential-nested-fork-coalesce:two-sequential-require-all"
    )
    evidence["stages"] = ["config", "build", "runtime", "audit"]

    with pytest.raises(ValidationError, match="semantic_runtime harness evidence cannot claim audit or recovery stages"):
        corpus_schema.ScenarioManifest.model_validate(raw)


def test_composed_coalesce_semantic_ledger_is_structured_and_identity_is_regression_guarded() -> None:
    manifest = load_manifest()
    semantic_cases = tuple(
        (scenario, case)
        for scenario, case in iter_harness_cases(manifest)
        if scenario.id in {"fork-coalesce-policies", "parallel-coalesces", "sequential-nested-fork-coalesce"}
        and isinstance(case.expected, corpus_schema.SemanticRunExpectation)
    )

    assert len(semantic_cases) == 20
    identity_regression = next(reference for reference in manifest.evidence if reference.id == "composed-coalesces-canonical-identity")
    assert (identity_regression.kind, identity_regression.locator, identity_regression.stages) == (
        "pytest",
        "tests/integration/core/dag/test_dag_scenario_production_path.py"
        "::test_b2_composed_coalesces_raw_identity_converges_across_equivalent_runs",
        ("audit",),
    )
    evidence_by_locator = {reference.locator: reference for reference in manifest.evidence}
    for scenario, case in semantic_cases:
        expected = case.expected
        assert isinstance(expected, corpus_schema.SemanticRunExpectation)
        assert len(expected.projection_sha256) == 64
        assert all(value > 0 for value in expected.projection_counts.model_dump().values())
        audit = scenario.dimensions["audit"]
        assert audit.status == "pass"
        assert audit.owner_issue is None
        assert identity_regression.id in audit.evidence
        assert evidence_by_locator[f"{scenario.id}:{case.id}"].stages == (
            "config",
            "build",
            "runtime",
        )


def _exact_run_expectation_values() -> dict[str, object]:
    return {
        "kind": "exact",
        "status": "completed",
        "sink_outputs": ({"sink_name": "output", "rows": ('{"id":1,"value":10}',)},),
        "rows_processed": 1,
        "rows_succeeded": 1,
        "rows_failed": 0,
        "projection": _exact_runtime_projection_values(),
        "audit_record_counts": ({"record_type": "run", "count": 1},),
        "source_operation_count": 1,
    }


def _exact_runtime_evidence_values(projection: dict[str, object]) -> dict[str, object]:
    return {
        "kind": "exact",
        "attempted": True,
        "run_id": "run-1",
        "status": "completed",
        "rows_processed": 1,
        "rows_succeeded": 1,
        "rows_failed": 0,
        "output_rows": 1,
        "sink_outputs": ({"sink_name": "output", "rows": ('{"id":1,"value":10}',)},),
        "durable_projection": projection,
    }


def _exact_audit_evidence_values(projection: dict[str, object]) -> dict[str, object]:
    return {
        "kind": "exact",
        "attempted": True,
        "total_records": 7,
        "record_counts": (
            {"record_type": "node_state", "count": 1},
            {"record_type": "row", "count": 1},
            {"record_type": "run", "count": 1},
            {"record_type": "scheduler_event", "count": 2},
            {"record_type": "token", "count": 1},
            {"record_type": "token_outcome", "count": 1},
        ),
        "source_operation_count": 0,
        "portable_projection": projection,
    }


def _failed_runtime_projection_values() -> dict[str, object]:
    projection = _exact_runtime_projection_values()
    projection["terminal_dispositions"] = (
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "failure",
            "path": "unrouted",
            "sink_name": None,
        },
    )
    return projection


def _scenario_exact_evidence_values(
    *,
    runtime: dict[str, object],
    audit: dict[str, object],
) -> dict[str, object]:
    return {
        "schema_version": 2,
        "scenario_id": "fork-coalesce-policies",
        "case_id": "union-collision-fail",
        "fixture_sha256": "fixture-sha",
        "config": {"loaded": True, "settings_sha256": "settings-sha"},
        "graph": {
            "accepted": True,
            "node_count": 2,
            "edge_count": 1,
            "node_type_counts": (
                {"node_type": "sink", "count": 1},
                {"node_type": "source", "count": 1},
            ),
            "edge_labels": ("on_success",),
            "topology_hash": "topology-sha",
        },
        "runtime": runtime,
        "audit": audit,
        "recovery": {
            "attempted": False,
            "database_reopened": False,
            "can_resume": False,
            "source_replayed": False,
            "checkpoint_removed": False,
        },
        "completed_stages": ("config", "build", "runtime", "audit"),
    }


def _projection_with_disconnected_terminal(*, cyclic: bool) -> dict[str, object]:
    projection = _exact_runtime_projection_values()
    projection["tokens"] = (
        {
            "key": "primary:0#0",
            "row_key": "primary:0",
            "parents": ({"ordinal": 0, "parent_key": "primary:0#1"},) if cyclic else (),
        },
        {
            "key": "primary:0#1",
            "row_key": "primary:0",
            "parents": ({"ordinal": 0, "parent_key": "primary:0#0"},),
        },
        {"key": "primary:0#2", "row_key": "primary:0", "parents": ()},
    )
    projection["terminal_dispositions"] = (
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "transient",
            "path": "fork_parent",
            "sink_name": None,
        },
        {
            "key": "primary:0#1",
            "token_key": "primary:0#1",
            "outcome": "transient",
            "path": "batch_consumed",
            "sink_name": None,
        },
        {
            "key": "primary:0#2",
            "token_key": "primary:0#2",
            "outcome": "success",
            "path": "default_flow",
            "sink_name": "output",
        },
    )
    return projection


def test_exact_runtime_projection_expectation_is_discriminated_immutable_and_canonical() -> None:
    expectation = RunExpectation.model_validate(_exact_run_expectation_values())

    assert expectation.kind == "exact"
    assert expectation.sink_outputs[0].rows == ('{"id":1,"value":10}',)
    assert expectation.projection.tokens[0].parents == ()
    with pytest.raises(ValidationError, match="frozen"):
        expectation.__setattr__("rows_processed", 2)


def test_exact_coalesce_counters_exclude_consumed_branch_tokens() -> None:
    values = _exact_run_expectation_values()
    projection = cast(dict[str, object], values["projection"])
    projection["tokens"] = (
        {"key": "primary:0#0", "row_key": "primary:0", "parents": ()},
        {
            "key": "primary:0#1",
            "row_key": "primary:0",
            "parents": (
                {"ordinal": 0, "parent_key": "primary:0#2"},
                {"ordinal": 1, "parent_key": "primary:0#3"},
                {"ordinal": 2, "parent_key": "primary:0#4"},
            ),
        },
        {
            "key": "primary:0#2",
            "row_key": "primary:0",
            "parents": ({"ordinal": 0, "parent_key": "primary:0#0"},),
        },
        {
            "key": "primary:0#3",
            "row_key": "primary:0",
            "parents": ({"ordinal": 1, "parent_key": "primary:0#0"},),
        },
        {
            "key": "primary:0#4",
            "row_key": "primary:0",
            "parents": ({"ordinal": 2, "parent_key": "primary:0#0"},),
        },
    )
    projection["terminal_dispositions"] = (
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "transient",
            "path": "fork_parent",
            "sink_name": None,
        },
        {
            "key": "primary:0#1",
            "token_key": "primary:0#1",
            "outcome": "success",
            "path": "coalesced",
            "sink_name": "output",
        },
        *(
            {
                "key": f"primary:0#{ordinal}",
                "token_key": f"primary:0#{ordinal}",
                "outcome": "success",
                "path": "coalesced",
                "sink_name": None,
            }
            for ordinal in (2, 3, 4)
        ),
    )

    expectation = RunExpectation.model_validate(values)
    runtime = RuntimeEvidence.model_validate(_exact_runtime_evidence_values(projection))

    assert expectation.rows_succeeded == 1
    assert runtime.rows_succeeded == 1


def test_exact_projection_counts_distinct_successful_terminal_publications_for_one_row() -> None:
    values = _exact_run_expectation_values()
    values["rows_succeeded"] = 2
    projection = cast(dict[str, object], values["projection"])
    projection["tokens"] = (
        {"key": "primary:0#0", "row_key": "primary:0", "parents": ()},
        {
            "key": "primary:0#1",
            "row_key": "primary:0",
            "parents": ({"ordinal": 0, "parent_key": "primary:0#0"},),
        },
        {
            "key": "primary:0#2",
            "row_key": "primary:0",
            "parents": ({"ordinal": 1, "parent_key": "primary:0#0"},),
        },
    )
    projection["terminal_dispositions"] = (
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "transient",
            "path": "fork_parent",
            "sink_name": None,
        },
        {
            "key": "primary:0#1",
            "token_key": "primary:0#1",
            "outcome": "success",
            "path": "default_flow",
            "sink_name": "left",
        },
        {
            "key": "primary:0#2",
            "token_key": "primary:0#2",
            "outcome": "success",
            "path": "default_flow",
            "sink_name": "right",
        },
    )

    expectation = RunExpectation.model_validate(values)

    assert expectation.rows_processed == 1
    assert expectation.rows_succeeded == 2


def _completed_coalesce_projection(*, lost_branch: bool = False) -> corpus_schema.StableRunProjection:
    node_key = "coalesce:merge@stable"
    expected_branches = ["path_a", "path_b"]
    if lost_branch:
        expected_branches.append("path_c")
    context = {
        "arrival_order": [{"branch": "path_a"}, {"branch": "path_b"}],
        "branches_arrived": ["path_a", "path_b"],
        "branches_lost": {"path_c": {}} if lost_branch else {},
        "expected_branches": expected_branches,
        "merge_strategy": "union",
        "policy": "quorum" if lost_branch else "require_all",
        "union_field_origins": {"id": "path_a"},
    }
    tokens: list[dict[str, object]] = [
        {"key": "primary:0#0", "row_key": "primary:0", "parents": ()},
        {
            "key": "primary:0#1",
            "row_key": "primary:0",
            "parents": (
                {"ordinal": 0, "parent_key": "primary:0#2"},
                {"ordinal": 1, "parent_key": "primary:0#3"},
            ),
        },
        {
            "key": "primary:0#2",
            "row_key": "primary:0",
            "parents": ({"ordinal": 0, "parent_key": "primary:0#0"},),
            "branch_name": "path_a",
        },
        {
            "key": "primary:0#3",
            "row_key": "primary:0",
            "parents": ({"ordinal": 1, "parent_key": "primary:0#0"},),
            "branch_name": "path_b",
        },
    ]
    dispositions: list[dict[str, object]] = [
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "transient",
            "path": "fork_parent",
            "sink_name": None,
        },
        {
            "key": "primary:0#1",
            "token_key": "primary:0#1",
            "outcome": "success",
            "path": "coalesced",
            "sink_name": "output",
        },
        {
            "key": "primary:0#2",
            "token_key": "primary:0#2",
            "outcome": "success",
            "path": "coalesced",
            "sink_name": None,
        },
        {
            "key": "primary:0#3",
            "token_key": "primary:0#3",
            "outcome": "success",
            "path": "coalesced",
            "sink_name": None,
        },
    ]
    if lost_branch:
        tokens.append(
            {
                "key": "primary:0#4",
                "row_key": "primary:0",
                "parents": ({"ordinal": 2, "parent_key": "primary:0#0"},),
                "branch_name": "path_c",
            }
        )
        dispositions.append(
            {
                "key": "primary:0#4",
                "token_key": "primary:0#4",
                "outcome": "failure",
                "path": "unrouted",
                "sink_name": None,
            }
        )
    node_config: dict[str, object] = {
        "branches": {branch: f"merge_{branch}" for branch in expected_branches},
        "merge": "union",
        "policy": context["policy"],
    }
    if lost_branch:
        node_config["quorum_count"] = 2
    values = {
        "rows": (
            {
                "key": "primary:0",
                "source_name": "primary",
                "source_row_index": 0,
                "ingest_sequence": 0,
                "source_data_hash": "a" * 64,
            },
        ),
        "tokens": tuple(tokens),
        "node_states": tuple(
            {
                "key": f"primary:0#{ordinal}|{node_key}|1|0",
                "token_key": f"primary:0#{ordinal}",
                "node_key": node_key,
                "step_index": 1,
                "attempt": 0,
                "status": "completed",
                "context_after": json.dumps(context, sort_keys=True, separators=(",", ":")),
            }
            for ordinal in (2, 3)
        ),
        "routes": (),
        "terminal_dispositions": tuple(dispositions),
        "scheduler_work": (),
        "audit_records": (
            {
                "key": f"node|{node_key}",
                "record_type": "node",
                "material": json.dumps({"config": node_config}, sort_keys=True, separators=(",", ":")),
                "references": (),
            },
        ),
    }
    return corpus_schema.StableRunProjection.model_validate(values)


@pytest.mark.parametrize("lost_branch", (False, True))
def test_completed_coalesce_projection_ties_arrivals_to_exact_merged_parents(lost_branch: bool) -> None:
    projection = _completed_coalesce_projection(lost_branch=lost_branch)

    completed_coalesce_states = tuple(
        state for state in projection.node_states if state.status == "completed" and state.node_key.startswith("coalesce:")
    )
    assert completed_coalesce_states


def test_completed_coalesce_projection_allows_merged_token_to_fork_again() -> None:
    values = _completed_coalesce_projection().model_dump(mode="python")
    tokens = list(cast(tuple[dict[str, object], ...], values["tokens"]))
    dispositions = list(cast(tuple[dict[str, object], ...], values["terminal_dispositions"]))
    values["tokens"] = tokens
    values["terminal_dispositions"] = dispositions
    merged_token = next(token for token in tokens if len(cast(tuple[dict[str, object], ...], token["parents"])) == 2)
    merged_key = cast(str, merged_token["key"])
    merged_disposition = next(disposition for disposition in dispositions if disposition["token_key"] == merged_key)
    merged_disposition.update(outcome="transient", path="fork_parent", sink_name=None)
    tokens.append(
        {
            "key": "primary:0#5",
            "row_key": "primary:0",
            "parents": ({"ordinal": 0, "parent_key": merged_key},),
            "branch_name": "next_branch",
        }
    )
    dispositions.append(
        {
            "key": "primary:0#5",
            "token_key": "primary:0#5",
            "outcome": "success",
            "path": "default_flow",
            "sink_name": "output",
        }
    )

    projection = corpus_schema.StableRunProjection.model_validate(values)

    projected_merged = next(disposition for disposition in projection.terminal_dispositions if disposition.token_key == merged_key)
    assert (projected_merged.outcome, projected_merged.path, projected_merged.sink_name) == (
        "transient",
        "fork_parent",
        None,
    )


def test_completed_coalesce_projection_rejects_merged_token_missing_consumed_parent() -> None:
    values = _completed_coalesce_projection().model_dump(mode="python")
    tokens = cast(list[dict[str, object]], values["tokens"])
    merged_token = next(token for token in tokens if len(cast(tuple[dict[str, object], ...], token["parents"])) == 2)
    merged_token["parents"] = cast(tuple[dict[str, object], ...], merged_token["parents"])[:-1]

    with pytest.raises(
        ValidationError,
        match=r"completed coalesce .* consumed token set must exactly parent one merged token",
    ):
        corpus_schema.StableRunProjection.model_validate(values)


def test_completed_coalesce_projection_rejects_arrived_branch_not_bound_to_consumed_token() -> None:
    values = _completed_coalesce_projection(lost_branch=True).model_dump(mode="python")
    states = cast(tuple[dict[str, object], ...], values["node_states"])
    for state in states:
        if state["status"] != "completed" or not cast(str, state["node_key"]).startswith("coalesce:"):
            continue
        context = json.loads(cast(str, state["context_after"]))
        context["arrival_order"][1]["branch"] = "path_c"
        context["branches_arrived"] = ["path_a", "path_c"]
        context["branches_lost"] = {"path_b": context["branches_lost"]["path_c"]}
        context["lost_branch_expected_fields"] = {"path_b": ["branch_marker"]}
        state["context_after"] = json.dumps(context, sort_keys=True, separators=(",", ":"))

    with pytest.raises(ValidationError, match="arrived branches must bind exactly to consumed upstream tokens"):
        corpus_schema.StableRunProjection.model_validate(values)


def test_completed_coalesce_projection_requires_exact_lost_branch_complement() -> None:
    values = _completed_coalesce_projection(lost_branch=True).model_dump(mode="python")
    states = cast(tuple[dict[str, object], ...], values["node_states"])
    for state in states:
        if state["status"] != "completed" or not cast(str, state["node_key"]).startswith("coalesce:"):
            continue
        context = json.loads(cast(str, state["context_after"]))
        context["branches_lost"] = {}
        state["context_after"] = json.dumps(context, sort_keys=True, separators=(",", ":"))

    with pytest.raises(ValidationError, match="branches_lost must exactly complement arrived branches"):
        corpus_schema.StableRunProjection.model_validate(values)


def test_completed_union_projection_refuses_value_material() -> None:
    values = _completed_coalesce_projection().model_dump(mode="python")
    for state in values["node_states"]:
        if state["status"] == "completed" and state["node_key"].startswith("coalesce:"):
            context = json.loads(state["context_after"])
            context["union_field_collision_values"] = {"id": [["path_a", {}], ["path_b", {}]]}
            state["context_after"] = json.dumps(context, sort_keys=True, separators=(",", ":"))
    with pytest.raises(ValidationError, match="collision values"):
        corpus_schema.StableRunProjection.model_validate(values)


def test_completed_union_projection_rejects_provenance_from_lost_branch() -> None:
    values = _completed_coalesce_projection(lost_branch=True).model_dump(mode="python")
    states = cast(tuple[dict[str, object], ...], values["node_states"])
    for state in states:
        if state["status"] != "completed" or not cast(str, state["node_key"]).startswith("coalesce:"):
            continue
        context = json.loads(cast(str, state["context_after"]))
        context["union_field_origins"]["id"] = "path_c"
        state["context_after"] = json.dumps(context, sort_keys=True, separators=(",", ":"))

    with pytest.raises(ValidationError, match="union provenance origins must reference arrived branches"):
        corpus_schema.StableRunProjection.model_validate(values)


def test_exact_runtime_evidence_allows_intentionally_absent_sink_artifacts() -> None:
    values = _exact_runtime_evidence_values(_exact_runtime_projection_values())
    values["output_rows"] = 0
    values["sink_outputs"] = ()

    runtime = RuntimeEvidence.model_validate(values)

    assert runtime.durable_projection is not None
    assert runtime.sink_outputs == ()
    assert runtime.output_rows == 0


def test_exact_failed_run_expectation_declares_no_exception() -> None:
    """A failed run is an outcome the run RETURNS; the manifest never declares
    an escaped exception as an expected result (the key is refused)."""
    values = _exact_run_expectation_values()
    values["status"] = "failed"

    assert RunExpectation.model_validate(values).status == "failed"

    values["expected_error"] = {"exception_type": "CoalesceCollisionError"}
    with pytest.raises(ValidationError, match="expected_error"):
        RunExpectation.model_validate(values)


def test_failed_run_evidence_types_portable_export_unavailable_by_policy() -> None:
    projection = _failed_runtime_projection_values()
    runtime = _exact_runtime_evidence_values(projection)
    runtime.update(
        status="failed",
        rows_succeeded=0,
        rows_failed=1,
        output_rows=0,
        sink_outputs=(),
    )
    audit = _exact_audit_evidence_values(projection)
    audit.update(
        kind="unavailable_by_policy",
        portable_projection=None,
        portable_export_unavailable={
            "run_status": "failed",
            "exception_type": "ValueError",
            "reason": "Audit export requires an immutable export-terminal run",
        },
    )

    evidence = ScenarioRunEvidence.model_validate(_scenario_exact_evidence_values(runtime=runtime, audit=audit))

    assert evidence.runtime.status == "failed"
    assert evidence.audit.kind == "unavailable_by_policy"
    assert evidence.audit.portable_export_unavailable is not None


def test_portable_export_unavailable_by_policy_requires_failed_runtime() -> None:
    projection = _exact_runtime_projection_values()
    runtime = _exact_runtime_evidence_values(projection)
    audit = _exact_audit_evidence_values(projection)
    audit.update(
        kind="unavailable_by_policy",
        portable_projection=None,
        portable_export_unavailable={
            "run_status": "failed",
            "exception_type": "ValueError",
            "reason": "Audit export requires an immutable export-terminal run",
        },
    )

    with pytest.raises(ValidationError, match="portable export unavailable_by_policy requires failed runtime"):
        ScenarioRunEvidence.model_validate(_scenario_exact_evidence_values(runtime=runtime, audit=audit))


def test_portable_export_unavailable_by_policy_rejects_completed_terminal() -> None:
    values = {
        "kind": "unavailable_by_policy",
        "attempted": True,
        "total_records": 1,
        "record_counts": ({"record_type": "run", "count": 1},),
        "source_operation_count": 1,
        "portable_export_unavailable": {
            "run_status": "completed",
            "exception_type": "ValueError",
            "reason": "Audit export requires an immutable export-terminal run",
        },
    }

    with pytest.raises(ValidationError, match="run_status"):
        AuditEvidence.model_validate(values)


def test_portable_export_unavailable_by_policy_rejects_empty_audit_evidence() -> None:
    values = {
        "kind": "unavailable_by_policy",
        "attempted": True,
        "total_records": 0,
        "record_counts": (),
        "source_operation_count": 0,
        "portable_export_unavailable": {
            "run_status": "failed",
            "exception_type": "ValueError",
            "reason": "Audit export requires an immutable export-terminal run",
        },
    }

    with pytest.raises(ValidationError, match="unavailable_by_policy requires non-empty durable audit evidence"):
        AuditEvidence.model_validate(values)


def test_unavailable_export_audit_counts_must_match_exact_durable_projection() -> None:
    projection = _failed_runtime_projection_values()
    runtime = _exact_runtime_evidence_values(projection)
    runtime.update(
        status="failed",
        rows_succeeded=0,
        rows_failed=1,
        output_rows=0,
        sink_outputs=(),
    )
    audit = _exact_audit_evidence_values(projection)
    audit.update(
        kind="unavailable_by_policy",
        portable_projection=None,
        portable_export_unavailable={
            "run_status": "failed",
            "exception_type": "ValueError",
            "reason": "Audit export requires an immutable export-terminal run",
        },
    )
    counts = [dict(record) for record in cast(tuple[dict[str, object], ...], audit["record_counts"])]
    next(record for record in counts if record["record_type"] == "row")["count"] = 2
    audit["record_counts"] = tuple(counts)
    audit["total_records"] = cast(int, audit["total_records"]) + 1

    with pytest.raises(ValidationError, match="audit record count for row must match exact durable projection"):
        ScenarioRunEvidence.model_validate(_scenario_exact_evidence_values(runtime=runtime, audit=audit))


def test_unavailable_export_source_operation_count_must_match_exact_durable_projection() -> None:
    projection = _failed_runtime_projection_values()
    runtime = _exact_runtime_evidence_values(projection)
    runtime.update(
        status="failed",
        rows_succeeded=0,
        rows_failed=1,
        output_rows=0,
        sink_outputs=(),
    )
    audit = _exact_audit_evidence_values(projection)
    audit.update(
        kind="unavailable_by_policy",
        source_operation_count=1,
        portable_projection=None,
        portable_export_unavailable={
            "run_status": "failed",
            "exception_type": "ValueError",
            "reason": "Audit export requires an immutable export-terminal run",
        },
    )

    with pytest.raises(ValidationError, match="audit source_operation_count must match exact durable projection"):
        ScenarioRunEvidence.model_validate(_scenario_exact_evidence_values(runtime=runtime, audit=audit))


def test_failed_runtime_rejects_exportable_exact_audit() -> None:
    projection = _failed_runtime_projection_values()
    runtime = _exact_runtime_evidence_values(projection)
    runtime.update(
        status="failed",
        rows_succeeded=0,
        rows_failed=1,
        output_rows=0,
        sink_outputs=(),
    )
    audit = _exact_audit_evidence_values(projection)

    with pytest.raises(ValidationError, match="failed runtime requires portable export unavailable_by_policy"):
        ScenarioRunEvidence.model_validate(_scenario_exact_evidence_values(runtime=runtime, audit=audit))


def test_stable_node_state_preserves_canonical_context_and_error_json() -> None:
    values = _exact_runtime_projection_values()
    states = cast(list[dict[str, object]], values["node_states"])
    state = states[0]
    state["context_after"] = '{"branches_arrived":["path_a","path_b"],"wait_duration_ms":"$DURATION_MS"}'
    state["error"] = '{"failure_reason":"quorum_impossible:need=3,max_possible=2"}'

    projection = corpus_schema.StableRunProjection.model_validate(values)

    assert projection.node_states[0].context_after == state["context_after"]
    assert projection.node_states[0].error == state["error"]


def test_stable_node_state_rejects_noncanonical_context_and_error_json() -> None:
    for field in ("context_after", "error"):
        values = _exact_runtime_projection_values()
        states = cast(list[dict[str, object]], values["node_states"])
        state = states[0]
        state[field] = '{"z":1, "a":2}'

        with pytest.raises(ValidationError, match=f"{field} must use canonical JSON"):
            corpus_schema.StableRunProjection.model_validate(values)


def test_absent_optional_audit_hash_preserves_pre_b3_serialization_shape() -> None:
    disposition = corpus_schema.StableTerminalDisposition(
        key="primary:0#0",
        token_key="primary:0#0",
        outcome="success",
        path="default_flow",
        sink_name="output",
    )

    assert disposition.model_dump(mode="json") == {
        "key": "primary:0#0",
        "token_key": "primary:0#0",
        "outcome": "success",
        "path": "default_flow",
        "sink_name": "output",
    }


def test_semantic_projection_excludes_only_audit_error_hash_while_raw_projection_retains_it() -> None:
    values = _exact_runtime_projection_values()
    dispositions = cast(tuple[dict[str, object], ...], values["terminal_dispositions"])
    dispositions[0]["error_hash"] = "a" * 16
    raw = corpus_schema.StableRunProjection.model_validate(values)
    without_hash = raw.model_copy(
        update={
            "terminal_dispositions": tuple(disposition.model_copy(update={"error_hash": None}) for disposition in raw.terminal_dispositions)
        }
    )

    assert raw.terminal_dispositions[0].error_hash == "a" * 16
    assert "error_hash" in raw.terminal_dispositions[0].model_dump(mode="json")
    assert semantic_runtime_projection(raw) == semantic_runtime_projection(without_hash)
    assert semantic_runtime_projection(raw).node_states == raw.node_states


def test_empty_stateful_families_preserve_pre_b3_semantic_shape_and_hash() -> None:
    raw = corpus_schema.StableRunProjection.model_validate(_exact_runtime_projection_values())
    semantic = semantic_runtime_projection(raw)

    assert tuple(semantic.model_dump(mode="json")) == (
        "rows",
        "tokens",
        "node_states",
        "routes",
        "terminal_dispositions",
        "scheduler_work",
    )
    assert corpus_harness.semantic_runtime_projection_sha256(semantic) == (
        "c5c717143eb397468f065d99ee7ef9464305f349c154f211867202e2e9d1a02d"
    )
    assert corpus_harness.semantic_runtime_projection_counts(semantic).model_dump(mode="json") == {
        "rows": 1,
        "tokens": 1,
        "parent_links": 0,
        "node_states": 1,
        "routes": 0,
        "terminal_dispositions": 1,
        "scheduler_work": 1,
    }


# Explicit reader tables instead of resolving a family name off the projection.
# Both projections are contract-owned pydantic models with these exact fields,
# so each family gets a named accessor (ADR-032); ``family`` itself stays a
# string because ``model_copy(update=...)`` is a keyed data-container API.
_STATEFUL_FAMILY_READERS: Mapping[str, Callable[[Any], object]] = MappingProxyType(
    {
        "intermediate_outcomes": lambda projection: projection.intermediate_outcomes,
        "batches": lambda projection: projection.batches,
        "expansions": lambda projection: projection.expansions,
        "validation_errors": lambda projection: projection.validation_errors,
        "transform_errors": lambda projection: projection.transform_errors,
    }
)

_STATEFUL_COUNT_READERS: Mapping[str, Callable[[corpus_harness.SemanticProjectionCounts], int]] = MappingProxyType(
    {
        "intermediate_outcomes": lambda counts: counts.intermediate_outcomes,
        "batches": lambda counts: counts.batches,
        "expansions": lambda counts: counts.expansions,
        "validation_errors": lambda counts: counts.validation_errors,
        "transform_errors": lambda counts: counts.transform_errors,
    }
)


@pytest.mark.parametrize(
    ("scenario_id", "case_id", "family", "count_field"),
    (
        ("aggregation-immutable-batch", "eof-immutable-membership", "intermediate_outcomes", "intermediate_outcomes"),
        ("aggregation-immutable-batch", "eof-immutable-membership", "batches", "batches"),
        ("row-expansion-parent-child-recovery", "json-explode-parent-child", "expansions", "expansions"),
        ("retry-quarantine-discard-routed-errors", "source-quarantine-routed", "validation_errors", "validation_errors"),
        ("retry-quarantine-discard-routed-errors", "transform-discard", "transform_errors", "transform_errors"),
    ),
)
def test_nonempty_stateful_family_changes_semantic_projection_and_hash(
    scenario_id: str,
    case_id: str,
    family: str,
    count_field: str,
) -> None:
    manifest = load_manifest()
    case = next(case for scenario, case in iter_harness_cases(manifest) if (scenario.id, case.id) == (scenario_id, case_id))
    assert isinstance(case.expected, RunExpectation)
    raw = case.expected.projection
    semantic = semantic_runtime_projection(raw)

    read_family = _STATEFUL_FAMILY_READERS[family]
    read_count = _STATEFUL_COUNT_READERS[count_field]
    assert read_family(semantic) == read_family(raw)
    assert read_count(corpus_harness.semantic_runtime_projection_counts(semantic)) > 0
    if family == "batches":
        first_batch, *remaining = semantic.batches
        mutated_value = (
            first_batch.model_copy(update={"trigger_reason": "semantic-mutation"}),
            *remaining,
        )
    else:
        mutated_value = ()
    mutated = semantic.model_copy(update={family: mutated_value})

    assert corpus_harness.semantic_runtime_projection_sha256(mutated) != (corpus_harness.semantic_runtime_projection_sha256(semantic))


def test_exact_failure_evidence_requires_typed_node_transform_and_validation_errors() -> None:
    projection = _exact_runtime_projection_values()
    states = cast(tuple[dict[str, object], ...], projection["node_states"])
    states[0]["error"] = '{"error":"boom","reason":"invalid_input"}'
    projection["validation_errors"] = (
        {
            "key": "primary:0|source:primary@stable|0",
            "node_key": "source:primary@stable",
            "row_key": "primary:0",
            "row_hash": "b" * 64,
            "row_data": None,
            "error": "invalid source row",
            "schema_mode": "fixed",
            "destination": "quarantine",
            "violation_type": None,
            "original_field_name": None,
            "normalized_field_name": None,
            "expected_type": None,
            "actual_type": None,
        },
    )
    projection["transform_errors"] = (
        {
            "key": "primary:0#0|transform:fail@stable",
            "token_key": "primary:0#0",
            "transform_node_key": "transform:fail@stable",
            "row_hash": "c" * 64,
            "row_data": None,
            "error_details": '{"error":"boom","reason":"invalid_input"}',
            "destination": "discard",
        },
    )
    runtime = _exact_runtime_evidence_values(projection)
    audit = _exact_audit_evidence_values(projection)
    counts = list(cast(tuple[dict[str, object], ...], audit["record_counts"]))
    counts.extend(
        (
            {"record_type": "transform_error", "count": 1},
            {"record_type": "validation_error", "count": 1},
        )
    )
    audit["record_counts"] = tuple(sorted(counts, key=lambda record: cast(str, record["record_type"])))
    audit["total_records"] = cast(int, audit["total_records"]) + 2

    evidence = ScenarioRunEvidence.model_validate(_scenario_exact_evidence_values(runtime=runtime, audit=audit))
    assert evidence.runtime.durable_projection is not None
    assert evidence.runtime.durable_projection.node_states[0].error == states[0]["error"]
    assert len(evidence.runtime.durable_projection.transform_errors) == 1
    assert len(evidence.runtime.durable_projection.validation_errors) == 1

    incomplete = deepcopy(projection)
    incomplete["transform_errors"] = ()
    incomplete_runtime = _exact_runtime_evidence_values(incomplete)
    incomplete_audit = dict(audit, portable_projection=incomplete)
    with pytest.raises(ValidationError, match="audit record count for transform_error must match exact durable projection"):
        ScenarioRunEvidence.model_validate(_scenario_exact_evidence_values(runtime=incomplete_runtime, audit=incomplete_audit))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        (
            "tokens",
            (
                {"key": "primary:0#0", "row_key": "primary:0", "parents": ()},
                {"key": "primary:0#0", "row_key": "primary:0", "parents": ()},
            ),
            "tokens must contain unique sorted keys",
        ),
        (
            "terminal_dispositions",
            (),
            "terminal dispositions must exactly cover tokens",
        ),
        (
            "rows",
            (
                {
                    "key": "primary:1",
                    "source_name": "primary",
                    "source_row_index": 1,
                    "ingest_sequence": 1,
                    "source_data_hash": "b" * 64,
                },
                {
                    "key": "primary:0",
                    "source_name": "primary",
                    "source_row_index": 0,
                    "ingest_sequence": 0,
                    "source_data_hash": "a" * 64,
                },
            ),
            "rows must contain unique sorted keys",
        ),
    ],
    ids=("duplicate-token", "missing-disposition", "unsorted-rows"),
)
def test_exact_runtime_projection_rejects_inexact_durable_shape(
    field: str,
    value: object,
    message: str,
) -> None:
    values = _exact_run_expectation_values()
    projection = cast(dict[str, object], values["projection"])
    projection[field] = value

    with pytest.raises(ValidationError, match=message):
        RunExpectation.model_validate(values)


def test_exact_runtime_projection_rejects_count_and_output_mismatches() -> None:
    values = _exact_run_expectation_values()
    values["rows_processed"] = 2

    with pytest.raises(ValidationError, match="rows_processed must equal distinct projected rows with terminal outcomes"):
        RunExpectation.model_validate(values)


@pytest.mark.parametrize("container", ("expectation", "runtime"))
@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        (
            "rows_succeeded",
            0,
            "rows_succeeded must equal projected successful terminal publications",
        ),
        ("rows_failed", 1, "rows_failed must equal projected failed terminal dispositions"),
    ),
)
def test_exact_projection_rejects_contradictory_terminal_counters(
    container: str,
    field: str,
    value: int,
    message: str,
) -> None:
    projection = _exact_runtime_projection_values()
    validator: type[RunExpectation] | type[RuntimeEvidence]
    if container == "expectation":
        values = _exact_run_expectation_values()
        validator = RunExpectation
    else:
        values = _exact_runtime_evidence_values(projection)
        validator = RuntimeEvidence
    values[field] = value

    with pytest.raises(ValidationError, match=message):
        validator.model_validate(values)


def test_run_expectation_rejects_unjustified_transient_fork_parent() -> None:
    values = _exact_run_expectation_values()
    values["rows_succeeded"] = 0
    projection = cast(dict[str, object], values["projection"])
    projection["terminal_dispositions"] = (
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "transient",
            "path": "fork_parent",
            "sink_name": None,
        },
    )

    with pytest.raises(ValidationError, match="transient fork_parent token must parent a projected child token"):
        RunExpectation.model_validate(values)


def test_runtime_evidence_rejects_unjustified_transient_fork_parent() -> None:
    projection = _exact_runtime_projection_values()
    projection["terminal_dispositions"] = (
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "transient",
            "path": "fork_parent",
            "sink_name": None,
        },
    )
    values = {
        "kind": "exact",
        "attempted": True,
        "run_id": "run-1",
        "status": "completed",
        "rows_processed": 1,
        "rows_succeeded": 0,
        "rows_failed": 0,
        "output_rows": 1,
        "sink_outputs": ({"sink_name": "output", "rows": ('{"id":1,"value":10}',)},),
        "durable_projection": projection,
    }

    with pytest.raises(ValidationError, match="transient fork_parent token must parent a projected child token"):
        RuntimeEvidence.model_validate(values)


def test_exact_projection_rejects_zero_terminal_outcomes_when_fork_parent_has_child() -> None:
    values = _exact_run_expectation_values()
    values["rows_succeeded"] = 0
    projection = cast(dict[str, object], values["projection"])
    projection["tokens"] = (
        {"key": "primary:0#0", "row_key": "primary:0", "parents": ()},
        {
            "key": "primary:0#1",
            "row_key": "primary:0",
            "parents": ({"ordinal": 0, "parent_key": "primary:0#0"},),
        },
    )
    projection["terminal_dispositions"] = (
        {
            "key": "primary:0#0",
            "token_key": "primary:0#0",
            "outcome": "transient",
            "path": "fork_parent",
            "sink_name": None,
        },
        {
            "key": "primary:0#1",
            "token_key": "primary:0#1",
            "outcome": "transient",
            "path": "batch_consumed",
            "sink_name": None,
        },
    )

    with pytest.raises(ValidationError, match="non-empty projection must contain a terminal success or failure outcome"):
        RunExpectation.model_validate(values)


@pytest.mark.parametrize("container", ("expectation", "runtime"))
def test_exact_projection_rejects_fork_parent_with_only_disconnected_terminal(container: str) -> None:
    projection = _projection_with_disconnected_terminal(cyclic=False)
    validator: type[RunExpectation] | type[RuntimeEvidence]
    if container == "expectation":
        values = _exact_run_expectation_values()
        values["projection"] = projection
        validator = RunExpectation
    else:
        values = _exact_runtime_evidence_values(projection)
        validator = RuntimeEvidence

    with pytest.raises(ValidationError, match="transient fork_parent token must reach a terminal descendant"):
        validator.model_validate(values)


@pytest.mark.parametrize("container", ("expectation", "runtime"))
def test_exact_projection_rejects_cyclic_token_parent_graph(container: str) -> None:
    projection = _projection_with_disconnected_terminal(cyclic=True)
    validator: type[RunExpectation] | type[RuntimeEvidence]
    if container == "expectation":
        values = _exact_run_expectation_values()
        values["projection"] = projection
        validator = RunExpectation
    else:
        values = _exact_runtime_evidence_values(projection)
        validator = RuntimeEvidence

    with pytest.raises(ValidationError, match="projected token parent graph must be acyclic"):
        validator.model_validate(values)


def test_expected_dimension_and_scenario_constants_are_exact_and_ordered() -> None:
    assert EXPECTED_DIMENSIONS == EXPECTED_DIMENSION_VALUES
    assert EXPECTED_SCENARIOS == EXPECTED_SCENARIO_VALUES


def test_closed_vocabularies_are_exact() -> None:
    assert get_args(CellStatus) == ("pass", "partial", "fail", "unknown", "not_applicable")
    assert get_args(Dimension) == EXPECTED_DIMENSION_VALUES
    assert get_args(EvidenceKind) == ("harness", "pytest", "document", "decision")
    assert get_args(Stage) == ("config", "build", "runtime", "audit", "recovery")
    assert get_args(Workflow) == ("run", "recovery", "build")
    assert get_args(RecoveryKind) == (
        "eof_aggregation",
        "expansion_child_enqueue",
        "parallel_sink_finalization",
        "pending_sink_redrive",
        "sink_boundary",
        "terminal_resume_idempotence",
    )


def test_build_expectation_is_dedicated_immutable_and_exact() -> None:
    expectation = BuildExpectation(
        node_count=3,
        edge_count=2,
        node_type_counts=(
            GraphNodeTypeCount(node_type="sink", count=1),
            GraphNodeTypeCount(node_type="source", count=2),
        ),
        edge_labels=("on_success", "on_success"),
    )

    assert expectation.model_dump(mode="json") == {
        "node_count": 3,
        "edge_count": 2,
        "node_type_counts": [
            {"node_type": "sink", "count": 1},
            {"node_type": "source", "count": 2},
        ],
        "edge_labels": ["on_success", "on_success"],
    }
    with pytest.raises(ValidationError, match="frozen"):
        expectation.__setattr__("node_count", 4)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        (
            "node_type_counts",
            ({"node_type": "source", "count": 2}, {"node_type": "sink", "count": 1}),
            "sorted order",
        ),
        (
            "node_type_counts",
            ({"node_type": "sink", "count": 1}, {"node_type": "source", "count": 1}),
            "sum exactly",
        ),
        ("edge_labels", ("on_success", "continue"), "sorted"),
        ("edge_labels", ("on_success",), "exactly edge_count"),
    ],
    ids=("node-types-order", "node-types-sum", "labels-order", "labels-count"),
)
def test_build_expectation_rejects_inexact_graph_shape(field: str, value: object, message: str) -> None:
    values: dict[str, object] = {
        "node_count": 3,
        "edge_count": 2,
        "node_type_counts": (
            {"node_type": "sink", "count": 1},
            {"node_type": "source", "count": 2},
        ),
        "edge_labels": ("on_success", "on_success"),
        field: value,
    }

    with pytest.raises(ValidationError, match=message):
        BuildExpectation.model_validate(values)


@pytest.mark.parametrize("model", ["build-expectation", "accepted-evidence"])
def test_accepted_graph_contracts_reject_zero_shape(model: str) -> None:
    values: dict[str, object] = {
        "node_count": 0,
        "edge_count": 0,
        "node_type_counts": (),
        "edge_labels": (),
    }
    if model == "accepted-evidence":
        values.update(accepted=True, topology_hash="topology-sha")

    contract = GraphEvidence if model == "accepted-evidence" else BuildExpectation
    with pytest.raises(ValidationError, match="positive node_count and edge_count"):
        contract.model_validate(values)


@pytest.mark.parametrize("model", ["build-expectation", "accepted-evidence"])
@pytest.mark.parametrize(
    "node_type_counts",
    [
        ({"node_type": "sink", "count": 1},),
        ({"node_type": "source", "count": 1},),
    ],
    ids=("missing-source", "missing-sink"),
)
def test_accepted_graph_contracts_require_source_and_sink(
    model: str,
    node_type_counts: tuple[dict[str, object], ...],
) -> None:
    values: dict[str, object] = {
        "node_count": 1,
        "edge_count": 1,
        "node_type_counts": node_type_counts,
        "edge_labels": ("on_success",),
    }
    if model == "accepted-evidence":
        values.update(accepted=True, topology_hash="topology-sha")

    contract = GraphEvidence if model == "accepted-evidence" else BuildExpectation
    with pytest.raises(ValidationError, match="at least one source and one sink"):
        contract.model_validate(values)


@pytest.mark.parametrize(
    ("workflow", "expected", "expected_kind"),
    [
        ("build", _expectation(), "BuildExpectation"),
        (
            "run",
            {
                "node_count": 3,
                "edge_count": 2,
                "node_type_counts": [
                    {"node_type": "sink", "count": 1},
                    {"node_type": "source", "count": 2},
                ],
                "edge_labels": ["on_success", "on_success"],
            },
            "a run expectation",
        ),
    ],
)
def test_harness_case_rejects_workflow_expectation_kind_mismatch(
    workflow: str,
    expected: object,
    expected_kind: str,
) -> None:
    values = {
        "id": "kind-mismatch",
        "workflow": workflow,
        "fixture": "linear/happy-path.yaml",
        "input_fixtures": {"primary": "linear/input.csv"},
        "output_artifacts": {"output": "output.jsonl"},
        "expected": expected,
    }

    with pytest.raises(ValidationError, match=rf"{workflow} workflow requires {expected_kind}"):
        HarnessCaseSpec.model_validate(values)


def test_non_empty_strings_are_strict_stripped_and_non_empty() -> None:
    reference = _reference()
    assert (
        EvidenceReference(
            id="  evidence-1  ",
            kind="harness",
            locator="  tests/path.py::test_case  ",
            claim="  claim  ",
        ).id
        == "evidence-1"
    )
    assert reference.executable is True

    with pytest.raises(ValidationError):
        EvidenceReference(id=" ", kind="harness", locator="test", claim="claim")
    with pytest.raises(ValidationError):
        EvidenceReference.model_validate({"id": 1, "kind": "harness", "locator": "test", "claim": "claim"})


@pytest.mark.parametrize("kind", ["harness", "pytest"])
def test_executable_evidence_kinds_are_executable(kind: EvidenceKind) -> None:
    assert _reference(kind=kind).executable is True


@pytest.mark.parametrize("kind", ["document", "decision"])
def test_non_executable_evidence_kinds_are_not_executable(kind: EvidenceKind) -> None:
    assert _reference(kind=kind).executable is False


def test_pass_without_evidence_is_rejected() -> None:
    with pytest.raises(ValidationError, match="pass"):
        EvidenceCell(status="pass")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reason", "gap remains"),
        ("owner_issue", "elspeth-0123456789"),
        ("exit_gate", "close the gap"),
    ],
)
def test_pass_with_gap_metadata_is_rejected(field: str, value: str) -> None:
    values: dict[str, object] = {"status": "pass", "evidence": ("evidence-1",), field: value}
    with pytest.raises(ValidationError, match="pass"):
        EvidenceCell.model_validate(values)


@pytest.mark.parametrize("status", ["partial", "fail", "unknown"])
@pytest.mark.parametrize("missing", ["reason", "owner_issue", "exit_gate"])
def test_gap_status_without_owned_exit_gate_is_rejected(status: CellStatus, missing: str) -> None:
    values: dict[str, object] = {
        "status": status,
        "reason": "coverage gap",
        "owner_issue": "elspeth-0123456789",
        "exit_gate": "focused regression passes",
    }
    del values[missing]

    with pytest.raises(ValidationError, match=r"reason.*owner_issue.*exit_gate"):
        EvidenceCell.model_validate(values)


def test_owned_gap_status_is_accepted() -> None:
    cell = EvidenceCell(
        status="partial",
        reason="coverage gap",
        owner_issue="elspeth-0123456789",
        exit_gate="focused regression passes",
    )
    assert cell.status == "partial"


def test_invalid_issue_id_is_rejected() -> None:
    with pytest.raises(ValidationError, match="owner_issue"):
        EvidenceCell(
            status="fail",
            reason="gap",
            owner_issue="ELSPETH-123",
            exit_gate="fix lands",
        )


def test_not_applicable_without_reason_is_rejected() -> None:
    with pytest.raises(ValidationError, match="not_applicable"):
        EvidenceCell(status="not_applicable")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("evidence", ("evidence-1",)),
        ("owner_issue", "elspeth-0123456789"),
        ("exit_gate", "not relevant"),
    ],
)
def test_not_applicable_with_evidence_or_ownership_is_rejected(field: str, value: object) -> None:
    values: dict[str, object] = {"status": "not_applicable", "reason": "not part of this scenario", field: value}
    with pytest.raises(ValidationError, match="not_applicable"):
        EvidenceCell.model_validate(values)


def test_not_applicable_with_reason_is_accepted() -> None:
    cell = EvidenceCell(status="not_applicable", reason="not part of this scenario")
    assert cell.reason == "not part of this scenario"


def test_unknown_fields_are_rejected_and_models_are_frozen() -> None:
    with pytest.raises(ValidationError, match="extra"):
        ConfigEvidence.model_validate({"loaded": True, "settings_sha256": "abc", "unexpected": "field"})

    evidence = ConfigEvidence(loaded=True, settings_sha256="abc")
    # Exercise Pydantic's runtime freeze guard without a statically invalid assignment.
    with pytest.raises(ValidationError, match="frozen"):
        evidence.__setattr__("loaded", False)


def test_scenario_dimensions_reject_post_validation_mutation() -> None:
    scenario = _scenario(EvidenceCell(status="pass", evidence=("evidence-1",)))

    with pytest.raises(TypeError):
        # Deliberately attempt mutation through the public read-only Mapping.
        scenario.dimensions["runtime"] = EvidenceCell(status="pass", evidence=("evidence-1",))  # type: ignore[index]


def test_scenario_dimensions_preserve_mapping_input_access_iteration_and_serialization() -> None:
    scenario = ScenarioSpec.model_validate(
        {
            "id": "linear",
            "ordinal": 1,
            "title": "Linear source → transform → sink",
            "dimensions": {
                "config": {
                    "status": "pass",
                    "evidence": ["evidence-1"],
                }
            },
        }
    )

    assert scenario.dimensions["config"].status == "pass"
    assert [(dimension, cell.status) for dimension, cell in scenario.dimensions.items()] == [("config", "pass")]
    assert scenario.model_dump(mode="json", exclude_none=True)["dimensions"] == {"config": {"status": "pass", "evidence": ["evidence-1"]}}
    assert ScenarioSpec.model_validate_json(scenario.model_dump_json()).dimensions["config"].status == "pass"


def test_strict_scalar_types_reject_coercion() -> None:
    with pytest.raises(ValidationError):
        ConfigEvidence.model_validate({"loaded": 1, "settings_sha256": "abc"})
    with pytest.raises(ValidationError):
        RunExpectation.model_validate({"status": "completed", "output_rows": "1", "required_audit_record_types": ()})
    with pytest.raises(ValidationError):
        AuditRecordCount(record_type="run_started", count=True)


@pytest.mark.parametrize(
    "missing",
    ["node_count", "edge_count", "node_type_counts", "edge_labels", "topology_hash"],
)
def test_accepted_graph_requires_all_graph_facts(missing: str) -> None:
    values: dict[str, object] = {
        "accepted": True,
        "node_count": 3,
        "edge_count": 2,
        "node_type_counts": (
            {"node_type": "sink", "count": 1},
            {"node_type": "source", "count": 2},
        ),
        "edge_labels": ("on_success", "on_success"),
        "topology_hash": "topology-sha",
    }
    del values[missing]
    with pytest.raises(ValidationError, match="accepted"):
        GraphEvidence.model_validate(values)


@pytest.mark.parametrize("field", ["rejection_type", "rejection_message"])
def test_accepted_graph_forbids_rejection_facts(field: str) -> None:
    values: dict[str, object] = {
        "accepted": True,
        "node_count": 3,
        "edge_count": 2,
        "node_type_counts": (
            {"node_type": "sink", "count": 1},
            {"node_type": "source", "count": 2},
        ),
        "edge_labels": ("on_success", "on_success"),
        "topology_hash": "topology-sha",
        field: "rejected",
    }
    with pytest.raises(ValidationError, match="accepted"):
        GraphEvidence.model_validate(values)


@pytest.mark.parametrize("missing", ["rejection_type", "rejection_message"])
def test_rejected_graph_requires_both_rejection_facts(missing: str) -> None:
    values: dict[str, object] = {
        "accepted": False,
        "rejection_type": "ValueError",
        "rejection_message": "unsupported topology",
    }
    del values[missing]
    with pytest.raises(ValidationError, match="rejected"):
        GraphEvidence.model_validate(values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("node_count", 3),
        ("edge_count", 2),
        ("node_type_counts", ({"node_type": "source", "count": 3},)),
        ("edge_labels", ("continue", "continue")),
        ("topology_hash", "topology-sha"),
    ],
)
def test_rejected_graph_forbids_graph_facts(field: str, value: object) -> None:
    values: dict[str, object] = {
        "accepted": False,
        "rejection_type": "ValueError",
        "rejection_message": "unsupported topology",
        field: value,
    }
    with pytest.raises(ValidationError, match="rejected"):
        GraphEvidence.model_validate(values)


def test_accepted_and_rejected_graph_shapes_are_accepted() -> None:
    accepted = GraphEvidence(
        accepted=True,
        node_count=3,
        edge_count=2,
        node_type_counts=(
            {"node_type": "sink", "count": 1},
            {"node_type": "source", "count": 2},
        ),
        edge_labels=("on_success", "on_success"),
        topology_hash="topology-sha",
    )
    rejected = GraphEvidence(accepted=False, rejection_type="ValueError", rejection_message="unsupported topology")
    assert accepted.node_count == 3
    assert accepted.node_type_counts is not None
    assert accepted.node_type_counts[1].node_type == "source"
    assert rejected.rejection_type == "ValueError"


@pytest.mark.parametrize("missing", ["run_id", "status"])
def test_attempted_runtime_requires_run_identity_and_status(missing: str) -> None:
    values: dict[str, object] = {"attempted": True, "run_id": "run-1", "status": "completed"}
    del values[missing]
    with pytest.raises(ValidationError, match="attempted"):
        RuntimeEvidence.model_validate(values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "run-1"),
        ("status", "completed"),
        ("rows_processed", 1),
        ("rows_succeeded", 1),
        ("rows_failed", 1),
        ("output_rows", 1),
    ],
)
def test_unattempted_runtime_forbids_identity_status_and_nonzero_counters(field: str, value: object) -> None:
    with pytest.raises(ValidationError, match="unattempted"):
        RuntimeEvidence.model_validate({"attempted": False, field: value})


def test_attempted_and_unattempted_runtime_shapes_are_accepted() -> None:
    assert _valid_runtime().rows_processed == 1
    assert RuntimeEvidence(attempted=False).rows_processed == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("total_records", 1),
        ("record_counts", ({"record_type": "run_started", "count": 1},)),
        ("source_operation_count", 1),
    ],
)
def test_unattempted_audit_forbids_records(field: str, value: object) -> None:
    values: dict[str, object] = {
        "attempted": False,
        "total_records": 0,
        "record_counts": (),
        "source_operation_count": 0,
        field: value,
    }
    with pytest.raises(ValidationError, match="unattempted"):
        AuditEvidence.model_validate(values)


def test_attempted_and_unattempted_audit_shapes_are_accepted() -> None:
    assert _valid_audit().record_counts[0].record_type == "run_started"
    unattempted = AuditEvidence(attempted=False, total_records=0, record_counts=(), source_operation_count=0)
    assert unattempted.total_records == 0


@pytest.mark.parametrize("missing", ["checkpoint_id", "checkpoint_sequence"])
def test_attempted_recovery_requires_checkpoint_identity(missing: str) -> None:
    values: dict[str, object] = {
        "attempted": True,
        "database_reopened": True,
        "checkpoint_id": "checkpoint-1",
        "checkpoint_sequence": 1,
        "can_resume": True,
        "source_replayed": False,
        "checkpoint_removed": True,
    }
    del values[missing]
    with pytest.raises(ValidationError, match="attempted"):
        RecoveryEvidence.model_validate(values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("checkpoint_id", "checkpoint-1"),
        ("checkpoint_sequence", 1),
        ("database_reopened", True),
        ("can_resume", True),
        ("source_replayed", True),
        ("checkpoint_removed", True),
    ],
)
def test_unattempted_recovery_forbids_checkpoint_identity_and_true_results(field: str, value: object) -> None:
    values: dict[str, object] = {
        "attempted": False,
        "database_reopened": False,
        "can_resume": False,
        "source_replayed": False,
        "checkpoint_removed": False,
        field: value,
    }
    with pytest.raises(ValidationError, match="unattempted"):
        RecoveryEvidence.model_validate(values)


def test_attempted_and_unattempted_recovery_shapes_are_accepted() -> None:
    assert _valid_recovery().checkpoint_id == "checkpoint-1"
    unattempted = RecoveryEvidence(
        attempted=False,
        database_reopened=False,
        can_resume=False,
        source_replayed=False,
        checkpoint_removed=False,
    )
    assert unattempted.checkpoint_id is None


def test_parallel_sink_finalization_recovery_pins_stable_identity_and_honest_ceiling() -> None:
    sink_recovery = _valid_sink_finalization_recovery()
    values = _valid_recovery().model_dump(mode="json")
    values["sink_finalization"] = sink_recovery.model_dump(mode="json")
    evidence = RecoveryEvidence.model_validate(values)

    assert evidence.sink_finalization == sink_recovery
    assert sink_recovery.first_effect_id_before == sink_recovery.first_effect_id_after
    assert sink_recovery.first_artifact_id_before == sink_recovery.first_artifact_id_after
    assert sink_recovery.first_attempt_ids_before == sink_recovery.first_attempt_ids_after
    assert sink_recovery.held_barrier_proven is False


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("first_effect_id_after", "e" * 64, "effect identity must be stable"),
        ("first_artifact_id_after", "e" * 64, "artifact identity must be stable"),
        ("first_attempt_ids_after", ("attempt-a", "attempt-b", "attempt-z"), "attempt identities must be stable"),
        ("second_effect_id_after", "a" * 64, "distinct effect identities"),
        ("second_artifact_id_after", "b" * 64, "distinct artifact identities"),
    ],
)
def test_parallel_sink_finalization_recovery_rejects_identity_drift(
    field: str,
    value: object,
    message: str,
) -> None:
    values = _valid_sink_finalization_recovery().model_dump(mode="json")
    values[field] = value

    with pytest.raises(ValidationError, match=message):
        ParallelSinkFinalizationRecoveryEvidence.model_validate(values)


def test_pending_sink_redrive_recovery_pins_exact_preserved_bundle_and_effect_counts() -> None:
    pending_redrive = _valid_pending_sink_redrive_recovery()
    values = _valid_recovery().model_dump(mode="json")
    values["pending_sink_redrive"] = pending_redrive.model_dump(mode="json")

    evidence = RecoveryEvidence.model_validate(values)

    assert evidence.pending_sink_redrive == pending_redrive
    assert pending_redrive.scheduler_attempt_before == pending_redrive.scheduler_attempt_after == 1
    assert pending_redrive.sink_effects_before == pending_redrive.artifacts_before == 0
    assert pending_redrive.sink_effects_after == pending_redrive.artifacts_after == 1


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("work_item_id_after", "work-drift", "preserve exact work item identity"),
        ("work_item_id_claimed", "work-drift", "preserve exact work item identity"),
        ("token_id_after", "token-drift", "preserve exact token identity"),
        ("token_id_claimed", "token-drift", "preserve exact token identity"),
        ("row_id_after", "row-drift", "preserve exact row identity"),
        ("row_id_claimed", "row-drift", "preserve exact row identity"),
        ("row_payload_hash_after", "d" * 64, "preserve exact row payload identity"),
        ("row_payload_hash_claimed", "d" * 64, "preserve exact row payload identity"),
        ("pending_sink_name_after", "other", "preserve exact sink name identity"),
        ("pending_sink_name_claimed", "other", "preserve exact sink name identity"),
        ("recover_event_work_item_id", "work-drift", "identify the exact recovered work item and token"),
        ("recover_event_token_id", "token-drift", "identify the exact recovered work item and token"),
        ("recover_event_from_lease_owner", "other-worker", "clear the exact expired lease owner"),
        ("reclaimed_lease_owner_after", "worker-before", "reclaimed by a fresh lease owner"),
        ("member_effect_id_after", "d" * 64, "member must retain the sole effect identity"),
        ("attempt_effect_ids_after", ("b" * 64, "d" * 64, "b" * 64), "attempts must retain the sole effect identity"),
        ("artifact_effect_id_after", "d" * 64, "artifact must retain the sole effect identity"),
        ("effect_attempt_ids_after", ("attempt-a", "attempt-a", "attempt-c"), "three unique sorted sink-effect attempt identities"),
    ),
)
def test_pending_sink_redrive_recovery_rejects_identity_event_and_attempt_drift(
    field: str,
    value: object,
    message: str,
) -> None:
    values = _valid_pending_sink_redrive_recovery().model_dump(mode="json")
    values[field] = value

    with pytest.raises(ValidationError, match=message):
        PendingSinkRedriveRecoveryEvidence.model_validate(values)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("scheduler_attempt_after", 2),
        ("scheduler_attempt_claimed", 2),
        ("pending_outcome_claimed", "discard"),
        ("pending_path_claimed", "error_route"),
        ("pending_error_hash_claimed", "unexpected-error"),
        ("pending_error_message_claimed", "unexpected error"),
        ("pending_error_hash_before", "unexpected-error"),
        ("pending_error_message_after", "unexpected error"),
        ("sink_effects_before", 1),
        ("publications_after", 0),
    ),
)
def test_pending_sink_redrive_recovery_rejects_non_exact_boundary_values(field: str, value: object) -> None:
    values = _valid_pending_sink_redrive_recovery().model_dump(mode="json")
    values[field] = value

    with pytest.raises(ValidationError):
        PendingSinkRedriveRecoveryEvidence.model_validate(values)


def test_sink_boundary_recovery_pins_exact_work_effect_and_resume_identity() -> None:
    proof = _valid_sink_boundary_recovery()
    values = _valid_recovery().model_dump(mode="json")
    values["sink_boundary"] = proof.model_dump(mode="json")

    evidence = RecoveryEvidence.model_validate(values)

    assert evidence.sink_boundary == proof


@pytest.mark.parametrize(
    ("mutation", "message"),
    (
        ("work-id", "preserve scheduler work identities"),
        ("effect-artifact", "preserve exact effect and member identity"),
        ("effect-state", "finalize the original effect identity"),
        ("payload-state", "transition pending-sink payloads"),
        ("payload-anchor", "pending-sink purge anchor must equal the token identity hash"),
    ),
)
def test_sink_boundary_recovery_rejects_identity_and_payload_drift(mutation: str, message: str) -> None:
    values = _valid_sink_boundary_recovery().model_dump(mode="json")
    if mutation == "work-id":
        cast(list[dict[str, object]], values["work_after"])[0]["work_item_id"] = "reminted-work"
    elif mutation == "effect-artifact":
        cast(list[dict[str, object]], values["effects_after"])[0]["artifact_id"] = "7" * 64
    elif mutation == "effect-state":
        cast(list[dict[str, object]], values["effects_after"])[0]["state"] = "in_flight"
    elif mutation == "payload-state":
        cast(list[dict[str, object]], values["work_after"])[0].update(
            row_payload_state="live",
            row_payload_anchor_sha256=None,
        )
    else:
        cast(list[dict[str, object]], values["work_after"])[0]["row_payload_anchor_sha256"] = "3" * 64

    with pytest.raises(ValidationError, match=message):
        SinkBoundaryRecoveryEvidence.model_validate(values)


def test_sink_boundary_recovery_preserves_non_token_anchor_for_already_terminal_work() -> None:
    proof = _valid_sink_boundary_recovery()
    terminal_work = proof.work_before[0].model_copy(
        update={
            "work_item_id": "work-0",
            "token_id": "token-0",
            "row_id": "row-0",
            "row_payload_sha256": "8" * 64,
            "row_payload_state": "purged",
            "row_payload_anchor_sha256": "9" * 64,
            "node_id": "barrier-1",
            "status": "terminal",
            "pending_sink_name": None,
            "pending_outcome": None,
            "pending_path": None,
            "pending_error_hash": None,
            "pending_error_message": None,
        }
    )
    values = proof.model_dump(mode="json")
    values["token_ids_before"] = ["token-0", "token-1"]
    values["token_ids_after"] = ["token-0", "token-1"]
    cast(list[dict[str, object]], values["work_before"]).insert(0, terminal_work.model_dump(mode="json"))
    cast(list[dict[str, object]], values["work_after"]).insert(0, terminal_work.model_dump(mode="json"))

    validated = SinkBoundaryRecoveryEvidence.model_validate(values)

    assert validated.work_before[0].row_payload_anchor_sha256 == "9" * 64
    assert validated.work_after[0] == validated.work_before[0]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("original_batch_id_after", "batch-drift", "preserve the original failed batch identity"),
        ("recovery_batch_id_after", "batch-original", "distinct retry batch attempt"),
        ("member_token_ids_after", ("token-0", "token-2", "token-1"), "preserve immutable ordered batch membership"),
        ("membership_unchanged", False, "Input should be True"),
    ),
)
def test_eof_aggregation_recovery_rejects_identity_and_flag_drift(
    field: str,
    value: object,
    message: str,
) -> None:
    values = _valid_aggregation_eof_recovery().model_dump(mode="json")
    values[field] = value

    with pytest.raises(ValidationError, match=message):
        AggregationEOFRecoveryEvidence.model_validate(values)


def test_eof_aggregation_recovery_rejects_duplicate_raw_member_ids() -> None:
    values = _valid_aggregation_eof_recovery().model_dump(mode="json")
    values["member_token_ids_before"] = ("token-0", "token-0", "token-2")
    values["member_token_ids_after"] = ("token-0", "token-0", "token-2")

    with pytest.raises(ValidationError, match="exactly three unique batch members"):
        AggregationEOFRecoveryEvidence.model_validate(values)


@pytest.mark.parametrize(
    ("mutation", "message"),
    (
        ("wrong-attempt", "failed-attempt then completed-retry"),
        ("missing-member", "exact three-member membership"),
        ("stable-member-drift", "reuse exact stable member identity and order"),
        ("invalid-ordinal", "ordinals must be dense from zero"),
    ),
)
def test_eof_aggregation_recovery_rejects_invalid_final_batch_evidence(mutation: str, message: str) -> None:
    values = _valid_aggregation_eof_recovery().model_dump(mode="json")
    batches = cast(list[dict[str, object]], values["final_batches"])
    if mutation == "wrong-attempt":
        batches[1]["attempt"] = 2
    elif mutation == "missing-member":
        batches[1]["members"] = cast(list[object], batches[1]["members"])[:2]
    elif mutation == "stable-member-drift":
        members = cast(list[dict[str, object]], batches[1]["members"])
        members[2]["token_key"] = "primary:99#0"
    else:
        members = cast(list[dict[str, object]], batches[1]["members"])
        members[0]["ordinal"] = 1

    with pytest.raises(ValidationError, match=message):
        AggregationEOFRecoveryEvidence.model_validate(values)


def test_terminal_resume_idempotence_pins_terminal_equivalence_and_every_no_mutation_view() -> None:
    proof = _valid_terminal_resume_idempotence()
    values = _valid_recovery().model_dump(mode="json")
    values["terminal_resume_idempotence"] = proof.model_dump(mode="json")

    evidence = RecoveryEvidence.model_validate(values)

    assert evidence.terminal_resume_idempotence == proof
    assert proof.control_terminal_projection == proof.resumed_terminal_projection
    assert proof.fresh_object_lifetimes == 4
    assert proof.database_sha256_before == proof.database_sha256_after
    assert proof.durable_records_sha256_before == proof.durable_records_sha256_after
    assert proof.portable_export_sha256_before == proof.portable_export_sha256_after
    assert proof.output_tree_sha256_before == proof.output_tree_sha256_after
    assert proof.artifact_digests_before == proof.artifact_digests_after


def test_terminal_resume_case_requires_manifest_pinned_full_history_hash() -> None:
    manifest = load_manifest()
    case = next(
        case
        for scenario in manifest.scenarios
        if scenario.id == "checkpoint-deterministic-resume"
        for case in scenario.cases
        if case.id == "reopen-resume"
    )
    values = case.model_dump(mode="json")
    expected = cast(dict[str, object], values["expected"])
    expected.pop("resumed_full_projection_sha256", None)

    with pytest.raises(ValidationError, match="terminal-resume recovery requires a pinned full-history hash"):
        HarnessCaseSpec.model_validate(values)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("second_resume_error_run_id", "run-other", "same completed run"),
        ("database_sha256_after", "2" * 64, "database bytes"),
        ("durable_records_sha256_after", "2" * 64, "durable records"),
        ("portable_export_sha256_after", "2" * 64, "portable export"),
        ("output_tree_sha256_after", "2" * 64, "output tree"),
        ("artifact_digests_after", ({"path": "output.jsonl", "sha256": "2" * 64},), "artifact bytes"),
        ("zero_mutation", False, "Input should be True"),
    ),
)
def test_terminal_resume_idempotence_rejects_identity_and_no_mutation_drift(
    field: str,
    value: object,
    message: str,
) -> None:
    values = _valid_terminal_resume_idempotence().model_dump(mode="json")
    values[field] = value

    with pytest.raises(ValidationError, match=message):
        corpus_schema.TerminalResumeIdempotenceEvidence.model_validate(values)


def test_terminal_resume_idempotence_rejects_semantic_terminal_drift() -> None:
    values = _valid_terminal_resume_idempotence().model_dump(mode="json")
    resumed = cast(dict[str, object], values["resumed_terminal_projection"])
    sink_outputs = cast(list[dict[str, object]], resumed["sink_outputs"])
    sink_outputs[0]["rows"] = ('{"count":2,"value":60}',)

    with pytest.raises(ValidationError, match="terminal projections must be exactly equal"):
        corpus_schema.TerminalResumeIdempotenceEvidence.model_validate(values)


@pytest.mark.parametrize(
    ("field", "bad_key", "message"),
    (
        ("terminal_node_states", "node-key-drift", "terminal node-state key"),
        ("terminal_scheduler_work", "work-key-drift", "terminal scheduler-work key"),
    ),
)
def test_terminal_equivalence_projection_rejects_derived_key_drift(
    field: str,
    bad_key: str,
    message: str,
) -> None:
    values = _valid_terminal_equivalence_projection()
    records = cast(tuple[dict[str, object], ...], values[field])
    records[0]["key"] = bad_key

    with pytest.raises(ValidationError, match=message):
        corpus_schema.TerminalEquivalenceProjection.model_validate(values)


def test_terminal_equivalence_projection_rejects_completed_batch_key_drift() -> None:
    values = _valid_terminal_equivalence_projection()
    values["completed_batches"] = (
        {
            "key": "batch-key-drift",
            "aggregation_node_key": "aggregation:eof_sum@stable",
            "trigger_type": "end_of_source",
            "trigger_reason": None,
            "member_token_keys": ("primary:0#0",),
        },
    )

    with pytest.raises(ValidationError, match="terminal batch key"):
        corpus_schema.TerminalEquivalenceProjection.model_validate(values)


@pytest.mark.parametrize(
    "field",
    (
        "parent_token_ids",
        "child_token_ids",
        "expand_group_ids",
        "scheduler_work_ids",
        "parent_scheduler_work_ids",
        "child_scheduler_work_ids",
    ),
)
def test_expansion_recovery_rejects_pre_post_identity_drift(field: str) -> None:
    values = _valid_expansion_child_enqueue_recovery().model_dump(mode="json")
    after_field = f"{field}_after"
    after = cast(list[str], values[after_field])
    after[-1] = f"{after[-1]}-drift"

    with pytest.raises(ValidationError, match=r"must preserve .* identities"):
        ExpansionChildEnqueueRecoveryEvidence.model_validate(values)


@pytest.mark.parametrize(
    "field",
    (
        "parent_token_ids",
        "child_token_ids",
        "expand_group_ids",
        "scheduler_work_ids",
        "parent_scheduler_work_ids",
        "child_scheduler_work_ids",
    ),
)
def test_expansion_recovery_rejects_duplicate_identities(field: str) -> None:
    values = _valid_expansion_child_enqueue_recovery().model_dump(mode="json")
    before_field = f"{field}_before"
    after_field = f"{field}_after"
    duplicated = cast(list[str], values[before_field])
    duplicated[-1] = duplicated[0]
    values[after_field] = duplicated

    with pytest.raises(ValidationError, match=r"requires unique .* identities"):
        ExpansionChildEnqueueRecoveryEvidence.model_validate(values)


@pytest.mark.parametrize(
    ("mutation", "message"),
    (
        ("missing-parent", "exactly 3 parents, 6 children, and 3 groups"),
        ("missing-scheduler", "exactly nine stable scheduler work identities"),
        ("token-overlap", "parent and child token identities must be disjoint"),
        ("wrong-work-cardinality", "exactly 3 parent and 6 child scheduler identities"),
        ("wrong-work-partition", "exactly partition parent and child work"),
        ("wrong-group-shape", "exact 2/1/3 child groups"),
        ("invalid-child-ordinal", "ordinals must be dense from zero"),
        ("false-identity-flag", "Input should be True"),
    ),
)
def test_expansion_recovery_rejects_inexact_partition_cardinality_and_shape(mutation: str, message: str) -> None:
    values = _valid_expansion_child_enqueue_recovery().model_dump(mode="json")
    if mutation == "missing-parent":
        values["parent_token_ids_before"] = cast(list[str], values["parent_token_ids_before"])[:2]
        values["parent_token_ids_after"] = cast(list[str], values["parent_token_ids_after"])[:2]
    elif mutation == "missing-scheduler":
        values["scheduler_work_ids_before"] = cast(list[str], values["scheduler_work_ids_before"])[:-1]
        values["scheduler_work_ids_after"] = cast(list[str], values["scheduler_work_ids_after"])[:-1]
    elif mutation == "token-overlap":
        child_ids = cast(list[str], values["child_token_ids_before"])
        child_ids[0] = cast(list[str], values["parent_token_ids_before"])[0]
        values["child_token_ids_after"] = child_ids
    elif mutation == "wrong-work-cardinality":
        parent_work = cast(list[str], values["parent_scheduler_work_ids_before"])
        child_work = cast(list[str], values["child_scheduler_work_ids_before"])
        values["parent_scheduler_work_ids_before"] = parent_work[:2]
        values["parent_scheduler_work_ids_after"] = parent_work[:2]
        values["child_scheduler_work_ids_before"] = [parent_work[2], *child_work]
        values["child_scheduler_work_ids_after"] = [parent_work[2], *child_work]
    elif mutation == "wrong-work-partition":
        child_work = cast(list[str], values["child_scheduler_work_ids_before"])
        child_work[0] = cast(list[str], values["parent_scheduler_work_ids_before"])[0]
        values["child_scheduler_work_ids_after"] = child_work
    elif mutation == "wrong-group-shape":
        expansions = cast(list[dict[str, object]], values["final_expansions"])
        expansions[0], expansions[1] = expansions[1], expansions[0]
    elif mutation == "invalid-child-ordinal":
        expansions = cast(list[dict[str, object]], values["final_expansions"])
        children = cast(list[dict[str, object]], expansions[0]["children"])
        children[0]["ordinal"] = 1
    else:
        values["scheduler_identity_unchanged"] = False

    with pytest.raises(ValidationError, match=message):
        ExpansionChildEnqueueRecoveryEvidence.model_validate(values)


@pytest.mark.parametrize(
    "seams",
    (
        ("sink_finalization", "aggregation_eof"),
        ("sink_finalization", "expansion_child_enqueue"),
        ("sink_finalization", "pending_sink_redrive"),
        ("sink_finalization", "sink_boundary"),
        ("sink_finalization", "terminal_resume_idempotence"),
        ("aggregation_eof", "expansion_child_enqueue"),
        ("aggregation_eof", "pending_sink_redrive"),
        ("aggregation_eof", "terminal_resume_idempotence"),
        ("expansion_child_enqueue", "pending_sink_redrive"),
        ("expansion_child_enqueue", "terminal_resume_idempotence"),
        ("pending_sink_redrive", "terminal_resume_idempotence"),
        (
            "sink_finalization",
            "aggregation_eof",
            "expansion_child_enqueue",
            "pending_sink_redrive",
            "sink_boundary",
            "terminal_resume_idempotence",
        ),
    ),
)
def test_recovery_evidence_rejects_multiple_seam_specific_proofs(seams: tuple[str, ...]) -> None:
    proofs = {
        "sink_finalization": _valid_sink_finalization_recovery(),
        "aggregation_eof": _valid_aggregation_eof_recovery(),
        "expansion_child_enqueue": _valid_expansion_child_enqueue_recovery(),
        "pending_sink_redrive": _valid_pending_sink_redrive_recovery(),
        "sink_boundary": _valid_sink_boundary_recovery(),
        "terminal_resume_idempotence": _valid_terminal_resume_idempotence(),
    }
    values = _valid_recovery().model_dump(mode="json")
    for seam in seams:
        values[seam] = proofs[seam].model_dump(mode="json")

    with pytest.raises(ValidationError, match="at most one seam-specific proof"):
        RecoveryEvidence.model_validate(values)


@pytest.mark.parametrize(
    ("seam", "proof"),
    (
        ("sink_finalization", _valid_sink_finalization_recovery()),
        ("aggregation_eof", _valid_aggregation_eof_recovery()),
        ("expansion_child_enqueue", _valid_expansion_child_enqueue_recovery()),
        ("pending_sink_redrive", _valid_pending_sink_redrive_recovery()),
        ("sink_boundary", _valid_sink_boundary_recovery()),
        ("terminal_resume_idempotence", _valid_terminal_resume_idempotence()),
    ),
)
@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("database_reopened", False),
        ("can_resume", False),
        ("source_replayed", True),
        ("checkpoint_removed", False),
    ),
)
def test_seam_specific_recovery_rejects_contradictory_public_resume_flags(
    seam: str,
    proof: BaseModel,
    field: str,
    value: bool,
) -> None:
    values = _valid_recovery().model_dump(mode="json")
    values[seam] = proof.model_dump(mode="json")
    values[field] = value

    with pytest.raises(ValidationError, match="requires successful fresh public resume flags"):
        RecoveryEvidence.model_validate(values)


@pytest.mark.parametrize(
    ("field", "proof"),
    (
        ("sink_finalization", _valid_sink_finalization_recovery()),
        ("aggregation_eof", _valid_aggregation_eof_recovery()),
        ("expansion_child_enqueue", _valid_expansion_child_enqueue_recovery()),
        ("pending_sink_redrive", _valid_pending_sink_redrive_recovery()),
        ("sink_boundary", _valid_sink_boundary_recovery()),
        ("terminal_resume_idempotence", _valid_terminal_resume_idempotence()),
    ),
)
def test_unattempted_recovery_forbids_seam_specific_proof(field: str, proof: BaseModel) -> None:
    values: dict[str, object] = {
        "attempted": False,
        "database_reopened": False,
        "can_resume": False,
        "source_replayed": False,
        "checkpoint_removed": False,
        field: proof.model_dump(mode="json"),
    }
    with pytest.raises(ValidationError, match="unattempted"):
        RecoveryEvidence.model_validate(values)


def test_scenario_run_evidence_accepts_the_complete_observed_shape() -> None:
    evidence = ScenarioRunEvidence(
        schema_version=2,
        scenario_id="linear",
        case_id="happy-path",
        fixture_sha256="fixture-sha",
        config=ConfigEvidence(loaded=True, settings_sha256="settings-sha"),
        graph=GraphEvidence(
            accepted=True,
            node_count=3,
            edge_count=2,
            node_type_counts=(
                {"node_type": "sink", "count": 1},
                {"node_type": "source", "count": 2},
            ),
            edge_labels=("on_success", "on_success"),
            topology_hash="topology-sha",
        ),
        runtime=_valid_runtime(),
        audit=_valid_audit(),
        recovery=_valid_recovery(),
        completed_stages=("config", "build", "runtime", "audit", "recovery"),
    )
    assert evidence.scenario_id == "linear"
    assert evidence.completed_stages[-1] == "recovery"


def test_manifest_verdict_is_complete_only_for_pass_or_not_applicable_cells() -> None:
    passing = EvidenceCell(status="pass", evidence=("evidence-1",))
    not_applicable = EvidenceCell(status="not_applicable", reason="not part of this scenario")
    assert _manifest(passing, not_applicable).verdict == "complete"

    for status in ("partial", "fail", "unknown"):
        gap = EvidenceCell(
            status=status,
            reason="coverage gap",
            owner_issue="elspeth-0123456789",
            exit_gate="focused regression passes",
        )
        assert _manifest(gap).verdict == "not_complete"


def valid_manifest_dict() -> dict[str, object]:
    loaded = yaml.safe_load(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return cast(dict[str, object], loaded)


def write_manifest(tmp_path: Path, raw: object) -> Path:
    path = tmp_path / "manifest.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return path


def _raw_scenarios(raw: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], raw["scenarios"])


def _raw_dimensions(scenario: dict[str, object]) -> dict[str, dict[str, object]]:
    return cast(dict[str, dict[str, object]], scenario["dimensions"])


def _raw_evidence(raw: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], raw["evidence"])


def _case_dict(case_id: str = "happy-path") -> dict[str, object]:
    return {
        "id": case_id,
        "workflow": "run",
        "fixture": "linear/happy-path.yaml",
        "input_fixtures": {"primary": "linear/input.csv"},
        "output_artifacts": {"output": "output.jsonl"},
        "expected": {
            "kind": "summary",
            "status": "completed",
            "output_rows": 3,
            "required_audit_record_types": ["run"],
        },
    }


def _add_harness_evidence(raw: dict[str, object], locator: str) -> str:
    evidence_id = f"harness-{locator.replace(':', '-')}"
    _raw_evidence(raw).append(
        {
            "id": evidence_id,
            "kind": "harness",
            "locator": locator,
            "claim": "Exercises a registered DAG scenario case",
            "stages": ["config", "build", "runtime", "audit"],
        }
    )
    return evidence_id


def _remove_harness_evidence(raw: dict[str, object], locator: str) -> None:
    removed_ids = {
        cast(str, evidence["id"])
        for evidence in _raw_evidence(raw)
        if evidence.get("kind") == "harness" and evidence.get("locator") == locator
    }
    raw["evidence"] = [evidence for evidence in _raw_evidence(raw) if evidence.get("id") not in removed_ids]
    for scenario in _raw_scenarios(raw):
        for cell in _raw_dimensions(scenario).values():
            cell["evidence"] = [evidence_id for evidence_id in cast(list[str], cell.get("evidence", [])) if evidence_id not in removed_ids]


def _clear_registered_linear_cases(raw: dict[str, object]) -> dict[str, object]:
    scenario = _raw_scenarios(raw)[0]
    for registered_case in cast(list[dict[str, object]], scenario["cases"]):
        _remove_harness_evidence(raw, f"linear:{registered_case['id']}")
    scenario["cases"] = []
    _raw_dimensions(scenario)["recovery"] = {
        "status": "unknown",
        "reason": "No complete database-reopen recovery case exists for this scenario.",
        "owner_issue": "elspeth-ef29ef6ba4",
        "exit_gate": "The scenario corpus case passes database-reopen and public-resume assertions without duplicate work.",
    }
    return scenario


def _register_linear_case(raw: dict[str, object], case: dict[str, object]) -> None:
    scenario = _clear_registered_linear_cases(raw)
    scenario["cases"] = [case]
    evidence_id = _add_harness_evidence(raw, f"linear:{case['id']}")
    for dimension in ("runtime", "audit"):
        cell = deepcopy(_raw_dimensions(scenario)[dimension])
        cell["evidence"] = [*cast(list[str], cell.get("evidence", [])), evidence_id]
        _raw_dimensions(scenario)[dimension] = cell


def test_manifest_has_exact_inventory_status_matrix_and_registered_cases() -> None:
    manifest = load_manifest()

    assert manifest.schema_version == 2
    assert manifest.criteria_ref == "docs/architecture/dag/completeness-criteria.md"
    assert tuple((scenario.id, scenario.title) for scenario in manifest.scenarios) == EXPECTED_SCENARIOS
    assert tuple(scenario.ordinal for scenario in manifest.scenarios) == tuple(range(1, 16))
    assert tuple(scenario.id for scenario in manifest.scenarios) == tuple(EXPECTED_STATUS_MATRIX)
    for scenario in manifest.scenarios:
        assert tuple(scenario.dimensions) == EXPECTED_DIMENSIONS
        assert tuple(cell.status for cell in scenario.dimensions.values()) == EXPECTED_STATUS_MATRIX[scenario.id]
    assert tuple((scenario.id, case.id) for scenario, case in iter_harness_cases(manifest)) == (
        ("linear", "happy-path"),
        ("linear", "reopen-after-source"),
        ("multiple-independent-sources", "independent-roots"),
        ("multiple-independent-sources", "independent-roots-reopen-resume"),
        ("multiple-independent-sources", "two-source-parallel-regions"),
        ("multi-source-queue-fan-in", "queued-fan-in"),
        ("multi-source-queue-fan-in", "queued-fan-in-reopen-resume"),
        ("conditional-routing", "two-way-gate"),
        ("conditional-routing", "error-route-and-discard"),
        ("conditional-routing", "route-reopen-resume"),
        ("conditional-routing", "route-reopen-resume-second-sink"),
        ("fork-multiple-terminals-partial-failure", "one-terminal-fails"),
        ("fork-multiple-terminals-partial-failure", "reopen-after-partial-terminal"),
        *(("fork-coalesce-policies", case_id) for case_id in B2_COALESCE_REGISTERED_CASE_IDS),
        ("sequential-nested-fork-coalesce", "two-sequential-require-all"),
        ("sequential-nested-fork-coalesce", "reopen-terminal-publication"),
        ("parallel-coalesces", "two-parallel-require-all"),
        ("parallel-coalesces", "resume-after-left-finalize"),
        ("aggregation-immutable-batch", "resume-after-eof-flush-fault"),
        ("aggregation-immutable-batch", "eof-immutable-membership"),
        ("row-expansion-parent-child-recovery", "resume-after-child-enqueue"),
        ("row-expansion-parent-child-recovery", "json-explode-parent-child"),
        ("row-union-interleave", "two-variant-ab"),
        ("row-union-interleave", "two-variant-ab-reopen-resume"),
        ("retry-quarantine-discard-routed-errors", "retry-then-success"),
        ("retry-quarantine-discard-routed-errors", "source-quarantine-routed"),
        ("retry-quarantine-discard-routed-errors", "transform-discard"),
        ("retry-quarantine-discard-routed-errors", "transform-error-route"),
        ("retry-quarantine-discard-routed-errors", "retry-success-reopen-resume"),
        ("sink-write-pending-redrive", "write-once"),
        ("sink-write-pending-redrive", "pending-redrive-reopen"),
        ("checkpoint-deterministic-resume", "reopen-resume"),
    )
    assert manifest.verdict == "not_complete"


def test_manifest_pins_every_exact_current_assessment_evidence_record() -> None:
    manifest = load_manifest()

    assessment_evidence = tuple((reference.id, reference.locator) for reference in manifest.evidence if reference.kind == "pytest")
    harness_evidence = tuple(
        (reference.id, reference.locator, reference.stages) for reference in manifest.evidence if reference.kind == "harness"
    )
    assert assessment_evidence == EXPECTED_ASSESSMENT_EVIDENCE
    assert harness_evidence == EXPECTED_HARNESS_EVIDENCE
    assert len(manifest.evidence) == 114
    assert len(assessment_evidence) == 63
    assert len(harness_evidence) == 51
    assert len({reference.id for reference in manifest.evidence}) == 114
    assert len({reference.locator for reference in manifest.evidence}) == 114
    normalized_registry = json.dumps(
        [reference.model_dump(mode="json") for reference in manifest.evidence],
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    assert hashlib.sha256(normalized_registry).hexdigest() == EXPECTED_EVIDENCE_REGISTRY_SHA256


def test_registered_cases_and_harness_references_have_exact_atomic_parity() -> None:
    manifest = load_manifest()
    cases = tuple((scenario.id, case.model_dump(mode="json")) for scenario, case in iter_harness_cases(manifest))
    assert tuple((scenario_id, case["id"]) for scenario_id, case in cases) == (
        ("linear", "happy-path"),
        ("linear", "reopen-after-source"),
        ("multiple-independent-sources", "independent-roots"),
        ("multiple-independent-sources", "independent-roots-reopen-resume"),
        ("multiple-independent-sources", "two-source-parallel-regions"),
        ("multi-source-queue-fan-in", "queued-fan-in"),
        ("multi-source-queue-fan-in", "queued-fan-in-reopen-resume"),
        ("conditional-routing", "two-way-gate"),
        ("conditional-routing", "error-route-and-discard"),
        ("conditional-routing", "route-reopen-resume"),
        ("conditional-routing", "route-reopen-resume-second-sink"),
        ("fork-multiple-terminals-partial-failure", "one-terminal-fails"),
        ("fork-multiple-terminals-partial-failure", "reopen-after-partial-terminal"),
        *(("fork-coalesce-policies", case_id) for case_id in B2_COALESCE_REGISTERED_CASE_IDS),
        ("sequential-nested-fork-coalesce", "two-sequential-require-all"),
        ("sequential-nested-fork-coalesce", "reopen-terminal-publication"),
        ("parallel-coalesces", "two-parallel-require-all"),
        ("parallel-coalesces", "resume-after-left-finalize"),
        ("aggregation-immutable-batch", "resume-after-eof-flush-fault"),
        ("aggregation-immutable-batch", "eof-immutable-membership"),
        ("row-expansion-parent-child-recovery", "resume-after-child-enqueue"),
        ("row-expansion-parent-child-recovery", "json-explode-parent-child"),
        ("row-union-interleave", "two-variant-ab"),
        ("row-union-interleave", "two-variant-ab-reopen-resume"),
        ("retry-quarantine-discard-routed-errors", "retry-then-success"),
        ("retry-quarantine-discard-routed-errors", "source-quarantine-routed"),
        ("retry-quarantine-discard-routed-errors", "transform-discard"),
        ("retry-quarantine-discard-routed-errors", "transform-error-route"),
        ("retry-quarantine-discard-routed-errors", "retry-success-reopen-resume"),
        ("sink-write-pending-redrive", "write-once"),
        ("sink-write-pending-redrive", "pending-redrive-reopen"),
        ("checkpoint-deterministic-resume", "reopen-resume"),
    )
    normalized_cases = json.dumps(cases, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(normalized_cases).hexdigest() == EXPECTED_CASE_REGISTRY_SHA256
    linear_case = cases[0][1]
    assert linear_case["input_fixtures"] == {"primary": "linear/input.csv"}
    assert linear_case["output_artifacts"] == {"output": {"filename": "output.jsonl", "presence": "required"}}
    assert linear_case["expected"]["kind"] == "exact"
    assert cases[-1][1]["expected"]["kind"] == "summary"
    assert all("input_fixture" not in case for _scenario_id, case in cases)

    referenced_cells = {
        reference.id: tuple(
            (scenario.id, dimension)
            for scenario in manifest.scenarios
            for dimension, cell in scenario.dimensions.items()
            if reference.id in cell.evidence
        )
        for reference in manifest.evidence
        if reference.kind == "harness"
    }
    assert referenced_cells == {
        "harness-linear-happy-path": (("linear", "runtime"), ("linear", "audit")),
        "harness-linear-reopen-after-source": (("linear", "recovery"),),
        "harness-multiple-independent-sources-independent-roots": (
            ("multiple-independent-sources", "config"),
            ("multiple-independent-sources", "build"),
            ("multiple-independent-sources", "runtime"),
            ("multiple-independent-sources", "audit"),
        ),
        "harness-multiple-independent-sources-independent-roots-reopen-resume": (("multiple-independent-sources", "recovery"),),
        "harness-multiple-independent-sources-two-source-parallel-regions": (
            ("multiple-independent-sources", "build"),
            ("multiple-independent-sources", "runtime"),
        ),
        "harness-multi-source-queue-fan-in-queued-fan-in": (
            ("multi-source-queue-fan-in", "config"),
            ("multi-source-queue-fan-in", "build"),
            ("multi-source-queue-fan-in", "runtime"),
            ("multi-source-queue-fan-in", "audit"),
        ),
        "harness-multi-source-queue-fan-in-queued-fan-in-reopen-resume": (("multi-source-queue-fan-in", "recovery"),),
        "harness-conditional-routing-two-way-gate": (
            ("conditional-routing", "config"),
            ("conditional-routing", "build"),
            ("conditional-routing", "runtime"),
            ("conditional-routing", "audit"),
        ),
        "harness-conditional-routing-error-route-and-discard": (
            ("conditional-routing", "config"),
            ("conditional-routing", "build"),
            ("conditional-routing", "runtime"),
            ("conditional-routing", "audit"),
        ),
        "harness-conditional-routing-route-reopen-resume": (("conditional-routing", "recovery"),),
        "harness-conditional-routing-route-reopen-resume-second-sink": (("conditional-routing", "recovery"),),
        "harness-fork-multiple-terminals-partial-failure-one-terminal-fails": (
            ("fork-multiple-terminals-partial-failure", "runtime"),
            ("fork-multiple-terminals-partial-failure", "audit"),
        ),
        "harness-fork-multiple-terminals-partial-failure-reopen-after-partial-terminal": (
            ("fork-multiple-terminals-partial-failure", "recovery"),
        ),
        **{
            f"harness-fork-coalesce-policies-{case_id}": (
                (("fork-coalesce-policies", "recovery"),)
                if case_id == "require-all-nested-reopen-after-coalesce"
                else (
                    (
                        ("fork-coalesce-policies", "config"),
                        ("fork-coalesce-policies", "build"),
                        ("fork-coalesce-policies", "runtime"),
                        ("fork-coalesce-policies", "audit"),
                    )
                    if case_id == "union-collision-fail"
                    else (
                        ("fork-coalesce-policies", "config"),
                        ("fork-coalesce-policies", "build"),
                        ("fork-coalesce-policies", "runtime"),
                    )
                )
            )
            for case_id in B2_COALESCE_REGISTERED_CASE_IDS
        },
        "harness-sequential-nested-fork-coalesce-two-sequential-require-all": (
            ("sequential-nested-fork-coalesce", "build"),
            ("sequential-nested-fork-coalesce", "runtime"),
        ),
        "harness-sequential-nested-fork-coalesce-reopen-terminal-publication": (("sequential-nested-fork-coalesce", "recovery"),),
        "harness-parallel-coalesces-two-parallel-require-all": (
            ("parallel-coalesces", "build"),
            ("parallel-coalesces", "runtime"),
        ),
        "harness-parallel-coalesces-resume-after-left-finalize": (("parallel-coalesces", "recovery"),),
        "harness-aggregation-immutable-batch-eof-immutable-membership": (
            ("aggregation-immutable-batch", "runtime"),
            ("aggregation-immutable-batch", "audit"),
        ),
        "harness-aggregation-immutable-batch-resume-after-eof-flush-fault": (("aggregation-immutable-batch", "recovery"),),
        "harness-row-expansion-parent-child-recovery-json-explode-parent-child": (
            ("row-expansion-parent-child-recovery", "runtime"),
            ("row-expansion-parent-child-recovery", "audit"),
        ),
        "harness-row-expansion-parent-child-recovery-resume-after-child-enqueue": (("row-expansion-parent-child-recovery", "recovery"),),
        "harness-row-union-interleave-two-variant-ab": (
            ("row-union-interleave", "config"),
            ("row-union-interleave", "build"),
            ("row-union-interleave", "runtime"),
        ),
        "harness-row-union-interleave-two-variant-ab-reopen-resume": (("row-union-interleave", "recovery"),),
        **{
            f"harness-retry-quarantine-discard-routed-errors-{case_id}": (
                ("retry-quarantine-discard-routed-errors", "runtime"),
                ("retry-quarantine-discard-routed-errors", "audit"),
            )
            for case_id in ("retry-then-success", "source-quarantine-routed", "transform-discard", "transform-error-route")
        },
        "harness-retry-quarantine-discard-routed-errors-retry-success-reopen-resume": (
            ("retry-quarantine-discard-routed-errors", "recovery"),
        ),
        "harness-sink-write-pending-redrive-write-once": (
            ("sink-write-pending-redrive", "runtime"),
            ("sink-write-pending-redrive", "audit"),
        ),
        "harness-sink-write-pending-redrive-pending-redrive-reopen": (("sink-write-pending-redrive", "recovery"),),
        "harness-checkpoint-deterministic-resume-reopen-resume": (
            ("checkpoint-deterministic-resume", "runtime"),
            ("checkpoint-deterministic-resume", "audit"),
            ("checkpoint-deterministic-resume", "recovery"),
        ),
    }


def test_exact_case_plugin_provenance_pins_match_registered_classes(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = install_corpus_plugin_manager(monkeypatch)
    transform_classes = {plugin.name: plugin for plugin in manager.get_transforms()}
    plugin_classes = {
        **{("source", plugin.name): plugin for plugin in manager.get_sources()},
        **{
            (node_type, plugin_name): plugin
            for plugin_name, plugin in transform_classes.items()
            for node_type in ("transform", "aggregation", "collector")
        },
        **{("sink", plugin.name): plugin for plugin in manager.get_sinks()},
    }
    declared_hashes: dict[str, str] = {}
    live_hashes: dict[str, str | None] = {}
    unhashed_plugin_nodes: set[tuple[str, str]] = set()

    for scenario, case in iter_harness_cases(load_manifest()):
        if not isinstance(case.expected, RunExpectation):
            continue
        for record in case.expected.projection.audit_records:
            if record.record_type != "node":
                continue
            material = json.loads(record.material)
            declared_hash = material["source_file_hash"]
            if declared_hash is None:
                unhashed_plugin_nodes.add((material["node_type"], material["plugin_name"]))
                continue
            pin_key = f"{scenario.id}:{case.id}:{record.key}"
            plugin_class = plugin_classes[(material["node_type"], material["plugin_name"])]
            declared_hashes[pin_key] = declared_hash
            live_hashes[pin_key] = plugin_class.source_file_hash

    assert declared_hashes
    assert declared_hashes == live_hashes
    assert plugin_classes[("aggregation", "batch_stats")] is transform_classes["batch_stats"]
    assert plugin_classes[("collector", "batch_stats")] is transform_classes["batch_stats"]
    assert plugin_classes[("sink", "dag_corpus_always_fail_sink")].source_file_hash == plugin_classes[("sink", "json")].source_file_hash
    assert ("aggregation", "dag_corpus_eof_batch_sum") in unhashed_plugin_nodes


def _corpus_rows() -> list[PipelineRow]:
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(
            FieldContract("id", "id", int, False, "inferred"),
            FieldContract("value", "value", int, False, "inferred"),
        ),
        locked=True,
    )
    return [
        PipelineRow({"id": 1, "value": 10}, contract),
        PipelineRow({"id": 2, "value": 20}, contract),
        PipelineRow({"id": 3, "value": 30}, contract),
    ]


def test_corpus_plugin_manager_exposes_builtins_and_custom_through_public_instantiation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = install_corpus_plugin_manager(monkeypatch)
    input_path = tmp_path / "input.csv"
    input_path.write_bytes(EXPECTED_INPUT_CSV)

    csv_source = manager.create_source(
        "csv",
        {
            "path": str(input_path),
            "on_validation_failure": "discard",
            "schema": {"mode": "fixed", "fields": ["id: int", "value: int"]},
        },
    )
    passthrough = manager.create_transform("passthrough", {"schema": {"mode": "observed"}})
    json_sink = manager.create_sink(
        "json",
        {"path": str(tmp_path / "output.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}},
    )
    custom = manager.create_transform(
        "dag_corpus_fail_once_eof_batch",
        {"fault_marker_path": str(tmp_path / "fault.marker")},
    )
    always_error = manager.create_transform("dag_corpus_always_error", {"schema": {"mode": "observed"}})
    branch_loss = manager.create_transform("dag_corpus_branch_loss", {"schema": {"mode": "observed"}})
    always_fail = manager.create_sink(
        "dag_corpus_always_fail_sink",
        {"path": str(tmp_path / "failing.jsonl"), "format": "jsonl", "schema": {"mode": "observed"}},
    )

    assert (csv_source.name, passthrough.name, json_sink.name, custom.name, always_error.name, branch_loss.name, always_fail.name) == (
        "csv",
        "passthrough",
        "json",
        "dag_corpus_fail_once_eof_batch",
        "dag_corpus_always_error",
        "dag_corpus_branch_loss",
        "dag_corpus_always_fail_sink",
    )
    registered_transform: object = manager.get_transform_by_name("dag_corpus_fail_once_eof_batch")
    assert registered_transform is CorpusFailOnceEOFBatchTransform
    registered_always_error: object = manager.get_transform_by_name("dag_corpus_always_error")
    assert registered_always_error is CorpusAlwaysErrorTransform
    registered_branch_loss: object = manager.get_transform_by_name("dag_corpus_branch_loss")
    assert registered_branch_loss is CorpusBranchLossTransform
    registered_always_fail: object = manager.get_sink_by_name("dag_corpus_always_fail_sink")
    assert registered_always_fail is CorpusAlwaysFailSink
    assert manager_module.get_shared_plugin_manager() is manager


def test_corpus_transform_declares_exact_schema_and_runtime_contract() -> None:
    # `input_schema` is a property on BaseTransform; a class-body assignment is
    # redirected to `_declared_input_schema` by __init_subclass__ so that reads
    # route through self-created-field demotion (elspeth-d6eeb3a71d). Asserting
    # the backing store is what "declares CorpusInputSchema" now means —
    # asserting `.input_schema` at CLASS level would only prove the property was
    # shadowed, which is the bug that redirect exists to prevent.
    assert issubclass(CorpusInputSchema, PluginSchema)
    assert CorpusInputSchema.model_fields["id"].annotation is int
    assert CorpusInputSchema.model_fields["value"].annotation is int
    assert issubclass(CorpusOutputSchema, PluginSchema)
    assert CorpusOutputSchema.model_fields["value"].annotation is int
    assert CorpusOutputSchema.model_fields["count"].annotation is int
    assert CorpusFailOnceEOFBatchTransform.name == "dag_corpus_fail_once_eof_batch"
    assert CorpusFailOnceEOFBatchTransform.determinism is Determinism.DETERMINISTIC
    assert CorpusFailOnceEOFBatchTransform._declared_input_schema is CorpusInputSchema
    assert CorpusFailOnceEOFBatchTransform.output_schema is CorpusOutputSchema
    assert CorpusFailOnceEOFBatchTransform.is_batch_aware is True
    assert CorpusFailOnceEOFBatchTransform.on_error == "discard"
    assert CorpusAlwaysErrorTransform.name == "dag_corpus_always_error"
    assert CorpusAlwaysErrorTransform.determinism is Determinism.DETERMINISTIC
    assert CorpusAlwaysErrorTransform._declared_input_schema is CorpusInputSchema
    assert CorpusAlwaysErrorTransform.output_schema is CorpusInputSchema
    assert CorpusAlwaysErrorTransform.on_error == "discard"
    assert CorpusBranchLossTransform.name == "dag_corpus_branch_loss"
    assert CorpusBranchLossTransform.determinism is Determinism.DETERMINISTIC
    assert CorpusBranchLossTransform._declared_input_schema is CorpusInputSchema
    assert CorpusBranchLossTransform.output_schema is None
    assert CorpusBranchLossTransform.on_error == "discard"


def test_corpus_always_error_transform_returns_stable_non_retryable_error() -> None:
    result = CorpusAlwaysErrorTransform({"schema": {"mode": "observed"}}).process(_corpus_rows()[0], object())

    assert result.status == "error"
    assert result.reason == {
        "reason": "invalid_input",
        "error": "injected DAG corpus routed error",
    }
    assert result.retryable is False


def test_corpus_branch_loss_transform_returns_stable_non_retryable_error() -> None:
    result = CorpusBranchLossTransform({"schema": {"mode": "observed"}}).process(_corpus_rows()[0], object())

    assert result.status == "error"
    assert result.reason == {
        "reason": "invalid_input",
        "error": "injected DAG corpus branch loss",
    }
    assert result.retryable is False


def test_corpus_transform_scalar_call_buffers_the_same_row(tmp_path: Path) -> None:
    transform = CorpusFailOnceEOFBatchTransform({"fault_marker_path": str(tmp_path / "fault.marker")})
    row = _corpus_rows()[0]

    result = transform.process(row, object())

    assert result.row is row
    assert result.success_reason == {"action": "buffer"}
    assert not (tmp_path / "fault.marker").exists()


def test_corpus_transform_first_atomic_batch_crashes_then_fresh_instance_succeeds(tmp_path: Path) -> None:
    marker = tmp_path / "nested" / "fault.marker"
    rows = _corpus_rows()
    crashing = CorpusFailOnceEOFBatchTransform({"fault_marker_path": str(marker)})

    with pytest.raises(RuntimeError, match=r"^injected DAG corpus EOF flush crash$"):
        crashing.process(rows, object())

    assert marker.read_bytes() == b""
    fresh = CorpusFailOnceEOFBatchTransform({"fault_marker_path": str(marker)})
    result = fresh.process(rows, object())
    expected_contract = SchemaContract(
        mode="OBSERVED",
        fields=(
            FieldContract("value", "value", int, False, "inferred"),
            FieldContract("count", "count", int, False, "inferred"),
        ),
        locked=True,
    )

    assert result.success_reason == {"action": "batch_sum"}
    assert result.row is not None
    assert result.row.to_dict() == {"value": 60, "count": 3}
    assert result.row.contract == expected_contract


def test_b3_eof_batch_sum_transform_produces_exact_fresh_result() -> None:
    transform = CorpusEOFBatchSumTransform({"schema": {"mode": "observed"}})
    rows = _corpus_rows()

    buffered = transform.process(rows[0], object())
    result = transform.process(rows, object())

    assert buffered.row is rows[0]
    assert buffered.success_reason == {"action": "buffer"}
    assert result.row is not None
    assert result.row.to_dict() == {"value": 60, "count": 3}
    assert result.success_reason == {"action": "batch_sum"}


def test_b3_retry_once_transform_raises_transiently_then_returns_same_row() -> None:
    transform = CorpusRetryOnceTransform({"schema": {"mode": "observed"}})
    row = _corpus_rows()[0]

    with pytest.raises(ConnectionError, match="injected DAG corpus retryable failure"):
        transform.process(row, object())
    second = transform.process(row, object())

    assert second.status == "success"
    assert second.row is row
    assert second.success_reason == {"action": "retry_recovered"}


def test_b3_routed_transform_error_fixture_keeps_one_exportable_control_disposition() -> None:
    fixture = yaml.safe_load(
        resolve_fixture_path("retry-quarantine-discard-routed-errors/transform-error-route.yaml").read_text(encoding="utf-8")
    )

    assert fixture["sources"]["primary"]["on_success"] == "select_error"
    assert fixture["gates"] == [
        {
            "name": "select_error",
            "input": "select_error",
            "condition": "row['id'] == 1",
            "routes": {"true": "error_in", "false": "discard"},
            "on_error": "discard",
        }
    ]
    assert fixture["transforms"][0]["on_success"] == fixture["transforms"][0]["on_error"] == "error_output"


@pytest.mark.parametrize("marker", [None, "", 0, False])
def test_corpus_transform_rejects_invalid_fault_marker_config(marker: object) -> None:
    with pytest.raises(ValueError, match=r"^fault_marker_path must be a non-empty string$"):
        CorpusFailOnceEOFBatchTransform({"fault_marker_path": marker})


def test_registered_fixture_bytes_and_production_config_loading_are_exact(tmp_path: Path) -> None:
    fixture_bytes = {
        "linear/happy-path.yaml": EXPECTED_HAPPY_PATH_YAML,
        "linear/input.csv": EXPECTED_INPUT_CSV,
        "multiple-independent-sources/independent-roots.yaml": EXPECTED_INDEPENDENT_ROOTS_YAML,
        "multiple-independent-sources/orders.csv": EXPECTED_ORDERS_CSV,
        "multiple-independent-sources/refunds.csv": EXPECTED_REFUNDS_CSV,
        "multi-source-queue-fan-in/queued-fan-in.yaml": EXPECTED_QUEUED_FAN_IN_YAML,
        "multi-source-queue-fan-in/orders.csv": EXPECTED_ORDERS_CSV,
        "multi-source-queue-fan-in/refunds.csv": EXPECTED_REFUNDS_CSV,
        "conditional-routing/two-way-gate.yaml": EXPECTED_TWO_WAY_GATE_YAML,
        "conditional-routing/error-route-and-discard.yaml": EXPECTED_ERROR_ROUTE_AND_DISCARD_YAML,
        "conditional-routing/input.csv": EXPECTED_INPUT_CSV,
        "fork-multiple-terminals-partial-failure/one-terminal-fails.yaml": EXPECTED_ONE_TERMINAL_FAILS_YAML,
        "fork-multiple-terminals-partial-failure/reopen-after-survivor-boundary.yaml": EXPECTED_ONE_TERMINAL_FAILS_YAML,
        "fork-multiple-terminals-partial-failure/input.csv": EXPECTED_INPUT_CSV,
        **{f"fork-coalesce-policies/{case_id}.yaml": expected for case_id, expected in EXPECTED_COALESCE_YAMLS.items()},
        "fork-coalesce-policies/matrix-input.csv": b"id,value\n1,10\n",
        "fork-coalesce-policies/input.csv": EXPECTED_INPUT_CSV,
        "sequential-nested-fork-coalesce/two-sequential-require-all.yaml": EXPECTED_SEQUENTIAL_COALESCE_YAML,
        "sequential-nested-fork-coalesce/input.csv": EXPECTED_INPUT_CSV,
        "parallel-coalesces/two-parallel-require-all.yaml": EXPECTED_PARALLEL_COALESCE_YAML,
        "parallel-coalesces/input.csv": EXPECTED_INPUT_CSV,
        "checkpoint-deterministic-resume/reopen-resume.yaml": EXPECTED_REOPEN_RESUME_YAML,
        "checkpoint-deterministic-resume/input.csv": EXPECTED_INPUT_CSV,
    }
    for relative_path, expected in fixture_bytes.items():
        assert resolve_fixture_path(relative_path).read_bytes() == expected

    manifest = load_manifest()
    assert {
        f"{scenario.id}:{case.id}": compute_fixture_sha256(case) for scenario, case in iter_harness_cases(manifest)
    } == EXPECTED_CASE_FIXTURE_SHA256

    substitutions = {
        "input_primary": str(resolve_fixture_path("linear/input.csv")),
        "output_output": str(tmp_path / "happy.jsonl"),
    }
    happy = load_settings_from_yaml_string(Template(EXPECTED_HAPPY_PATH_YAML.decode()).substitute(substitutions))
    assert happy.sources["primary"].plugin == "csv"
    assert happy.transforms[0].plugin == "passthrough"
    assert happy.sinks["output"].plugin == "json"

    substitutions.update(
        input_primary=str(resolve_fixture_path("checkpoint-deterministic-resume/input.csv")),
        output_output=str(tmp_path / "recovery.jsonl"),
        fault_marker=str(tmp_path / "fault.marker"),
    )
    recovery = load_settings_from_yaml_string(Template(EXPECTED_REOPEN_RESUME_YAML.decode()).substitute(substitutions))
    assert recovery.sources["primary"].on_success == "batch_in"
    assert recovery.aggregations[0].name == "eof_sum"
    assert recovery.aggregations[0].plugin == "dag_corpus_fail_once_eof_batch"
    assert recovery.aggregations[0].trigger.count == 100
    assert recovery.aggregations[0].options == {
        "schema": {"mode": "observed"},
        "fault_marker_path": str(tmp_path / "fault.marker"),
    }


@pytest.mark.parametrize(
    ("scenario_id", "case_id"),
    [
        ("linear", "happy-path"),
        ("linear", "reopen-after-source"),
        ("multiple-independent-sources", "independent-roots"),
        ("multiple-independent-sources", "independent-roots-reopen-resume"),
        ("multiple-independent-sources", "two-source-parallel-regions"),
        ("multi-source-queue-fan-in", "queued-fan-in"),
        ("multi-source-queue-fan-in", "queued-fan-in-reopen-resume"),
        ("conditional-routing", "two-way-gate"),
        ("conditional-routing", "error-route-and-discard"),
        ("conditional-routing", "route-reopen-resume"),
        ("conditional-routing", "route-reopen-resume-second-sink"),
        ("fork-multiple-terminals-partial-failure", "one-terminal-fails"),
        ("fork-multiple-terminals-partial-failure", "reopen-after-partial-terminal"),
        *(("fork-coalesce-policies", case_id) for case_id in B2_COALESCE_REGISTERED_CASE_IDS),
        ("sequential-nested-fork-coalesce", "reopen-terminal-publication"),
        ("row-union-interleave", "two-variant-ab"),
        ("checkpoint-deterministic-resume", "reopen-resume"),
    ],
)
def test_registered_fixtures_cross_the_real_production_build_boundary(
    scenario_id: str,
    case_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_corpus_plugin_manager(monkeypatch)
    manifest = load_manifest()
    case = next(case for scenario, case in iter_harness_cases(manifest) if (scenario.id, case.id) == (scenario_id, case_id))
    rendered = render_settings(case, tmp_path).settings_yaml
    settings = load_settings_from_yaml_string(rendered)
    bundle = instantiate_plugins_from_config(settings, preflight_mode=True)
    execution_sinks = execution_sinks_for_runtime(settings, bundle.sinks)
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=execution_sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        coalesce_settings=list(settings.coalesce) if settings.coalesce else None,
        row_union_settings=list(settings.row_unions) if settings.row_unions else None,
        queues=settings.queues,
    )
    graph.validate()
    graph.validate_edge_compatibility()

    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
    )

    assert config.sources == bundle.sources


def test_manifest_pytest_evidence_batch_collects_without_running_suites() -> None:
    manifest = load_manifest()
    # Fixed interpreter and repository-owned selectors; no shell is involved.
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-n",
            "0",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:dotenv",
            *(reference.locator for reference in manifest.evidence if reference.kind == "pytest"),
        ],
        cwd=REPOSITORY_ROOT,
        env=child_environment(),
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_manifest_gap_ownership_and_not_applicable_reasons_follow_the_approved_rules() -> None:
    manifest = load_manifest()
    expected_not_applicable_reasons = {
        "checkpoint-deterministic-resume": "Checkpoint/resume is a runtime lifecycle, not an authored topology.",
        "multi-worker-lease-reclaim-late-completion": "Worker multiplicity is deployment/runtime configuration, not DAG authoring.",
    }

    for scenario in manifest.scenarios:
        for dimension, cell in scenario.dimensions.items():
            if cell.status == "not_applicable":
                assert cell.reason == expected_not_applicable_reasons[scenario.id]
                continue
            if cell.status == "pass":
                continue
            if scenario.id == "row-union-interleave":
                expected_owner = "elspeth-a5b86149d4"
            elif scenario.id == "row-expansion-parent-child-recovery" and dimension == "recovery":
                expected_owner = "elspeth-7cdc4da434"
            elif scenario.id == "retry-quarantine-discard-routed-errors" and dimension == "contracts":
                expected_owner = "elspeth-67b44040ee"
            elif scenario.id == "retry-quarantine-discard-routed-errors" and dimension in {"runtime", "audit"}:
                expected_owner = "elspeth-6f6bbbec00"
            elif scenario.id == "checkpoint-deterministic-resume" and dimension == "contracts":
                expected_owner = "elspeth-f321e3ff21"
            elif scenario.id == "checkpoint-deterministic-resume" and dimension == "recovery":
                expected_owner = "elspeth-245b21351b"
            elif dimension == "round_trip":
                expected_owner = "elspeth-7cf763da7c"
            elif dimension == "scale":
                expected_owner = "elspeth-cb1053fe46"
            else:
                expected_owner = "elspeth-ef29ef6ba4"
            assert cell.owner_issue == expected_owner
            assert cell.exit_gate is not None
            assert "corpus" in cell.exit_gate.lower()
            assert "pass" in cell.exit_gate.lower()


def test_row_expansion_delta_is_backed_by_repaired_cross_backend_evidence() -> None:
    manifest = load_manifest()
    references = {reference.id: reference for reference in manifest.evidence}
    unit = references["cardinality-identity-09"]
    postgres = references["cardinality-identity-10"]
    replay = references["cardinality-identity-11"]

    assert unit.locator == (
        "tests/unit/core/landscape/repository_integration/test_recorder_tokens.py"
        "::TestAtomicTokenOperations::test_expand_token_records_batch_parent_outcome_atomically"
    )
    assert unit.stages == ("runtime", "audit")
    assert postgres.locator == (
        "tests/testcontainer/core/test_token_outcome_atomicity_postgres.py"
        "::test_postgres_batch_expansion_claims_batch_once_under_contention"
    )
    assert postgres.stages == ("runtime", "audit")
    assert replay.locator == (
        "tests/unit/core/landscape/test_token_recording.py"
        "::TestExpandToken::test_batch_expansion_claim_is_scoped_to_batch_not_selected_parent"
    )
    assert replay.stages == ("runtime", "audit")

    scenario = next(item for item in manifest.scenarios if item.id == "row-expansion-parent-child-recovery")
    affected_dimensions: tuple[Dimension, ...] = ("contracts", "runtime", "audit", "recovery", "concurrency")
    assert {dimension: scenario.dimensions[dimension].evidence for dimension in affected_dimensions} == {
        "contracts": (
            "cardinality-identity-02",
            "cardinality-identity-03",
            "cardinality-identity-04",
            "cardinality-identity-05",
            "cardinality-identity-06",
            "cardinality-identity-07",
            "cardinality-identity-09",
            "cardinality-identity-10",
            "cardinality-identity-11",
            "b3-stateful-runtime-exact-contracts",
        ),
        "runtime": (
            "cardinality-identity-04",
            "cardinality-identity-05",
            "cardinality-identity-06",
            "cardinality-identity-07",
            "cardinality-identity-09",
            "cardinality-identity-10",
            "cardinality-identity-11",
            "harness-row-expansion-parent-child-recovery-json-explode-parent-child",
            "b3-stateful-runtime-exact-contracts",
        ),
        "audit": (
            "cardinality-identity-02",
            "cardinality-identity-03",
            "cardinality-identity-04",
            "cardinality-identity-05",
            "cardinality-identity-07",
            "cardinality-identity-09",
            "cardinality-identity-10",
            "cardinality-identity-11",
            "harness-row-expansion-parent-child-recovery-json-explode-parent-child",
            "b3-stateful-runtime-exact-contracts",
        ),
        "recovery": ("harness-row-expansion-parent-child-recovery-resume-after-child-enqueue",),
        "concurrency": ("cardinality-identity-10",),
    }
    assert scenario.dimensions["recovery"].status == "pass"
    assert scenario.dimensions["recovery"].owner_issue is None
    assert scenario.dimensions["recovery"].evidence == ("harness-row-expansion-parent-child-recovery-resume-after-child-enqueue",)
    assert scenario.dimensions["concurrency"].status == "partial"
    for dimension in ("contracts", "runtime", "audit"):
        assert scenario.dimensions[dimension].status == "pass"
        assert scenario.dimensions[dimension].owner_issue is None
    assert scenario.dimensions["concurrency"].owner_issue == "elspeth-ef29ef6ba4"
    assert all(cell.owner_issue != "elspeth-a25e9c009e" for cell in scenario.dimensions.values())


def test_manifest_rejects_non_mapping_yaml(tmp_path: Path) -> None:
    path = write_manifest(tmp_path, ["not", "a", "mapping"])
    with pytest.raises(ValueError, match="must be a YAML mapping"):
        load_manifest(path)


@pytest.mark.parametrize(
    "schema_version",
    [None, 1, True, 2.0, "2"],
    ids=("missing", "wrong-integer", "boolean", "float", "string"),
)
def test_manifest_rejects_schema_version_that_is_not_exact_integer_two(
    tmp_path: Path,
    schema_version: object,
) -> None:
    raw = valid_manifest_dict()
    if schema_version is None:
        raw.pop("schema_version")
    else:
        raw["schema_version"] = schema_version

    with pytest.raises(ValueError, match="schema_version must be exactly integer 2"):
        load_manifest(write_manifest(tmp_path, raw))


@pytest.mark.parametrize(
    ("duplicate_key", "source"),
    [
        (
            "schema_version",
            "schema_version: 2\nschema_version: 2\ncriteria_ref: docs/architecture/dag/completeness-criteria.md\n",
        ),
        (
            "id",
            "schema_version: 2\ncriteria_ref: docs/architecture/dag/completeness-criteria.md\nevidence: []\nscenarios:\n  - id: linear\n    id: linear\n",
        ),
        (
            "config",
            "schema_version: 2\ncriteria_ref: docs/architecture/dag/completeness-criteria.md\nevidence: []\nscenarios:\n  - id: linear\n    ordinal: 1\n    title: Linear\n    dimensions:\n      config: {}\n      config: {}\n",
        ),
    ],
    ids=("top-level", "scenario", "dimension"),
)
def test_manifest_rejects_duplicate_yaml_mapping_keys(
    tmp_path: Path,
    duplicate_key: str,
    source: str,
) -> None:
    path = tmp_path / "duplicate.yaml"
    path.write_text(source, encoding="utf-8")

    with pytest.raises(ValueError, match=rf"duplicate YAML mapping key.*{duplicate_key}"):
        load_manifest(path)


def test_manifest_rejects_extra_keys(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    raw["verdict"] = "complete"
    with pytest.raises(ValidationError, match="extra_forbidden"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_duplicate_scenario(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    scenarios = _raw_scenarios(raw)
    scenarios.append(deepcopy(scenarios[0]))
    with pytest.raises(ValueError, match=r"duplicate scenario id.*linear"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_missing_scenario(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_scenarios(raw).pop()
    with pytest.raises(ValueError, match="scenario IDs/order"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_wrong_scenario_id(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_scenarios(raw)[0]["id"] = "renamed-linear"
    with pytest.raises(ValueError, match="scenario IDs/order"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_reordered_scenarios(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    scenarios = _raw_scenarios(raw)
    scenarios[0], scenarios[1] = scenarios[1], scenarios[0]
    with pytest.raises(ValueError, match="scenario IDs/order"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_wrong_scenario_title(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_scenarios(raw)[0]["title"] = "Linear-ish"
    with pytest.raises(ValueError, match=r"title.*linear"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_wrong_scenario_ordinal(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_scenarios(raw)[0]["ordinal"] = 2
    with pytest.raises(ValueError, match=r"ordinal.*linear"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_missing_dimension(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_dimensions(_raw_scenarios(raw)[0]).pop("scale")
    with pytest.raises(ValueError, match=r"dimension keys/order.*linear"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_reordered_dimensions(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    scenario = _raw_scenarios(raw)[0]
    dimensions = _raw_dimensions(scenario)
    reordered = list(dimensions.items())
    reordered[0], reordered[1] = reordered[1], reordered[0]
    scenario["dimensions"] = dict(reordered)

    with pytest.raises(ValueError, match=r"dimension keys/order.*linear"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_invalid_dimension_key(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    dimensions = _raw_dimensions(_raw_scenarios(raw)[0])
    dimensions["unsupported"] = dimensions.pop("scale")
    with pytest.raises(ValidationError, match="unsupported"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_duplicate_evidence_ids(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    evidence = _raw_evidence(raw)
    evidence.append(deepcopy(evidence[0]))
    with pytest.raises(ValueError, match="duplicate evidence id"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_unknown_evidence_reference(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_dimensions(_raw_scenarios(raw)[0])["config"]["evidence"] = ["missing-id"]
    with pytest.raises(ValueError, match=r"unknown evidence id.*missing-id"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_unreferenced_evidence_record(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_evidence(raw).append(
        {
            "id": "unreferenced-decision",
            "kind": "decision",
            "locator": "elspeth-ef29ef6ba4",
            "claim": "A valid declaration that no scenario cell references",
        }
    )

    with pytest.raises(ValueError, match=r"orphan evidence id.*unreferenced-decision"):
        load_manifest(write_manifest(tmp_path, raw))


@pytest.mark.parametrize(
    ("kind", "locator"),
    [
        ("document", "docs/architecture/dag/completeness-criteria.md"),
        ("decision", "elspeth-ef29ef6ba4"),
    ],
)
def test_manifest_rejects_pass_with_only_documentary_evidence(
    tmp_path: Path,
    kind: str,
    locator: str,
) -> None:
    raw = valid_manifest_dict()
    _raw_evidence(raw).append(
        {
            "id": "non-executable",
            "kind": kind,
            "locator": locator,
            "claim": "Documents a claim without executing it",
        }
    )
    _raw_dimensions(_raw_scenarios(raw)[0])["config"]["evidence"] = ["non-executable"]
    with pytest.raises(ValueError, match=r"pass cell.*only document/decision evidence"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_pass_lifecycle_cell_without_matching_executable_stage(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    config_evidence = set(cast(list[str], _raw_dimensions(_raw_scenarios(raw)[0])["config"]["evidence"]))
    for evidence in _raw_evidence(raw):
        if evidence["id"] in config_evidence:
            evidence["stages"] = ["runtime"]

    with pytest.raises(ValueError, match=r"pass lifecycle cell linear\.config.*executable evidence declaring stage 'config'"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_incomplete_harness_stages_for_registered_run_workflow(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    run_evidence = next(
        evidence for evidence in _raw_evidence(raw) if evidence["id"] == "harness-multiple-independent-sources-independent-roots"
    )
    run_evidence["stages"] = ["config", "build", "runtime"]

    with pytest.raises(
        ValueError,
        match=r"harness evidence.*independent-roots.*run workflow.*exact stages.*config.*build.*runtime.*audit",
    ):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_harness_attached_beyond_its_workflow_even_with_other_executable_evidence(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    independent_sources = next(scenario for scenario in _raw_scenarios(raw) if scenario["id"] == "multiple-independent-sources")
    recovery_cell = deepcopy(_raw_dimensions(independent_sources)["recovery"])
    recovery_cell["evidence"] = [
        *cast(list[str], recovery_cell.get("evidence", [])),
        "harness-multiple-independent-sources-independent-roots",
    ]
    _raw_dimensions(independent_sources)["recovery"] = recovery_cell

    with pytest.raises(
        ValueError,
        match=r"harness evidence.*independent-roots.*multiple-independent-sources\.recovery.*stage 'recovery'",
    ):
        load_manifest(write_manifest(tmp_path, raw))


@pytest.mark.parametrize("dimension", ["concurrency", "freeform", "scale"])
def test_manifest_rejects_run_harness_attached_to_non_lifecycle_dimension(tmp_path: Path, dimension: str) -> None:
    raw = valid_manifest_dict()
    independent_sources = next(scenario for scenario in _raw_scenarios(raw) if scenario["id"] == "multiple-independent-sources")
    cell = deepcopy(_raw_dimensions(independent_sources)[dimension])
    cell["evidence"] = ["harness-multiple-independent-sources-independent-roots"]
    _raw_dimensions(independent_sources)[dimension] = cell

    with pytest.raises(
        ValueError,
        match=rf"harness evidence.*independent-roots.*multiple-independent-sources\.{dimension}.*run workflow.*validated lifecycle",
    ):
        load_manifest(write_manifest(tmp_path, raw))


@pytest.mark.parametrize("dimension", ["config", "build"])
def test_manifest_rejects_harness_attached_to_another_scenario(tmp_path: Path, dimension: str) -> None:
    raw = valid_manifest_dict()
    linear = next(scenario for scenario in _raw_scenarios(raw) if scenario["id"] == "linear")
    cell = deepcopy(_raw_dimensions(linear)[dimension])
    cell["evidence"] = [
        *cast(list[str], cell.get("evidence", [])),
        "harness-multiple-independent-sources-independent-roots",
    ]
    _raw_dimensions(linear)[dimension] = cell

    with pytest.raises(
        ValueError,
        match=rf"harness evidence.*independent-roots.*locator scenario.*multiple-independent-sources.*linear\.{dimension}",
    ):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_duplicate_case_ids(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    case = _case_dict()
    _raw_scenarios(raw)[0]["cases"] = [case, deepcopy(case)]
    with pytest.raises(ValueError, match=r"duplicate case id.*linear:happy-path"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_unknown_harness_locator(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _add_harness_evidence(raw, "linear:unregistered")
    with pytest.raises(ValueError, match=r"unknown harness locator.*linear:unregistered"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_case_without_matching_harness_locator(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    scenario = _clear_registered_linear_cases(raw)
    for dimension in ("runtime", "audit"):
        _raw_dimensions(scenario)[dimension]["evidence"] = ["runtime-disposition-drains"]
    scenario["cases"] = [_case_dict()]
    with pytest.raises(ValueError, match=r"harness case.*linear:happy-path.*matching evidence locator"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_registered_case_fixture_escape(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    case = _case_dict("escape")
    case["fixture"] = "../../outside.yaml"
    _register_linear_case(raw, case)

    with pytest.raises(ValueError, match=r"linear:escape.*escapes DAG scenario fixture root"):
        load_manifest(write_manifest(tmp_path, raw))


@pytest.mark.parametrize(
    ("input_path", "error"),
    [
        ("../outside.csv", "escapes DAG scenario fixture root"),
        ("linear/missing.csv", "DAG scenario fixture does not exist"),
    ],
    ids=("escape", "missing"),
)
def test_manifest_rejects_registered_case_invalid_input_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    input_path: str,
    error: str,
) -> None:
    fixture_root = tmp_path / "fixtures"
    linear_root = fixture_root / "linear"
    linear_root.mkdir(parents=True)
    (linear_root / "happy-path.yaml").write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(loader_module, "FIXTURE_ROOT", fixture_root)
    raw = valid_manifest_dict()
    case = _case_dict("invalid-input")
    case["input_fixtures"] = {"primary": input_path}
    _register_linear_case(raw, case)

    with pytest.raises(ValueError, match=rf"linear:invalid-input.*{error}"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_malformed_pytest_locator(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_evidence(raw)[0]["locator"] = "docs/architecture/dag/README.md"
    with pytest.raises(ValueError, match="repository-relative pytest locator under tests"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_missing_pytest_file(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_evidence(raw)[0]["locator"] = "tests/unit/test_does_not_exist.py"
    with pytest.raises(ValueError, match="pytest locator file does not exist"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_missing_pytest_node(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_evidence(raw)[0]["locator"] = "tests/unit/core/dag/test_builder_validation.py::test_missing_node"
    with pytest.raises(ValueError, match=r"does not select pytest node.*test_missing_node"):
        load_manifest(write_manifest(tmp_path, raw))


@pytest.mark.parametrize(
    "locator",
    [
        "tests/unit/architecture/test_dag_scenario_corpus_contract.py::_reference",
        "tests/unit/core/dag/test_builder_validation.py::_BuilderValidationMockSource",
    ],
    ids=("private-helper-function", "private-helper-class"),
)
def test_manifest_rejects_non_collectable_pytest_helper(tmp_path: Path, locator: str) -> None:
    raw = valid_manifest_dict()
    _raw_evidence(raw)[0]["locator"] = locator

    with pytest.raises(ValueError, match="not a pytest-collectable test node"):
        load_manifest(write_manifest(tmp_path, raw))


def test_manifest_rejects_unverified_parameter_specific_pytest_locator(tmp_path: Path) -> None:
    raw = valid_manifest_dict()
    _raw_evidence(raw)[0]["locator"] = (
        "tests/unit/core/test_multi_source_foundation.py::test_plural_sources_are_canonical_and_stable_named[does-not-exist]"
    )

    with pytest.raises(ValueError, match="parameter-specific pytest locator is not supported"):
        load_manifest(write_manifest(tmp_path, raw))


def test_resolve_fixture_path_rejects_containment_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture_root = tmp_path / "fixtures"
    fixture_root.mkdir()
    (tmp_path / "outside.yaml").write_text("outside", encoding="utf-8")
    monkeypatch.setattr(loader_module, "FIXTURE_ROOT", fixture_root)

    with pytest.raises(ValueError, match="escapes DAG scenario fixture root"):
        resolve_fixture_path("../outside.yaml")


@pytest.mark.parametrize("nested", [False, True])
def test_resolve_fixture_path_rejects_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    nested: bool,
) -> None:
    fixture_root = tmp_path / "fixtures"
    fixture_root.mkdir()
    real_directory = fixture_root / "real"
    real_directory.mkdir()
    (real_directory / "fixture.yaml").write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(loader_module, "FIXTURE_ROOT", fixture_root)
    if nested:
        (fixture_root / "linked").symlink_to(real_directory, target_is_directory=True)
        relative_path = "linked/fixture.yaml"
    else:
        (fixture_root / "linked.yaml").symlink_to(real_directory / "fixture.yaml")
        relative_path = "linked.yaml"

    with pytest.raises(ValueError, match="must not be a symlink"):
        resolve_fixture_path(relative_path)


def test_resolve_fixture_path_rejects_missing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture_root = tmp_path / "fixtures"
    fixture_root.mkdir()
    monkeypatch.setattr(loader_module, "FIXTURE_ROOT", fixture_root)

    with pytest.raises(ValueError, match="does not exist"):
        resolve_fixture_path("missing.yaml")


def test_resolve_fixture_path_rejects_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture_root = tmp_path / "fixtures"
    fixture_root.mkdir()
    directory = fixture_root / "directory"
    directory.mkdir()
    monkeypatch.setattr(loader_module, "FIXTURE_ROOT", fixture_root)

    with pytest.raises(ValueError, match="must be a regular file"):
        resolve_fixture_path("directory")


def test_resolve_fixture_path_accepts_contained_regular_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture_root = tmp_path / "fixtures"
    fixture_root.mkdir()
    fixture = fixture_root / "scenario.yaml"
    fixture.write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(loader_module, "FIXTURE_ROOT", fixture_root)

    assert resolve_fixture_path("scenario.yaml") == fixture.resolve()


def test_iter_harness_cases_flattens_constructed_manifest_in_scenario_order() -> None:
    first_case = _case()
    second_case = first_case.model_copy(update={"id": "second"})
    first_scenario = _scenario(EvidenceCell(status="pass", evidence=("evidence-1",))).model_copy(
        update={"cases": (first_case, second_case)}
    )
    second_scenario = first_scenario.model_copy(update={"id": "second-scenario", "cases": (second_case,)})
    manifest = ScenarioManifest(
        schema_version=2,
        criteria_ref="docs/architecture/dag/completeness-criteria.md",
        evidence=(_reference(),),
        scenarios=(first_scenario, second_scenario),
    )

    assert tuple((scenario.id, case.id) for scenario, case in iter_harness_cases(manifest)) == (
        ("linear", "happy-path"),
        ("linear", "second"),
        ("second-scenario", "second"),
    )
