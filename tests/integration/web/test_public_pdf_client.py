"""Run the published reference client through the app over TLS with deterministic providers."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from pydantic import SecretBytes, SecretStr

from elspeth.core.llm_profiles import LLMProfileSettings
from elspeth.web.app import create_app
from elspeth.web.composer import prompt_guard_clients
from elspeth.web.config import WebSettings
from elspeth.web.prompt_guard_config import AzurePromptGuardSettings
from tests.fixtures.identities import grant_test_pipeline_user
from tests.helpers.composer_https import local_composer_tls
from tests.helpers.prompt_guard_shield import _Shield

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = ROOT / "docs/reference/remote-desktop-api/0.8.20/pdf-workflow"
PAGE = "The project kickoff is Thursday at 10 AM."
SUMMARY = "The project kickoff is scheduled for Thursday at 10 AM."


def _completion(body, calls):
    model = body["model"]
    tools = [tool["function"]["name"] for tool in body.get("tools", [])]
    messages = body["messages"]
    prompt = json.dumps(messages)
    reply = {"role": "assistant", "content": None}
    finish = "stop"
    if model == "gpt-5-mini" and "Complete the uploaded PDF workflow" in prompt:
        has_proposal = any(msg.get("tool_call_id") == "pdf-proposal" for msg in messages)
        if not has_proposal:
            assert "upsert_node" in tools
            calls["proposal"] += 1
            args = {
                "id": "read_page",
                "node_type": "transform",
                "plugin": "llm",
                "input": "pages",
                "on_success": "results",
                "on_error": "failures",
                "options": {
                    "profile": "standard",
                    "response_field": "summary",
                    "required_input_fields": ["page_text", "page_number"],
                    "schema": {"mode": "observed"},
                    "prompt_template": "Summarize the supplied page. Page text: {{ row.page_text }}.",
                },
            }
            reply["tool_calls"] = [
                {"type": "function", "id": "pdf-proposal", "function": {"name": "upsert_node", "arguments": json.dumps(args)}}
            ]
            finish = "tool_calls"
        else:
            reply["content"] = "The page summary transform is ready to review."
    elif model == "gpt-5" and "publication_verdict" in prompt:
        calls["advisor"] += 1
        reply["content"] = json.dumps(
            {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "", "note": None, "publication_verdict": "ADMIT"}
        )
    elif model == "openai/gpt-4o-mini" and PAGE in prompt and not tools:
        calls["summary"] += 1
        reply["content"] = SUMMARY
    elif "pre-flight smoke test" in prompt:
        reply["content"] = "OK"
    else:
        raise AssertionError(f"Unexpected model request for {model}")
    return {
        "id": "chatcmpl-fixture",
        "object": "chat.completion",
        "created": 1780000000,
        "model": model,
        "choices": [{"index": 0, "message": reply, "finish_reason": finish}],
        "usage": {"prompt_tokens": 48, "completion_tokens": 16, "total_tokens": 64},
    }


@contextmanager
def _model_server(calls):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            response = json.dumps(_completion(body, calls)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join()


def _run_example(workdir):
    # Model transport and the production worker use process-global configuration.
    # This function runs only in the subprocess with a clean environment below.
    data = workdir / "data"
    data.mkdir(mode=0o700)
    (data / "blobs").mkdir(mode=0o700)
    calls = Counter()
    guards = {f"https://{role}.example.test": _Shield() for role in ("composer", "advisor")}

    def guard(role):
        return AzurePromptGuardSettings(endpoint=f"https://{role}.example.test", subscription_key=SecretStr(secrets.token_hex(24)))

    def guard_client(settings):
        return prompt_guard_clients.AzurePromptGuardClient(settings, http_transport=httpx.MockTransport(guards[settings.endpoint]))

    with _model_server(calls) as endpoint, pytest.MonkeyPatch.context() as patch:
        patch.setattr(prompt_guard_clients, "build_prompt_guard_client", guard_client)
        app = create_app(
            WebSettings(
                data_dir=data,
                secret_key=secrets.token_hex(32),
                shareable_link_signing_key=SecretBytes(secrets.token_bytes(32)),
                registration_mode="open",
                composer_max_composition_turns=15,
                composer_max_discovery_turns=10,
                composer_context_max_prompt_tokens=200000,
                composer_timeout_seconds=180,
                composer_rate_limit_per_minute=60,
                composer_prompt_guard=guard("composer"),
                composer_advisor_prompt_guard=guard("advisor"),
                composer_model="openai/gpt-5-mini",
                composer_advisor_model="openai/gpt-5",
                composer_endpoint_base_url=endpoint,
                composer_advisor_endpoint_base_url=endpoint,
                composer_endpoint_api_key=SecretStr(secrets.token_hex(16)),
                composer_advisor_endpoint_api_key=SecretStr(secrets.token_hex(16)),
                plugin_allowlist=("source:blob_rows", "transform:pdf_rasterize", "transform:llm", "sink:json"),
                default_llm_profile="standard",
                llm_profiles={
                    "standard": LLMProfileSettings(
                        provider="openrouter",
                        model="openai/gpt-4o-mini",
                        base_url=endpoint,
                        credential_scope="server",
                        credential_ref="OPENROUTER_API_KEY",
                    )
                },
            )
        )
        with local_composer_tls(app, workdir / "https") as tls:
            login = {"username": "pdf-reader", "password": secrets.token_urlsafe(22)}
            with httpx.Client(base_url=tls.base_url, verify=tls.verify, trust_env=False) as http:
                response = http.post("/api/auth/register", json={**login, "display_name": "PDF reader"})
                response.raise_for_status()
                token = response.json()["access_token"]
                profile = http.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
                profile.raise_for_status()
                with app.state.session_engine.begin() as conn:
                    grant_test_pipeline_user(conn, identity_id=profile.json()["user_id"])
            client_dir = shutil.copytree(EXAMPLE, workdir / "client")
            credentials = workdir / "login.json"
            credentials.touch(mode=0o600)
            credentials.write_text(json.dumps(login))
            result = subprocess.run(
                [sys.executable, "-I", "replay.py", tls.base_url, "--login-file", str(credentials)],
                cwd=client_dir,
                input="y\ny\ny\ny\n",  # Proposal, prompt shield decision, prompt and fanout.
                text=True,
                capture_output=True,
                env={"PATH": os.environ["PATH"], "CURL_CA_BUNDLE": str(workdir / "https/localhost.crt")},
                timeout=120,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            assert result.stdout.count("[y/N]") == 4
            assert SUMMARY in result.stdout
    assert calls["proposal"] == calls["summary"] == 1
    assert calls["advisor"] >= 1
    assert all(shield.payloads for shield in guards.values())


def _proxy_errors(workdir: Path) -> str:
    """The local TLS proxy's error entries, so a failure says whether the proxy or the app answered."""
    log = workdir / "https" / "caddy.log"
    if not log.exists():
        return "\nlocal TLS proxy log: not written"
    errors = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            errors.append(line)
            continue
        if type(entry) is dict and entry.get("level") == "error":
            errors.append(line)
    return "\nlocal TLS proxy errors:\n" + ("\n".join(errors[-20:]) if errors else "none")


def test_public_pdf_client(tmp_path: Path):
    # Isolate the live factory and worker from ambient credentials, configured stores
    # and model endpoints. Only a loopback provider is used for the three roles.
    result = subprocess.run(
        [sys.executable, "-m", "tests.integration.web.test_public_pdf_client", str(tmp_path)],
        cwd=ROOT,
        env={
            "PATH": os.environ["PATH"],
            "TMPDIR": str(tmp_path),
            "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "src")]),
            "LITELLM_MODE": "PRODUCTION",
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            "AWS_EC2_METADATA_DISABLED": "true",
            "OPENROUTER_API_KEY": secrets.token_hex(32),
            "ELSPETH_FINGERPRINT_KEY": secrets.token_hex(32),
            # The optional public model catalog prime falls back to bundled prices offline.
            "HTTPS_PROXY": "http://127.0.0.1:1",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "NO_PROXY": "127.0.0.1,localhost",
        },
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr + _proxy_errors(tmp_path)


if __name__ == "__main__":
    _run_example(Path(sys.argv[1]))
