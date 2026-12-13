"""Registered ``error_code`` values survive redaction; nothing else does.

A plugin-option rejection is a SUCCESS dispatch whose ``validation.errors[]``
entry carries a closed, server-authored ``error_code``. Before S0 the redactor
summarized that code to ``<redacted-response-text>``, so a persisted rejection
recorded *that* it was refused but not *why* (plan §2.3). The closed registry
``composer/error_codes.py`` is the allowlist; this file pins its membership
against every producer and against the guidance catalogue.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.web.composer.error_codes import REGISTERED_ERROR_CODES
from elspeth.web.composer.redaction import redact_arg_error_response, redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools._common import _failure_result
from elspeth.web.composer.tools.generation import _VALIDATION_GUIDANCE_BY_CODE
from elspeth.web.execution.schemas import ADVISOR_SIGNOFF_BLOCKED_CODE
from tests.helpers.tree_gate import iter_gate_files

_SRC = Path(__file__).resolve().parents[4] / "src" / "elspeth"
_WEB = _SRC / "web"
# The census covers every web module whose ``error_code`` can reach a composer
# tool response: the composer itself, and the plugin-policy findings and
# execution validation it embeds (``validate_composition_state`` ->
# ``validate_authored_composition_state`` and ``ToolResult.runtime_preflight``).
# It walks all of ``web/`` and excludes only what cannot, each with its reason.
_CENSUS_EXCLUDED: dict[tuple[str, ...], str] = {
    ("_acceptance_common",): "deployment acceptance HTTP client; its codes are probe results, never a tool response",
    ("_aws_ecs_acceptance",): "deployment acceptance client (AWS ECS)",
    ("_azure_container_apps_acceptance",): "deployment acceptance client (Azure Container Apps)",
    ("aws_ecs_acceptance.py",): "deployment acceptance entry point (AWS ECS)",
    ("azure_container_apps_acceptance.py",): "deployment acceptance entry point (Azure Container Apps)",
}
_REDACTED_TEXT = "<redacted-response-text>"

# ---------------------------------------------------------------------------
# Producer census
# ---------------------------------------------------------------------------

# Zero-based positions of the scalar ``error_code`` argument. The explanation
# helper emits the same dictionary key its callers previously emitted directly.
_POSITIONAL_CODE_ARGUMENTS = {"ValidationEntry": 3, "_err": 3, "_explanation_with_code_payload": 1}
# The session-store rejection record copies an outcome's class or its first
# entry's code; it is not a response producer.
_NOT_A_PRODUCER = frozenset({"RejectionRecord"})

# Sites whose ``error_code`` is not a literal: each forwards a code produced
# (and so censused) elsewhere, or reads a closed enum the registry includes.
# Keyed by (file under web/composer, enclosing function, expression). A new
# non-literal site fails the census until it is reviewed and added here.
_REVIEWED_FORWARDERS: frozenset[tuple[str, str, str]] = frozenset(
    {
        # Parameter forwarding inside the rejection builders.
        ("composer/tools/_common.py", "_failure_result", "error_code"),
        ("blobs/prompt_text_routes.py", "_prompt_save_refusal", "code"),
        ("composer/tools/_common.py", "reject", "error_code"),
        ("composer/tools/_common.py", "_build_rejection_result", "error_code"),
        ("composer/tools/_common.py", "_candidate_rejection_result", "error_code"),
        ("composer/tools/_common.py", "_saved_graph_rejection_result", "error_code"),
        ("composer/tools/_common.py", "_build_credential_wiring_contract_failure", "error_code"),
        ("composer/tools/_common.py", "_prepend_rejection_entry", "error_code"),
        ("composer/tools/_common.py", "_rejection_only_validation", "error_code"),
        ("composer/tools/sessions.py", "_failure_result", "error_code"),
        ("composer/tools/sources.py", "_failure_result", "error_code"),
        ("composer/state.py", "add", "code"),
        # PluginUnavailableReason members; the registry holds every value.
        ("composer/tools/_common.py", "_plugin_policy_failure", "violation.error_code.value"),
        ("composer/tools/_common.py", "_candidate_plugin_policy_failure", "violation.error_code.value"),
        ("composer/tools/_common.py", "_saved_graph_plugin_policy_failure", "violation.error_code.value"),
        ("composer/tools/_common.py", "_plugin_selection_violation", "PluginUnavailableReason.NOT_INSTALLED"),
        ("composer/tools/_common.py", "_validate_plugin_name", "PluginUnavailableReason.LOCAL_REQUIREMENT_MISSING"),
        ("composer/tools/_common.py", "_plugin_selection_violation", "reason"),
        ("composer/tools/sources.py", "_resolve_source_blob", "plugin_error.error_code.value"),
        # Context prevalidation carries a censused policy code or the ordinary
        # plugin_options_invalid fallback alongside its message, including the
        # nested legacy-source rejection and the plural-source builder path.
        ("composer/tools/sources.py", "_resolve_source_blob", "prevalidation_error[1]"),
        ("composer/tools/sources.py", "_execute_set_source", "prevalidation_error[1]"),
        ("composer/tools/sources.py", "_resolve_source_blobs", "prevalidation_error[1]"),
        ("composer/tools/sources.py", "_execute_patch_source_options", "prevalidation_error[1]"),
        ("composer/tools/transforms.py", "_execute_upsert_node", "prevalidation_error[1]"),
        ("composer/tools/transforms.py", "_apply_guarded_node_option_patch", "prevalidation_error[1]"),
        ("composer/tools/transforms.py", "_prepare_transform_candidate", "prevalidation_error[1]"),
        ("composer/tools/sessions.py", "_build_set_pipeline_candidate", "src_prevalidation[1]"),
        ("composer/tools/sessions.py", "_legacy_source_rejection", "src_prevalidation[1]"),
        ("composer/tools/sessions.py", "_build_set_pipeline_candidate", "node_prevalidation[1]"),
        # A code read back from a state-validation entry, directly or through
        # ``_post_mutation_invariant_error`` / ``_row_union_node_contract_error``
        # (both return an entry's own ``error_code``), or a local chosen from
        # literals (``transforms.py`` / ``sessions.py`` ``"interpretation_
        # requirements_invalid" if ... else None``; ``review_contract_code``).
        ("composer/tools/outputs.py", "_execute_set_output", "error_code"),
        ("composer/tools/sessions.py", "_build_set_pipeline_candidate", "error_code"),
        ("composer/tools/sessions.py", "_build_set_pipeline_candidate", "review_contract_code"),
        ("composer/tools/sessions.py", "_legacy_source_rejection", "header_conflict.error_code"),
        ("composer/tools/transforms.py", "_execute_upsert_node", "error_code"),
        ("composer/tools/transforms.py", "_commit_node_candidate", "error_code"),
        ("composer/tools/transforms.py", "_execute_upsert_edge", "error_code"),
        ("composer/tools/transforms.py", "_apply_guarded_node_option_patch", "error_code"),
        ("composer/tools/transforms.py", "_substring_refusal", "code"),
        ("composer/tools/transforms.py", "_prepare_transform_candidate", "error_code"),
        ("composer/turn_audit.py", "_state_payload_for_compose_turn", "error.error_code"),
        # Re-emits the primary refusal entry's code, already censused at its producer.
        ("composer/tools/state_inspection.py", "enforce_state_inspection_limit", "primary.error_code"),
        # Re-emits a state-validation entry's own code in the bounded page summary.
        ("composer/tools/state_inspection.py", "_summarized_validation", "entry.error_code"),
        # The imported ``ADVISOR_SIGNOFF_BLOCKED_CODE`` (pinned below).
        ("composer/advisor_policy.py", "_advisor_signoff_fully_blocking_validation", "_ADVISOR_SIGNOFF_BLOCKED_CODE"),
        # The required-control refusal's imported ``REQUIRED_CONTROL_COVERAGE_CODE`` (pinned below).
        ("composer/required_controls.py", "tool_result", "REQUIRED_CONTROL_COVERAGE_CODE"),
        # Planner / discovery feedback that projects an already-produced code,
        # a closed ``ToolArgumentError.code`` or a closed category value.
        ("composer/pipeline_planner.py", "_compile_candidate_feedback", "code"),
        ("composer/pipeline_planner.py", "_allowlisted_argument_error_entry", "error.code or 'argument_error'"),
        ("composer/pipeline_planner.py", "_plan_pipeline_inner", "entry.error_code or 'validation_error'"),
        ("composer/pipeline_planner.py", "execute_one_discovery", "exc.category.value"),
        ("composer/pipeline_commit.py", "prepare_pipeline_proposal_commit", "exc.category.value"),
        ("composer/provider_discovery_response.py", "to_wire", "code"),
        ("composer/provider_discovery_response.py", "to_wire", "self.error_code"),
        # The payload builder writes the same scalar it receives. Census both
        # its return and the handler arguments so moving the dictionary does
        # not detach the written code from the reviewed catalogue sources.
        ("composer/tools/generation.py", "_explanation_with_code_payload", "error_code"),
        # Fuzzy resolution iterates the keys of the closed guidance catalogue.
        ("composer/tools/generation.py", "_execute_explain_validation_error", "code"),
        # The exact explain_validation_code catalogue lookup succeeds before
        # the input is echoed as a canonical code; unknown text is not echoed.
        ("composer/tools/generation.py", "_execute_explain_validation_error", "error_text"),
        # Selected only from catalogue keys bound by identity to the matched
        # record; ambiguous/unowned prose omits it. The subset pin below
        # requires every catalogue key to belong to the closed registry.
        ("composer/tools/generation.py", "_execute_explain_validation_error", "matched_code"),
        # Source-proof completion retains detector-owned blocking codes (the
        # _blocking_diagnostic closed set is pinned below) and existing
        # state.validate() entries, whose producers this census already scans.
        ("composer/composition_completion.py", "_source_proof_unavailable_validation", "diagnostic['code']"),
        ("composer/composition_completion.py", "_source_proof_unavailable_validation", "error.error_code"),
        # The per-tool accept 422 re-emits each validation entry's own code, censused at its producer.
        ("sessions/routes/composer/proposals.py", "accept_composition_proposal", "entry.error_code"),
        # Conversation diagnostics forward only the leading persisted code
        # after registry membership and public catalogue lookup succeed.
        ("sessions/routes/_helpers.py", "_message_response", "projected.rejection.error_code"),
        # Not a producer: the redaction allowlist entry for the field itself.
        ("composer/redaction.py", "<module>", "REGISTERED_ERROR_CODES"),
        # --- Outside web/composer ---
        # Plugin-policy findings: the finding's own (censused) code, and the
        # PluginUnavailableReason members the registry holds.
        ("plugin_policy/validation.py", "_validation_entry", "finding.error_code"),
        ("plugin_policy/validation.py", "validate_plugin_policy", "reason.value"),
        ("sessions/routes/composer/state.py", "_reject_imported_plugin_policy", "reason.value"),
        # Execution validation: a policy finding's code, a local chosen from two
        # registered literals, imported interpretation-state constants, the
        # settings-reframe table, the closed inline-blob category, and the
        # closed source-proof blocker set (each pinned below).
        ("execution/_validation_authoring.py", "lower_plugin_policy", "item.error_code"),
        ("execution/_validation_authoring.py", "validate_web_network_policy", "error_code"),
        ("execution/_validation_authoring.py", "review_interpretations", "INTERPRETATION_REVIEW_PENDING_CODE"),
        ("execution/validation.py", "_interpretation_review_capacity_failure", "SOURCE_DATA_CONTRACT_ANALYSIS_LIMIT_CODE"),
        ("execution/validation.py", "_interpretation_review_drift_failure", "INTERPRETATION_REVIEW_DRIFT_CODE"),
        ("execution/_validation_diagnostics.py", "_reframe_settings_missing_parts", "_SETTINGS_MISSING_PART_REFRAMES[part][0]"),
        (
            "execution/_validation_materialization.py",
            "_blob_inline_validation_error",
            "INLINE_BLOB_NOT_TEXT_CODE if not_text else f'{violation.category}_inline_blob_content'",
        ),
        ("composer/tools/blobs.py", "_execute_wire_blob_inline_ref", "INLINE_BLOB_NOT_TEXT_CODE"),
        # YAML import refuses a non-text prompt file with the same Final constant.
        ("sessions/routes/composer/state.py", "_state_with_imported_inline_blobs", "INLINE_BLOB_NOT_TEXT_CODE"),
        ("sessions/routes/composer/state.py", "_reject_pasted_inline_prompt_blob_mime", "INLINE_BLOB_NOT_TEXT_CODE"),
        ("execution/service.py", "_merge_authoritative_proof_diagnostics", "code"),
        ("execution/service.py", "_authoritative_state_preflight_sync", "exc.error_code"),
        # Route projections and persistence of codes produced (and censused)
        # elsewhere; none of them authors a code.
        # The execute route, the tutorial run and approval requests share this one projection.
        ("execution/http_errors.py", "pipeline_validation_http_exception", "err.error_code"),
        # RuntimeYamlImportError's only code is the literal censused at yaml_importer.py.
        ("sessions/routes/composer/state.py", "seed_state_from_runtime_yaml", "exc.error_code"),
        # PromptFileTooLargeError's only code is a class constant (pinned below).
        ("sessions/routes/composer/state.py", "_import_prompt_file_too_large_refusal", "exc.error_code"),
        ("sessions/composer_operation_errors.py", "project_composer_operation_error", "leaf.error_code"),
        ("coordination/repository.py", "record_composition_rejection", "error_code"),
        ("sessions/protocol.py", "decode_stored_composition_validation_errors", "error_code"),
        ("sessions/protocol.py", "serialize_composition_validation_error", "value.error_code"),
        ("sessions/routes/_helpers.py", "_composer_persisted_validation", "error.error_code"),
        ("sessions/routes/_helpers.py", "_message_response", "rejection_record.error_code"),
        ("sessions/routes/_helpers.py", "_validation_entry_responses", "e.error_code"),
        ("sessions/service.py", "_sync", "error.error_code"),
        ("sessions/service.py", "_validate_patched_composition_state", "error.error_code"),
        ("sessions/service.py", "list_composition_rejection_events", "row.error_code"),
        ("sessions/service.py", "persist_compose_turn", "record.error_code"),
    }
)


@dataclass(frozen=True, slots=True)
class _CodeSite:
    path: str
    function: str
    expression: str
    literals: tuple[str, ...]
    is_literal: bool


def _module_str_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets: list[ast.expr] = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value.value
    return constants


def _is_literal(expression: ast.expr, constants: dict[str, str]) -> bool:
    if isinstance(expression, ast.Constant):
        return True
    if isinstance(expression, ast.Name):
        return expression.id in constants
    if isinstance(expression, ast.IfExp):
        return _is_literal(expression.body, constants) and _is_literal(expression.orelse, constants)
    return False


def _walk_outside_fstrings(expression: ast.expr) -> list[ast.AST]:
    """Walk potential code values, excluding predicates and f-string fragments.

    An f-string's constant fragments are not codes (``f"{category}_suffix"``
    would otherwise report ``"_suffix"``); the whole f-string is a non-literal
    site and must be a reviewed forwarder. A conditional's predicate chooses
    between code values; its own comparison strings are not emitted codes.
    A subscript's lookup key selects a value; it is not itself that value.
    Keep walking the indexed container so literal code values remain visible.
    """
    nodes: list[ast.AST] = []
    pending: list[ast.AST] = [expression]
    while pending:
        node = pending.pop()
        nodes.append(node)
        if isinstance(node, ast.IfExp):
            pending.extend((node.body, node.orelse))
        elif isinstance(node, ast.Subscript):
            pending.append(node.value)
        elif not isinstance(node, ast.JoinedStr):
            pending.extend(ast.iter_child_nodes(node))
    return nodes


def _code_sites(relative_path: str, source: str) -> list[_CodeSite]:
    """Every ``error_code`` value a module emits or passes to a producer."""
    tree = ast.parse(source)
    constants = _module_str_constants(tree)
    sites: list[_CodeSite] = []

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        expressions: list[ast.expr] = []
        if isinstance(node, ast.Call):
            callee = ast.unparse(node.func).rsplit(".", 1)[-1]
            if callee not in _NOT_A_PRODUCER:
                expressions.extend(keyword.value for keyword in node.keywords if keyword.arg == "error_code")
                position = _POSITIONAL_CODE_ARGUMENTS.get(callee)
                if position is not None and position < len(node.args):
                    expressions.append(node.args[position])
        elif isinstance(node, ast.Dict):
            expressions.extend(
                value
                for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant) and key.value == "error_code"
            )
        for expression in expressions:
            literals = [
                sub.value if isinstance(sub, ast.Constant) else constants[sub.id]
                for sub in _walk_outside_fstrings(expression)
                if (isinstance(sub, ast.Constant) and isinstance(sub.value, str)) or (isinstance(sub, ast.Name) and sub.id in constants)
            ]
            sites.append(
                _CodeSite(
                    path=relative_path,
                    function=function,
                    expression=ast.unparse(expression),
                    literals=tuple(literals),
                    is_literal=_is_literal(expression, constants),
                )
            )
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "<module>")
    return sites


def _is_excluded(relative: Path) -> bool:
    return any(relative.parts[: len(prefix)] == prefix for prefix in _CENSUS_EXCLUDED)


def _live_code_sites() -> list[_CodeSite]:
    sites: list[_CodeSite] = []
    for path in iter_gate_files(_WEB):
        relative = path.relative_to(_WEB)
        if _is_excluded(relative):
            continue
        sites.extend(_code_sites(relative.as_posix(), path.read_text()))
    return sites


def _unregistered_literals(sites: list[_CodeSite]) -> set[tuple[str, str, str]]:
    return {(site.path, site.function, code) for site in sites for code in site.literals if code not in REGISTERED_ERROR_CODES}


def _unreviewed_forwarders(sites: list[_CodeSite]) -> set[tuple[str, str, str]]:
    return {(site.path, site.function, site.expression) for site in sites if not site.is_literal} - _REVIEWED_FORWARDERS


class TestRegistryCensus:
    def test_instrument_sees_known_producers(self) -> None:
        sites = _live_code_sites()
        codes = {code for site in sites for code in site.literals}
        # Keyword producer, positional ``_err`` producer, and dict-key producer.
        assert "plugin_options_invalid" in codes
        assert "pipeline_cycle" in codes
        assert "schema_contract_violation" in codes
        # Producers outside ``web/composer`` whose codes reach tool responses.
        assert "profile_alias_used_as_bucket" in codes
        assert "fabricated_secret" in codes

    def test_exclusions_skip_only_what_they_name(self) -> None:
        paths = {site.path for site in _live_code_sites()}
        assert not any(path.startswith("_acceptance_common/") for path in paths)
        assert "plugin_policy/validation.py" in paths
        assert "execution/_validation_authoring.py" in paths
        assert not _is_excluded(Path("composer/ordinary.py"))

    def test_instrument_flags_a_planted_unregistered_code(self) -> None:
        planted = "def f(state):\n    return _failure_result(state, 'm', error_code='zz_planted_unregistered')\n"
        assert _unregistered_literals(_code_sites("planted.py", planted)) == {("planted.py", "f", "zz_planted_unregistered")}

    def test_instrument_flags_a_planted_positional_code(self) -> None:
        planted = "_err = ValidationEntry\ndef f():\n    return _err('c', 'm', 'high', 'zz_positional_unregistered')\n"
        assert _unregistered_literals(_code_sites("planted.py", planted)) == {("planted.py", "f", "zz_positional_unregistered")}

    @pytest.mark.parametrize("code_argument", ["'zz_explanation_unregistered'", "error_code='zz_explanation_unregistered'"])
    def test_instrument_checks_only_the_code_argument_of_the_explanation_helper(self, code_argument: str) -> None:
        planted = (
            "def f():\n    return _explanation_with_code_payload("
            f"'not_a_code_echo', {code_argument}, explanation='not_a_code_explanation', suggested_fix='not_a_code_fix')\n"
        )
        assert _unregistered_literals(_code_sites("planted.py", planted)) == {("planted.py", "f", "zz_explanation_unregistered")}

    @pytest.mark.parametrize("other_code", ["plugin_unavailable", "zz_branch_unregistered"])
    def test_instrument_ignores_condition_strings_but_checks_both_code_values(self, other_code: str) -> None:
        planted = (
            "def f(state, reason):\n"
            "    return _failure_result(state, 'm', error_code='plugin_options_invalid' "
            f"if reason == 'zz_condition_literal' else {other_code!r})\n"
        )
        sites = _code_sites("planted.py", planted)
        assert sites[0].literals == (other_code, "plugin_options_invalid")
        assert _unregistered_literals(sites) == (
            set() if other_code == "plugin_unavailable" else {("planted.py", "f", "zz_branch_unregistered")}
        )
        assert _unreviewed_forwarders(sites) == set()

    def test_instrument_flags_a_planted_code_emitted_through_a_module_constant(self) -> None:
        planted = "ZZ_CODE = 'zz_constant_unregistered'\ndef f():\n    return ValidationError(message='m', error_code=ZZ_CODE)\n"
        assert _unregistered_literals(_code_sites("planted.py", planted)) == {("planted.py", "f", "zz_constant_unregistered")}
        assert _unreviewed_forwarders(_code_sites("planted.py", planted)) == set()

    def test_instrument_accepts_a_registered_code_emitted_through_a_module_constant(self) -> None:
        planted = "ZZ_CODE = 'fabricated_secret'\ndef f():\n    return ValidationError(message='m', error_code=ZZ_CODE)\n"
        assert _unregistered_literals(_code_sites("planted.py", planted)) == set()
        assert _unreviewed_forwarders(_code_sites("planted.py", planted)) == set()

    @pytest.mark.parametrize(
        ("prelude", "expression"), [("from elsewhere import ZZ_CODE\n", "ZZ_CODE"), ("import codes\n", "codes.ZZ_CODE")]
    )
    def test_instrument_flags_a_code_constant_it_cannot_read_as_an_unreviewed_forwarder(self, prelude: str, expression: str) -> None:
        planted = f"{prelude}def f():\n    return ValidationError(message='m', error_code={expression})\n"
        assert _unregistered_literals(_code_sites("planted.py", planted)) == set()
        assert _unreviewed_forwarders(_code_sites("planted.py", planted)) == {("planted.py", "f", expression)}

    def test_instrument_flags_a_planted_unreviewed_forwarder(self) -> None:
        planted = "def f(state, code):\n    return _failure_result(state, 'm', error_code=code)\n"
        assert _unreviewed_forwarders(_code_sites("planted.py", planted)) == {("planted.py", "f", "code")}

    @pytest.mark.parametrize("expression", ["error_text", "matched_code", "code"])
    def test_diagnostic_code_forwarder_is_reviewed_at_its_exact_site(self, expression: str) -> None:
        source = f"def _execute_explain_validation_error():\n    return {{'error_code': {expression}}}\n"
        sites = _code_sites("composer/tools/generation.py", source)
        assert len(sites) == 1 and not sites[0].is_literal, "probe premise: one nonliteral forwarding site"
        assert _unreviewed_forwarders(sites) == set()

    def test_live_diagnostic_codes_are_censused_in_the_helper_and_all_callers(self) -> None:
        path = "composer/tools/generation.py"
        handler = "_execute_explain_validation_error"
        helper = "_explanation_with_code_payload"
        sites = [site for site in _code_sites(path, (_WEB / path).read_text()) if site.function in {handler, helper}]
        assert [(site.function, site.expression) for site in sites] == [
            (helper, "error_code"),
            (handler, "error_text"),
            (handler, "matched_code"),
            (handler, "code"),
        ]
        assert all(not site.is_literal for site in sites)
        assert _unreviewed_forwarders(sites) == set()

    @pytest.mark.parametrize("expression", ["error_text", "matched_code", "code"])
    @pytest.mark.parametrize("changed", ["expression", "function", "path"])
    def test_diagnostic_code_forwarder_review_does_not_cover_a_changed_site(self, expression: str, changed: str) -> None:
        path = "composer/tools/generation.py"
        function = "_execute_explain_validation_error"
        if changed == "expression":
            expression = f"{expression}_unreviewed"
        elif changed == "function":
            function = "_execute_unreviewed_diagnostic"
        else:
            path = "composer/tools/unreviewed_generation.py"
        source = f"def {function}():\n    return _explanation_with_code_payload(error_text, {expression}, explanation, suggested_fix)\n"
        assert _unreviewed_forwarders(_code_sites(path, source)) == {(path, function, expression)}

    def test_every_emitted_literal_code_is_registered(self) -> None:
        assert _unregistered_literals(_live_code_sites()) == set()

    def test_every_non_literal_code_site_is_a_reviewed_forwarder(self) -> None:
        assert _unreviewed_forwarders(_live_code_sites()) == set()

    def test_reviewed_forwarders_all_still_exist(self) -> None:
        live = {(site.path, site.function, site.expression) for site in _live_code_sites() if not site.is_literal}
        assert _REVIEWED_FORWARDERS - live == set()

    def test_guidance_catalogue_is_a_subset_of_the_registry(self) -> None:
        assert set(_VALIDATION_GUIDANCE_BY_CODE) - REGISTERED_ERROR_CODES == set()

    def test_subset_pin_detects_an_unregistered_catalogue_key(self) -> None:
        catalogue = {*_VALIDATION_GUIDANCE_BY_CODE, "zz_catalogue_only"}
        assert catalogue - REGISTERED_ERROR_CODES == {"zz_catalogue_only"}

    def test_imported_advisor_signoff_code_is_registered(self) -> None:
        assert ADVISOR_SIGNOFF_BLOCKED_CODE in REGISTERED_ERROR_CODES

    def test_imported_required_control_coverage_code_is_registered(self) -> None:
        from elspeth.web.composer.error_codes import REQUIRED_CONTROL_COVERAGE_CODE

        assert REQUIRED_CONTROL_COVERAGE_CODE in REGISTERED_ERROR_CODES

    def test_every_category_is_registered(self) -> None:
        assert {category.value for category in ToolArgumentErrorCategory} <= REGISTERED_ERROR_CODES

    def test_every_tool_argument_error_code_is_registered(self) -> None:
        # Forwarded as ``error_code`` by the planner and discovery feedback.
        from elspeth.web.composer.protocol import _TOOL_ARGUMENT_ERROR_CODES

        assert _TOOL_ARGUMENT_ERROR_CODES <= REGISTERED_ERROR_CODES

    def test_forwarded_execution_code_sources_are_registered(self) -> None:
        """The closed sources behind the execution forwarders above."""
        from typing import get_args

        from elspeth.contracts.blobs_inline import BlobInlineValidationCategory
        from elspeth.web.execution._validation_diagnostics import _SETTINGS_MISSING_PART_REFRAMES
        from elspeth.web.interpretation_state import (
            INTERPRETATION_REVIEW_DRIFT_CODE,
            INTERPRETATION_REVIEW_PENDING_CODE,
            SOURCE_DATA_CONTRACT_ANALYSIS_LIMIT_CODE,
        )

        assert {
            INTERPRETATION_REVIEW_PENDING_CODE,
            INTERPRETATION_REVIEW_DRIFT_CODE,
            SOURCE_DATA_CONTRACT_ANALYSIS_LIMIT_CODE,
        } <= REGISTERED_ERROR_CODES
        assert {reframe[0] for reframe in _SETTINGS_MISSING_PART_REFRAMES.values()} <= REGISTERED_ERROR_CODES
        assert {
            f"{category}_inline_blob_content" for category in get_args(BlobInlineValidationCategory) if category != "not_text"
        } <= REGISTERED_ERROR_CODES
        assert "inline_blob_not_text" in REGISTERED_ERROR_CODES
        from elspeth.web.sessions.protocol import PromptFileTooLargeError

        assert PromptFileTooLargeError.error_code in REGISTERED_ERROR_CODES
        assert {"web_scrape_private_network_not_allowed", "web_fetch_private_network_not_allowed"} <= REGISTERED_ERROR_CODES

    def test_every_blocking_proof_diagnostic_code_is_registered(self) -> None:
        from elspeth.web.composer.tools.generation import _BLOCKING_DIAGNOSTIC_CODES

        assert _BLOCKING_DIAGNOSTIC_CODES <= REGISTERED_ERROR_CODES

    def test_instrument_does_not_read_fstring_fragments_as_codes(self) -> None:
        planted = "def f(state, c):\n    return _failure_result(state, 'm', error_code=f'{c}_zz_suffix')\n"
        sites = _code_sites("planted.py", planted)
        assert _unregistered_literals(sites) == set()
        assert _unreviewed_forwarders(sites) == {("planted.py", "f", "f'{c}_zz_suffix'")}

    @pytest.mark.parametrize("expression", ["diagnostic['code']", "error.error_code"])
    def test_source_proof_reuses_reviewed_code_forwarders(self, expression: str) -> None:
        source = f"def _source_proof_unavailable_validation():\n    return ValidationError(error_code={expression})\n"
        sites = _code_sites("composer/composition_completion.py", source)
        assert _unregistered_literals(sites) == set()
        assert _unreviewed_forwarders(sites) == set()

    @pytest.mark.parametrize(
        "expression",
        ["'zz_unregistered_source_proof'", "diagnostic['other_code']", "other_error.error_code"],
    )
    def test_source_proof_census_still_refuses_new_code_values(self, expression: str) -> None:
        source = f"def _source_proof_unavailable_validation():\n    return ValidationError(error_code={expression})\n"
        sites = _code_sites("composer/composition_completion.py", source)
        assert _unregistered_literals(sites) or _unreviewed_forwarders(sites)

    def test_subscript_value_does_not_hide_unregistered_literal_codes(self) -> None:
        source = (
            "def _source_proof_unavailable_validation():\n"
            "    return ValidationError(error_code=['plugin_options_invalid', 'zz_unregistered_source_proof'][0])\n"
        )
        sites = _code_sites("composer/composition_completion.py", source)
        assert _unregistered_literals(sites) == {
            ("composer/composition_completion.py", "_source_proof_unavailable_validation", "zz_unregistered_source_proof")
        }

    def test_source_proof_diagnostic_producer_refuses_unregistered_forwarded_code(self) -> None:
        from elspeth.web.composer.tools.generation import _blocking_diagnostic

        with pytest.raises(AssertionError, match="not registered"):
            _blocking_diagnostic(
                code="zz_unregistered_source_proof",
                message="Synthetic diagnostic.",
                suggested_repair="Retry the synthetic check.",
                evidence_locator={"source": "blob", "source_name": "source"},
            )

    def test_source_proof_forwards_registered_owned_diagnostics(self) -> None:
        from elspeth.web.composer.composition_completion import _source_proof_unavailable_validation
        from elspeth.web.composer.tools.generation import ProofUnavailable, _blocking_diagnostic

        codes = ("source_blob_unavailable", "csv_duplicate_headers")
        proof = ProofUnavailable(
            tuple(
                _blocking_diagnostic(
                    code=code,
                    message="Synthetic source diagnostic.",
                    suggested_repair="Retry the synthetic source check.",
                    evidence_locator={"source": "blob", "source_name": "source"},
                )
                for code in codes
            )
        )

        result = _source_proof_unavailable_validation(_empty_state(), proof, None)

        assert [error.error_code for error in result.errors[:2]] == list(codes)
        assert {error.error_code for error in result.errors} <= REGISTERED_ERROR_CODES

    def test_every_plugin_unavailable_reason_is_registered(self) -> None:
        from elspeth.web.plugin_policy.models import PluginUnavailableReason

        assert {reason.value for reason in PluginUnavailableReason} <= REGISTERED_ERROR_CODES


# ---------------------------------------------------------------------------
# Redaction behaviour
# ---------------------------------------------------------------------------


def _empty_state() -> CompositionState:
    return CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _persisted_first_error(tool_name: str, error_code: str) -> dict[str, object]:
    result = _failure_result(_empty_state(), "Invalid option 'secretvalue'", error_code=error_code)
    redacted = redact_tool_call_response(tool_name, result.to_dict(), telemetry=NoopRedactionTelemetry())
    errors = redacted["validation"]["errors"]
    assert isinstance(errors, list)
    first = errors[0]
    assert isinstance(first, dict)
    return first


@pytest.mark.parametrize(
    ("tool_name", "error_code"),
    [
        ("set_source", "plugin_options_invalid"),
        ("upsert_node", "plugin_options_invalid"),
        ("set_output", "plugin_options_invalid"),
        ("set_pipeline", "plugin_options_invalid"),
        ("patch_source_options", "plugin_options_invalid"),
        ("set_source_from_blob", "plugin_options_invalid"),
        ("set_source_from_blobs", "plugin_options_invalid"),
        ("splice_transform", "plugin_options_invalid"),
        ("patch_output_options", "plugin_options_invalid"),
        ("patch_node_options", "plugin_options_invalid"),
        ("patch_node_options", "prompt_template_parts_required"),
        ("inspect_prompt_targets", "inspect_after_uncheckpointed_mutation"),
        ("wire_blob_inline_ref", "inline_blob_not_text"),
        ("wire_blob_inline_ref", "inline_blob_missing"),
        ("wire_blob_inline_ref", "inline_blob_not_ready"),
        ("wire_blob_inline_ref", "inline_blob_field_path_invalid"),
        ("wire_blob_inline_ref", "inline_blob_session_required"),
        ("wire_blob_inline_ref", "inline_blob_id_invalid"),
        ("update_blob", "blob_bound_update"),
        ("delete_blob", "blob_bound_delete"),
        # Plugin-policy and execution-validation codes (produced outside
        # web/composer) on option tools.
        ("upsert_node", "profile_alias_used_as_bucket"),
        ("upsert_node", "required_control_unavailable"),
        ("set_pipeline", "required_control_coverage"),
        ("set_pipeline", "source_data_contract_analysis_limit_exceeded"),
        ("patch_node_options", "llm_base_url_not_allowed"),
        ("set_source", "fabricated_secret"),
        ("set_source", "power_automate_origin_not_allowed"),
        ("set_output", "power_automate_origin_not_allowed"),
        ("set_pipeline", "source_path_policy_invalid"),
        ("set_pipeline", "sink_path_policy_invalid"),
        ("set_pipeline", "provider_config_path_policy_invalid"),
        ("set_pipeline", "llm_retry_budget_policy"),
        ("set_pipeline", "source_binding_ambiguous"),
        ("set_pipeline", "source_binding_context_unavailable"),
        ("set_pipeline", "inline_source_content_conflict"),
        ("set_pipeline", "inline_source_csv_inspection_failed"),
        ("set_pipeline", "inline_source_comparison_incomplete"),
        ("set_pipeline", "credential_literal_forbidden"),
        ("set_pipeline", "source_blob_identity_invalid"),
        ("set_pipeline", "source_blob_unavailable"),
        ("set_pipeline", "source_blob_plugin_required"),
        ("set_pipeline", "source_blob_changed"),
        ("set_pipeline", "source_blob_encoding_invalid"),
        ("set_source_from_blobs", "source_blob_duplicate"),
        ("set_source_from_blobs", "source_blob_review_required"),
        ("patch_source_options", "source_binding_locked"),
        ("clear_source", "source_not_found"),
        ("get_blob_content", "blob_content_size_limit"),
    ],
)
def test_registered_code_survives_response_redaction(tool_name: str, error_code: str) -> None:
    entry = _persisted_first_error(tool_name, error_code)
    assert entry["error_code"] == error_code
    # The message stays redacted: only the closed code crosses.
    assert entry["message"] != "Invalid option 'secretvalue'"


# The 10 option-bearing tools (plan §1.2): R1 is decided on their rejection codes.
_OPTION_TOOLS = (
    "set_source",
    "patch_source_options",
    "set_source_from_blob",
    "set_source_from_blobs",
    "set_pipeline",
    "upsert_node",
    "splice_transform",
    "patch_node_options",
    "set_output",
    "patch_output_options",
)


@pytest.mark.parametrize("tool_name", _OPTION_TOOLS)
def test_unregistered_code_is_still_redacted(tool_name: str) -> None:
    entry = _persisted_first_error(tool_name, "zz_not_a_registered_code")
    assert entry["error_code"] == _REDACTED_TEXT


def test_arg_error_projection_persists_the_category() -> None:
    projection = redact_arg_error_response(
        error_class="ToolArgumentError",
        error_category=ToolArgumentErrorCategory.SCHEMA_SHAPE,
        error_message="m",
    )
    assert projection["error_category"] == "schema_shape"
    assert projection["error_class"] == "ToolArgumentError"
