"""Drive the live acceptance instance over external HTTPS for a graph battery.

Built for acceptance battery round 2 (2026-08-04) and kept because every
round re-derives the same choreography. Ordinary operational tooling: no
secrets live here, and every verdict is read from the run API / Landscape
audit trail rather than from output-file mtimes.

Per-graph choreography (see ADR-037 and the round-2 report for why each gate
exists):

    POST /api/sessions                      -> session id
    POST /api/sessions/{id}/messages        -> 202 durable admission; provide
                                               content, operation_id and state_id
    GET /api/sessions/{id}/operations/{op}  -> poll that operation until terminal;
                                               use its completed result before
                                               continuing the graph choreography
    resolve-reviews                         -> gate 1: pending interpretation
                                               reviews must be resolved
    POST /api/sessions/{id}/validate        -> real execution contracts
    POST /api/sessions/{id}/execute         -> gate 2: >=2 LLM nodes answers
                                               428 with a fanout ack token
    GET  /api/runs/{run_id}                 -> poll to a terminal status
    GET  /api/runs/{run_id}/diagnostics     -> per-token node states, error
                                               reasons, sink attribution

State (bearer token, per-graph response archive) is written under
``--state-dir``, which defaults to a path OUTSIDE the repository so a
captured token is never committed.

The account needs the deployment "user" role, granted by an administrator of
the instance; this driver never grants roles. ``/api/auth/me`` does not report
roles, so ensure-account cannot check the role without creating state: a
missing role shows as an HTTP 403 at the first session call. Every HTTP 403 is
refused with one ``REFUSED:`` line on stderr and exit 1. The line names the
missing "user" role only when the body says so (``detail.error_type`` is
``user_role_required``); any other 403 names its ``error_type``, or
``forbidden`` when the body carries none.

Exit codes: 0 success (run-graph: the run reached ``--expect-status``,
default ``completed``); 1 failure (validation or execution refused, any other
terminal run status, an HTTP error on the run status poll, or an HTTP 403);
3 run-graph timeout (the run was still running when ``--budget`` ran out);
64 no ``--base``.

Usage::

    python scripts/acceptance_battery.py ensure-account
    python scripts/acceptance_battery.py api POST /api/sessions body.json g01/session.json
    python scripts/acceptance_battery.py resolve-reviews <session-id> g01
    python scripts/acceptance_battery.py run-graph <session-id> g01 [--expect-status completed_with_failures]
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

import requests

DEFAULT_STATE_DIR = Path(os.environ.get("ELSPETH_BATTERY_STATE_DIR", "/tmp/elspeth-battery"))
# Terminal run statuses. ``completed_with_failures`` is healthy: rows were
# quarantined by an on_error route, which is frequently the property under test.
RUNNING_STATUSES = frozenset({"running", "pending", "created", "in_progress", "queued"})


# The error_type the instance sends with a 403 when the account lacks the deployment "user" role.
USER_ROLE_REQUIRED = "user_role_required"


class Refused(Exception):
    """An HTTP 403 from the instance: the account may not do this; the driver stops with exit 1."""


def forbidden_error_type(body: Any) -> str | None:
    """``detail.error_type`` of a 403 body, or None when the body is not that shape."""
    detail = body.get("detail") if isinstance(body, dict) else None
    error_type = detail.get("error_type") if isinstance(detail, dict) else None
    return error_type if isinstance(error_type, str) else None


def refuse_if_forbidden(status: int, body: Any, method: str, path: str) -> None:
    if status != 403:
        return
    error_type = forbidden_error_type(body)
    if error_type == USER_ROLE_REQUIRED:
        raise Refused(
            f'REFUSED: HTTP 403 at {method} {path}: this account lacks the deployment "user" role; '
            "an administrator must grant it before the battery can create sessions"
        )
    raise Refused(f"REFUSED: HTTP 403 at {method} {path}: {error_type or 'forbidden'}")


def response_body(response: requests.Response) -> Any:
    """The parsed JSON body, or ``{"_raw": <text>}`` when the body is not JSON."""
    try:
        return response.json()
    except ValueError:
        return {"_raw": response.text[:2000]}


class Battery:
    """One authenticated driver bound to a base URL and a state directory."""

    def __init__(self, base: str, state_dir: Path) -> None:
        self.base = base.rstrip("/")
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.creds_path = self.state_dir / "credentials.json"

    # ── plumbing ────────────────────────────────────────────────────────

    def _session(self) -> requests.Session:
        session = requests.Session()
        session.headers["User-Agent"] = "elspeth-acceptance-battery"
        if self.creds_path.exists():
            token = json.loads(self.creds_path.read_text())["access_token"]
            session.headers["Authorization"] = f"Bearer {token}"
        return session

    def api(
        self,
        method: str,
        path: str,
        *,
        save: str | None = None,
        timeout: int = 240,
        **kwargs: Any,
    ) -> tuple[int, Any]:
        """Call the instance, archive the response, return (status, body)."""
        response = self._session().request(method, f"{self.base}{path}", timeout=timeout, **kwargs)
        body = response_body(response)
        if save:
            out = self.state_dir / save
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"status": response.status_code, "body": body}, indent=2, default=str))
        refuse_if_forbidden(response.status_code, body, method, path)
        return response.status_code, body

    # ── commands ────────────────────────────────────────────────────────

    def ensure_account(self) -> int:
        """Reuse a valid token, else self-register (registration_mode=open)."""
        if self.creds_path.exists():
            status, body = self.api("GET", "/api/auth/me", timeout=30)
            if status == 200:
                print("token valid:", body.get("username", "?"))
                return 0
        username = "battery-" + secrets.token_hex(4)
        password = secrets.token_urlsafe(24)
        session = requests.Session()
        registered = session.post(
            f"{self.base}/api/auth/register",
            json={"username": username, "password": password, "display_name": "Acceptance battery"},
            timeout=30,
        )
        refuse_if_forbidden(registered.status_code, response_body(registered), "POST", "/api/auth/register")
        payload = registered.json()
        if "access_token" not in payload:
            login = session.post(
                f"{self.base}/api/auth/login",
                json={"username": username, "password": password},
                timeout=30,
            )
            refuse_if_forbidden(login.status_code, response_body(login), "POST", "/api/auth/login")
            payload = login.json()
        self.creds_path.write_text(json.dumps({"username": username, "password": password, **payload}))
        self.creds_path.chmod(0o600)
        print("account ready:", username)
        return 0

    def resolve_reviews(self, session_id: str, graph: str) -> int:
        """Gate 1: resolve every pending interpretation review.

        A compose CORRECTION can stage further reviews, so callers should
        re-run this after any repair turn until it reports zero.
        """
        _, body = self.api("GET", f"/api/sessions/{session_id}/interpretations?status=pending")
        events = body.get("events", []) if isinstance(body, dict) else []
        print("pending reviews:", len(events))
        for event in events:
            event_id = event.get("id") or event.get("event_id")
            resolve_body: dict[str, Any] = {"choice": "accepted_as_drafted"}
            if event.get("kind") == "llm_prompt_template":
                # A prompt card approves the stored snapshot it showed, named by its anchor.
                status, snapshot = self.api(
                    "GET",
                    f"/api/sessions/{session_id}/interpretations/{event_id}/prompt",
                    save=f"{graph}/review-prompt-{event_id}.json",
                )
                if status != 200:
                    print("review prompt", event_id, "->", status)
                    continue
                resolve_body["reviewed_anchor"] = snapshot["anchor"]
            status, _ = self.api(
                "POST",
                f"/api/sessions/{session_id}/interpretations/{event_id}/resolve",
                save=f"{graph}/resolve-{event_id}.json",
                json=resolve_body,
            )
            print("resolved", event_id, "->", status)
        return 0

    def run_graph(self, session_id: str, graph: str, budget: int, expect_status: str = "completed") -> int:
        """Validate, execute (acking LLM fanout if demanded), poll, diagnose; 0 only on the expected terminal status."""
        status, validation = self.api("POST", f"/api/sessions/{session_id}/validate", save=f"{graph}/validate.json")
        valid = bool(validation.get("is_valid") or validation.get("valid"))
        print("validate:", status, "is_valid=", valid)
        if status != 200 or not valid:
            for check in validation.get("checks", []):
                if not check.get("passed") and "Skipped" not in str(check.get("detail")):
                    print("  FAILED:", check.get("name"), "|", str(check.get("detail"))[:300])
            return 1

        status, launched = self.api("POST", f"/api/sessions/{session_id}/execute", save=f"{graph}/execute.json")
        if status == 428:
            # Gate 2: the LLM-fanout guard wants explicit acknowledgement that
            # high-cardinality provider calls are intended.
            detail = launched.get("detail", launched) if isinstance(launched, dict) else {}
            token = (detail.get("fanout_guard") or {}).get("ack_token")
            if token:
                status, launched = self.api(
                    "POST",
                    f"/api/sessions/{session_id}/execute",
                    save=f"{graph}/execute-acked.json",
                    json={"fanout_ack_token": token},
                )
                print("fanout acknowledged")
        print("execute:", status)
        if status != 202:
            print("  ", str(launched)[:400])
            return 1

        run_id = launched["run_id"]
        deadline = time.time() + budget
        run: dict[str, Any] = {}
        status_seen: str | None = None
        poll_failed: int | None = None
        while time.time() < deadline:
            poll_status, run = self.api("GET", f"/api/runs/{run_id}", save=f"{graph}/run.json")
            if poll_status != 200:
                # An HTTP error (expired token, unknown run, server error) is not a run status.
                poll_failed = poll_status
                break
            status_seen = run.get("status") or run.get("state")
            if status_seen not in RUNNING_STATUSES:
                break
            time.sleep(12)
        # The evidence is archived whatever the verdict.
        self.api("GET", f"/api/runs/{run_id}/diagnostics", save=f"{graph}/diagnostics.json")
        self.api("GET", f"/api/runs/{run_id}/outputs", save=f"{graph}/outputs.json")
        if poll_failed is not None:
            print(f"RUN POLL FAILED: HTTP {poll_failed} for run {run_id}")
            return 1
        if status_seen is None or status_seen in RUNNING_STATUSES:
            print(f"TIMEOUT: run {run_id} still {status_seen} after {budget} s")
            return 3
        if status_seen != expect_status:
            print(f"RUN {run_id} -> {status_seen} (expected {expect_status})")
            return 1
        print("RUN", run_id, "->", status_seen)
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--base",
        default=os.environ.get("ELSPETH_EVAL_BASE_URL"),
        help="instance base URL (default $ELSPETH_EVAL_BASE_URL; no built-in host)",
    )
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="token + response archive (kept out of the repo)")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("ensure-account")

    call = commands.add_parser("api")
    call.add_argument("method")
    call.add_argument("path")
    call.add_argument("body", nargs="?", default=None, help="path to a JSON request body, or '-' for none")
    call.add_argument("save", nargs="?", default=None, help="archive name under the state dir")
    call.add_argument("--timeout", type=int, default=240)

    reviews = commands.add_parser("resolve-reviews")
    reviews.add_argument("session_id")
    reviews.add_argument("graph", nargs="?", default="misc")

    run = commands.add_parser("run-graph")
    run.add_argument("session_id")
    run.add_argument("graph")
    run.add_argument("--budget", type=int, default=900, help="seconds to poll before giving up (exit 3)")
    run.add_argument("--expect-status", default="completed", help="the terminal run status that exits 0 (default completed)")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.base:
        print("--base or $ELSPETH_EVAL_BASE_URL is required (there is no default instance)", file=sys.stderr)
        return 64
    battery = Battery(args.base, args.state_dir)
    try:
        return run_command(battery, args)
    except Refused as exc:
        print(exc, file=sys.stderr)
        return 1


def run_command(battery: Battery, args: argparse.Namespace) -> int:
    if args.command == "ensure-account":
        return battery.ensure_account()
    if args.command == "api":
        payload = None
        if args.body and args.body != "-":
            payload = json.loads(Path(args.body).read_text())
        status, body = battery.api(args.method, args.path, save=args.save, timeout=args.timeout, json=payload)
        print(status)
        print(json.dumps(body, indent=2, default=str)[:4000])
        return 0
    if args.command == "resolve-reviews":
        return battery.resolve_reviews(args.session_id, args.graph)
    if args.command == "run-graph":
        return battery.run_graph(args.session_id, args.graph, args.budget, args.expect_status)
    raise AssertionError(f"unhandled command {args.command!r}")


if __name__ == "__main__":
    raise SystemExit(main())
