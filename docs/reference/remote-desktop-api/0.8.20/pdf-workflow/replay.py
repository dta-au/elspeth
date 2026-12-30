"""Replay the PDF walkthrough against the current ELSPETH API using Python and curl."""

import argparse
import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
EXPECTED_PAGE = "The project kickoff is Thursday at 10 AM."
MESSAGE = (
    "Complete the uploaded PDF workflow with exactly one incremental upsert_node proposal. "
    "The managed blob source and pdf_rasterize are already bound. Add a transform named "
    "read_page using plugin llm, input pages, on_success results, on_error failures. Use "
    "profile standard, response_field summary, required_input_fields [page_text, page_number], "
    "schema mode observed. Use this prompt: Write one sentence summarizing the supplied page, "
    "retaining factual details. Return only the sentence. Page text: {{ row.page_text }}. "
    "Keep page_number in the output row. Do not execute. Present the change for approval."
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def confirm(question):
    require(input(question + " [y/N] ").strip().lower() == "y", "Review declined")


def display(text):
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


class Client:
    def __init__(self, origin, directory):
        self.base = origin + "/api"
        self.header = directory / "authorization.bearer_token"

    def request(self, method, route, *, body=None, upload=None, expected=200, binary=False):
        cmd = ["curl", "-q", "-sS", "--max-time", "45", "--proto", "=https", "--request", method, "--write-out", "\n%{http_code}"]
        if self.header.exists():
            cmd += ["--header", "@" + str(self.header)]
        if body is not None:
            cmd += ["--json", "@-"]
        if upload is not None:
            cmd += ["--form", f"file=@{upload};type=application/pdf"]
        cmd.append(self.base + route)
        is_launch = method == "POST" and route.partition("?")[0].endswith("/execute")
        status = None
        try:
            raw = subprocess.check_output(cmd, input=json.dumps(body).encode() if body is not None else None)
            data, code = raw.rsplit(b"\n", 1)
            status = int(code)
            display(f"{method} /api{route} -> {status}")
            accepted = (expected,) if isinstance(expected, int) else expected
            if status not in accepted:
                raise RuntimeError(f"Unexpected HTTP {status} for {route}")
            result = data if binary else (json.loads(data) if data else None)
            if is_launch and status == 202:
                require(isinstance(result, dict) and isinstance(result.get("run_id"), str), "Missing run ID")
                result["run_id"] = str(uuid.UUID(result["run_id"]))
            return (status, result) if isinstance(expected, tuple) else result
        except (subprocess.CalledProcessError, ValueError, RuntimeError) as exc:
            if is_launch and (status is None or status == 408 or not 400 <= status < 500):
                session = route.rpartition("/execute")[0]
                raise RuntimeError(f"Unknown execution outcome. Inspect GET /api{session}/runs before another launch.") from exc
            raise


def compose(api, session, state_id):
    api.request("PATCH", session + "/composer/preferences", body={"trust_mode": "explicit_approve", "density_default": "high"})
    operation = str(uuid.uuid4())
    poll_route = session + "/operations/" + operation
    display(f"Recover this Composer turn with GET /api{poll_route}")
    ack = api.request(
        "POST", session + "/messages", expected=202, body={"operation_id": operation, "state_id": state_id, "content": MESSAGE}
    )
    require(ack["operation_id"] == operation, "Admission returned a different operation")
    deadline = time.monotonic() + 540
    while time.monotonic() < deadline:
        snapshot = api.request("GET", poll_route)
        if snapshot["status"] == "completed":
            break
        require(snapshot["status"] in ("running", "queued"), f"Composer stopped: {snapshot['error']}")
        time.sleep(max(3, ack["poll_after_ms"] / 1000))
    else:
        raise RuntimeError(f"Composer still pending; inspect operation {operation}")
    proposals = api.request("GET", session + "/proposals?status=pending")
    require(len(proposals) == 1, f"Expected one proposal, received {len(proposals)}")
    proposal = proposals[0]
    args = proposal["arguments_redacted_json"]
    require(
        proposal["tool_name"] == "upsert_node"
        and args["id"] == "read_page"
        and args["plugin"] == "llm"
        and args["input"] == "pages"
        and args["on_success"] == "results"
        and args["on_error"] == "failures",
        "Unexpected proposed topology; inspect before accepting",
    )
    display("Proposed change:\n" + json.dumps(args, indent=2))
    md = proposal["pipeline_metadata"]
    if md is not None:
        display("Pipeline draft:\n" + json.dumps(md, indent=2))
    confirm("Apply the displayed proposal?")
    approved = api.request(
        "POST", session + "/proposals/" + proposal["id"] + "/accept", body={"draft_hash": md["draft_hash"]} if md else {}
    )
    require(approved["status"] == "committed", "Proposal did not commit")


def review_prompt(api, session):
    reviews = session + "/interpretations"
    unexpected = "Unexpected review cards; inspect pending decisions manually"
    events = api.request("GET", reviews + "?status=pending")["events"]
    if len(events) == 2:
        cards = {event["kind"]: event for event in events}
        require(set(cards) == {"llm_prompt_template", "pipeline_decision"}, unexpected)
        require(all(event["affected_node_id"] == "read_page" for event in events), unexpected)
        risk = cards["pipeline_decision"]
        require(risk["user_term"] == "prompt_injection_shield_recommendation", unexpected)
        decision = risk["decision"]
        require(decision is not None and decision["shown_by_value"] is True, unexpected)
        require(any(fact["name"] == "shield_risk" and fact["value"] for fact in decision["facts"]), unexpected)
        display("Prompt shield review for read_page\n" + json.dumps({"facts": decision["facts"], "draft": risk["llm_draft"]}, indent=2))
        confirm("Accept the displayed risk for read_page?")
        api.request("POST", reviews + "/" + risk["id"] + "/resolve", body={"choice": "accepted_as_drafted"})
        events = api.request("GET", reviews + "?status=pending")["events"]
    require(len(events) == 1 and events[0]["kind"] == "llm_prompt_template", unexpected)
    route = reviews + "/" + events[0]["id"]
    snapshot = api.request("GET", route + "/prompt")
    display("Review this prompt before running the model:\n" + json.dumps(snapshot["authored_surface"], indent=2))
    require(snapshot["is_live_review"] and snapshot["node_id"] == "read_page", "Unexpected prompt card")
    confirm("Approve the displayed prompt and run it on the fixture page?")
    resolved = api.request("POST", route + "/resolve", body={"choice": "accepted_as_drafted", "reviewed_anchor": snapshot["anchor"]})
    return resolved["new_state"]["id"]


def execute(api, session, revision):
    changed = "The session head has changed since approval. Stop and review the current workflow."

    def check_head():
        head = api.request("GET", session + "/state/head")
        require(head["state_id"] == revision, changed)

    check_head()
    state = api.request("GET", session + "/state")
    require(state["id"] == revision, changed)
    nodes = {n["id"]: n for n in state["nodes"]}
    require(
        set(nodes) == {"extract_pages", "read_page"} and nodes["read_page"]["options"]["profile"] == "standard",
        "Unexpected execution graph",
    )
    validation = api.request("POST", session + "/validate?state_id=" + revision)
    require(validation["is_valid"] and validation["readiness"]["execution_ready"], f"Validation blocked: {validation['errors']}")
    route = session + "/execute?state_id=" + revision
    check_head()
    status, response = api.request("POST", route, expected=(202, 428))
    if status == 428:
        detail = response["detail"]
        require(detail["error_type"] == "execution_fanout_ack_required", "Unexpected acknowledgement")
        guard = detail["fanout_guard"]
        risks = guard["risks"]
        require(
            len(risks) == 1 and risks[0]["node_id"] == "read_page" and risks[0]["provider_calls_per_row"] == 1,
            "Unexpected provider call scope",
        )
        display("Model call scope: " + guard["summary"])
        confirm("Authorize the displayed model call scope?")
        check_head()
        response = api.request("POST", route, expected=202, body={"fanout_ack_token": guard["ack_token"]})
    run = "/runs/" + response["run_id"]
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        status = api.request("GET", run)["status"]
        if status == "completed":
            break
        require(status in ("running", "pending", "queued"), f"Run ended as {status}")
        time.sleep(2)
    else:
        raise RuntimeError("Run still pending: " + run)
    result = api.request("GET", run + "/results")
    accounting = result["accounting"]
    require(accounting["source"]["rows_processed"] == 1 and accounting["tokens"]["failed"] == 0, "Unexpected run accounting")
    return run


def walkthrough(api):
    require(api.request("GET", "/auth/me")["username"] == api.username, "Principal mismatch")
    session = "/sessions/" + api.request("POST", "/sessions", expected=201, body={"title": "Independent PDF API replay"})["id"]
    fixture = HERE / "input.pdf"
    blob = api.request("POST", session + "/blobs", upload=fixture, expected=201)
    downloaded = api.request("GET", session + "/blobs/" + blob["id"] + "/content", binary=True)
    require(
        downloaded == fixture.read_bytes() and hashlib.sha256(downloaded).hexdigest() == blob["content_hash"], "PDF round trip mismatch"
    )
    state = api.request(
        "POST",
        session + "/state/yaml",
        body={
            "yaml": (HERE / "input-workflow.yaml").read_text(),
            "source_blob_rows": {"documents": {"blob_ids": [blob["id"]]}},
            "sink_path_bindings": {k: {"path": {"folder": "outputs", "relative_path": k + ".jsonl"}} for k in ("results", "failures")},
        },
    )
    compose(api, session, state["id"])
    revision = review_prompt(api, session)
    run = execute(api, session, revision)
    manifest = api.request("GET", run + "/outputs")
    for artifact in manifest["artifacts"]:
        if not artifact["downloadable"]:
            continue
        content = api.request("GET", run + "/outputs/" + artifact["artifact_id"] + "/content", binary=True)
        if not content.strip():
            continue
        require(hashlib.sha256(content).hexdigest() == artifact["content_hash"], "Output digest mismatch")
        row = json.loads(content)
        require(row["blob_id"] == blob["id"] and row["document_id"] == blob["content_hash"], "Output belongs to a different input")
        require(row["page_number"] == 1 and row["page_text"].strip() == EXPECTED_PAGE, "Extraction mismatch")
        summary = row["summary"].lower()
        require(
            "kickoff" in summary and "thursday" in summary and re.search(r"10(?::00)?\s*a\.?m", summary),
            f"Summary content mismatch: {summary!r}",
        )
        display(
            json.dumps(
                {
                    "session": session,
                    "revision": revision,
                    "run": run,
                    "artifact": artifact["artifact_id"],
                    "output_sha256": artifact["content_hash"],
                    "model": row["summary_model"],
                    "page": row["page_number"],
                    "extracted": row["page_text"],
                    "summary": row["summary"],
                },
                indent=2,
            )
        )
        return
    raise RuntimeError("No downloadable summary")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("origin", help="Public HTTPS origin of the ELSPETH deployment")
    p.add_argument("--login-file", type=Path, help="Private JSON file with username and password")
    args = p.parse_args()
    origin = args.origin.rstrip("/")
    url = urlsplit(origin)
    require(
        url.scheme == "https" and url.hostname and not (url.username or url.password or url.path or url.query or url.fragment),
        "Expected an HTTPS origin",
    )
    login = json.loads(args.login_file.read_text()) if args.login_file else {"username": input("Username: "), "password": getpass.getpass()}
    with tempfile.TemporaryDirectory() as private:
        api = Client(origin, Path(private))
        api.username = login["username"]
        token = api.request("POST", "/auth/login", body=login)["access_token"]
        with open(api.header, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
            f.write("Authorization: Bearer " + token + "\n")
        try:
            walkthrough(api)
        finally:
            api.request("POST", "/auth/logout", expected=204)


if __name__ == "__main__":
    main()
