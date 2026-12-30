"""Name SDK senders and their header admission calls.

HTTPX construction has a separate gate. The runtime tests exercise the values
these owners accept. Here we check call sites, including admission in shared
configuration code, without importing optional SDKs.
"""

import ast
from collections import Counter
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3] / "src" / "elspeth"
_OTLP = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter.OTLPSpanExporter"
_SENDERS = {
    "boto3.client",
    "chat.completions.create",
    "langfuse.Langfuse",
    "litellm.acompletion",
    "litellm.completion",
    "openai.AsyncAzureOpenAI",
    "openai.AsyncOpenAI",
    "openai.AzureOpenAI",
    "openai.OpenAI",
    _OTLP,
}

# Identify each call by module and enclosing function. A second call in the
# same owner needs review too. Header checks at dispatch precede SDK entry.
_REVIEWED = {
    "plugins/infrastructure/clients/llm.py:AuditedLLMClient.chat_completion": (
        "_header_audited_request",
        "_provider_headers_admissible",
        "_provider_headers_admissible",
        "chat.completions.create",
    ),
    "plugins/infrastructure/clients/llm.py:AuditedLLMClient._provider_headers_admissible": ("_provider_header_check",),
    "plugins/infrastructure/clients/llm.py:AuditedLLMClient._header_audited_request": ("_header_options_admissible",),
    "plugins/infrastructure/clients/llm.py:AuditedLLMClient._header_options_admissible": ("require_provider_headers",),
    "plugins/infrastructure/clients/llm.py:AuditedLLMClient._provider_headers_admissible": ("_provider_header_check",),
    "plugins/transforms/llm/providers/azure.py:AzureLLMProvider.__init__": ("require_http_header_value",),
    "plugins/transforms/llm/providers/azure.py:AzureLLMProvider._get_underlying_client": ("deadline_bound_client", "openai.AzureOpenAI"),
    "plugins/transforms/llm/providers/bedrock.py:BedrockCredentials.check_environment": ("require_provider_namespace",),
    "plugins/transforms/llm/providers/bedrock.py:_LiteLLMSDKAdapter.create": (
        "require_bearer_token",
        "require_http_header_value",
        "require_provider_headers",
        "litellm.completion",
    ),
    "web/composer/provider_gateway.py:_litellm_acompletion": (
        "require_provider_environment",
        "require_bearer_token",
        "require_provider_headers",
        "litellm.acompletion",
    ),
    "plugins/transforms/llm/langfuse.py:create_langfuse_tracer": ("langfuse.Langfuse",),
    "plugins/transforms/llm/tracing.py:LangfuseTracingConfig.__post_init__": ("is_admissible_http_header_value",),
    "telemetry/exporters/otlp.py:OTLPExporter.configure": ("_validate_headers", _OTLP),
    "telemetry/exporters/otlp.py:_validate_headers": ("is_admissible_http_header_value",),
    "plugins/transforms/aws/textract_config_shared.py:validate_textract_credential_fields": (
        "require_http_header_value",
        "require_http_header_value",
    ),
    "plugins/transforms/aws/textract_document_analysis.py:AWSTextractDocumentAnalysisConfig._consistency": (
        "validate_textract_credential_fields",
    ),
    "plugins/transforms/aws/textract_inline_analysis.py:AWSTextractInlineAnalysisConfig._consistency": (
        "validate_textract_credential_fields",
    ),
    "plugins/transforms/aws/textract_client.py:build_textract_sdk_client": ("boto3.client",),
    "plugins/transforms/aws/textract_bucket_region.py:build_s3_head_bucket_sdk_client": ("boto3.client",),
    "plugins/aws_s3_common.py:build_s3_client": ("boto3.client",),
    "plugins/transforms/aws/guardrails_client.py:build_bedrock_runtime_client": ("boto3.client",),
    "web/_aws_ecs_acceptance/operator_telemetry.py:_build_aws_observability_client": ("boto3.client",),
    "web/_aws_ecs_acceptance/orphan_sweep.py:_build_orphan_sweep_clients.client": ("boto3.client",),
}

type Site = tuple[str, str]


def _sites(path: str, tree: ast.Module) -> Counter[Site]:
    found: Counter[Site] = Counter()

    def resolve(expr: ast.expr, aliases: dict[str, str]) -> str:
        if isinstance(expr, ast.Name):
            return aliases.get(expr.id, expr.id)
        if isinstance(expr, ast.Attribute):
            return resolve(expr.value, aliases) + "." + expr.attr
        return ""

    def visit(node: ast.AST, owner: str, aliases: dict[str, str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            owner = f"{owner}.{node.name}" if owner else node.name
            aliases = aliases.copy()
            if owner == "AuditedLLMClient.chat_completion":
                # Each invocation checks after waiting and again when the host admits a paid attempt.
                steps = [ast.unparse(s.body[0] if isinstance(s, ast.Try) else s) for s in node.body]
                markers = ("_acquire_rate_limit(", "_provider_headers_admissible(", "_before_llm_call(", "chat.completions.create(")
                assert [step for step in steps if any(marker in step for marker in markers)] == [
                    "self._acquire_rate_limit(timing=timing)",
                    "if not self._provider_headers_admissible():\n    raise record_header_refusal() from None",
                    "llm_call_attempt = self._before_llm_call()",
                    "if llm_call_attempt is not None and (not self._provider_headers_admissible()):\n    raise record_header_refusal() from None",
                    "with timing.provider_call():\n    response = self._client.chat.completions.create(**sdk_kwargs)",
                ]
            if owner == "AuditedLLMClient._provider_headers_admissible":
                assert ast.unparse(ast.Module(body=node.body, type_ignores=[])) == ast.unparse(
                    ast.parse("""
if self._provider_header_check is not None:
    try:
        self._provider_header_check()
    except InvalidHTTPHeaderValue:
        return False
return True
""")
                )
        elif isinstance(node, ast.Import):
            for item in node.names:
                if item.asname:
                    aliases[item.asname] = item.name
        elif isinstance(node, ast.ImportFrom):
            for item in node.names:
                aliases[item.asname or item.name] = f"{node.module}.{item.name}"
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, (ast.Name, ast.Attribute)):
            value = resolve(node.value, aliases)
            for binding in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(binding, ast.Name):
                    aliases[binding.id] = value
        elif isinstance(node, ast.Call):
            site = f"{path}:{owner}"
            target = resolve(node.func, aliases)
            if target.endswith(".chat.completions.create"):
                target = "chat.completions.create"
            if target in _SENDERS:
                found[site, target] += 1
            elif (name := target.rsplit(".", 1)[-1]) in _REVIEWED.get(site, ()):
                assert not any(found[site, sender] for sender in _SENDERS), f"{site} called {name} after SDK entry"
                found[site, name] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, owner, aliases)

    visit(tree, "", {})
    return found


def _check(actual: Counter[Site], reviewed: dict[str, tuple[str, ...]]) -> None:
    expected = Counter((owner, name) for owner, calls in reviewed.items() for name in calls)
    assert actual == expected, f"Unreviewed calls {actual - expected}. Missing calls {expected - actual}."


def test_sdk_header_senders() -> None:
    actual: Counter[Site] = Counter()
    for parsed in iter_gate_sources(_ROOT):
        actual.update(_sites(parsed.path.relative_to(_ROOT).as_posix(), parsed.tree))
    _check(actual, _REVIEWED)


def test_litellm_completion_senders_are_exactly_the_two_dispatch_boundaries() -> None:
    actual: Counter[Site] = Counter()
    for parsed in iter_gate_sources(_ROOT):
        actual.update(_sites(parsed.path.relative_to(_ROOT).as_posix(), parsed.tree))
    assert Counter({site: count for site, count in actual.items() if site[1].startswith("litellm.")}) == Counter(
        {
            ("plugins/transforms/llm/providers/bedrock.py:_LiteLLMSDKAdapter.create", "litellm.completion"): 1,
            ("web/composer/provider_gateway.py:_litellm_acompletion", "litellm.acompletion"): 1,
        }
    )


@pytest.mark.parametrize("sender", sorted(_SENDERS))
def test_new_sender_requires_review(sender: str) -> None:
    source = f"def send():\n    dispatch = {sender}\n    dispatch()"
    actual = _sites("new.py", ast.parse(source))
    assert actual == Counter({("new.py:send", sender): 1})
    with pytest.raises(AssertionError, match="Unreviewed calls"):
        _check(actual, {})


def test_import_alias_and_missing_admission() -> None:
    owner = "web/composer/provider_gateway.py:_litellm_acompletion"
    code = """from litellm import acompletion as send
async def _litellm_acompletion():
    require_provider_environment()
    require_bearer_token(key)
    require_provider_headers(headers)
    await send()
"""
    reviewed = {owner: _REVIEWED[owner]}
    path = "web/composer/provider_gateway.py"
    _check(_sites(path, ast.parse(code)), reviewed)
    with pytest.raises(AssertionError, match="Unreviewed calls"):
        _check(_sites(path, ast.parse(code + "    await send()\n")), reviewed)
    with pytest.raises(AssertionError, match=r"Missing calls.*require_provider_headers"):
        _check(_sites(path, ast.parse(code.replace("require_provider_headers(headers)", "pass"))), reviewed)
    with pytest.raises(AssertionError, match="after SDK entry"):
        _sites(path, ast.parse(code + "    require_provider_headers(headers)\n"))
    assert not _sites(path, ast.parse("response.get('headers')"))
