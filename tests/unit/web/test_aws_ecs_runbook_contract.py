"""Executable contract for the AWS ECS deployment runbook."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from elspeth.web._aws_ecs_acceptance import task_definition
from elspeth.web.aws_ecs_acceptance import SCENARIO_ASSIGNMENT_NAMES

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "aws-ecs-deployment.md"
COLD_INSTALL_RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "aws-ecs-cold-install.md"
REDEPLOY_RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "aws-ecs-existing-service-redeploy.md"
BEDROCK_RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "aws-ecs-bedrock-opus-sonnet.md"
RUNBOOK_INDEX = REPO_ROOT / "docs" / "runbooks" / "index.md"
DOCKER_GUIDE = REPO_ROOT / "docs" / "guides" / "docker.md"
OIDC_PLAYWRIGHT_CONFIG = REPO_ROOT / "src" / "elspeth" / "web" / "frontend" / "playwright.oidc.config.ts"
TERRAFORM_README = REPO_ROOT / "deploy" / "aws-ecs" / "terraform" / "README.md"
TRACKED_OTEL_CONFIG = (
    REPO_ROOT / "deploy" / "aws-ecs" / "terraform" / "telemetry" / "elspeth.cloudwatch-agent.v1" / "elspeth.cloudwatch-agent.v1.otel.yaml"
)


def _text() -> str:
    return RUNBOOK.read_text(encoding="utf-8")


def _bedrock_text() -> str:
    return BEDROCK_RUNBOOK.read_text(encoding="utf-8")


def _fences(language: str) -> list[str]:
    return re.findall(rf"```{language}\n(.*?)```", _text(), flags=re.DOTALL)


def _markdown_link_targets(text: str) -> set[str]:
    return set(re.findall(r"\[[^]]+\]\(([^)]+)\)", text))


def _container_insights_cleanup_function() -> str:
    text = _text()
    start = text.index("cleanup_container_insights_log_group() {")
    end = text.index('\nif ! cleanup_container_insights_log_group "$SCENARIO_A_INVENTORY"', start)
    return text[start:end]


def _run_container_insights_cleanup(
    tmp_path: Path,
    *,
    present_at: int,
    fail_describe_at: int = 0,
    max_wait_seconds: int = 50,
    quiet_seconds: int = 20,
) -> subprocess.CompletedProcess[str]:
    inventory = tmp_path / "inventory.json"
    inventory.write_text('{"values":{"ECS_CLUSTER":"acceptance-test-cluster"}}', encoding="utf-8")
    describe_count = tmp_path / "describe-count"
    describe_count.write_text("0", encoding="utf-8")
    delete_count = tmp_path / "delete-count"
    delete_count.write_text("0", encoding="utf-8")

    script = f"""
set -Eeuo pipefail
# Bash's SECONDS is special: every read returns the assigned base plus real
# wall-clock seconds since assignment, so a loaded test host would leak real
# time into the runbook's elapsed/quiet arithmetic. Unsetting it strips the
# special behavior for this shell (and its subshells), leaving an ordinary
# variable that the mocked sleep below fully owns — a deterministic clock.
unset SECONDS
SECONDS=0
sleep() {{ SECONDS=$((SECONDS + $1)); }}
aws_capture() {{
  case "$*" in
    *"logs describe-log-groups"*)
      count=$(<"$DESCRIBE_COUNT_FILE")
      count=$((count + 1))
      printf '%s' "$count" >"$DESCRIBE_COUNT_FILE"
      if test "$MOCK_FAIL_DESCRIBE_AT" -gt 0 && test "$count" -eq "$MOCK_FAIL_DESCRIBE_AT"; then
        printf '%s\n' 'aws_command_failed' >&2
        return 254
      fi
      if test "$count" -eq "$MOCK_PRESENT_AT"; then
        printf '{{"logGroups":[{{"logGroupName":"%s"}}]}}\n' "$log_group"
      else
        printf '%s\n' '{{"logGroups":[]}}'
      fi
      ;;
    *"logs delete-log-group"*)
      count=$(<"$DELETE_COUNT_FILE")
      printf '%s' "$((count + 1))" >"$DELETE_COUNT_FILE"
      ;;
    *) return 64 ;;
  esac
}}
{_container_insights_cleanup_function()}
set +e
cleanup_container_insights_log_group "$INVENTORY_PATH"
status=$?
set -e
printf 'status=%s describe_calls=%s delete_calls=%s\n' \
  "$status" "$(<"$DESCRIBE_COUNT_FILE")" "$(<"$DELETE_COUNT_FILE")"
exit "$status"
"""
    env = {
        **os.environ,
        "AWS_REGION": "ap-southeast-1",
        "DESCRIBE_COUNT_FILE": str(describe_count),
        "DELETE_COUNT_FILE": str(delete_count),
        "INVENTORY_PATH": str(inventory),
        "MOCK_PRESENT_AT": str(present_at),
        "MOCK_FAIL_DESCRIBE_AT": str(fail_describe_at),
        "ELSPETH_CONTAINER_INSIGHTS_MAX_WAIT_SECONDS": str(max_wait_seconds),
        "ELSPETH_CONTAINER_INSIGHTS_POLL_INTERVAL_SECONDS": "10",
        "ELSPETH_CONTAINER_INSIGHTS_QUIET_SECONDS": str(quiet_seconds),
    }
    return subprocess.run(["bash"], input=script, capture_output=True, text=True, check=False, env=env)


def _json_documents() -> list[object]:
    return [json.loads(block) for block in _fences("json")]


def _yaml_documents() -> list[object]:
    return [yaml.safe_load(block) for block in _fences("yaml")]


def test_runbook_preserves_task_local_nonessential_healthy_sidecar() -> None:
    task = next(document for document in _json_documents() if isinstance(document, dict) and "containerDefinitions" in document)
    containers = {container["name"]: container for container in task["containerDefinitions"]}
    sidecar = containers["cloudwatch-agent"]
    app = containers["elspeth-web"]

    assert sidecar["essential"] is False
    assert sidecar["image"] == "${CLOUDWATCH_AGENT_IMAGE}"
    assert "portMappings" not in sidecar
    assert app["dependsOn"] == [{"containerName": "cloudwatch-agent", "condition": "HEALTHY"}]
    assert app["command"] == ["web", "--host", "0.0.0.0", "--port", "8451"]
    environment = {entry["name"]: entry["value"] for entry in app["environment"]}
    assert environment == {
        "ELSPETH_WEB__PLUGIN_ALLOWLIST": "${ELSPETH_WEB__PLUGIN_ALLOWLIST}",
        "ELSPETH_WEB__PLUGIN_PREFERENCES": "${ELSPETH_WEB__PLUGIN_PREFERENCES}",
        "ELSPETH_WEB__PLUGIN_CONTROL_MODES": "${ELSPETH_WEB__PLUGIN_CONTROL_MODES}",
        "ELSPETH_WEB__LLM_PROFILES": "${ELSPETH_WEB__LLM_PROFILES}",
        "ELSPETH_WEB__DEFAULT_LLM_PROFILE": "${ELSPETH_WEB__DEFAULT_LLM_PROFILE}",
        "ELSPETH_WEB__BEDROCK_GUARDRAIL_PROFILES": "${ELSPETH_WEB__BEDROCK_GUARDRAIL_PROFILES}",
        "ELSPETH_WEB__BEDROCK_GUARDRAIL_DEFAULT_PROFILES": "${ELSPETH_WEB__BEDROCK_GUARDRAIL_DEFAULT_PROFILES}",
        "ELSPETH_ACCEPTANCE_PLUGIN_POLICY_BINDING_SHA256": "${ELSPETH_ACCEPTANCE_PLUGIN_POLICY_BINDING_SHA256}",
        "ELSPETH_BEDROCK_LIVE_TEST_MODEL": "${ELSPETH_BEDROCK_LIVE_TEST_MODEL}",
        "AWS_REGION": "${AWS_REGION}",
        "ELSPETH_WEB__OPERATOR_TELEMETRY": "aws-otlp",
        "ELSPETH_WEB__OPERATOR_TELEMETRY_ENVIRONMENT": "production",
        "ELSPETH_WEB__OPERATOR_TELEMETRY_RELEASE": "${ELSPETH_RELEASE_SHA_OR_DIGEST}",
        "ELSPETH_WEB__OPERATOR_TELEMETRY_ECS_CLUSTER": "${ECS_CLUSTER_NAME}",
        "ELSPETH_WEB__OPERATOR_TELEMETRY_ECS_SERVICE": "${ECS_SERVICE_NAME}",
        "ELSPETH_WEB__OPERATOR_TELEMETRY_TASK_DEFINITION_FAMILY": "${ECS_TASK_DEFINITION_FAMILY}",
        "ELSPETH_WEB__OPERATOR_TELEMETRY_TASK_DEFINITION_REVISION": "${ECS_TASK_DEFINITION_REVISION}",
        "ELSPETH_ACCEPTANCE_RUN_ID": "${ACCEPTANCE_RUN_ID}",
        "ELSPETH_ACCEPTANCE_CANDIDATE_SHA": "${CANDIDATE_SHA}",
        "ELSPETH_ACCEPTANCE_SCENARIO_ID": "${SCENARIO_ID}",
        "ELSPETH_ACCEPTANCE_S3_BUCKET": "${ELSPETH_TEST_S3_BUCKET}",
        "ELSPETH_ACCEPTANCE_S3_PREFIX": "${SCENARIO_RESOURCE_NAMESPACE}/${ACCEPTANCE_RUN_ID}",
    }
    assert "127.0.0.1:4317" in _text()


def test_runbook_consumes_complete_web_plugin_policy_handoff() -> None:
    text = _text()

    for required in (
        "ELSPETH_WEB__PLUGIN_ALLOWLIST",
        "ELSPETH_WEB__PLUGIN_PREFERENCES",
        "ELSPETH_WEB__PLUGIN_CONTROL_MODES",
        "ELSPETH_WEB__LLM_PROFILES",
        "ELSPETH_WEB__DEFAULT_LLM_PROFILE",
        "ELSPETH_WEB__BEDROCK_GUARDRAIL_PROFILES",
        "ELSPETH_WEB__BEDROCK_GUARDRAIL_DEFAULT_PROFILES",
        "ELSPETH_BEDROCK_LIVE_TEST_MODEL",
        "GET /api/system/status",
        "tutorial_required_control_coverage",
        "typed HTTP 409",
        "plugin_policy",
        "landscape_evidence",
        "run_web_plugin_policy",
    ):
        assert required in text

    assert "register a new task-definition revision" in text
    assert "force a new deployment" in text
    assert "validate-task-definition-policy" in text
    assert "resolve_bound_task_definition CANDIDATE_TASK_DEFINITION" in text
    assert "resolve_bound_task_definition DOCTOR_TASK_DEFINITION" in text
    assert "resolve_bound_task_definition PAYLOAD_VERIFIER_TASK_DEFINITION" in text
    assert "resolve_bound_task_definition LOCAL_AUTH_VERIFIER_TASK_DEFINITION" in text
    assert "resolve_bound_task_definition ROLLBACK_DOCTOR_TASK_DEFINITION" not in text
    assert "--plugin-policy-binding-sha256" in text
    assert "target_llm" in text
    assert "selected_controls" in text
    assert "prompt-shield" in text
    assert "content-safety" in text


def test_runbook_preserves_versioned_config_sidecar_startup() -> None:
    task = next(document for document in _json_documents() if isinstance(document, dict) and "containerDefinitions" in document)
    sidecar = next(container for container in task["containerDefinitions"] if container["name"] == "cloudwatch-agent")

    assert sidecar["entryPoint"] == ["/bin/sh", "-ceu"]
    assert sidecar["command"] == [task_definition._CLOUDWATCH_AGENT_COMMAND]
    environment = {entry["name"]: entry["value"] for entry in sidecar["environment"]}
    assert environment == {
        "ELSPETH_CW_AGENT_CONFIG_JSON_B64": "${CLOUDWATCH_AGENT_CONFIG_JSON_B64}",
        "ELSPETH_CW_AGENT_CONFIG_JSON_SHA256": "${CLOUDWATCH_AGENT_CONFIG_JSON_SHA256}",
        "ELSPETH_CW_AGENT_OTEL_YAML_B64": "${CLOUDWATCH_AGENT_OTEL_YAML_B64}",
        "ELSPETH_CW_AGENT_OTEL_YAML_SHA256": "${CLOUDWATCH_AGENT_OTEL_YAML_SHA256}",
    }
    assert len(sidecar["command"]) == 1
    script = sidecar["command"][0]
    json_path = "/tmp/elspeth-cloudwatch-agent/elspeth.cloudwatch-agent.v1.json"
    otel_path = "/tmp/elspeth-cloudwatch-agent/elspeth.cloudwatch-agent.v1.otel.yaml"
    toml_path = "/tmp/elspeth-cloudwatch-agent/amazon-cloudwatch-agent.toml"
    json_verify = f'"$ELSPETH_CW_AGENT_CONFIG_JSON_SHA256  {json_path}" | sha256sum -c -'
    otel_verify = f'"$ELSPETH_CW_AGENT_OTEL_YAML_SHA256  {otel_path}" | sha256sum -c -'
    translate = f'-mode auto -os linux -input "{json_path}" -output "{toml_path}"'
    exec_agent = f'exec "$AGENT" -config "{toml_path}" -otelconfig "{otel_path}"'
    assert f'base64 -d > "{json_path}"' in script
    assert f'base64 -d > "{otel_path}"' in script
    assert json_verify in script
    assert otel_verify in script
    assert translate in script
    assert exec_agent in script
    assert script.index(json_verify) < script.index(translate)
    assert script.index(otel_verify) < script.index(exec_agent)
    assert script.index(translate) < script.index(exec_agent)


def test_runbook_preserves_supported_agent_health_mode() -> None:
    task = next(document for document in _json_documents() if isinstance(document, dict) and "containerDefinitions" in document)
    sidecar = next(container for container in task["containerDefinitions"] if container["name"] == "cloudwatch-agent")

    assert sidecar["healthCheck"]["command"] == [
        "CMD",
        "python",
        "-c",
        "import socket; socket.create_connection(('127.0.0.1', 4317), timeout=3).close()",
    ]
    assert sidecar["healthCheck"] == task_definition._CLOUDWATCH_AGENT_HEALTH_CHECK
    assert "-m ecs" not in json.dumps(sidecar)


def test_runbook_preserves_versioned_hashed_bounded_agent_config() -> None:
    text = _text()
    for required in (
        "elspeth.cloudwatch-agent.v1",
        "memory_limiter/elspeth",
        "batch/elspeth",
        "awsemf/elspeth",
        "awsxray/elspeth",
        "sha256sum",
        "ELSPETH/Operator",
    ):
        assert required in text

    otel = next(document for document in _yaml_documents() if isinstance(document, dict) and "receivers" in document)
    tracked_otel = yaml.safe_load(TRACKED_OTEL_CONFIG.read_text(encoding="utf-8"))
    assert otel == tracked_otel
    assert set(otel["receivers"]) == {"otlp/elspeth"}
    assert otel["receivers"]["otlp/elspeth"] == {"protocols": {"grpc": {"endpoint": "127.0.0.1:4317"}}}
    assert set(otel["processors"]) == {"memory_limiter/elspeth", "batch/elspeth"}
    assert set(otel["exporters"]) == {"awsemf/elspeth", "awsxray/elspeth"}
    assert otel["exporters"]["awsemf/elspeth"] == {
        "namespace": "ELSPETH/Operator",
        "log_group_name": "${OPERATOR_METRICS_LOG_GROUP}",
        "log_stream_name": "telemetry",
        "dimension_rollup_option": "NoDimensionRollup",
        "retain_initial_value_of_delta_metric": True,
        "resource_to_telemetry_conversion": {"enabled": True},
    }
    assert otel["exporters"]["awsxray/elspeth"] == {}
    assert {
        "OPERATOR_METRICS_LOG_GROUP",
        "CLOUDWATCH_AGENT_IMAGE",
        "CLOUDWATCH_AGENT_CONFIG_JSON_SHA256",
        "CLOUDWATCH_AGENT_OTEL_YAML_SHA256",
    } <= set(SCENARIO_ASSIGNMENT_NAMES)
    assert otel["service"]["pipelines"] == {
        "metrics/elspeth": {
            "receivers": ["otlp/elspeth"],
            "processors": ["memory_limiter/elspeth", "batch/elspeth"],
            "exporters": ["awsemf/elspeth"],
        },
        "traces/elspeth": {
            "receivers": ["otlp/elspeth"],
            "processors": ["memory_limiter/elspeth", "batch/elspeth"],
            "exporters": ["awsxray/elspeth"],
        },
    }
    rendered = json.dumps(otel)
    assert '"awscloudwatch"' not in rendered
    assert '"debug' not in rendered
    assert '"file' not in rendered
    assert "role_arn" not in rendered
    assert "endpoint_override" not in rendered


def test_runbook_preserves_role_separation_without_credentials() -> None:
    text = _text()
    policy = next(
        document
        for document in _json_documents()
        if isinstance(document, dict) and document.get("Version") == "2012-10-17" and "Statement" in document
    )
    actions = {
        action
        for statement in policy["Statement"]
        for action in ([statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"])
    }
    assert {
        "xray:PutTraceSegments",
        "xray:PutTelemetryRecords",
        "logs:DescribeLogStreams",
        "logs:CreateLogStream",
        "logs:PutLogEvents",
        "cloudwatch:GetMetricData",
        "xray:BatchGetTraces",
    } <= actions
    assert "cloudwatch:PutMetricData" not in actions
    assert "Execution role" in text
    assert "Task role" in text
    assert "Do not add keys, profiles, credential headers, role overrides" in text


def test_runbook_preserves_dashboard_cardinality_cost_and_audit_authority() -> None:
    text = _text()
    for required in (
        "run failures",
        "run duration",
        "external-call failures",
        "external-call latency",
        "LLM token",
        "LLM cost",
        "export failure",
        "queue drop",
        "stale export",
        "missing sidecar signal",
        "Landscape",
        "lifecycle",
        "rows",
        "full",
        "retention",
    ):
        assert required in text
    manifest = next(
        document
        for document in _json_documents()
        if isinstance(document, dict) and document.get("schema") == "elspeth.cloudwatch-dimensions.v1"
    )
    dimensions = set(manifest["dimensions"])
    assert dimensions == {
        "service.name",
        "deployment.environment",
        "service.version",
        "cloud.provider",
        "aws.ecs.cluster.name",
        "aws.ecs.service.name",
        "aws.ecs.task.family",
        "aws.ecs.task.revision",
        "cap_type",
        "completion_path",
        "completion_verb",
        "component_type",
        "failure_class",
        "from_mode",
        "kind",
        "reason",
        "operation",
        "probe_status",
        "result",
        "source",
        "status",
        "outcome",
        "to_mode",
    }
    assert dimensions.isdisjoint(
        {
            "user_id",
            "session_id",
            "run_id",
            "row_id",
            "token_id",
            "task_arn",
            "account_id",
            "request_id",
            "prompt",
            "content",
            "url",
            "exception",
        }
    )


def test_every_bash_fence_is_syntactically_valid() -> None:
    fences = _fences("bash")
    assert len(fences) >= 8

    for index, script in enumerate(fences, start=1):
        result = subprocess.run(
            ["bash", "-n"],
            input=script,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"bash fence {index}: {result.stderr}"


def test_every_bash_fence_routes_aws_calls_through_protected_capture() -> None:
    for script in _fences("bash"):
        for line in script.splitlines():
            assert not line.lstrip().startswith("aws "), line


def test_protected_command_wrappers_are_bounded_redacted_and_complete() -> None:
    text = _text()
    capture = text[text.index("export ELSPETH_COMMAND_OUTPUT_LIMIT_BYTES") : text.index("### Closed lifecycle helper wrappers")]

    for helper in ("aws_capture_with_kind", "aws_ecr_login", "terraform_capture", "verify_tf_binding"):
        assert f"{helper}() (" in capture
    for helper in ("aws_capture", "aws_waiter_capture"):
        assert f"{helper}() {{" in capture
    for marker in (
        "ELSPETH_COMMAND_OUTPUT_LIMIT_BYTES=2097152",
        "ulimit -f 4096",
        "timeout --signal=TERM --kill-after=5s",
        '--cli-connect-timeout "$AWS_CLI_CONNECT_TIMEOUT"',
        '--cli-read-timeout "$AWS_CLI_READ_TIMEOUT"',
        "trap 'rm -f",
        "aws_command_failed",
        "terraform_command_failed",
        "docker login --username AWS --password-stdin",
        "elspeth.aws-ecs-tf-binding.v1",
        "terraform_binding_live_mismatch",
    ):
        assert marker in capture
    assert 'cat "$stderr_file"' not in capture
    assert "get-login-password" in capture
    terraform = capture[capture.index("terraform_capture()") : capture.index("verify_tf_binding()")]
    assert "ulimit -f" not in terraform
    assert "ELSPETH_AWS_EXEC_CEILING_SECONDS=420" in capture
    assert "aws_exec_capture()" in capture


def test_container_health_command_is_parseable_json_and_liveness_only() -> None:
    documents: list[Any] = []
    for fence in _fences("json"):
        documents.append(json.loads(fence))

    health_checks = [
        document["healthCheck"] for document in documents if isinstance(document, dict) and isinstance(document.get("healthCheck"), dict)
    ]
    assert len(health_checks) == 1
    command = health_checks[0]["command"]
    assert command[:2] == ["CMD", "python"]
    assert "http.client.HTTPConnection('127.0.0.1',8451,timeout=5)" in command[3]
    assert "r.status == 200" in command[3]
    assert "/api/health" in command[3]
    assert "/api/ready" not in command[3]
    assert "elspeth health" not in command[3]


def test_runbook_pins_core_runtime_and_identity_contracts() -> None:
    text = _text()
    required = (
        "ELSPETH_WEB__DEPLOYMENT_TARGET=aws-ecs",
        "AWS Secrets Manager",
        "Azure equivalent",
        "PostgreSQL",
        "session_db_url",
        "landscape_url",
        "payload_store_path",
        "Cognito/OIDC",
        "auth.db",
        "DELETE",
        "elspeth:ecs-0.8.22-closeout",
        "TARGET_PLATFORM",
        "runtimePlatform",
        "linux/amd64",
        "X86_64",
        "linux/arm64",
        "ARM64",
        "healthCheckGracePeriodSeconds",
        "startPeriod",
        "minimum ACU",
    )
    for marker in required:
        assert marker in text, marker


def test_verifier_overrides_do_not_repeat_the_python_module_entrypoint() -> None:
    text = _text()

    assert '"entryPoint": ["python", "-m", "elspeth.web.aws_ecs_acceptance"]' in text
    assert 'command:["verify-payloads","--landscape-run-id",$run]' in text
    assert 'command:["verify-local-auth"]' in text
    assert 'command:["python","-m","elspeth.web.aws_ecs_acceptance","verify-payloads"' not in text
    assert 'command:["python","-m","elspeth.web.aws_ecs_acceptance","verify-local-auth"]' not in text


def test_runbook_pins_guardrail_telemetry_and_task_role_contracts() -> None:
    text = _text()
    required = (
        "bedrock:InvokeModel",
        "bedrock:ApplyGuardrail",
        "aws_bedrock_prompt_shield",
        "aws_bedrock_content_safety",
        "DRAFT",
        "CloudWatch Agent",
        "127.0.0.1:4317",
        "RunStarted",
        "RunFinished",
        "Landscape-first",
        "s3:GetObject",
        "s3:PutObject",
        "s3:DeleteObject",
        "ELSPETH_ACCEPTANCE_S3_PREFIX",
        "taskRoleArn",
        "executionRoleArn",
        "ssmmessages:CreateControlChannel",
        "ssmmessages:CreateDataChannel",
        "ssmmessages:OpenControlChannel",
        "ssmmessages:OpenDataChannel",
    )
    for marker in required:
        assert marker in text, marker


def test_runbook_pins_ordered_rollout_rollback_and_schema_authority() -> None:
    text = _text()
    required = (
        "DEPLOYMENT_MODE",
        "first-recovery",
        "FIRST_DEPLOY_LISTENER_RULE_ARN",
        "FIRST_DEPLOY_DISABLED_ACTIONS",
        "DOCTOR_TASK_DEFINITION",
        "DOCTOR_CONTAINER_NAME",
        "DOCTOR_NETWORK_CONFIGURATION",
        "DOCTOR_OVERRIDES",
        "DOCTOR_TASK_ARN",
        "OBSERVATION_START_EPOCH_MS",
        "ACCEPTANCE_START_UTC",
        "ECS_DEPLOYMENT_EVENT_RULE",
        "ECS_DEPLOYMENT_EVENT_TARGET_ID",
        "ECS_DEPLOYMENT_EVENT_LOG_GROUP",
        "WEB_LOG_GROUP",
        "WEB_LOG_STREAM_PREFIX",
        "DOCTOR_LOG_GROUP",
        "DOCTOR_LOG_STREAM_PREFIX",
        "--launch-type FARGATE",
        "application-autoscaling describe-scalable-targets",
        'TargetType == "ip"',
        "HealthCheckEnabled == true",
        'HealthCheckPath == "/api/ready"',
        'Matcher.HttpCode == "200"',
        "HealthCheckTimeoutSeconds >= 6",
        "--force-new-deployment",
        "services-stable",
        "SERVICE_DEPLOYMENT_FAILED",
        "privateIpv4Address",
        "every 30 seconds for 20 iterations",
        "readiness_check_not_ready",
        "release/schema compatibility record",
        "rollback_permitted",
        "Unknown or unapproved compatibility is NO-GO",
    )
    for marker in required:
        assert marker in text, marker


def test_every_desired_one_update_forces_a_new_deployment() -> None:
    for fence in _fences("bash"):
        normalized = fence.replace("\\\n", " ")
        for command in re.findall(r"aws ecs update-service.*?(?=\n\n|$)", normalized, flags=re.DOTALL):
            if "--desired-count 1" in command:
                assert "--force-new-deployment" in command
                assert "minimumHealthyPercent" in command
                assert "maximumPercent" in command


def test_runbook_rejects_unsafe_probe_evidence_and_promotion_regressions() -> None:
    text = _text()
    assert "curl -fsS" not in text
    assert "raw logs are never printed or persisted" in text
    assert "container healthCheck" in text
    assert "elspeth health" in text
    assert re.search(r"elspeth health.*not wired", text, flags=re.IGNORECASE | re.DOTALL)
    assert "any old target may be ignored only while `draining`" in text


def test_runbook_pins_disposable_cleanup_and_orphan_sweep() -> None:
    text = _text()
    required = (
        "ACCEPTANCE_RUN_ID",
        "teardown deadline",
        "Terraform",
        "Cognito test identity",
        "rollback-baseline ECR tag",
        "candidate acceptance ECR tag",
        "Cleanup failure is itself NO-GO",
        "orphan-sweep",
        "DELETE_IN_PROGRESS",
        "CLEANUP_REQUIRED=0",
        "promotion",
    )
    for marker in required:
        assert marker in text, marker


def test_runbook_defines_every_packaged_lifecycle_wrapper_before_first_runtime_use() -> None:
    text = _text()
    for helper in (
        "persist_sanitized_receipt",
        "record_testcontainer_run",
        "require_signed_tf_plan_approval",
        "require_signed_tf_destroy_approval",
        "load_scenario",
        "run_orphan_sweep",
        "finalize_cleanup_evidence",
    ):
        definition = text.index(f"{helper}() {{")
        invocations = [match.start() for match in re.finditer(rf"(?m)^\s*{helper}(?:\s|$)", text)]
        assert not invocations or min(invocations) >= definition
    for command in (
        "receipt-store",
        "approval-verify",
        "scenario-load",
        "orphan-sweep",
        "cleanup-evidence-finalize",
    ):
        assert command in text


def test_runbook_records_the_testcontainer_run_before_deploy_and_binds_the_tests_stage() -> None:
    """6b-4 option (b): the run is recorded with CI's exact selection, stored as a receipt, and bound to the ledger."""
    from elspeth.web._acceptance_common.testcontainer_run import TESTCONTAINER_SELECTION

    text = _text()
    helper = text[text.index("record_testcontainer_run() {") : text.index("require_signed_tf_plan_approval() {")]
    assert "uv run --frozen pytest " + " ".join(TESTCONTAINER_SELECTION) in helper
    assert "python -m elspeth.web._acceptance_common.testcontainer_run" in helper
    assert "--provider aws" in helper
    # The run targets the provisioned RDS through the suites' one seam, and the
    # helper refuses to run without it so the receipt never records a Docker run
    # on the acceptance host as acceptance evidence (elspeth-0ec6918940).
    assert "no external-DSN seam" not in helper
    assert "tests/helpers/postgres_target.py" in helper and "`database`, `database_identity_sha256`" in helper
    assert ': "${ELSPETH_TEST_POSTGRES_URL:?' in helper
    assert helper.index(': "${ELSPETH_TEST_POSTGRES_URL:?') < helper.index("uv run --frozen pytest ")
    assert 'persist_sanitized_receipt "$ACTIVE_SCENARIO_ID" testcontainer-run' in helper
    assert "gate-ledger record" in helper and "--check-id tests" in helper and '--receipt-hash "$receipt_hash"' in helper
    assert 'return "$exit_status"' in helper
    gate = text[text.index("### 3. Apply the schema compatibility gate") : text.index("### 4. Deploy exactly one candidate task")]
    assert "\nrecord_testcontainer_run\n" in gate
    for reason in ("testcontainer_run_missing", "testcontainer_run_failed", "testcontainer_run_ledger"):
        assert reason in gate, reason
    assert text.index("record_testcontainer_run() {") < text.index("\nrecord_testcontainer_run\n")


def test_load_scenario_clears_every_closed_assignment_before_loading() -> None:
    text = _text()
    wrapper = text[text.index("load_scenario() {") : text.index("run_orphan_sweep() {")]
    unset_block = wrapper[: wrapper.index("assignments=$(uv run")]

    for name in SCENARIO_ASSIGNMENT_NAMES:
        assert re.search(rf"\b{name}\b", unset_block), name


def test_oidc_client_and_browser_evidence_stay_bound_to_the_declared_callback() -> None:
    module = TERRAFORM_README.parent / "modules" / "scenario"
    assert "ELSPETH_WEB__SSO_ENDPOINT_ORIGINS" in (module / "locals.tf").read_text(encoding="utf-8")
    identity = " ".join((module / "storage_identity.tf").read_text(encoding="utf-8").split())
    for setting in (
        "generate_secret = true",
        "allowed_oauth_flows_user_pool_client = true",
        'allowed_oauth_flows = ["code"]',
        'allowed_oauth_scopes = ["openid", "profile", "email"]',
        'callback_urls = ["https://${aws_lb.web.dns_name}/api/auth/sso/callback"]',
    ):
        assert setting in identity
    browser = OIDC_PLAYWRIGHT_CONFIG.parent / "tests" / "e2e"
    assert "OIDC_BEARER_HANDOFF_FILE" in (browser / "aws-ecs-oidc.staging.spec.ts").read_text(encoding="utf-8")
    evidence = (browser / "harness" / "oidc-evidence.ts").read_text(encoding="utf-8")
    assert "candidate-after-rollback-refusal" not in evidence
    for field in (
        "previous-before-candidate",
        "candidate-initial",
        "previous-after-rollback",
        "candidate-after-redeploy",
        "subject_sha256",
        "auth_me_status",
        "session_create_status",
        "session_read_status",
        "session_delete_status",
        "session_round_trip",
    ):
        assert field in evidence


def test_runbook_refuses_scenario_b_before_mutation(tmp_path: Path) -> None:
    text = _text()
    for function in ("activate_scenario_stack", "plan_and_apply_scenario", "provision_scenario_storage"):
        start = text.index(f"{function}() {{")
        definition = text[start : text.index("\n}", start) + 2]
        result = subprocess.run(
            ["/bin/bash", "-eu"],
            input=f"{definition}\nACTIVE_SCENARIO_ID=B\n{function} B dir vars binding file inventory\n",
            env={"PATH": str(tmp_path)},
            cwd=tmp_path,
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 64, result.stderr
        assert result.stderr.strip() == "compatibility_transition_unsupported"


def test_runbook_refuses_rollback_and_checks_current_candidate() -> None:
    text = _text()
    section = text[text.index("### 7. Prove rollback refusal without crossing the schema stop") : text.index("For first/first-recovery")]

    for forbidden in (
        '--task-definition "$PREVIOUS_TASK_DEFINITION"',
        "previous-after-rollback",
        "set_traffic_action disabled",
        "aws ecs update-service",
    ):
        assert forbidden not in section
    ordered = (
        "rollback_permitted",
        "require_compatibility_record_current",
        "verify_candidate_target_mapping",
        "verify_public_probes",
    )
    positions = [section.index(marker) for marker in ordered]
    assert positions == sorted(positions)
    role_check = text[text.index("run_candidate_role_check() {") : text.index("# Run once in Scenario A")]
    assert "ELSPETH_ACCEPTANCE_BEARER_TOKEN" not in role_check


def test_fresh_account_https_uses_per_scenario_certificate_and_exact_browser_spki_pin() -> None:
    text = _text()
    config = OIDC_PLAYWRIGHT_CONFIG.read_text(encoding="utf-8")

    for marker in (
        "tls_self_signed_cert",
        "aws_acm_certificate",
        "aws_lb.web.dns_name",
        "ACCEPTANCE_TLS_CA_BUNDLE",
        "ACCEPTANCE_TLS_SPKI_SHA256",
        '--cacert "$ACCEPTANCE_TLS_CA_BUNDLE"',
        'SSL_CERT_FILE="$ACCEPTANCE_TLS_CA_BUNDLE"',
        'NODE_EXTRA_CA_CERTS="$ACCEPTANCE_TLS_CA_BUNDLE"',
        'openssl x509 -in "$ca_file" -pubkey -noout',
        "openssl pkey -pubin -outform DER",
        "openssl dgst -sha256 -binary",
        "ACCEPTANCE_TLS_SPKI_SHA256=${!spki_name:?prepare scenario TLS first}",
    ):
        assert marker in text
    assert "--ignore-certificate-errors-spki-list=" in config
    assert "OIDC_TLS_SPKI_SHA256" in config
    assert "ignoreHTTPSErrors: true" not in config


def test_fresh_account_bootstrap_is_manifest_armed_backends_initialized_and_destroyed_before_orphan_sweep() -> None:
    text = _text()
    bootstrap = text[text.index("### Fresh-account shared bootstrap") : text.index("### Temporary image publication")]
    cleanup = text[text.index("## Disposable acceptance cleanup") :]

    for marker in (
        'BOOTSTRAP_TF_DIR="$IAC_PACKAGE_DIR/bootstrap"',
        'BACKEND_STATE_BUCKET="elspeth-acc-${ACCEPTANCE_RUN_ID//-/}"',
        "arm_external_cleanup",
        'terraform_capture -chdir="$BOOTSTRAP_TF_DIR" apply',
        "checkpoint_cleanup shared_resource_cleanup pending",
        "initialize_scenario_backend A",
        "initialize_scenario_backend B",
        "backend_state_bucket",
        "ECR_REPOSITORY",
    ):
        assert marker in bootstrap
    assert bootstrap.index("arm_external_cleanup") < bootstrap.index('terraform_capture -chdir="$BOOTSTRAP_TF_DIR" apply')
    assert bootstrap.index("initialize_scenario_backend A") < text.index("### Temporary image publication")
    assert 'terraform_capture -chdir="$BOOTSTRAP_TF_DIR" plan -destroy' in cleanup
    assert "destroy_scenario B" not in cleanup
    assert cleanup.index("unused_inventory=$(aws_capture aws s3api list-object-versions") < cleanup.index(
        'if test "$scenario_a_destroyed" = 1'
    )
    assert cleanup.index('if test "$scenario_a_destroyed" = 1') < cleanup.index("run_orphan_sweep")
    shared_destroy = cleanup[cleanup.index("destroy_shared_bootstrap() {") : cleanup.index("destroy_scenario A")]
    ordered = (
        'terraform_capture -chdir="$BOOTSTRAP_TF_DIR" plan -destroy',
        "approval-require-current",
        'empty_state_bucket "$BACKEND_STATE_BUCKET"',
        'terraform_capture -chdir="$BOOTSTRAP_TF_DIR" apply',
        "checkpoint_cleanup shared_resource_cleanup confirmed",
    )
    positions = [shared_destroy.index(command) for command in ordered]
    assert positions == sorted(positions)


def test_container_insights_cleanup_converges_after_full_already_absent_quiet_window(tmp_path: Path) -> None:
    result = _run_container_insights_cleanup(tmp_path, present_at=99)

    assert result.returncode == 0, result.stderr
    assert "container_insights_log_group_stable elapsed_seconds=20 quiet_seconds=20 samples=3 deletions=0" in result.stdout
    assert "status=0 describe_calls=3 delete_calls=0" in result.stdout


def test_container_insights_cleanup_restarts_full_quiet_window_after_delayed_recreation(tmp_path: Path) -> None:
    result = _run_container_insights_cleanup(tmp_path, present_at=3)

    assert result.returncode == 0, result.stderr
    assert "container_insights_log_group_stable elapsed_seconds=40 quiet_seconds=20 samples=5 deletions=1" in result.stdout
    assert "status=0 describe_calls=5 delete_calls=1" in result.stdout


def test_container_insights_cleanup_fails_when_recreation_leaves_no_full_quiet_window(tmp_path: Path) -> None:
    result = _run_container_insights_cleanup(tmp_path, present_at=3, max_wait_seconds=30)

    assert result.returncode != 0
    assert "status=1 describe_calls=4 delete_calls=1" in result.stdout
    assert "container_insights_log_group_not_stabilized" in result.stderr


def test_container_insights_cleanup_propagates_aws_errors_after_recreation(tmp_path: Path) -> None:
    result = _run_container_insights_cleanup(tmp_path, present_at=1, fail_describe_at=2)

    assert result.returncode != 0
    assert "status=1 describe_calls=2 delete_calls=1" in result.stdout
    assert "aws_command_failed" in result.stderr


def test_rollback_image_packages_baseline_source_with_candidate_docker_contract() -> None:
    text = _text()
    publication = text[text.index("### Temporary image publication") : text.index("### Saved-plan apply")]

    ordered = (
        'ROLLBACK_CONTEXT="$(mktemp -d -p "$TMPDIR" elspeth-rollback-context.XXXXXX)"',
        'chmod 700 "$ROLLBACK_CONTEXT"',
        "trap 'rm -rf -- \"$ROLLBACK_CONTEXT\"' EXIT HUP INT TERM",
        'git archive "$ROLLBACK_BASELINE_SHA" | tar -x -C "$ROLLBACK_CONTEXT"',
        'rm -rf -- "$ROLLBACK_CONTEXT/Dockerfile" "$ROLLBACK_CONTEXT/.dockerignore"',
        'test ! -e "$ROLLBACK_CONTEXT/Dockerfile" && test ! -L "$ROLLBACK_CONTEXT/Dockerfile"',
        'test ! -e "$ROLLBACK_CONTEXT/.dockerignore" && test ! -L "$ROLLBACK_CONTEXT/.dockerignore"',
        'git show "$CANDIDATE_SHA:Dockerfile" >"$ROLLBACK_CONTEXT/Dockerfile"',
        'git show "$CANDIDATE_SHA:.dockerignore" >"$ROLLBACK_CONTEXT/.dockerignore"',
        'chmod 600 "$ROLLBACK_CONTEXT/Dockerfile" "$ROLLBACK_CONTEXT/.dockerignore"',
        "docker buildx build",
        '--platform "$TARGET_PLATFORM" --load',
        '--build-arg INSTALL_EXTRAS="webui llm aws postgres"',
        '--label "org.opencontainers.image.revision=$ROLLBACK_BASELINE_SHA"',
        '-t elspeth:ecs-rollback-baseline "$ROLLBACK_CONTEXT"',
        "docker image inspect elspeth:ecs-rollback-baseline --format",
    )
    positions = [publication.index(marker) for marker in ordered]
    assert positions == sorted(positions)
    assert re.findall(r'^\s*git show "\$CANDIDATE_SHA:[^\"]+"', publication, flags=re.MULTILINE) == [
        '  git show "$CANDIDATE_SHA:Dockerfile"',
        '  git show "$CANDIDATE_SHA:.dockerignore"',
    ]
    assert "'{{.Os}}/{{.Architecture}}'" in publication
    assert 'git archive "$ROLLBACK_BASELINE_SHA" | docker buildx build' not in publication
    assert "The rollback build takes only `Dockerfile` and `.dockerignore` from the\ncandidate." in publication
    assert "Check the baseline archive before building. Stop if it lacks\nany required input" in publication
    for required_input in ("deploy/third-party-licences/", "deploy/compiled-licences/", "gateway/compiled_notices/"):
        assert f"`{required_input}`" in publication


def test_scenario_plan_noop_and_destroy_keep_the_provider_account_binding() -> None:
    text = _text()
    apply = text[text.index("plan_and_apply_scenario()") : text.index("activate_scenario_stack()")]
    first_plan, noop_plan = apply.split('  plan="$work/noop.tfplan"', maxsplit=1)
    cleanup = text[text.index("destroy_scenario()") : text.index("delete_ecr_tag()")]

    account_binding = '-var="aws_account_id=$AWS_ACCOUNT_ID"'
    assert first_plan.count(account_binding) == 1
    assert noop_plan.count(account_binding) == 1
    assert cleanup.count(account_binding) == 1


def test_cleanup_boolean_reads_accept_and_validate_false() -> None:
    text = _text()
    cleanup = text[text.index("## Disposable acceptance cleanup") : text.index("Durable lean-image publication")]

    assert "SCENARIO_B_COGNITO_POOL_OWNED=$(jq -r" in cleanup
    assert "EARLY_BOOTSTRAP_ONLY=$(jq -r" in cleanup
    assert 'case "$SCENARIO_B_COGNITO_POOL_OWNED" in true|false)' in cleanup
    assert 'case "$EARLY_BOOTSTRAP_ONLY" in true|false)' in cleanup
    assert "SCENARIO_B_COGNITO_POOL_OWNED=$(jq -er" not in cleanup
    assert "EARLY_BOOTSTRAP_ONLY=$(jq -er" not in cleanup


def test_local_image_cleanup_returns_success_after_all_absence_checks() -> None:
    text = _text()
    helper = text[text.index("remove_local_acceptance_images()") : text.index("remove_local_acceptance_evidence()")]

    assert helper.index('docker image inspect "$ref" >/dev/null 2>&1 && return 1') < helper.index("return 0")


def test_cleanup_loader_exports_deadline_for_subprocess_validation() -> None:
    text = _text()
    loader = text[text.index("load_cleanup_state()") : text.index("remove_local_acceptance_images()")]

    assert "export ACCEPTANCE_TEARDOWN_DEADLINE_UTC" in loader


def test_terraform_binding_hash_matches_python_canonical_json_without_newline() -> None:
    text = _text()
    capture = text[text.index("verify_tf_binding()") : text.index("### Closed lifecycle helper wrappers")]

    assert 'binding_hash=$(jq -cjS . "$binding_file"' in capture
    assert 'binding_hash=$(jq -cS . "$binding_file"' not in capture


def test_fresh_scenario_bootstraps_schema_before_first_candidate() -> None:
    text = _text()
    first = text[text.index("### Fresh Scenario A database baseline") : text.index("## ECS probe wiring")]
    first_ordered = (
        'test "$ACTIVE_SCENARIO_ID" = A',
        '"doctor","aws-ecs","--init-schema","--json"',
        '--task-definition "$DOCTOR_TASK_DEFINITION"',
    )
    first_positions = [first.index(marker) for marker in first_ordered]
    assert first_positions == sorted(first_positions)
    assert '--task-definition "$CANDIDATE_TASK_DEFINITION"' not in first

    for forbidden in (
        "load_scenario B",
        '--task-definition "$ROLLBACK_DOCTOR_TASK_DEFINITION"',
        '--task-definition "$PREVIOUS_TASK_DEFINITION"',
        "run_oidc_evidence",
        "candidate-after-rollback-refusal",
    ):
        assert forbidden not in text


def test_runbook_pins_replacement_then_persistence_role_and_drained_local_auth_order() -> None:
    text = _text()
    sequence = text[text.index("#### Persistence, replacement") : text.index("### 6. Observe")]
    ordered = (
        "aws_ecs_acceptance capture",
        "PRE_REPLACEMENT_TASK_ARN",
        "aws_ecs_acceptance verify-api",
        "PAYLOAD_VERIFIER_TASK_DEFINITION",
        'run_candidate_role_check "$CANDIDATE_TASK_ARN" verify-s3',
        "LOCAL_AUTH_VERIFIER_TASK_DEFINITION",
    )
    positions = [sequence.index(marker) for marker in ordered]
    assert positions == sorted(positions)
    assert sequence.index("require_compatibility_record_current") < sequence.index("PRE_REPLACEMENT_TASK_ARN")
    assert 'task-level `user: "1654:1654"`' in text
    assert "root-running ECS Exec" in text

    phase = text[text.index("### 5. Perform candidate-aware acceptance") : text.index("### 6. Observe")]
    helper = phase[phase.index("run_candidate_role_check()") : phase.index("verify_candidate_target_mapping\n")]
    assert phase.index("run_candidate_role_check()") < phase.index('run_candidate_role_check "$CANDIDATE_TASK_ARN" verify-s3')
    assert phase.index("checkpoint_operator_retained_evidence()") < phase.index(
        'run_candidate_role_check "$CANDIDATE_TASK_ARN" verify-operator-telemetry'
    )
    assert helper.index("persist_sanitized_receipt") < helper.index("checkpoint_operator_retained_evidence")
    assert helper.index("checkpoint_operator_retained_evidence") < helper.index('rm -f "$receipt_file"')


def test_runbook_uses_canonical_orphan_and_two_phase_finalizer_commands() -> None:
    text = _text()
    assert '--file "$CONTROL_MANIFEST" --acceptance-run-id "$ACCEPTANCE_RUN_ID"' in text
    assert "--control-manifest" not in text
    assert "--scenario all" not in text
    assert "finalize_cleanup_evidence prepare" in text
    assert "finalize_cleanup_evidence commit" in text
    assert text.index("finalize_cleanup_evidence prepare") < text.index("finalize_cleanup_evidence commit")


def test_runbook_omits_identity_mutations_and_persists_local_evidence_paths_first() -> None:
    text = _text()
    for forbidden in ("admin-create-user", "admin-set-user-password", "prepare_scenario_b_oidc", "capture_oidc_lifecycle_handoff"):
        assert forbidden not in text
    state_create = text.index("ACCEPTANCE_STATE=$(mktemp")
    state_update = text.index('--acceptance-state-path "$ACCEPTANCE_STATE"', state_create)
    capture = text.index("aws_ecs_acceptance capture", state_create)
    assert state_create < state_update < capture
    assert "--receipt-stdin" in text


def test_runbook_verifies_the_initialized_remote_backend_identity() -> None:
    text = _text()
    assert 'backend_metadata="$directory/.terraform/terraform.tfstate"' in text
    assert '.backend.type == "s3"' in text
    assert ".backend.config.encrypt" in text
    assert ".backend.config.use_lockfile" in text
    assert ".backend.config.dynamodb_table" in text
    assert "backend_key_hash=$(jq -jr" in text
    assert ".backend_state_key_sha256 == $backend_key_hash" in text


def test_runbook_refreshes_emergency_deadline_inside_every_protected_call() -> None:
    text = _text()
    timeout_helper = text[text.index("protected_timeout_seconds()") : text.index("aws_capture()")]
    assert "ELSPETH_CLEANUP_MODE" in timeout_helper
    assert "control-manifest load-cleanup" in timeout_helper
    assert "EMERGENCY_CLEANUP_DEADLINE_UTC" in timeout_helper


def test_runbook_pins_operator_telemetry_positive_outage_replacement_positive_order() -> None:
    text = _text()
    sequence = text[text.index("# Run once in Scenario A") : text.index("LOCAL_AUTH_OVERRIDES=")]
    markers = (
        'run_candidate_role_check "$CANDIDATE_TASK_ARN" verify-operator-telemetry outage',
        'OUTAGE_TASK_ARN="$CANDIDATE_TASK_ARN"',
        "--force-new-deployment",
        'test "$CANDIDATE_TASK_ARN" != "$OUTAGE_TASK_ARN"',
        'run_candidate_role_check "$CANDIDATE_TASK_ARN" verify-operator-telemetry positive',
    )
    positions = [sequence.index(marker) for marker in markers]
    assert positions == sorted(positions)
    outage = sequence[sequence.index('OUTAGE_TASK_ARN="$CANDIDATE_TASK_ARN"') :]
    assert outage.index("require_compatibility_record_current") < outage.index("aws_capture aws ecs update-service")
    assert "--container cloudwatch-agent" in sequence


def test_runbook_starts_connection_observation_on_a_future_minute_boundary() -> None:
    text = _text()
    observe = text[text.index("### 6. Observe for ten minutes") : text.index("### 7. Prove rollback refusal")]
    assert "OBSERVATION_ALIGNMENT_SECONDS=$((60 - 10#$(date -u +%S)))" in observe
    assert observe.index('sleep "$OBSERVATION_ALIGNMENT_SECONDS"') < observe.index("ACCEPTANCE_START_UTC=$(date -u +%Y-%m-%dT%H:%M:00Z)")
    assert "ACCEPTANCE_START_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)" not in observe


def test_runbook_binds_terraform_receipts_to_plan_bytes_and_retains_connection_envelope() -> None:
    text = _text()
    assert text.count("sanitize-evidence --kind terraform-plan") == 3
    assert text.count("sanitize-evidence --kind terraform-destroy-plan") == 2
    assert text.count("--plan-sha256") == 5

    connection = text[
        text.index("run_connection_budget_check()") : text.index("run_candidate_role_check", text.index("run_connection_budget_check()"))
    ]
    assert "jq -e '.details'" not in connection
    assert 'persist_sanitized_receipt "$ACTIVE_SCENARIO_ID" connection-budget' in connection
    assert '"$task_arn" "$envelope_file"' in connection
    assert "details_file" not in connection


def test_runbook_validates_task_definitions_and_compatibility_before_baseline_mutation() -> None:
    text = _text()
    assert "load_scenario B" not in text
    start = text.index("load_scenario A")
    block = text[start : text.index("## ECS probe wiring", start)]
    assert block.index("validate_scenario_task_definitions") < block.index("bind_compatibility_record")
    assert block.index("bind_compatibility_record") < block.index("provision_scenario_storage")
    assert block.index("provision_scenario_storage") < block.index("--init-schema")
    assert ".containers[] | select(.essential == true)" not in text
    assert "require_stopped_task_success" in text


def test_runbook_binds_bootstrap_approvals_and_terminal_receipt_lifecycle() -> None:
    text = _text()
    bootstrap_apply = text[
        text.index('BOOTSTRAP_PLAN="$BOOTSTRAP_TF_DIR/bootstrap.tfplan"') : text.index("checkpoint_cleanup shared_resource_cleanup pending")
    ]
    assert bootstrap_apply.index("persist_sanitized_receipt bootstrap terraform-plan") < bootstrap_apply.index("approval-require-current")
    assert bootstrap_apply.index("approval-require-current") < bootstrap_apply.rindex('sha256sum "$BOOTSTRAP_PLAN"')
    assert bootstrap_apply.rindex('sha256sum "$BOOTSTRAP_PLAN"') < bootstrap_apply.index(" apply -input=false")
    bootstrap_destroy = text[text.index("destroy_shared_bootstrap()") : text.index("scenario_a_destroyed=0")]
    assert "persist_sanitized_receipt bootstrap terraform-destroy-plan" in bootstrap_destroy
    assert bootstrap_destroy.index("approval-require-current") < bootstrap_destroy.rindex('sha256sum "$plan"')
    assert bootstrap_destroy.rindex('sha256sum "$plan"') < bootstrap_destroy.index(" apply -input=false")
    assert 'SANITIZED_ORPHAN_RECEIPT="$TMPDIR/elspeth-orphan-${ACCEPTANCE_RUN_ID}.json"' in text
    orphan = text[text.index("ORPHAN_RECEIPT_DIR=") : text.index('if test "${#cleanup_failures[@]}"')]
    assert "install -m 600 /dev/null" not in orphan
    assert orphan.index("mktemp") < orphan.index("run_orphan_sweep") < orphan.index("mv -fT")
    assert "protected_timeout_seconds orphan-sweep" in text
    removal = text[text.index("remove_local_acceptance_evidence()") : text.index("Use these transitions")]
    assert 'rm -f -- "$SANITIZED_ORPHAN_RECEIPT"' in removal


def test_runbook_is_linked_from_operator_indexes() -> None:
    index = RUNBOOK_INDEX.read_text(encoding="utf-8")
    guide = DOCKER_GUIDE.read_text(encoding="utf-8")

    assert COLD_INSTALL_RUNBOOK.is_file()
    assert REDEPLOY_RUNBOOK.is_file()
    assert RUNBOOK.is_file()
    assert {
        "aws-ecs-cold-install.md",
        "aws-ecs-existing-service-redeploy.md",
        "aws-ecs-deployment.md",
    } <= _markdown_link_targets(index)
    assert {
        "../runbooks/aws-ecs-cold-install.md",
        "../runbooks/aws-ecs-existing-service-redeploy.md",
        "../runbooks/aws-ecs-deployment.md",
    } <= _markdown_link_targets(guide)


def test_existing_service_redeploy_requires_immutable_scan_clean_identity() -> None:
    text = REDEPLOY_RUNBOOK.read_text(encoding="utf-8")
    normalized = " ".join(text.split())

    for phrase in (
        'test -z "$(git status --porcelain)"',
        '--build-arg INSTALL_EXTRAS="webui llm aws postgres"',
        'CANDIDATE_IMAGE="$ECR_REPOSITORY_URI@$IMAGE_DIGEST"',
        "describe-image-scan-findings",
        'test "$SCAN_STATUS" = COMPLETE',
        'setenv("ELSPETH_WEB__OPERATOR_TELEMETRY_RELEASE"; $sha)',
        'setenv("ELSPETH_WEB__OPERATOR_TELEMETRY_TASK_DEFINITION_REVISION"; $revision)',
        'command:["doctor","aws-ecs","--json"]',
        '"minimumHealthyPercent":0,"maximumPercent":100',
        "$ELSPETH_BASE_URL/api/health",
        "$ELSPETH_BASE_URL/api/ready",
        "ELSPETH_ACCEPTANCE_BASE_URL",
    ):
        assert phrase in text

    assert "Do not interpret an unavailable parent-index scan as a clean platform image." in normalized
    assert "direct ECS Exec inherits the task definition's static environment" in normalized


def test_existing_service_redeploy_accepts_only_the_index_or_scanned_child() -> None:
    text = REDEPLOY_RUNBOOK.read_text(encoding="utf-8")
    (check,) = (line for line in text.splitlines() if line.startswith('[[ "$RUNNING_DIGEST"'))
    for running, expected in (("index", 0), ("child", 0), ("unrelated", 1)):
        result = subprocess.run(
            ["bash", "-c", check],
            env={"IMAGE_DIGEST": "index", "SCAN_DIGEST": "child", "RUNNING_DIGEST": running},
            check=False,
        )
        assert result.returncode == expected


@pytest.mark.parametrize("init", [None, False, True])
def test_existing_service_redeploy_switches_on_the_init_process(tmp_path: Path, init: bool | None) -> None:
    """Run the runbook's own programs: the switch is set, allowed, and nothing else may differ."""
    text = REDEPLOY_RUNBOOK.read_text(encoding="utf-8")
    register = text[text.index('jq --arg container "$WEB_CONTAINER_NAME"') : text.index('chmod 600 "$WORK/candidate-task-definition.json"')]
    start = text.index("jq -S --arg web")
    compare = text[start : text.index("```", start)]
    web: dict[str, object] = {"name": "web", "image": "old", "cpu": 1}
    if init is not None:
        web["linuxParameters"] = {"initProcessEnabled": init}
    (tmp_path / "current-task-definition.json").write_text(json.dumps({"taskDefinition": {"containerDefinitions": [web]}}))
    names = ("CANDIDATE_IMAGE", "CANDIDATE_SHA", "TASK_FAMILY", "EXPECTED_REVISION")
    env = {"PATH": os.environ["PATH"], "WORK": str(tmp_path), "WEB_CONTAINER_NAME": "web"} | dict.fromkeys(names, "x")
    subprocess.run(["bash", "-ec", register], env=env, check=True)
    candidate = tmp_path / "candidate-task-definition.json"
    document = json.loads(candidate.read_text())
    assert document["containerDefinitions"][0]["linuxParameters"] == {"initProcessEnabled": True}
    subprocess.run(["bash", "-ec", compare], env=env, check=True)
    document["containerDefinitions"][0]["cpu"] = 2
    candidate.write_text(json.dumps(document))
    assert subprocess.run(["bash", "-ec", compare], env=env, check=False).returncode != 0


def test_existing_service_redeploy_disables_automatic_rollback() -> None:
    text = REDEPLOY_RUNBOOK.read_text(encoding="utf-8")
    deploy = text[text.index("## 6. Deploy with zero overlap") : text.index("## 7. Prove public behavior")]

    assert '"deploymentCircuitBreaker":{"enable":true,"rollback":false}' in deploy
    assert '"rollback":true' not in deploy


def test_bedrock_runbook_removes_openrouter_secret_for_all_bedrock_composer() -> None:
    text = _bedrock_text()
    candidate = text[text.index("Create a registrable task-definition document") : text.index("Before registration")]
    assert '.secrets = ((.secrets // []) | map(select(.name != "OPENROUTER_API_KEY")))' in candidate

    assertion = text[text.index("normalize_bedrock_candidate()") : text.index("Register the revision")]
    assert 'map(select(.name != "OPENROUTER_API_KEY"))' in assertion


def test_bedrock_runbook_normalizes_and_asserts_composer_model_switch() -> None:
    text = _bedrock_text()
    verification = text[text.index("normalize_bedrock_candidate()") : text.index("Register the revision")]
    for name in (
        "ELSPETH_WEB__COMPOSER_MODEL",
        "ELSPETH_WEB__COMPOSER_ADVISOR_MODEL",
    ):
        assert f'.name != "{name}"' in verification
    assert ".ELSPETH_WEB__COMPOSER_MODEL == $composer_model" in verification
    assert ".ELSPETH_WEB__COMPOSER_ADVISOR_MODEL == $composer_advisor_model" in verification


def test_runbook_requires_immutable_rds_trust_before_release_promotion() -> None:
    text = _text()
    assert "/etc/elspeth/rds/global-bundle.pem" in text
    assert "e5bb2084ccf45087bda1c9bffdea0eb15ee67f0b91646106e466714f9de3c7e3" in text
    assert "rds-ca-rsa2048-g1" in text
    assert "readonlyRootFilesystem" in text
    assert "session_tls" in text
    assert "landscape_tls" in text
    assert "c5e65357b7470cf1a702eeb084e865f0f5e0e43ab9741b76e872fa7568029700" in text
    assert text.index("session_tls") < text.index("0.8.0-RC-290726")
    assert text.index("landscape_tls") < text.index("0.8.0-RC-290726")


def test_commit_route_check_is_named_wherever_the_doctor_checks_are_required() -> None:
    maintenance = REPO_ROOT / "docs" / "runbooks" / "database-maintenance.md"
    assert "\n## Commit requirements\n" in maintenance.read_text(encoding="utf-8")
    for guide in (RUNBOOK, COLD_INSTALL_RUNBOOK, TERRAFORM_README):
        text = guide.read_text(encoding="utf-8")
        required = text[text.index("`landscape_tls`") :]
        assert required.index("`landscape_commit_route`") < required.index("`session_schema`") < required.index("`landscape_schema`")
        (link,) = re.findall(r"\(([^)\s]*database-maintenance\.md)#commit-requirements\)", text)
        assert (guide.parent / link).resolve() == maintenance


def test_terraform_readme_one_shot_verifier_fails_closed_per_step() -> None:
    """run_one_shot() must never print its ok line after a failed step: each
    of run-task, wait tasks-stopped, and the exit-code test reports a
    distinguishable stderr failure and returns nonzero on its own.
    """
    text = TERRAFORM_README.read_text(encoding="utf-8")
    helper = text[text.index("run_one_shot() {") : text.index("run_one_shot \\")]

    assert helper.count("|| {") == 3
    assert helper.count("return 1") == 3
    assert helper.count(">&2") == 3
    ordered = (
        "aws ecs run-task",
        "FAILED (run-task)",
        "aws ecs wait tasks-stopped",
        "FAILED (wait tasks-stopped)",
        "aws ecs describe-tasks",
        "FAILED (nonzero container exit code)",
        "printf '%s: ok\\n' \"$expected_command\"",
    )
    positions = [helper.index(marker) for marker in ordered]
    assert positions == sorted(positions)
    assert helper.rindex("return 1") < helper.index("printf '%s: ok")
    result = subprocess.run(["sh", "-n"], input=helper, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_terraform_readme_acceptance_env_carries_the_server_data_dir_from_inventory() -> None:
    """capture/verify-api derive the expected sink node id from the server's
    canonical data dir, so acceptance.env must project the inventory's
    ELSPETH_WEB__DATA_DIR alongside the tutorial profile.
    """
    text = TERRAFORM_README.read_text(encoding="utf-8")
    env_block = text[text.index("umask 077") : text.index('>"$acceptance_dir/acceptance.env"')]

    assert "printf 'ELSPETH_WEB__DATA_DIR=%s\\n' \\" in env_block
    assert "jq -er '.values.ELSPETH_WEB__DATA_DIR'" in env_block
    assert env_block.index("ELSPETH_WEB__DEFAULT_LLM_PROFILE=") < env_block.index("ELSPETH_WEB__DATA_DIR=")


def test_terraform_readme_requires_immutable_rds_trust_before_release_promotion() -> None:
    text = TERRAFORM_README.read_text(encoding="utf-8")
    assert "/etc/elspeth/rds/global-bundle.pem" in text
    assert "e5bb2084ccf45087bda1c9bffdea0eb15ee67f0b91646106e466714f9de3c7e3" in text
    assert "rds-ca-rsa2048-g1" in text
    assert "readonlyRootFilesystem" in text
    assert "session_tls" in text
    assert "landscape_tls" in text
    assert "c5e65357b7470cf1a702eeb084e865f0f5e0e43ab9741b76e872fa7568029700" in text
