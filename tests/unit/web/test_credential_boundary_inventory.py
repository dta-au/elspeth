"""Closed inventories for Web/Composer credential-boundary owner seams."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

ROOT = Path(__file__).resolve().parents[3]

_EXPLICIT_REQUEST_BASES = frozenset({"_Provenance", "CreateInlineBlobRequest"})

# The values name the owner policy, not a second implementation. Exact
# equality makes a newly added free-text request field choose a disposition.
_FREE_TEXT_DISPOSITIONS = {
    "src/elspeth/web/_acceptance_common/replica_probes.py:ProbeRequest.method": "private_acceptance_probe",
    "src/elspeth/web/_acceptance_common/replica_probes.py:ProbeRequest.path": "private_acceptance_probe",
    "src/elspeth/web/auth/admin_routes.py:CreateUserRequest.display_name": "model_guard",
    "src/elspeth/web/auth/admin_routes.py:CreateUserRequest.email": "model_guard",
    "src/elspeth/web/auth/admin_routes.py:CreateUserRequest.username": "model_guard",
    "src/elspeth/web/auth/admin_routes.py:DeleteUserRequest.reason": "model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:ActivateIdentityRequest.note": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:AssertRelationshipRequest.from_identity_id": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:AssertRelationshipRequest.note": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:AssertRelationshipRequest.to_identity_id": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:DisableIdentityRequest.reason": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:EnableIdentityRequest.note": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:GrantRoleRequest.identity_id": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:GrantRoleRequest.note": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:GrantRoleRequest.scope": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:PreProvisionIdentityRequest.note": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:PreProvisionIdentityRequest.organisation_id": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:PreProvisionIdentityRequest.subject": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:PreProvisionIdentityRequest.username": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:RevokeRequest.note": "inherited_model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:_Provenance.console_request_id": "model_guard",
    "src/elspeth/web/auth/identity_admin_routes.py:_Provenance.on_behalf_of": "model_guard",
    "src/elspeth/web/auth/quota_routes.py:RevokeQuotaBody.console_request_id": "model_guard",
    "src/elspeth/web/auth/quota_routes.py:RevokeQuotaBody.on_behalf_of": "model_guard",
    "src/elspeth/web/auth/quota_routes.py:SetQuotaBody.console_request_id": "model_guard",
    "src/elspeth/web/auth/quota_routes.py:SetQuotaBody.on_behalf_of": "model_guard",
    "src/elspeth/web/auth/routes.py:LoginRequest.password": "authentication_credential_channel",  # secret-scan: allow-this-line
    "src/elspeth/web/auth/routes.py:LoginRequest.username": "authentication_credential_channel",
    "src/elspeth/web/auth/routes.py:RegisterRequest.display_name": "authentication_credential_channel",
    "src/elspeth/web/auth/routes.py:RegisterRequest.email": "authentication_credential_channel",
    "src/elspeth/web/auth/routes.py:RegisterRequest.password": "authentication_credential_channel",  # secret-scan: allow-this-line
    "src/elspeth/web/auth/routes.py:RegisterRequest.username": "authentication_credential_channel",
    "src/elspeth/web/auth/routes.py:SsoCompleteRequest.code": "authentication_credential_channel",
    "src/elspeth/web/auth/routes.py:VerifyEmailRequest.token": "authentication_credential_channel",
    "src/elspeth/web/blobs/schemas.py:CreateInlineBlobRequest.content": "data_plane_body",
    "src/elspeth/web/blobs/schemas.py:CreateInlineBlobRequest.filename": "route_guard",
    "src/elspeth/web/blobs/prompt_text_routes.py:SavePromptFileRequest.content": "data_plane_body",
    "src/elspeth/web/blobs/prompt_text_routes.py:SavePromptFileRequest.expected_sha256": "structural_identifier",
    "src/elspeth/web/blobs/prompt_text_routes.py:SavePromptFileRequest.field_path": "structural_identifier",
    "src/elspeth/web/blobs/prompt_text_routes.py:SavePromptFileRequest.node_id": "structural_identifier",
    "src/elspeth/web/composer/boot_probe.py:ComposerProbeRequest.model": "server_configuration_probe",
    "src/elspeth/web/composer/pipeline_planner.py:PlannerPriorUserRequest.content": "provider_boundary_guard",
    "src/elspeth/web/composer/pipeline_planner.py:_PlannerRequest.instruction": "provider_boundary_guard",
    "src/elspeth/web/composer/pipeline_planner.py:_PlannerRequest.intent": "provider_boundary_guard",
    "src/elspeth/web/composer/advisor_context.py:AdvisorContextRequest.attempted_actions": "provider_boundary_guard",
    "src/elspeth/web/composer/advisor_context.py:AdvisorContextRequest.problem_summary": "provider_boundary_guard",
    "src/elspeth/web/composer/advisor_context.py:AdvisorContextRequest.recent_errors": "provider_boundary_guard",
    "src/elspeth/web/composer/advisor_context.py:AdvisorContextRequest.schema_excerpt": "provider_boundary_guard",
    "src/elspeth/web/execution/schemas.py:ExecuteRequest.fanout_ack_token": "execution_acknowledgement",
    "src/elspeth/web/execution/schemas.py:ExecuteRequest.secret_ack_token": "execution_acknowledgement",
    "src/elspeth/web/preferences/models.py:UpdateComposerPreferencesRequest.tutorial_run_id": "structural_identifier",
    "src/elspeth/web/preferences/models.py:UpdateComposerPreferencesRequest.tutorial_session_id": "structural_identifier",
    "src/elspeth/web/preferences/models.py:UpdateComposerPreferencesRequest.tutorial_source_data_hash": "structural_identifier",
    "src/elspeth/web/secrets/schemas.py:CreateSecretRequest.name": "managed_secret_channel",
    "src/elspeth/web/secrets/schemas.py:CreateSecretRequest.value": "managed_secret_channel",
    # Parsed in memory and answered to the same user; the import scans the text where it enters.
    "src/elspeth/web/sessions/routes/composer/state.py:ImportMissingFilesRequest.yaml": "parsed_not_persisted",
    "src/elspeth/web/sessions/routes/composer/state.py:ImportStateYamlRequest.common_prompt_queries": "structural_identifier",
    "src/elspeth/web/sessions/routes/composer/state.py:ImportStateYamlRequest.yaml": "parsed_state_guard",
    "src/elspeth/web/sessions/routes/composer/state.py:InlineBlobBindingRequest.blob_id": "structural_identifier",
    "src/elspeth/web/sessions/routes/composer/state.py:SourceBlobRowsBindingRequest.blob_ids": "structural_identifier",
    "src/elspeth/web/sessions/routes/composer/state.py:SinkPathBindingRequest.relative_path": "field_guard",
    "src/elspeth/web/sessions/prompt_file_approval.py:PromptFileApprovalRequest.actor_user_id": "structural_identifier",
    "src/elspeth/web/sessions/prompt_file_approval.py:PromptFileApprovalRequest.content_sha256": "structural_identifier",
    "src/elspeth/web/sessions/prompt_file_approval.py:PromptFileApprovalRequest.field_path": "structural_identifier",
    "src/elspeth/web/sessions/prompt_file_approval.py:PromptFileApprovalRequest.node_id": "structural_identifier",
    "src/elspeth/web/sessions/routes/workflow/approvals.py:ApprovalDecisionBody.note": "field_guard",
    "src/elspeth/web/sessions/routes/workflow/approvals.py:ApprovalRequestBody.approver_identity_id": "structural_identifier",
    "src/elspeth/web/sessions/routes/workflow/approvals.py:ApprovalRequestBody.note": "field_guard",
    "src/elspeth/web/sessions/routes/workflow/library.py:CurateLibraryEntryRequest.note": "field_guard",
    "src/elspeth/web/sessions/routes/workflow/library.py:PublishLibraryEntryRequest.title": "field_guard",
    "src/elspeth/web/sessions/routes/workflow/reviews.py:AttestBody.note": "field_guard",
    "src/elspeth/web/sessions/routes/workflow/reviews.py:RequestReviewBody.note": "field_guard",
    "src/elspeth/web/sessions/routes/workflow/reviews.py:RequestReviewBody.reviewer_identity_id": "structural_identifier",
    "src/elspeth/web/sessions/routes/workflow/reviews.py:RequestReviewBody.state_id": "structural_identifier",
    "src/elspeth/web/sessions/schemas.py:_SessionOperationRequest.operation_id": "structural_identifier",
    "src/elspeth/web/sessions/schemas.py:AcceptProposalRequest.draft_hash": "structural_identifier",
    "src/elspeth/web/sessions/schemas.py:CreateSessionRequest.title": "route_guard",
    "src/elspeth/web/sessions/schemas.py:ForkSessionRequest.new_message_content": "route_guard",
    "src/elspeth/web/sessions/schemas.py:InterpretationResolveRequest.amended_value": "field_guard",
    "src/elspeth/web/sessions/schemas.py:InterpretationResolveRequest.reviewed_anchor": "structural_identifier",
    "src/elspeth/web/sessions/schemas.py:RejectProposalRequest.reason": "unused_not_persisted",
    "src/elspeth/web/sessions/schemas.py:SendMessageRequest.content": "route_guard",
    "src/elspeth/web/sessions/schemas.py:UpdateSessionRequest.title": "route_guard",
    "src/elspeth/web/sessions/shared_imports.py:ImportRequest.token_hash": "structural_identifier",
    "src/elspeth/web/sessions/shared_imports.py:ImportRequest.user_id": "structural_identifier",
    "src/elspeth/web/shareable_reviews/models.py:MarkReadyForReviewRequest.file_manifest_fingerprint": "structural_identifier",
}


# A collection of text carries free text just as a single string does.
_TEXT_COLLECTIONS = frozenset({"tuple", "list", "set", "frozenset", "Sequence", "Collection", "Iterable"})


def _is_text_annotation(annotation: ast.expr) -> bool:
    if isinstance(annotation, ast.Name):
        return annotation.id == "str"
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _is_text_annotation(annotation.left) or _is_text_annotation(annotation.right)
    if isinstance(annotation, ast.Subscript) and isinstance(annotation.value, ast.Name):
        if annotation.value.id in {"Annotated", "Optional"}:
            inner = annotation.slice.elts[0] if isinstance(annotation.slice, ast.Tuple) else annotation.slice
            return _is_text_annotation(inner)
        if annotation.value.id in _TEXT_COLLECTIONS:
            elements = annotation.slice.elts if isinstance(annotation.slice, ast.Tuple) else [annotation.slice]
            return any(_is_text_annotation(element) for element in elements if not isinstance(element, ast.Constant))
    return False


def _free_text_request_fields(source: str, *, path: str) -> set[str]:
    found: set[str] = set()
    for node in ast.parse(source).body:
        if not isinstance(node, ast.ClassDef):
            continue
        if not (node.name.endswith(("Request", "Body")) or node.name in _EXPLICIT_REQUEST_BASES):
            continue
        for item in node.body:
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name) and _is_text_annotation(item.annotation):
                found.add(f"{path}:{node.name}.{item.target.id}")
    return found


def test_free_text_inventory_scanner_has_positive_and_negative_controls() -> None:
    source = """
class ExampleRequest(BaseModel):
    note: str
    memo: str | None
    count: int
    notes: tuple[str, ...]
    labels: list[str] | None
    remarks: Optional[Sequence[Annotated[str, Field(max_length=10)]]]
    counts: tuple[int, ...]
    references: list[UUID] | None

class ExampleResponse(BaseModel):
    note: str
"""

    assert _free_text_request_fields(source, path="example.py") == {
        "example.py:ExampleRequest.labels",
        "example.py:ExampleRequest.memo",
        "example.py:ExampleRequest.note",
        "example.py:ExampleRequest.notes",
        "example.py:ExampleRequest.remarks",
    }


def test_every_scoped_request_free_text_field_has_a_closed_disposition() -> None:
    observed: set[str] = set()
    for parsed in iter_gate_sources(ROOT / "src/elspeth/web"):
        relative = parsed.path.relative_to(ROOT).as_posix()
        observed.update(_free_text_request_fields(parsed.source, path=relative))

    assert observed == set(_FREE_TEXT_DISPOSITIONS)
    assert set(_FREE_TEXT_DISPOSITIONS.values()) == {
        "authentication_credential_channel",
        "data_plane_body",
        "execution_acknowledgement",
        "field_guard",
        "inherited_model_guard",
        "managed_secret_channel",
        "model_guard",
        "parsed_not_persisted",
        "parsed_state_guard",
        "private_acceptance_probe",
        "provider_boundary_guard",
        "route_guard",
        "server_configuration_probe",
        "structural_identifier",
        "unused_not_persisted",
    }


def test_only_the_missing_files_check_is_parsed_without_being_stored() -> None:
    """The kind is true only for a field whose own test shows that its text stays nowhere.

    For this field: test_missing_files_check_neither_stores_nor_logs_the_document.
    """
    assert {field for field, kind in _FREE_TEXT_DISPOSITIONS.items() if kind == "parsed_not_persisted"} == {
        "src/elspeth/web/sessions/routes/composer/state.py:ImportMissingFilesRequest.yaml"
    }


_ROUTE_GUARD_ARGUMENTS = {
    "src/elspeth/web/blobs/schemas.py:CreateInlineBlobRequest.filename": (
        "src/elspeth/web/blobs/routes.py",
        "body.filename",
    ),
    "src/elspeth/web/sessions/schemas.py:CreateSessionRequest.title": (
        "src/elspeth/web/sessions/routes/sessions.py",
        "title",
    ),
    "src/elspeth/web/sessions/schemas.py:ForkSessionRequest.new_message_content": (
        "src/elspeth/web/sessions/routes/sessions.py",
        "body.new_message_content",
    ),
    "src/elspeth/web/sessions/schemas.py:SendMessageRequest.content": (
        "src/elspeth/web/sessions/routes/composer/operations.py",
        "body.content",
    ),
    "src/elspeth/web/sessions/schemas.py:UpdateSessionRequest.title": (
        "src/elspeth/web/sessions/routes/sessions.py",
        "body.title",
    ),
}
_REQUEST_GUARD_CALLS = frozenset(
    {
        "reject_credential_material",
        "_validate_accepted_value_content",
    }
)


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _node_calls(node: ast.AST, names: frozenset[str]) -> bool:
    return any(isinstance(child, ast.Call) and _call_name(child) in names for child in ast.walk(node))


def _classes_by_name(tree: ast.Module) -> dict[str, ast.ClassDef]:
    return {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}


def _class_has_model_guard(class_name: str, classes: dict[str, ast.ClassDef], seen: frozenset[str] = frozenset()) -> bool:
    if class_name in seen:
        return False
    node = classes[class_name]
    guarded_method = any(
        isinstance(method, ast.FunctionDef)
        and _node_calls(method, frozenset({"reject_credential_material"}))
        and any(
            (isinstance(decorator, ast.Call) and _call_name(decorator) == "model_validator")
            or (isinstance(decorator, ast.Name) and decorator.id == "model_validator")
            for decorator in method.decorator_list
        )
        for method in node.body
    )
    if guarded_method:
        return True
    parent_names = [base.id for base in node.bases if isinstance(base, ast.Name) and base.id in classes]
    return any(_class_has_model_guard(parent, classes, seen | {class_name}) for parent in parent_names)


def _class_has_field_guard(class_name: str, field_name: str, classes: dict[str, ast.ClassDef]) -> bool:
    node = classes[class_name]
    for method in node.body:
        if not isinstance(method, ast.FunctionDef) or not _node_calls(method, _REQUEST_GUARD_CALLS):
            continue
        decorated_fields = {
            arg.value
            for decorator in method.decorator_list
            if isinstance(decorator, ast.Call) and _call_name(decorator) == "field_validator"
            for arg in decorator.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        }
        referenced_fields = {child.attr for child in ast.walk(method) if isinstance(child, ast.Attribute) and isinstance(child.attr, str)}
        if field_name in decorated_fields or field_name in referenced_fields:
            return True
    return False


def _guard_call_arguments(source: str, guard_name: str) -> set[str]:
    return {
        ast.unparse(call.args[0])
        for call in ast.walk(ast.parse(source))
        if isinstance(call, ast.Call) and _call_name(call) == guard_name and call.args
    }


def _unguarded_model_fields(source: str, *, path: str) -> set[str]:
    tree = ast.parse(source)
    classes = _classes_by_name(tree)
    gaps: set[str] = set()
    for site in _free_text_request_fields(source, path=path):
        owner = site.rsplit(":", 1)[1]
        class_name, field_name = owner.split(".", 1)
        if not (_class_has_model_guard(class_name, classes) or _class_has_field_guard(class_name, field_name, classes)):
            gaps.add(site)
    return gaps


def test_model_and_field_guard_dispositions_are_mechanically_verified() -> None:
    trees: dict[str, tuple[ast.Module, dict[str, ast.ClassDef]]] = {}
    for site, disposition in _FREE_TEXT_DISPOSITIONS.items():
        if disposition not in {"field_guard", "inherited_model_guard", "model_guard"}:
            continue
        relative, owner = site.rsplit(":", 1)
        class_name, field_name = owner.split(".", 1)
        if relative not in trees:
            tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
            trees[relative] = (tree, _classes_by_name(tree))
        classes = trees[relative][1]
        if disposition in {"inherited_model_guard", "model_guard"}:
            assert _class_has_model_guard(class_name, classes), site
        else:
            assert _class_has_field_guard(class_name, field_name, classes), site


def test_route_guard_dispositions_are_mechanically_verified() -> None:
    assert set(_ROUTE_GUARD_ARGUMENTS) == {site for site, disposition in _FREE_TEXT_DISPOSITIONS.items() if disposition == "route_guard"}
    for site, (relative, argument) in _ROUTE_GUARD_ARGUMENTS.items():
        arguments = _guard_call_arguments((ROOT / relative).read_text(encoding="utf-8"), "require_no_credential_material")
        assert argument in arguments, site


def test_request_inventory_mutation_controls_detect_new_ingress_and_removed_guard() -> None:
    guarded = """
class ExampleRequest(BaseModel):
    note: str

    @model_validator(mode="after")
    def validate_control(self):
        reject_credential_material(self.model_dump())
        return self
"""
    assert _unguarded_model_fields(guarded, path="example.py") == set()

    removed_guard = guarded.replace("reject_credential_material(self.model_dump())", "pass")
    assert _unguarded_model_fields(removed_guard, path="example.py") == {"example.py:ExampleRequest.note"}

    new_ingress = """
class ExampleRequest(BaseModel):
    note: str

    @field_validator("note")
    def validate_note(cls, value):
        reject_credential_material(value)
        return value

    memo: str
"""
    assert _unguarded_model_fields(new_ingress, path="example.py") == {"example.py:ExampleRequest.memo"}


_PROVIDER_MODULES = (
    "src/elspeth/web/composer/provider_gateway.py",
    "src/elspeth/web/composer/advisor_checkpoint.py",
    "src/elspeth/web/composer/boot_probe.py",
    "src/elspeth/web/composer/pipeline_planner.py",
    "src/elspeth/web/sessions/_auto_title.py",
)
_PROVIDER_CALL_DISPOSITIONS = {
    "src/elspeth/web/composer/advisor_checkpoint.py:AdvisorCheckpointOwner._call_advisor_with_audit_body._litellm_acompletion": "complete_response_guard",
    "src/elspeth/web/composer/pipeline_planner.py:_plan_pipeline_inner.call_model_body._litellm_acompletion": "complete_response_guard",
    "src/elspeth/web/composer/pipeline_planner.py:_complete_planner_provider._litellm_acompletion": "complete_response_guard",
    "src/elspeth/web/composer/provider_gateway.py:ProviderGateway._call_llm._litellm_acompletion": "complete_response_guard",
    "src/elspeth/web/composer/provider_gateway.py:ProviderGateway._call_text_llm._litellm_acompletion": "complete_response_guard",
    "src/elspeth/web/composer/provider_gateway.py:_litellm_acompletion.acompletion": "request_guard",
    "src/elspeth/web/sessions/_auto_title.py:_maybe_auto_title_session_required._litellm_acompletion": "admitted_title_only",
}
_PROVIDER_GUARD_OWNERS = {
    "src/elspeth/web/composer/advisor_checkpoint.py:AdvisorCheckpointOwner._call_advisor_with_audit_body._litellm_acompletion": (
        ("AdvisorCheckpointOwner._call_advisor_with_audit_body", "_require_no_credential_material_in_completion_fields"),
    ),
    "src/elspeth/web/composer/pipeline_planner.py:_plan_pipeline_inner.call_model_body._litellm_acompletion": (
        ("_parse_response_tool_calls", "require_no_credential_material"),
        ("_parse_response_tool_calls", "require_no_credential_material_in_tool_wire"),
        ("_plan_pipeline_inner", "build_llm_call_record"),
    ),
    "src/elspeth/web/composer/pipeline_planner.py:_complete_planner_provider._litellm_acompletion": (
        ("_parse_response_tool_calls", "require_no_credential_material"),
        ("_parse_response_tool_calls", "require_no_credential_material_in_tool_wire"),
        ("_plan_pipeline_inner", "build_llm_call_record"),
    ),
    "src/elspeth/web/composer/provider_gateway.py:ProviderGateway._call_llm._litellm_acompletion": (
        ("ProviderGateway._call_llm", "require_no_credential_material_in_tool_wire"),
        ("ProviderGateway._call_llm", "_require_no_credential_material_in_completion"),
        ("ProviderGateway._call_llm_with_audit_body", "_require_no_credential_material_in_completion"),
        ("_require_no_credential_material_in_completion_fields", "require_no_credential_material_in_llm_metadata"),
    ),
    "src/elspeth/web/composer/provider_gateway.py:ProviderGateway._call_text_llm._litellm_acompletion": (
        ("ProviderGateway._call_text_llm", "_require_no_credential_material_in_completion_fields"),
    ),
    "src/elspeth/web/composer/provider_gateway.py:_litellm_acompletion.acompletion": (
        ("_litellm_acompletion", "require_no_credential_material"),
    ),
    "src/elspeth/web/sessions/_auto_title.py:_maybe_auto_title_session_required._litellm_acompletion": (
        ("_admit_title_candidate", "reject_credential_material"),
    ),
}


class _ProviderCallVisitor(ast.NodeVisitor):
    def __init__(self, *, path: str) -> None:
        self.path = path
        self.scopes: list[str] = []
        self.found: set[str] = set()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scopes.append(node.name)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.scopes.append(node.name)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.scopes.append(node.name)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_Call(self, node: ast.Call) -> None:
        call_name: str | None = None
        if isinstance(node.func, ast.Name) and node.func.id == "_litellm_acompletion":
            call_name = node.func.id
        elif isinstance(node.func, ast.Attribute) and node.func.attr in {"_litellm_acompletion", "acompletion", "completion"}:
            call_name = node.func.attr
        if call_name is not None:
            self.found.add(f"{self.path}:{'.'.join(self.scopes)}.{call_name}")
        self.generic_visit(node)


def _provider_calls(source: str, *, path: str) -> set[str]:
    visitor = _ProviderCallVisitor(path=path)
    visitor.visit(ast.parse(source))
    return visitor.found


class _ScopedCallVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scopes: list[str] = []
        self.calls: dict[str, set[str]] = {}

    def _visit_scope(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scopes.append(node.name)
        self.calls.setdefault(".".join(self.scopes), set())
        self.generic_visit(node)
        self.scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scope(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scope(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _call_name(node)
        if self.scopes and name is not None:
            for depth in range(1, len(self.scopes) + 1):
                self.calls.setdefault(".".join(self.scopes[:depth]), set()).add(name)
        self.generic_visit(node)


def _scoped_calls(source: str) -> dict[str, set[str]]:
    visitor = _ScopedCallVisitor()
    visitor.visit(ast.parse(source))
    return visitor.calls


class _ConstructorCallVisitor(ast.NodeVisitor):
    def __init__(self, *, path: str, constructor_names: frozenset[str]) -> None:
        self.path = path
        self.constructor_names = constructor_names
        self.scopes: list[str] = []
        self.found: set[str] = set()

    def _visit_scope(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scopes.append(node.name)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scope(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scope(node)

    def visit_Call(self, node: ast.Call) -> None:
        call_name = _call_name(node)
        if call_name in self.constructor_names:
            self.found.add(f"{self.path}:{'.'.join(self.scopes)}.{call_name}")
        self.generic_visit(node)


def _constructor_calls(source: str, *, path: str, names: frozenset[str]) -> set[str]:
    visitor = _ConstructorCallVisitor(path=path, constructor_names=names)
    visitor.visit(ast.parse(source))
    return visitor.found


def _llm_audit_sources() -> dict[str, str]:
    return {parsed.path.relative_to(ROOT).as_posix(): parsed.source for parsed in iter_gate_sources(ROOT / "src/elspeth")}


def _assert_llm_audit_constructor_inventory(sources: dict[str, str]) -> None:
    direct_record_sites: set[str] = set()
    malformed_sites: set[str] = set()
    for path, source in sources.items():
        direct_record_sites.update(_constructor_calls(source, path=path, names=frozenset({"ComposerLLMCall"})))
        malformed_sites.update(_constructor_calls(source, path=path, names=frozenset({"_MalformedLLMResponseError"})))

    parsing_path = "src/elspeth/web/composer/llm_response_parsing.py"
    provider_path = "src/elspeth/web/composer/provider_gateway.py"
    assert direct_record_sites == {f"{parsing_path}:build_llm_call_record.ComposerLLMCall"}
    assert malformed_sites
    parsing_calls = _scoped_calls(sources[parsing_path])
    provider_calls = _scoped_calls(sources[provider_path])
    assert "require_no_credential_material_in_llm_metadata" in parsing_calls["build_llm_call_record"]
    assert "_require_no_credential_material_in_completion_fields" in provider_calls["_MalformedLLMResponseError.__init__"]
    assert "require_no_credential_material_in_llm_metadata" in provider_calls["_require_no_credential_material_in_completion_fields"]


def test_llm_audit_constructors_are_behind_the_common_metadata_guard() -> None:
    _assert_llm_audit_constructor_inventory(_llm_audit_sources())


def test_llm_audit_constructor_inventory_detects_new_bypass_and_guard_removal() -> None:
    sources = _llm_audit_sources()
    direct_bypass = dict(sources)
    direct_bypass["src/elspeth/web/composer/new_audit_path.py"] = """
def bypass():
    return ComposerLLMCall()
"""
    with pytest.raises(AssertionError):
        _assert_llm_audit_constructor_inventory(direct_bypass)

    record_guard_removed = dict(sources)
    parsing_path = "src/elspeth/web/composer/llm_response_parsing.py"
    record_guard_removed[parsing_path] = record_guard_removed[parsing_path].replace(
        "require_no_credential_material_in_llm_metadata(",
        "removed_credential_guard(",
        1,
    )
    with pytest.raises(AssertionError):
        _assert_llm_audit_constructor_inventory(record_guard_removed)

    malformed_guard_removed = dict(sources)
    provider_path = "src/elspeth/web/composer/provider_gateway.py"
    malformed_guard_removed[provider_path] = malformed_guard_removed[provider_path].replace(
        "_require_no_credential_material_in_completion_fields(",
        "removed_credential_guard(",
        1,
    )
    with pytest.raises(AssertionError):
        _assert_llm_audit_constructor_inventory(malformed_guard_removed)


def test_provider_inventory_scanner_has_positive_and_negative_controls() -> None:
    source = """
async def guarded():
    await gateway._litellm_acompletion(messages=[])

async def ordinary():
    await other_call()
"""

    assert _provider_calls(source, path="example.py") == {"example.py:guarded._litellm_acompletion"}


def test_every_direct_composer_provider_call_has_an_explicit_response_disposition() -> None:
    observed: set[str] = set()
    for relative in _PROVIDER_MODULES:
        observed.update(_provider_calls((ROOT / relative).read_text(encoding="utf-8"), path=relative))

    assert observed == set(_PROVIDER_CALL_DISPOSITIONS)


def test_provider_dispositions_mechanically_verify_their_guard_owners() -> None:
    assert set(_PROVIDER_GUARD_OWNERS) == {
        site for site, disposition in _PROVIDER_CALL_DISPOSITIONS.items() if disposition != "discarded_probe_response"
    }
    calls_by_module: dict[str, dict[str, set[str]]] = {}
    for site, owners in _PROVIDER_GUARD_OWNERS.items():
        relative = site.split(":", 1)[0]
        calls = calls_by_module.setdefault(relative, _scoped_calls((ROOT / relative).read_text(encoding="utf-8")))
        for scope, guard_name in owners:
            assert guard_name in calls.get(scope, set()), (site, scope, guard_name)


def test_provider_guard_mutation_control_detects_removal() -> None:
    source = """
async def call_provider():
    response = await completion()
    require_no_credential_material(response, ())
    return response
"""
    assert "require_no_credential_material" in _scoped_calls(source)["call_provider"]
    mutant = source.replace("require_no_credential_material(response, ())", "pass")
    assert "require_no_credential_material" not in _scoped_calls(mutant)["call_provider"]


def test_common_tool_owners_hold_the_guard_for_new_tools_automatically() -> None:
    owners = {
        "src/elspeth/web/composer/tools/_dispatch.py": ("require_no_credential_material_for_tool",),
        "src/elspeth/web/composer/tool_batch.py": (
            "require_no_credential_material",
            "require_no_credential_material_in_llm_metadata",
        ),
        "src/elspeth/web/composer/provider_gateway.py": ("require_no_credential_material_in_tool_wire",),
        "src/elspeth/web/composer/pipeline_planner.py": ("require_no_credential_material_in_tool_wire",),
        "src/elspeth/composer_mcp/server.py": ("require_no_credential_material_for_tool",),
    }

    for relative, required_calls in owners.items():
        source = (ROOT / relative).read_text(encoding="utf-8")
        for required_call in required_calls:
            assert any(required_call in calls for calls in _scoped_calls(source).values())
            mutant = source.replace(required_call, "removed_credential_guard")
            assert all(required_call not in calls for calls in _scoped_calls(mutant).values())


# Whole-state scans run only where a graph arrives from outside the session: a YAML
# import and a fork of another user's library entry. A session's own saved graph is
# not scanned again when it is read, validated, executed, approved, published or
# disclosed; its bytes reach a provider only through the provider request scan.
_STATE_GUARD_DISPOSITIONS = {
    "src/elspeth/web/sessions/routes/composer/state.py:seed_state_from_runtime_yaml": "yaml_persistence",
    "src/elspeth/web/sessions/routes/workflow/library.py:create_library_router.fork_entry": "library_fork",
}
_STATE_MATERIALIZATION_DISPOSITIONS = {
    # Diff publishes baseline component ids/names and resolved warning messages in a
    # tool result, which reaches the provider only through the provider request scan.
    "src/elspeth/web/composer/tool_batch.py:run_tool_batch._do_dispatch.state_from_committed_record": "provider_guard_downstream",
    # The nominal committed witness is checked against this session/fence;
    # materialization compares authored hashes and effects, not a new input.
    "src/elspeth/web/composer/turn_effects.py:TurnEvidence.accept_checkpoint.state_from_record": "committed_checkpoint_comparison",
    # Graph-review qualification compares the committed checkpoint's identity,
    # fingerprint and field bounds; neither hydration dispatches or publishes it.
    "src/elspeth/web/sessions/service.py:SessionServiceImpl._graph_review_on_connection.read_state.state_from_committed_record": "committed_checkpoint_comparison",
    "src/elspeth/web/sessions/service.py:SessionServiceImpl._validate_terminal_graph_review.state_from_committed_record": "committed_checkpoint_comparison",
    "src/elspeth/web/sessions/service.py:SessionServiceImpl.prepare_graph_recovery._sync.state_from_committed_record": "committed_checkpoint_comparison",
    "src/elspeth/web/composer/held_draft.py:HeldDraft.after.state_from_committed_record": "provider_guard_downstream",
    "src/elspeth/web/sessions/graph_recovery.py:read_editable_checkpoint.composition_payload_from_record": "recovery_checkpoint_guard",
    "src/elspeth/web/sessions/graph_recovery.py:read_editable_checkpoint.state_from_committed_record": "recovery_checkpoint_guard",
    "src/elspeth/web/sessions/graph_recovery.py:require_editable_stored_graph.state_from_committed_record": "recovery_checkpoint_guard",
    "src/elspeth/web/audit_readiness/routes.py:create_audit_readiness_router.explain.state_from_committed_record": "provider_guard_downstream",
    "src/elspeth/web/audit_readiness/service.py:ReadinessService.compute_snapshot._state_from_record": "read_only_diagnostics",
    "src/elspeth/web/composer/tutorial_service.py:_require_tutorial_launch_readiness.state_from_committed_record": "validation_guard_downstream",
    "src/elspeth/web/execution/routes.py:create_execution_router.validate_session_pipeline.state_from_committed_record": "validation_guard_downstream",
    "src/elspeth/web/coordination/repository.py:_RepositoryBlobMutations._require_blob_deletion_retention_clear.state_from_committed_record": "own_state_not_rescanned",
    "src/elspeth/web/execution/service.py:ExecutionServiceImpl._execute_locked.state_from_committed_record": "own_state_not_rescanned",
    "src/elspeth/web/execution/service.py:ExecutionServiceImpl._run_pipeline.state_from_committed_record": "prompt_file_approval_guard",
    "src/elspeth/web/execution/service.py:ExecutionServiceImpl._approval_inputs_from_frozen.state_from_committed_record": "prompt_file_approval_guard",
    "src/elspeth/web/execution/service.py:ExecutionServiceImpl.compile_approval_binding.state_from_committed_record": "own_state_not_rescanned",
    "src/elspeth/web/execution/service.py:ExecutionServiceImpl.validate.state_from_committed_record": "own_state_not_rescanned",
    "src/elspeth/web/sessions/converters.py:pipeline_dict_from_record.state_from_committed_record": "serialization_helper",
    # The row projection inside the restore adapter itself; every site that
    # restores through state_from_record carries its own disposition here.
    "src/elspeth/web/sessions/converters.py:state_from_record.composition_payload_from_record": "restore_adapter",
    "src/elspeth/web/sessions/converters.py:preview_stored_graph.state_from_record": "copy_structure_check",
    # Committed reads and copies share the restore adapter. It retains the
    # restored graph and decision references on the owned record.
    "src/elspeth/web/sessions/converters.py:_admit_stored_composition.state_from_record": "committed_restore_adapter",
    "src/elspeth/web/sessions/converters.py:state_from_committed_record._admit_stored_composition": "committed_restore_adapter",
    "src/elspeth/web/sessions/converters.py:require_copyable_state._admit_stored_composition": "copy_structure_check",
    "src/elspeth/web/sessions/protocol.py:CompositionStateRecord.admitted.state_from_committed_record": "stored_state_admission_check",
    # Revert and fork compare the chosen state with the head to carry matching shield decisions.
    "src/elspeth/web/sessions/service.py:SessionServiceImpl.revert_state_for_operation_receipt._sync.state_from_committed_record": "interpretation_internal",
    "src/elspeth/web/sessions/service.py:SessionServiceImpl.fork_session._sync.state_from_committed_record": "interpretation_internal",
    # Admission of an owned checkpoint (a revert target, a fork point, an attested
    # checkpoint) before the caller's durable operation: the record is already
    # saved in the caller's session, the hydrated graph only has its review rows
    # parsed and is then discarded, and nothing is returned, sent to a provider,
    # written or published.
    "src/elspeth/web/sessions/converters.py:require_readable_stored_state.state_from_committed_record": "stored_state_admission_check",
    "src/elspeth/web/sessions/composer_turn.py:_run_composer_turn._state_from_record": "provider_guard_downstream",
    # Reads the draft a decision was taken on, only to write its metadata into the next draft.
    "src/elspeth/web/sessions/converters.py:stored_metadata_after_decision.state_from_committed_record": "interpretation_internal",
    "src/elspeth/web/sessions/service.py:SessionServiceImpl._read_pipeline_settlement_replay.state_from_committed_record": "proposal_internal",
    "src/elspeth/web/sessions/mutation_capabilities.py:_SessionComposerMutations.create_pipeline_composition_proposal.state_from_committed_record": "proposal_internal",
    "src/elspeth/web/sessions/pending_interpretation.py:_SessionPendingInterpretationPlanner.plan.state_from_committed_record": "interpretation_internal",
    # Automatic source settlement rebuilds this session's decision metadata. The repository
    # independently checks that projection. Neither resolves secret references or sends the draft.
    "src/elspeth/web/sessions/pending_interpretation.py:_SessionPendingInterpretationPlanner.plan.state_from_record": "interpretation_internal",
    "src/elspeth/web/coordination/repository.py:_RepositoryInterpretationMutations._create_pending.state_from_record": "interpretation_internal",
    "src/elspeth/web/sessions/pending_interpretation.py:_SessionPendingInterpretationValidator.__call__.state_from_record": "interpretation_internal",
    # The draft a review is judged against; it is compared and dropped, never returned, sent or written.
    "src/elspeth/web/sessions/pending_interpretation.py:StoredDraft.restored_draft.state_from_committed_record": "interpretation_internal",
    "src/elspeth/web/sessions/pending_interpretation.py:_source_data_contract_demand_from_state_record.state_from_committed_record": "interpretation_internal",
    # Reads only which sources of the published head still need a contract decision.
    "src/elspeth/web/sessions/dead_site_supersession.py:supersede_dead_site_pending_interpretation_events.state_from_committed_record": "interpretation_internal",
    "src/elspeth/web/sessions/proposal_authority.py:_verify_committed_pipeline_authority.state_from_committed_record": "proposal_internal",
    # Source counts for an authenticated card list use the same admitted head as GET state.
    "src/elspeth/web/sessions/routes/interpretation.py:register_interpretation_routes.list_interpretations._state_from_record": "authenticated_state_response",
    "src/elspeth/web/sessions/routes/_helpers.py:_open_decision_matters._state_from_record": "authenticated_state_response",
    "src/elspeth/web/sessions/routes/composer/pipeline_settlement.py:_settle_pipeline_proposal_under_compose_lock._state_from_record": "proposal_internal",
    "src/elspeth/web/sessions/routes/composer/proposals.py:accept_composition_proposal._state_from_record": "proposal_internal",
    "src/elspeth/web/sessions/routes/composer/state.py:_surface_reverted_interpretation_reviews._state_from_record": "interpretation_internal",
    "src/elspeth/web/sessions/routes/composer/state.py:get_current_state._state_from_record": "authenticated_state_response",
    "src/elspeth/web/sessions/routes/composer/state.py:get_state_yaml._state_from_record": "authenticated_state_response",
    "src/elspeth/web/sessions/routes/composer/state.py:list_files_missing_from_import.composition_state_from_runtime_yaml": "read_only_diagnostics",
    "src/elspeth/web/sessions/routes/composer/state.py:seed_state_from_runtime_yaml.composition_state_from_runtime_yaml": "direct_state_guard",
    "src/elspeth/web/sessions/routes/workflow/inspect.py:create_workflow_inspect_router.inspect_workflow_state.state_from_committed_record": "authenticated_state_response",
    "src/elspeth/web/sessions/routes/workflow/library.py:create_library_router.fork_entry.composition_state_from_runtime_yaml": "direct_state_guard",
    # Another user's copy is scanned where it arrives: the fork (fork_entry) and its seed.
    "src/elspeth/web/sessions/routes/workflow/library.py:create_library_router.publish_entry.state_from_committed_record": "consumer_scanned_at_fork",
    "src/elspeth/web/sessions/service.py:SessionServiceImpl.resolve_interpretation_event._sync.state_from_record": "interpretation_internal",
    "src/elspeth/web/sessions/service.py:SessionServiceImpl._settle_pipeline_composition_proposal._sync.state_from_committed_record": "proposal_internal",
    "src/elspeth/web/sessions/service.py:SessionServiceImpl._settle_pipeline_composition_proposal._sync.state_from_record": "proposal_internal",
    "src/elspeth/web/shareable_reviews/service.py:ShareableReviewService.mark_ready_for_review.state_from_committed_record": "validation_guard_downstream",
    "src/elspeth/web/shareable_reviews/service.py:ShareableReviewService.preview_shareable_files.state_from_committed_record": "read_only_diagnostics",
    "src/elspeth/web/shareable_reviews/service.py:_build_snapshot.state_from_committed_record": "validated_publication",
}
_STATE_MATERIALIZATION_NAMES = frozenset(
    {
        "_admit_stored_composition",
        "_state_from_record",
        "composition_payload_from_record",
        "composition_state_from_runtime_yaml",
        "state_from_committed_record",
        "state_from_record",
    }
)


class _ExactCallSiteVisitor(ast.NodeVisitor):
    def __init__(self, *, path: str, names: frozenset[str]) -> None:
        self.path = path
        self.names = names
        self.scopes: list[str] = []
        self.found: set[str] = set()

    def _visit_scope(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scopes.append(node.name)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scope(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scope(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _call_name(node)
        if name == "run_sync_in_worker" and node.args and isinstance(node.args[0], ast.Name):
            name = node.args[0].id  # The worker calls its first argument.
        if name in self.names:
            self.found.add(f"{self.path}:{'.'.join(self.scopes)}.{name}")
        self.generic_visit(node)


def _call_sites(source: str, *, path: str, names: frozenset[str]) -> set[str]:
    visitor = _ExactCallSiteVisitor(path=path, names=names)
    visitor.visit(ast.parse(source))
    return visitor.found


def test_state_use_and_publication_inventory_discovers_new_materialization_sites() -> None:
    observed: set[str] = set()
    for parsed in iter_gate_sources(ROOT / "src/elspeth/web"):
        relative = parsed.path.relative_to(ROOT).as_posix()
        observed.update(_call_sites(parsed.source, path=relative, names=_STATE_MATERIALIZATION_NAMES))

    assert observed == set(_STATE_MATERIALIZATION_DISPOSITIONS)


def test_state_materialization_inventory_detects_new_consumer_and_removed_copy_check() -> None:
    path = "src/elspeth/web/sessions/converters.py"
    source = (ROOT / path).read_text(encoding="utf-8")
    expected = {site for site in _STATE_MATERIALIZATION_DISPOSITIONS if site.startswith(f"{path}:")}
    names = _STATE_MATERIALIZATION_NAMES
    assert _call_sites(source, path=path, names=names) == expected

    for materialization in (
        "state_from_record",
        "state_from_committed_record",
        "composition_payload_from_record",
        "_admit_stored_composition",
    ):
        with_new_consumer = source + f"\n\ndef new_consumer(record):\n    return {materialization}(record)\n"
        assert _call_sites(with_new_consumer, path=path, names=names) == expected | {f"{path}:new_consumer.{materialization}"}

    copy_check = '    _admit_stored_composition(record, "Saved composition state cannot be copied")\n'
    assert source.count(copy_check) == 1
    without_copy_check = source.replace(copy_check, "")
    assert _call_sites(without_copy_check, path=path, names=names) == expected - {
        f"{path}:require_copyable_state._admit_stored_composition"
    }

    restore = "        state = state_from_record(record)\n"
    assert source.count(restore) == 1
    without_restore = source.replace(restore, "        pass\n")
    assert _call_sites(without_restore, path=path, names=names) == expected - {f"{path}:_admit_stored_composition.state_from_record"}


def test_state_guard_inventory_and_removal_mutation_control() -> None:
    observed: set[str] = set()
    names = frozenset({"require_no_credential_material_in_state"})
    for parsed in iter_gate_sources(ROOT / "src/elspeth"):
        relative = parsed.path.relative_to(ROOT).as_posix()
        observed.update(_call_sites(parsed.source, path=relative, names=names))

    expected = {f"{scope}.require_no_credential_material_in_state" for scope in _STATE_GUARD_DISPOSITIONS}
    assert observed == expected

    source = """
def publish(state):
    require_no_credential_material_in_state(state)
    persist(state)
"""
    found = {"example.py:publish.require_no_credential_material_in_state"}
    assert _call_sites(source, path="example.py", names=names) == found
    mutant = source.replace("require_no_credential_material_in_state(state)", "pass")
    assert _call_sites(mutant, path="example.py", names=names) == set()
    in_worker = source.replace("material_in_state(state)", "material_in_state, state)").replace(
        "    require_no", "    await run_sync_in_worker(require_no"
    )
    assert _call_sites(in_worker.replace("def publish", "async def publish"), path="example.py", names=names) == found
