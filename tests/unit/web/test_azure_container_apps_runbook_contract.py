"""Executable contract for the Azure Container Apps runbooks.

Mirrors ``test_aws_ecs_runbook_contract.py`` for the ACA trio. The two rules
that matter most here are the ECS lessons: every current epoch literal in prose
or JSON is byte-bound to the live constants, declared history is pinned to its
historical contract, and every platform call in the
acceptance runbook goes through the protected capture wrappers so raw output
never reaches a receipt.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH
from elspeth.web._aws_ecs_acceptance import receipt_contracts
from elspeth.web.sessions.models import SESSION_SCHEMA_EPOCH

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNBOOK_DIR = REPO_ROOT / "docs" / "runbooks"
ACCEPTANCE_RUNBOOK = RUNBOOK_DIR / "azure-container-apps-deployment.md"
COLD_INSTALL_RUNBOOK = RUNBOOK_DIR / "azure-container-apps-cold-install.md"
REDEPLOY_RUNBOOK = RUNBOOK_DIR / "azure-container-apps-existing-service-redeploy.md"
RUNBOOKS = (ACCEPTANCE_RUNBOOK, COLD_INSTALL_RUNBOOK, REDEPLOY_RUNBOOK)
KEY_DERIVATION_MODULE = REPO_ROOT / "src" / "elspeth" / "web" / "key_derivation.py"
KEY_DERIVATION_TEST = REPO_ROOT / "tests" / "unit" / "web" / "test_key_derivation_wiring.py"

FACTS_LINK = (
    "https://github.com/dta-au/elspeth/blob/58b25d524d9c5a2550b0f895ea8f70e1dea9ea51/"
    "docs/plans/2026-09-05-phase6b-azure-container-apps-platform-facts.md"
)
CURRENT_VERSION = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
RECEIPT_PATH = f"docs/operator/evidence/azure-container-apps/{CURRENT_VERSION}.json"
HISTORICAL_REDEPLOY_SCHEMA_STATEMENT = "**Historical 0.8.6:** The 0.8.6 candidate expects session epoch 76 and Landscape epoch 49."
HISTORICAL_0821_SCHEMA_STATEMENTS = (
    "> **LIVE:** for 0.8.21 acceptance, run the Jobs with the candidate digest and\n"
    "> require both schema checks to pass after initial creation at session epoch 85\n"
    "> and Landscape epoch 57.",
    '    "candidate": {"session_epoch": 85, "landscape_epoch": 57, "run_web_plugin_policy_present": true},',
)
INGRESS_REQUEST_TIMEOUT_SECONDS = 240
MECHANISMS = (
    "session_operation_fence",
    "session_operation_fence_execute",
    "role_revocation_lease_expiry",
    "graceful_stop",
    "postgresql_and_nfs",
    "owner_affine",
)
CHECK_KINDS = (
    "verify-doctor-job",
    "verify-storage-job",
    "verify-blob-managed-identity",
    "verify-log-analytics",
    "verify-connection-budget",
    "compatibility-record",
    "revision-rollout",
    "replica-fence-conflict",
    "replica-run-start",
    "replica-lease-takeover",
    "replica-progress",
    "single-revision-fence-conflict",
    "single-revision-progress",
    "resource-graph-cleanup",
    "testcontainer-run",
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _fences(text: str, language: str) -> list[str]:
    return re.findall(rf"```{language}\n(.*?)```", text, flags=re.DOTALL)


def _assert_example_pricing(resolved: dict[str, Any]) -> None:
    """Admit the resolved example with real settings and the bundled cost map."""
    from litellm import Usage

    from elspeth.core.llm_pricing import calculate_missing_provider_cost
    from elspeth.web.config import settings_from_env

    with pytest.MonkeyPatch.context() as patch:
        for key in tuple(os.environ):
            if key.startswith("ELSPETH_WEB__"):
                patch.delenv(key)
        patch.setenv("ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY", base64.b64encode(b"synthetic-test-value-32-bytes-long").decode())
        for parameter, field in (
            ("composerMaxCompositionTurns", "COMPOSER_MAX_COMPOSITION_TURNS"),
            ("composerContextMaxPromptTokens", "COMPOSER_CONTEXT_MAX_PROMPT_TOKENS"),
            ("composerMaxDiscoveryTurns", "COMPOSER_MAX_DISCOVERY_TURNS"),
            ("composerTimeoutSeconds", "COMPOSER_TIMEOUT_SECONDS"),
            ("composerRateLimitPerMinute", "COMPOSER_RATE_LIMIT_PER_MINUTE"),
            ("composerModel", "COMPOSER_MODEL"),
            ("composerAdvisorModel", "COMPOSER_ADVISOR_MODEL"),
            ("authProvider", "AUTH_PROVIDER"),
            ("registrationMode", "REGISTRATION_MODE"),
        ):
            patch.setenv(f"ELSPETH_WEB__{field}", str(resolved[parameter]["value"]))
        for entry in resolved["extraEnvironment"]["value"]:
            if "value" in entry:
                patch.setenv(entry["name"], entry["value"])
            elif entry["name"] in {"ELSPETH_WEB__COMPOSER_PROMPT_GUARD", "ELSPETH_WEB__COMPOSER_ADVISOR_PROMPT_GUARD"}:
                patch.setenv(
                    entry["name"],
                    json.dumps(
                        {
                            "endpoint": "https://guard.example.test",
                            "subscription_key": "synthetic-guard-value-for-offline-test",
                        }
                    ),
                )
            else:
                patch.setenv(entry["name"], "synthetic-secret-value-for-offline-test")
        settings = settings_from_env()
    assert settings.composer_model == "azure/enclave-primary"
    assert settings.composer_advisor_model == "azure/enclave-advisor"
    usage = Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120)
    for identity in (
        settings.composer_pricing_model,
        settings.composer_advisor_pricing_model,
        settings.llm_profiles["standard"].pricing_model,
    ):
        cost, source = calculate_missing_provider_cost(usage, pricing_model=identity)
        assert cost is not None and cost > 0
        assert source == "litellm.cost_per_token"
    for alias in (settings.composer_model, settings.composer_advisor_model):
        assert calculate_missing_provider_cost(usage, pricing_model=alias) == (None, "not_available")


def _compatibility_record() -> dict[str, object]:
    text = _text(ACCEPTANCE_RUNBOOK)
    heading = text.index("## Bound release/schema compatibility record")
    fence = text.index("```json\n", heading) + len("```json\n")
    record, _ = json.JSONDecoder().raw_decode(text[fence:])
    assert isinstance(record, dict)
    return record


def test_every_bash_fence_is_syntactically_valid() -> None:
    for runbook in RUNBOOKS:
        fences = _fences(_text(runbook), "bash")
        assert len(fences) >= 4, runbook.name
        for index, script in enumerate(fences, start=1):
            result = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True, check=False)
            assert result.returncode == 0, f"{runbook.name} bash fence {index}: {result.stderr}"


def test_acceptance_fences_route_platform_calls_through_protected_capture() -> None:
    for script in _fences(_text(ACCEPTANCE_RUNBOOK), "bash"):
        for line in script.splitlines():
            stripped = line.lstrip()
            for raw in ("az ", "psql ", "bicep ", "curl "):
                assert not stripped.startswith(raw), line


def test_protected_command_wrappers_are_bounded_and_redacted() -> None:
    text = _text(ACCEPTANCE_RUNBOOK)
    capture = text[text.index("### Protected command capture") : text.index("### Inputs")]

    for helper in ("az_capture", "az_deploy_capture", "az_exec_capture", "bicep_capture", "curl_capture", "psql_capture"):
        assert f"{helper}() {{" in capture, helper
    for marker in (
        "ELSPETH_COMMAND_OUTPUT_LIMIT_BYTES=2097152",
        'mkfifo "$scratch/stderr-pipe"',
        "command_output_limit_exceeded",
        "timeout --signal=TERM --kill-after=5s",
        'trap "$cleanup" EXIT',
        "chmod 600",
        "az_command_failed",
        "az_deployment_failed",
        "psql_command_failed",
        "bicep_command_failed",
        "http_request_failed",
        "command_kind_invalid",
        "command_timeout_invalid",
        "--set=ON_ERROR_STOP=1",
        "AZURE_CORE_ONLY_SHOW_ERRORS=true",
    ):
        assert marker in capture, marker
    assert 'cat "$scratch/stderr"' not in capture
    assert "ulimit -f" not in capture
    for script in _fences(capture, "bash"):
        assert "PGPASSWORD" not in script
    assert "never receives a connection URI on its command line" in " ".join(capture.split())


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_documented_capture_rejects_output_overflow_without_exposing_it(stream: str) -> None:
    text = _text(ACCEPTANCE_RUNBOOK)
    capture = text[text.index("### Protected command capture") : text.index("### Inputs")]
    script = _fences(capture, "bash")[0]
    redirect = " >&2" if stream == "stderr" else ""
    script += "\nexport ELSPETH_COMMAND_OUTPUT_LIMIT_BYTES=16\n"
    script += f"protected_capture http expected_failure bash -c 'printf PRIVATE_OUTPUT_MUST_NOT_ESCAPE{redirect}'\n"
    result = subprocess.run(["bash"], input=script, capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "command_output_limit_exceeded\n"


def test_documented_capture_preserves_child_file_size_limit_and_failure_status() -> None:
    text = _text(ACCEPTANCE_RUNBOOK)
    capture = text[text.index("### Protected command capture") : text.index("### Inputs")]
    script = _fences(capture, "bash")[0]
    script += '\nbefore=$(ulimit -f)\nafter=$(protected_capture http expected_failure bash -c "ulimit -f")\n'
    script += 'test "$before" = "$after"\nprotected_capture http expected_failure bash -c "exit 7"\n'
    result = subprocess.run(["bash"], input=script, capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == 7
    assert result.stdout == ""
    assert result.stderr == "expected_failure\n"


def test_compatibility_record_is_byte_bound_to_the_live_derivation() -> None:
    record = _compatibility_record()

    assert record["schema"] == "elspeth.azure-container-apps-compatibility-receipt.v2"
    assert record["scenario_id"] == "A"
    live = receipt_contracts._expected_schema_facts("A")
    assert record["candidate_package_version"] == CURRENT_VERSION
    assert receipt_contracts._CANDIDATE_PACKAGE_VERSION == CURRENT_VERSION
    assert record["schema_facts"] == live
    assert f'`"candidate": {json.dumps(live["candidate"])}`' in _text(ACCEPTANCE_RUNBOOK)
    for empty_field in (
        "previous_source_sha",
        "previous_image_digest",
        "previous_revision_sha256",
        "rollback_doctor_job_sha256",
        "previous_package_version",
    ):
        assert record[empty_field] == "", empty_field
    for subject in ("candidate_revision_sha256", "candidate_doctor_job_sha256"):
        assert subject in record, subject
    assert record["backward_compatible"] is False
    assert record["rollback_permitted"] is False
    assert record["new_store_compatible"] is True
    assert "forward_compatible" not in record
    for stale_subject in ("task_definition", "task_arn"):
        assert stale_subject not in json.dumps(record), stale_subject


def _assert_epoch_literals(text: str, *, historical_statement: str | None = None) -> tuple[int, int]:
    if historical_statement is not None:
        assert text.count(historical_statement) == 1, "historical schema statement must retain its exact contract"
        text = text.replace(historical_statement, "")
    session_hits = 0
    landscape_hits = 0
    for match in re.finditer(r"session epoch (\d+)", text, flags=re.IGNORECASE):
        session_hits += 1
        assert int(match.group(1)) == SESSION_SCHEMA_EPOCH, match.group(0)
    for match in re.finditer(r"landscape epoch (\d+)", text, flags=re.IGNORECASE):
        landscape_hits += 1
        assert int(match.group(1)) == SQLITE_SCHEMA_EPOCH, match.group(0)
    for match in re.finditer(r'"session_epoch":\s*(\d+)', text):
        assert int(match.group(1)) == SESSION_SCHEMA_EPOCH, match.group(0)
    for match in re.finditer(r'"landscape_epoch":\s*(\d+)', text):
        assert int(match.group(1)) == SQLITE_SCHEMA_EPOCH, match.group(0)
    return session_hits, landscape_hits


@pytest.mark.parametrize("statement", HISTORICAL_0821_SCHEMA_STATEMENTS)
def test_live_acceptance_rejects_0821_schema_statements(statement: str) -> None:
    text = _text(ACCEPTANCE_RUNBOOK)
    current = statement.replace("0.8.21", CURRENT_VERSION).replace("85", str(SESSION_SCHEMA_EPOCH)).replace("57", str(SQLITE_SCHEMA_EPOCH))
    assert text.count(current) == 1
    changed = text.replace(current, statement)
    assert changed != text
    with pytest.raises(AssertionError, match="85"):
        _assert_epoch_literals(changed)


def test_every_current_epoch_literal_matches_live_constants_and_history_is_pinned() -> None:
    session_hits = 0
    landscape_hits = 0
    for runbook in RUNBOOKS:
        sessions, landscape = _assert_epoch_literals(_text(runbook))
        session_hits += sessions
        landscape_hits += landscape
    assert session_hits >= 3
    assert landscape_hits >= 3


@pytest.mark.parametrize(
    "mutation",
    [
        "current-session",
        "current-landscape",
        "json-session",
        "json-landscape",
        "historical-epoch",
        "historical-removed",
        "historical-duplicated",
    ],
)
def test_epoch_gate_rejects_current_drift_and_historical_corruption(mutation: str) -> None:
    if mutation.startswith("historical"):
        historical_statement = HISTORICAL_REDEPLOY_SCHEMA_STATEMENT
        original = historical_statement
        if mutation == "historical-epoch":
            changed = original.replace("session epoch 76", "session epoch 77", 1)
        elif mutation == "historical-removed":
            changed = original.replace(historical_statement, "", 1)
        else:
            changed = original.replace(historical_statement, historical_statement + "\n" + historical_statement, 1)
        expected = "historical schema statement must retain its exact contract"
    else:
        original = _text(ACCEPTANCE_RUNBOOK)
        historical_statement = None
        if mutation == "current-session":
            changed = original.replace(f"session epoch {SESSION_SCHEMA_EPOCH}", "session epoch 79", 1)
            expected = "session epoch 79"
        elif mutation == "current-landscape":
            changed = original.replace(f"Landscape epoch {SQLITE_SCHEMA_EPOCH}", "Landscape epoch 48", 1)
            expected = "Landscape epoch 48"
        elif mutation == "json-session":
            changed = original.replace(f'"session_epoch": {SESSION_SCHEMA_EPOCH}', '"session_epoch": 79', 1)
            expected = '"session_epoch": 79'
        else:
            changed = original.replace(f'"landscape_epoch": {SQLITE_SCHEMA_EPOCH}', '"landscape_epoch": 48', 1)
            expected = '"landscape_epoch": 48'
    _assert_epoch_literals(original, historical_statement=historical_statement)
    assert changed != original, "document mutation must activate"
    with pytest.raises(AssertionError, match=re.escape(expected)):
        _assert_epoch_literals(changed, historical_statement=historical_statement)


def test_storage_contract_is_stated_identically_in_every_runbook() -> None:
    for runbook in RUNBOOKS:
        assert "Azure Files carries no database" in _text(runbook), runbook.name
    for runbook in (ACCEPTANCE_RUNBOOK, COLD_INSTALL_RUNBOOK):
        normalized = " ".join(_text(runbook).split())
        for phrase in (
            "NFS 4.1",
            "SMB Azure Files is not supported",
            "Azure Database for PostgreSQL Flexible Server",
            "`sqlite-single`",
            "no SQLite mode at replicas > 1",
            "/mnt/elspeth",
            "1654:1654",
            "NoRootSquash",
        ):
            assert phrase in normalized, (runbook.name, phrase)


def test_replica_probes_name_their_mechanism_and_run_in_order() -> None:
    text = _text(ACCEPTANCE_RUNBOOK)
    probes = text[text.index("## Replica probes") : text.index("## Connection budget")]
    normalized = " ".join(probes.split())

    assert "in the order **P1, P2, P4, P3**" in normalized
    for mechanism in MECHANISMS:
        assert f"`{mechanism}`" in probes, mechanism
    for phrase in (
        "terminationGracePeriodSeconds: 0",
        "downgrades to `graceful_stop`",
        "does not measure durable permit admission or handoff",
        "P4b (recorded, cannot pass)",
        "`kill -9 1`",
        "recorded, not used",
        "`outcome: unreachable`",
        "https://elspeth-web---<label>.<defaultDomain>",
        "X-Elspeth-Instance",
        "stickySessions.affinity: none",
    ):
        assert phrase in normalized or phrase in probes, phrase
    assert "cannot grant `pg_signal_backend`" in normalized
    assert "GRANT pg_signal_backend" not in probes
    controller = _text(REPO_ROOT / "src/elspeth/web/_azure_container_apps_acceptance/controller.py")
    for statement in (
        'ALTER ROLE "{_runtime_role(role)}" NOLOGIN',
        "pg_terminate_backend(pid)",
        "usename = current_user AND pid <> pg_backend_pid()",
        'ALTER ROLE "{_runtime_role(role)}" LOGIN',
    ):
        assert statement in controller
    assert "acceptance.sh restore" in probes


def test_transport_ceiling_is_bound_below_the_ingress_timeout() -> None:
    for runbook in (ACCEPTANCE_RUNBOOK, COLD_INSTALL_RUNBOOK):
        text = _text(runbook)
        assert "ELSPETH_WEB__COMPOSER_TRANSPORT_IDLE_CEILING_SECONDS" in text, runbook.name
        assert f"{INGRESS_REQUEST_TIMEOUT_SECONDS} seconds" in text, runbook.name
        assert 'test "$ELSPETH_WEB__COMPOSER_TRANSPORT_IDLE_CEILING_SECONDS" -le 240' in text, runbook.name
        for match in re.finditer(r"COMPOSER_TRANSPORT_IDLE_CEILING_SECONDS=(\d+)", text):
            assert int(match.group(1)) <= INGRESS_REQUEST_TIMEOUT_SECONDS, match.group(0)
    acceptance = _text(ACCEPTANCE_RUNBOOK)
    assert "the example parameter file uses 210" in " ".join(acceptance.split())


def test_cold_install_describes_independent_durable_job_budget_and_sync_headroom() -> None:
    text = _text(COLD_INSTALL_RUNBOOK)
    assert "independent of the transport idle ceiling" in text
    assert "ceiling above 30 seconds for synchronous request headroom" in text
    assert "package and image from the same commit" in text


def test_runbooks_cite_the_measured_facts_and_the_bundle_and_declare_their_status() -> None:
    for runbook in RUNBOOKS:
        text = _text(runbook)
        assert FACTS_LINK in text, runbook.name
        assert "deploy/azure-container-apps" in text, runbook.name
        assert RECEIPT_PATH in text, runbook.name
        assert "**Status.**" in text, runbook.name
        normalized = " ".join(text.replace("> ", "").split())
        assert "desktop acceptance" in normalized, runbook.name
        assert "closed on 2026-09-10" in normalized, runbook.name
        assert "No live cloud acceptance is claimed" in normalized, runbook.name
        assert "durable run-event replay" in normalized, runbook.name
        assert "shared budgets" in normalized, runbook.name
        assert "interrupted provider request is not automatically resumed" in normalized, runbook.name
        assert "reconnect" in normalized, runbook.name
        assert "not a support claim" not in normalized, runbook.name
        assert "**LIVE" in text, runbook.name
    for surface in (
        REPO_ROOT / ".agents" / "skills" / "operating-azure-container-apps" / "SKILL.md",
        REPO_ROOT / ".agents" / "skills" / "operating-azure-container-apps" / "references" / "command-cheatsheet.md",
    ):
        assert FACTS_LINK in _text(surface), surface


def test_prospective_receipt_paths_match_the_current_release() -> None:
    surfaces = (
        *RUNBOOKS,
        REPO_ROOT / "deploy" / "azure-container-apps" / "README.md",
        REPO_ROOT / ".agents" / "skills" / "operating-azure-container-apps" / "SKILL.md",
    )
    for surface in surfaces:
        versions = re.findall(r"docs/operator/evidence/azure-container-apps/(\d+\.\d+\.\d+)\.json", _text(surface))
        assert set(versions) == {CURRENT_VERSION}, surface


def test_image_publication_is_a_digest_preserving_copy_in_every_runbook() -> None:
    for runbook in RUNBOOKS:
        text = _text(runbook)
        if runbook == ACCEPTANCE_RUNBOOK:
            driver = _text(REPO_ROOT / "deploy/azure-container-apps/scripts/acceptance.sh")
            image = driver[driver.index("stage_image()") : driver.index("candidate_image()")]
            assert 'test "$digest" = "$CANDIDATE_IMAGE_DIGEST" || fail' in image
            assert "docker buildx imagetools create" in image
            assert "acr manifest show-metadata" in image
            assert "@${CANDIDATE_IMAGE_DIGEST}" in image
            assert "docker build " not in image + text
            assert "cosign verify" in text
            continue
        assert "docker buildx imagetools create" in text, runbook.name
        assert "acr manifest show-metadata" in text, runbook.name
        assert 'test "$ACR_DIGEST" = "$' in text, runbook.name
        assert "@sha256:" in text or "@${ACR_DIGEST}" in text, runbook.name
        assert "docker build " not in text, runbook.name


def test_redeploy_pins_single_revision_rollout_and_conditional_rollback() -> None:
    text = _text(REDEPLOY_RUNBOOK)
    normalized = " ".join(text.split())
    for phrase in (
        'test -z "$(git status --porcelain)"',
        "activeRevisionsMode: Single",
        'Require `activeRevisionsMode == "Single"`',
        "--revision-suffix",
        "elspeth doctor deployment --json",
        "az containerapp update --name",
        "/api/health",
        "/api/ready",
        "/api/system/status",
        "X-Elspeth-Instance",
        "rollback_permitted: false",
        "repair forward",
        "cosign verify",
    ):
        assert phrase in normalized or phrase in text, phrase
    rollback = text[text.index("## Rollback") :]
    for operation in ("revision activate", "revision deactivate", "--revision-weight"):
        assert operation not in rollback
    assert text.index("On hold") < text.index("```bash")


def test_cold_install_orders_storage_schema_runtime_before_traffic() -> None:
    text = _text(COLD_INSTALL_RUNBOOK)
    headings = [line for line in text.splitlines() if re.match(r"^## \d\. ", line)]
    assert [heading[:5] for heading in headings] == [f"## {n}." for n in range(1, 10)]
    order = (
        "## 2. Deploy the environment",
        "## 3. Publish the image by digest",
        "## 4. Store secrets in Key Vault",
        "## 5. Provision storage",
        "## 6. Initialize schemas",
        "## 7. Prove runtime credentials",
        "## 8. Deploy the workload",
        "## 9. Verify",
    )
    positions = [text.index(heading) for heading in order]
    assert positions == sorted(positions)
    normalized = " ".join(text.split())
    for phrase in (
        "provision-storage",
        "doctor-schema-init",
        "elspeth doctor deployment --init-schema --json",
        "elspeth doctor deployment --json",
        "sslmode=verify-full&sslrootcert=system",
        "`STALE` is a stop",
        "supportsHttpsTrafficOnly: false",
        "445 and 2049",
        "privatelink.file.core.windows.net",
        "privatelink.postgres.database.azure.com",
        "purge protection",
        "failureThreshold` at 10",
    ):
        assert phrase in normalized, phrase


def test_cold_install_secret_upload_routes_owner_credentials_to_separate_vault(tmp_path: Path) -> None:
    secret_names = (
        "elspeth-session-db-url-runtime",
        "elspeth-landscape-url-runtime",
        "elspeth-session-db-url-schema-owner",
        "elspeth-landscape-url-schema-owner",
        "elspeth-secret-key",
        "elspeth-shareable-link-signing-key",
        "elspeth-fingerprint-key",
        "elspeth-operator-metrics-bearer-token",
    )
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for name in secret_names:
        (secrets / name).write_text("private-secret-value")
    (tmp_path / "environment-outputs.json").write_text(
        json.dumps({"keyVaultName": {"value": "runtime-vault"}, "schemaOwnerKeyVaultName": {"value": "owner-vault"}})
    )
    azure = tmp_path / "az"
    azure.write_text("""#!/usr/bin/env python3
import pathlib, sys
args = sys.argv[1:]
assert args[:3] == ["keyvault", "secret", "set"]
name = args[args.index("--name") + 1]
vault = args[args.index("--vault-name") + 1]
assert vault == ("owner-vault" if name.endswith("-schema-owner") else "runtime-vault")
assert pathlib.Path(args[args.index("--file") + 1]).read_text() == "private-secret-value"
print("https://" + vault + ".vault.azure.net/secrets/" + name + "/" + "a" * 32)
""")
    azure.chmod(0o755)
    script = next(block for block in _fences(_text(COLD_INSTALL_RUNBOOK), "bash") if "SECRET_VALUE_DIR:?" in block)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "OPERATOR_DIR": str(tmp_path), "SECRET_VALUE_DIR": str(secrets)}
    result = subprocess.run(["bash", "-Eeuo", "pipefail", "-c", script], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    for name in secret_names:
        assert (tmp_path / f"{name}.version").is_file()


@pytest.mark.parametrize("export_ceiling", [True, False])
@pytest.mark.parametrize("failed_job", ["", "provision-storage", "doctor-schema-init", "doctor-runtime"])
def test_cold_install_commands_create_dependencies_and_stop_on_failed_execution(
    tmp_path: Path, failed_job: str, export_ceiling: bool
) -> None:
    """Execute the actual runbook commands with stateful Azure API responses."""
    output = tmp_path / "environment-outputs.json"
    prefix = "/subscriptions/12345678-1234-1234-1234-123456789abc/resourceGroups/aca-live/providers/"
    output.write_text(
        json.dumps(
            {
                "environmentResourceId": {"type": "String", "value": prefix + "Microsoft.App/managedEnvironments/aca-env"},
                "identityResourceId": {"type": "String", "value": prefix + "Microsoft.ManagedIdentity/userAssignedIdentities/aca-id"},
                "identityClientId": {"value": "12345678-1234-1234-1234-123456789abc"},
                "schemaOwnerIdentityResourceId": {"value": prefix + "Microsoft.ManagedIdentity/userAssignedIdentities/aca-schema-id"},
                "nfsStorageName": {"value": "elspeth"},
                "keyVaultName": {"value": "aca-vault"},
                "schemaOwnerKeyVaultName": {"value": "aca-schema-vault"},
            }
        )
    )
    azure = tmp_path / "az"
    azure.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
state = pathlib.Path(os.environ["OPERATOR_DIR"])
with (state / "events.jsonl").open("a") as stream:
    stream.write(json.dumps(args) + "\\n")
if args[:3] == ["keyvault", "secret", "show"]:
    name = args[args.index("--name") + 1]
    vault = args[args.index("--vault-name") + 1]
    assert vault == ("aca-schema-vault" if name.endswith("-schema-owner") else "aca-vault")
    print("https://" + vault + ".vault.azure.net/secrets/" + name + "/" + "a" * 32)
elif args[:3] == ["deployment", "group", "create"]:
    if "deployWebApp=false" in args:
        (state / "jobs-created").touch()
    else:
        assert (state / "doctor-runtime-succeeded").exists()
        (state / "app-created").touch()
elif args[:3] == ["containerapp", "job", "start"]:
    assert (state / "jobs-created").exists(), "job was started before creation"
    print("new-execution")
elif args[:4] == ["containerapp", "job", "execution", "show"]:
    assert args[args.index("--job-execution-name") + 1] == "new-execution"
    name = args[args.index("--name") + 1]
    failed = name == os.environ["FAILED_JOB"]
    if not failed:
        (state / (name + "-succeeded")).touch()
    print("Failed" if failed else "Succeeded")
elif args[:3] != ["deployment", "group", "what-if"]:
    raise AssertionError(args)
""")
    azure.chmod(0o755)
    candidate = "b" * 40
    params = tmp_path / "workload.parameters.json"
    application = tmp_path / "application.json"
    example = _text(REPO_ROOT / "deploy/azure-container-apps/application.example.json")
    replacements = {
        "REPLACE_PRIMARY_PRICING_MODEL": "azure/gpt-4o",
        "REPLACE_ADVISOR_PRICING_MODEL": "azure/gpt-4o-mini",
        "REPLACE_PRIMARY_DEPLOYMENT": "enclave-primary",
        "REPLACE_ADVISOR_DEPLOYMENT": "enclave-advisor",
        "REPLACE_AZURE_RESOURCE": "enclave-models",
        "REPLACE_AZURE_API_VERSION": "2024-10-21",
        "REPLACE_ENTRA_TENANT_ID": "12345678-1234-1234-1234-123456789abc",
        "REPLACE_ENTRA_CLIENT_ID": "12345678-1234-1234-1234-123456789def",
        "REPLACE_APP_FQDN": "elspeth-web.example.com",
        "REPLACE_FIRST_ADMIN_SUBJECT": "enclave-admin",
        "replace-runtime-vault": "aca-vault",
        "0" * 32: "a" * 32,
    }
    for placeholder, value in replacements.items():
        example = example.replace(placeholder, value)
    application.write_text(example)
    for secret_name in (
        "elspeth-session-db-url-runtime",
        "elspeth-landscape-url-runtime",
        "elspeth-session-db-url-schema-owner",
        "elspeth-landscape-url-schema-owner",
        "elspeth-secret-key",
        "elspeth-shareable-link-signing-key",
        "elspeth-fingerprint-key",
        "elspeth-operator-metrics-bearer-token",
    ):
        vault = "aca-schema-vault" if secret_name.endswith("-schema-owner") else "aca-vault"
        (tmp_path / f"{secret_name}.version").write_text(f"https://{vault}.vault.azure.net/secrets/{secret_name}/" + "a" * 32)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "OPERATOR_DIR": str(tmp_path),
        "WORKLOAD_PARAMETERS": str(params),
        "APPLICATION_PARAMETERS": str(application),
        "SECRET_VERSION_DIR": str(tmp_path),
        "CANDIDATE_SHA": candidate,
        "CANDIDATE_IMAGE": "registry.azurecr.io/elspeth@sha256:" + "c" * 64,
        "PROVISION_STORAGE_IMAGE": "mcr.microsoft.com/azurelinux/base/core@sha256:" + "d" * 64,
        "RESOURCE_GROUP": "aca-live",
        "FAILED_JOB": failed_job,
    }
    ceiling_name = "ELSPETH_WEB__COMPOSER_TRANSPORT_IDLE_CEILING_SECONDS"
    env.pop(ceiling_name, None)
    text = _text(COLD_INSTALL_RUNBOOK)
    setup = next(block for block in _fences(text, "bash") if f': "${{{ceiling_name}:?' in block)
    # Execute the documented check/export with an ordinary, unexported shell
    # variable. The negative control removes the export, reproducing the bug.
    ceiling_setup = "\n".join(line for line in setup.splitlines() if ceiling_name in line)
    if not export_ceiling:
        ceiling_setup = ceiling_setup.replace(f"export {ceiling_name}", ":")
    commands = "\n".join(_fences(text[text.index("## 5.") : text.index("## 9.")], "bash"))
    commands = f"{ceiling_name}=210\n{ceiling_setup}\n{commands}"
    result = subprocess.run(["bash", "-Eeuo", "pipefail", "-c", commands], cwd=REPO_ROOT, env=env, capture_output=True, text=True)
    if not export_ceiling:
        assert result.returncode != 0
        assert "explicit transport ceiling required" in result.stderr
        assert not params.exists()
        assert not (tmp_path / "events.jsonl").exists()
        return
    assert result.returncode == (1 if failed_job else 0), result.stderr
    assert (tmp_path / "app-created").exists() == (not failed_job)
    resolved = json.loads(params.read_text())["parameters"]
    assert resolved["candidateSourceSha"]["value"] == candidate
    assert resolved["composerTransportIdleCeilingSeconds"]["value"] == 210
    assert resolved["extraEnvironment"]["value"] == json.loads(example)["extraEnvironment"]
    _assert_example_pricing(resolved)
    assert all(set(entry) == {"value"} for entry in resolved.values())
    assert resolved["environmentResourceId"]["value"] == prefix + "Microsoft.App/managedEnvironments/aca-env"
    assert resolved["sessionDbUrlRuntimeSecretUrl"]["value"].endswith("/" + "a" * 32)
    assert params.stat().st_mode & 0o777 == 0o600
    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    starts = [args[args.index("--name") + 1] for args in events if args[:3] == ["containerapp", "job", "start"]]
    jobs = ["provision-storage", "doctor-schema-init", "doctor-runtime"]
    assert starts == (jobs[: jobs.index(failed_job) + 1] if failed_job else jobs)


@pytest.mark.parametrize(
    "parameter,value",
    [
        ("image", "registry.azurecr.io/elspeth:latest"),
        ("candidateSourceSha", "0" * 40),
        ("sessionDbUrlRuntimeSecretUrl", "https://aca-vault.vault.azure.net/secrets/runtime/latest"),
        ("composerTransportIdleCeilingSeconds", 0),
        pytest.param(
            "schemaOwnerIdentityResourceId",
            "/SUBSCRIPTIONS/12345678-1234-1234-1234-123456789ABC/RESOURCEGROUPS/ACA-LIVE/PROVIDERS/"
            "MICROSOFT.MANAGEDIDENTITY/USERASSIGNEDIDENTITIES/ACA-ID",
            id="same-identity-different-case",
        ),
    ],
)
def test_parameter_validator_rejects_unresolved_configuration(tmp_path: Path, parameter: str, value: object) -> None:
    prefix = "/subscriptions/12345678-1234-1234-1234-123456789abc/resourceGroups/aca-live/providers/"
    inputs = {
        "environmentResourceId": prefix + "Microsoft.App/managedEnvironments/aca-env",
        "identityResourceId": prefix + "Microsoft.ManagedIdentity/userAssignedIdentities/aca-id",
        "schemaOwnerIdentityResourceId": prefix + "Microsoft.ManagedIdentity/userAssignedIdentities/aca-schema-id",
        "identityClientId": "12345678-1234-1234-1234-123456789abc",
        "nfsStorageName": "elspeth",
        "containerAppName": "elspeth-web",
        "image": "registry.azurecr.io/elspeth@sha256:" + "b" * 64,
        "provisionStorageImage": "mcr.microsoft.com/azurelinux/base/core@sha256:" + "c" * 64,
        "candidateSourceSha": "d" * 40,
        "revisionSuffix": "r" + "d" * 12,
        "composerTransportIdleCeilingSeconds": 210,
        "composerMaxCompositionTurns": 15,
        "composerContextMaxPromptTokens": 200000,
        "composerMaxDiscoveryTurns": 10,
        "composerTimeoutSeconds": 180,
        "composerRateLimitPerMinute": 10,
        "authProvider": "entra",
        "registrationMode": "closed",
        "composerEndpointApiKeySecretUrl": "",
        "minReplicas": 2,
        "maxReplicas": 4,
        "activeRevisionsMode": "Single",
        "stickySessionsAffinity": "sticky",
    }
    for name in (
        "sessionDbUrlRuntimeSecretUrl",
        "landscapeUrlRuntimeSecretUrl",
        "sessionDbUrlSchemaOwnerSecretUrl",
        "landscapeUrlSchemaOwnerSecretUrl",
        "secretKeySecretUrl",
        "shareableLinkSigningKeySecretUrl",
        "fingerprintKeySecretUrl",
        "operatorMetricsBearerTokenSecretUrl",
    ):
        vault = "aca-schema-vault" if "SchemaOwner" in name else "aca-vault"
        inputs[name] = "https://" + vault + ".vault.azure.net/secrets/" + name.lower() + "/" + "e" * 32
    path = tmp_path / "invalid.json"
    command = ["jq", "-e", "-f", str(REPO_ROOT / "deploy/azure-container-apps/scripts/validate-workload-parameters.jq"), str(path)]
    path.write_text(json.dumps({"parameters": {key: {"value": item} for key, item in inputs.items()}}))
    assert subprocess.run(command, capture_output=True).returncode == 0
    inputs[parameter] = value
    path.write_text(json.dumps({"parameters": {key: {"value": item} for key, item in inputs.items()}}))
    result = subprocess.run(command, capture_output=True)
    assert result.returncode != 0


@pytest.mark.parametrize("fail_sql", [False, True])
@pytest.mark.parametrize("rbac", ["ready", "delayed", "firewall", "permanent"])
def test_acceptance_bootstrap_creates_role_secret_dependencies_and_protects_values(tmp_path: Path, fail_sql: bool, rbac: str) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    password = "sensitive:+ /?password"
    names = (
        "elspeth-schema-owner-password",
        "elspeth-runtime-password",
        "elspeth-runtime-a-password",
        "elspeth-runtime-b-password",
        "elspeth-secret-key",
        "elspeth-shareable-link-signing-key",
        "elspeth-fingerprint-key",
        "elspeth-operator-metrics-bearer-token",
    )
    for name in names:
        (secrets / name).write_text(password)
    inventory = tmp_path / "inventory.json"
    prefix = "/subscriptions/12345678-1234-1234-1234-123456789abc/resourceGroups/aca-live/providers/"
    inventory.write_text(
        json.dumps(
            {
                key: {"type": "String", "value": value}
                for key, value in {
                    "postgresFqdn": "aca-pg.postgres.database.azure.com",
                    "keyVaultName": "aca-vault",
                    "schemaOwnerKeyVaultName": "aca-schema-vault",
                    "environmentResourceId": prefix + "Microsoft.App/managedEnvironments/aca-env",
                    "identityResourceId": prefix + "Microsoft.ManagedIdentity/userAssignedIdentities/aca-id",
                    "schemaOwnerIdentityResourceId": prefix + "Microsoft.ManagedIdentity/userAssignedIdentities/aca-schema-id",
                    "nfsStorageName": "elspeth",
                    "blobStorageAccountName": "acabls",
                    "payloadContainerName": "elspeth-payloads",
                    "identityClientId": "12345678-1234-1234-1234-123456789abc",
                }.items()
            }
        )
    )
    main = tmp_path / "main.json"
    main.write_text(
        json.dumps(
            {
                "parameters": {
                    "postgresAdministratorLogin": {"value": "aca_admin"},
                    "postgresAdministratorPassword": {"value": password},
                }
            }
        )
    )
    psql = tmp_path / "psql"
    psql.write_text("""#!/usr/bin/env python3
import os, pathlib, sys
root = pathlib.Path(os.environ["FAKE_STATE"])
assert os.environ["ELSPETH_RUNTIME_A_PASSWORD"] == "sensitive:+ /?password"
assert sys.argv[-1].endswith("bootstrap-acceptance-roles.sql")
print("sensitive:+ /?password", file=sys.stderr)
if os.environ["FAIL_SQL"] == "true":
    sys.exit(3)
(root / "sql-done").touch()
""")
    psql.chmod(0o755)
    az = tmp_path / "az"
    az.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ["FAKE_STATE"])
a = sys.argv[1:]
with (root / "azure-argv.jsonl").open("a") as log:
    log.write(json.dumps(a) + "\\n")
if a[:2] == ["keyvault", "show"]:
    print("/subscriptions/live/resourceGroups/live/providers/Microsoft.KeyVault/vaults/" + a[a.index("--name") + 1])
elif a[:3] == ["role", "assignment", "create"]:
    (root / "role-done").touch()
elif a[:3] == ["keyvault", "secret", "set"]:
    assert (root / "role-done").exists()
    name = a[a.index("--name") + 1]
    vault = a[a.index("--vault-name") + 1]
    if "-url-" in name:
        assert vault == ("aca-schema-vault" if name.endswith("-schema-owner") else "aca-vault")
    if name in ("elspeth-secret-key", "elspeth-session-db-url-schema-owner"):
        attempts = root / "rbac-attempts"
        attempt = int(attempts.read_text()) + 1 if attempts.exists() else 1
        attempts.write_text(str(attempt))
        mode = os.environ["FAKE_RBAC"]
        if mode == "firewall":
            print('Inner error: {"code":"ForbiddenByFirewall"}', file=sys.stderr)
            sys.exit(1)
        if mode == "permanent" or (mode == "delayed" and attempt == 1):
            print('Inner error: {"code":"ForbiddenByRbac"}', file=sys.stderr)
            sys.exit(1)
    else:
        assert (root / "sql-done").exists()
    value = pathlib.Path(a[a.index("--file") + 1]).read_text()
    if "-url-" in name:
        assert "sensitive%3A%2B%20%2F%3Fpassword" in value
        assert not value.endswith("\\n")
    (root / (name + ".uploaded")).touch()
    print("https://" + vault + ".vault.azure.net/secrets/" + name + "/" + "a" * 32)
elif a[:3] == ["keyvault", "secret", "show"]:
    name = a[a.index("--name") + 1]
    vault = a[a.index("--vault-name") + 1]
    assert vault == ("aca-schema-vault" if name.endswith("-schema-owner") else "aca-vault")
    assert (root / (name + ".uploaded")).exists()
    print("https://" + vault + ".vault.azure.net/secrets/" + name + "/" + "a" * 32)
else:
    raise AssertionError(a)
""")
    az.chmod(0o755)
    sleeper = tmp_path / "sleep"
    sleeper.write_text('#!/bin/bash\nif [[ "$FAKE_RBAC" != delayed ]]; then exec /bin/sleep "$@"; fi\n')
    sleeper.chmod(0o755)
    output = tmp_path / "parameters"
    application = tmp_path / "application.json"
    application.write_text(
        json.dumps(
            {
                "composerMaxCompositionTurns": 15,
                "composerContextMaxPromptTokens": 200000,
                "composerMaxDiscoveryTurns": 10,
                "composerTimeoutSeconds": 180,
                "composerRateLimitPerMinute": 10,
                "authProvider": "entra",
                "registrationMode": "closed",
            }
        )
    )
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "FAKE_STATE": str(tmp_path),
        "MAIN_PARAMETERS": str(main),
        "APPLICATION_PARAMETERS": str(application),
        "PGSSLROOTCERT": "/operator/trust.pem",
        "BOOTSTRAP_PRINCIPAL_ID": "12345678-1234-1234-1234-123456789abc",
        "BOOTSTRAP_PRINCIPAL_TYPE": "User",
        "CANDIDATE_SHA": "b" * 40,
        "CANDIDATE_IMAGE": "registry.azurecr.io/elspeth@sha256:" + "c" * 64,
        "PROVISION_STORAGE_IMAGE": "mcr.microsoft.com/azurelinux/base/core@sha256:" + "d" * 64,
        "ELSPETH_WEB__COMPOSER_TRANSPORT_IDLE_CEILING_SECONDS": "210",
        "FAIL_SQL": str(fail_sql).lower(),
        "FAKE_RBAC": rbac,
        # Successful retries also launch several mock CLI processes; allow host
        # scheduling time while keeping the permanent-denial timeout bounded.
        "KEY_VAULT_RBAC_WAIT_SECONDS": "1" if rbac == "permanent" else "10",
    }
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "deploy/azure-container-apps/scripts/bootstrap-acceptance.sh"), str(inventory), str(secrets), str(output)],
        env=env,
        capture_output=True,
        text=True,
    )
    expected = 1 if rbac == "firewall" else 124 if rbac == "permanent" else 3 if fail_sql else 0
    assert result.returncode == expected, result.stderr
    assert password not in result.stdout + result.stderr
    assert list(output.glob("bootstrap-private.*")) == []
    if rbac in {"firewall", "permanent"}:
        assert not (tmp_path / "sql-done").exists()
        assert not (output / "workload.parameters.json").exists()
        if rbac == "firewall":
            assert (tmp_path / "rbac-attempts").read_text() == "1"
        else:
            assert "key_vault_rbac_propagation_timeout" in result.stderr
    elif fail_sql:
        assert not (tmp_path / "elspeth-session-db-url-runtime.uploaded").exists()
        assert not (output / "workload.parameters.json").exists()
        assert (output / "bootstrap-error.log").stat().st_mode & 0o777 == 0o600
    else:
        assert (tmp_path / "rbac-attempts").read_text() == ("3" if rbac == "delayed" else "2")
        assert not (output / "bootstrap-error.log").exists()
        assert password not in (tmp_path / "azure-argv.jsonl").read_text()
        credentials_path = output / "acceptance-env.json"
        assert credentials_path.stat().st_mode & 0o777 == 0o600
        credentials = json.loads(credentials_path.read_text())
        assert set(credentials) == {
            "ELSPETH_ACCEPTANCE_PG_ADMIN_URL",
            "ELSPETH_ACCEPTANCE_PG_RUNTIME_A_URL",
            "ELSPETH_ACCEPTANCE_PG_RUNTIME_B_URL",
            "ELSPETH_ACCEPTANCE_SESSION_DB_URL",
            "ELSPETH_ACCEPTANCE_LANDSCAPE_URL",
            "ELSPETH_TEST_POSTGRES_URL",
        }
        assert "elspeth_runtime_a:" in credentials["ELSPETH_ACCEPTANCE_PG_RUNTIME_A_URL"]
        assert "elspeth_runtime_b:" in credentials["ELSPETH_ACCEPTANCE_PG_RUNTIME_B_URL"]
        assert "/postgres?" in credentials["ELSPETH_TEST_POSTGRES_URL"]
        assert all("sslrootcert=%2Foperator%2Ftrust.pem" in url for url in credentials.values())
        production_parameters = json.loads((output / "workload.parameters.json").read_text())["parameters"]
        for role in ("", "a", "b"):
            suffix = f"-{role}" if role else ""
            parameters = json.loads((output / f"workload{suffix}.parameters.json").read_text())["parameters"]
            role_urls = parameters["acceptanceRuntimeSecretUrls"]["value"]
            assert role_urls == production_parameters["acceptanceRuntimeSecretUrls"]["value"]
            for name in ("sessionDbUrlRuntimeSecretUrl", "landscapeUrlRuntimeSecretUrl"):
                assert parameters[name] == production_parameters[name]
                assert "-runtime/" in parameters[name]["value"]
            assert set(role_urls) == {"a", "b"}
            for label in ("a", "b"):
                assert f"runtime-{label}/" in role_urls[label]["sessionDbUrl"]
                assert f"runtime-{label}/" in role_urls[label]["landscapeUrl"]
            if role:
                assert parameters["runtimeRoleLabel"]["value"] == role
            assert parameters["verifyBlobManagedIdentity"]["value"] is True
            assert parameters["blobAccountUrl"]["value"] == "https://acabls.blob.core.windows.net"
            assert parameters["identityClientId"]["value"] == env["BOOTSTRAP_PRINCIPAL_ID"]


def test_secret_rotation_cites_the_key_derivation_authority() -> None:
    assert KEY_DERIVATION_MODULE.is_file()
    assert KEY_DERIVATION_TEST.is_file()
    text = _text(ACCEPTANCE_RUNBOOK)
    rotation = " ".join(text[text.index("## Secret rotation") : text.index("## Disposable acceptance cleanup")].split())
    assert "src/elspeth/web/key_derivation.py" in rotation
    assert "tests/unit/web/test_key_derivation_wiring.py" in rotation
    assert "rotating the SSO transaction secret does not invalidate user secrets or session tokens" in rotation
    assert "rotating `secret_key` itself invalidates all four derived keys" in rotation
    assert "do not restate the consumer list here" in rotation


def test_receipt_vocabulary_is_closed_and_named() -> None:
    text = _text(ACCEPTANCE_RUNBOOK)
    receipt = " ".join(text[text.index("## Receipt from an operator-run acceptance") :].split())
    for kind in CHECK_KINDS:
        assert f"`{kind}`" in receipt, kind
    assert "only after the live procedure completes" in receipt
    assert "Task `elspeth-5ec3befc1a` already closed through desktop acceptance" in receipt
    assert "Never create a receipt from desktop analysis" in receipt
    assert "legacy v2 P4b" in text
    assert "does not measure the new runtime capabilities" in " ".join(text.split())


def test_package_documents_v3_deferral_without_erasing_future_triggers() -> None:
    path = REPO_ROOT / "src/elspeth/web/_azure_container_apps_acceptance/README.md"
    text = " ".join(_text(path).split())
    assert "0.8.1 disposition (2026-09-10): explicitly defer v3 implementation" in text
    assert "changes neither the receipt envelope nor the provider set" in text
    assert "third acceptance provider" in text
    assert "compatibility-record field set" in text
    assert "both provider regression suites" in text


def test_testcontainer_run_is_recorded_with_the_ci_selection_and_gated() -> None:
    """6b-4 option (b): the ACA driver records CI's exact testcontainer selection and the shared gate requires it."""
    from elspeth.web._acceptance_common.testcontainer_run import TESTCONTAINER_RUN_GATE_REASONS, TESTCONTAINER_SELECTION

    text = _text(ACCEPTANCE_RUNBOOK)
    section = text[text.index("## Testcontainer run") : text.index("## Evidence")]
    scripts = REPO_ROOT / "deploy/azure-container-apps/scripts"
    driver = _text(scripts / "acceptance.sh")
    stage = driver[driver.index("stage_testcontainer()") : driver.index("stage_workload()")]
    selection = " ".join(TESTCONTAINER_SELECTION).replace("testcontainer-junit.xml", '"$junit"')
    assert 'local junit="$EVIDENCE_DIR/testcontainer-junit.xml"' in stage
    assert '"$PYTHON" -m pytest ' + selection in stage
    assert '"$PYTHON" -m elspeth.web._acceptance_common.testcontainer_run' in stage
    assert '--provider azure --junit "$junit" --exit-code "$status"' in stage
    assert "`testcontainer_run_gate`" in section
    for reason in sorted(TESTCONTAINER_RUN_GATE_REASONS - {"testcontainer_run_invalid"}):
        assert f"`{reason}`" in section, reason
    flat = " ".join(section.split())
    assert "no external-DSN seam" not in flat
    assert "`tests/helpers/postgres_target.py`" in flat and "`ELSPETH_TEST_POSTGRES_URL`" in flat
    assert "`database`, `database_identity_sha256`" in flat
    bootstrap = _text(scripts / "bootstrap-acceptance.sh")
    assert 'ELSPETH_TEST_POSTGRES_URL: ($admin + "postgres" + $tls)' in bootstrap
    assert '"?sslmode=verify-full&sslrootcert=" + ($cert | @uri)' in bootstrap
    assert '--arg cert "$PGSSLROOTCERT"' in bootstrap
    assert "testcontainer) load_database_environment; stage_testcontainer" in driver
    assert stage.index("ELSPETH_TEST_POSTGRES_URL:?") < stage.index("postgres_target_mismatch") < stage.index("-m pytest ")
    assert 'export TESTCONTAINER_RECEIPT="$EVIDENCE_DIR/testcontainer-run.json"' in text
    assert 'TESTCONTAINER_RECEIPT="$EVIDENCE_DIR/testcontainer-run.json"' in stage
    assert text.index("## Connection budget") < text.index("## Testcontainer run") < text.index("## Evidence")
