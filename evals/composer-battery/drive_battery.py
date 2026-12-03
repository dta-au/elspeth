"""Run the live planner tripwires or clean up sessions from a captured battery round."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from evals.lib.battery_capture import Instrument  # noqa: E402
from evals.lib.battery_score import path_from_disk  # noqa: E402

CLIENT_TIMEOUT_S = 620.0
PAGE = 500
SESSION_PAGE = 200  # GET /api/sessions caps limit at 200 and defaults to 50 (web/sessions.py list_sessions)
MAX_PAGES = 40
MAX_REVIEW_ROUNDS = 5
SETTLE_POLLS = 12
SETTLE_INTERVAL_S = 5.0
PINNED_PREFERENCES = {
    "trust_mode": "auto_commit",
    "density_default": "high",
}  # the product defaults (sessions/models.py), pinned per session for comparability


# ── HTTP seam ──────────────────────────────────────────────────────────────


@dataclass
class HttpResponse:
    status_code: int
    body: Any
    text: str = ""


class HttpTimeout(Exception):
    pass


class HttpTransportError(Exception):
    """Connection-level failure during a capture or session cleanup."""


class HttpClient(Protocol):
    def request(
        self, method: str, path: str, *, json: Any = None, params: Mapping[str, Any] | None = None, timeout: float | None = None
    ) -> HttpResponse: ...
    def set_token(self, token: str) -> None: ...


class RequestsClient:
    def __init__(self, base: str) -> None:
        import requests

        self._requests = requests
        self._base = base.rstrip("/")
        self._s = requests.Session()

    def set_token(self, token: str) -> None:
        self._s.headers["Authorization"] = f"Bearer {token}"

    def request(
        self, method: str, path: str, *, json: Any = None, params: Mapping[str, Any] | None = None, timeout: float | None = None
    ) -> HttpResponse:
        try:
            r = self._s.request(method, self._base + path, json=json, params=dict(params or {}), timeout=timeout or 60.0)
        except self._requests.Timeout as exc:
            raise HttpTimeout(str(exc)) from exc
        except self._requests.RequestException as exc:
            raise HttpTransportError(f"{type(exc).__name__}: {exc}") from exc
        try:
            body = r.json() if r.content else None
        except ValueError:
            body = None
        return HttpResponse(r.status_code, body, r.text)


class UnixSocketClient:
    """Address uvicorn over its Unix socket and record that substrate in capture metadata."""

    def __init__(self, base: str) -> None:
        import httpx

        self._httpx = httpx
        self._socket_path = unix_socket_path(base)
        if not Path(self._socket_path).is_socket():
            raise ValueError(f"{base}: {self._socket_path} is not a unix socket — refusing to fire against nothing")
        self._c = httpx.Client(
            transport=httpx.HTTPTransport(uds=self._socket_path),
            base_url="http://localhost",
            # requests follows redirects by default and httpx does not; keep the seam's
            # two implementations behaving identically.
            follow_redirects=True,
        )

    def set_token(self, token: str) -> None:
        self._c.headers["Authorization"] = f"Bearer {token}"

    def request(
        self, method: str, path: str, *, json: Any = None, params: Mapping[str, Any] | None = None, timeout: float | None = None
    ) -> HttpResponse:
        try:
            r = self._c.request(method, path, json=json, params=dict(params or {}), timeout=timeout or 60.0)
        except self._httpx.TimeoutException as exc:
            raise HttpTimeout(str(exc)) from exc
        except self._httpx.HTTPError as exc:
            raise HttpTransportError(f"{type(exc).__name__}: {exc}") from exc
        try:
            body = r.json() if r.content else None
        except ValueError:
            body = None
        return HttpResponse(r.status_code, body, r.text)


def unix_socket_path(base: str) -> str:
    """Extract the socket path from a ``unix://`` base URL, or reject the base."""
    parts = urlsplit(base)
    if parts.scheme != "unix":
        raise ValueError(f"{base}: not a unix:// base URL")
    if parts.netloc:
        raise ValueError(f"{base}: expected unix:///absolute/path (three slashes), got a host component")
    if not parts.path.startswith("/"):
        raise ValueError(f"{base}: socket path must be absolute")
    return parts.path


def build_client(base: str) -> HttpClient:
    """Select the transport the ``--base`` URL names."""
    return UnixSocketClient(base) if base.startswith("unix://") else RequestsClient(base)


class BatteryAuthError(RuntimeError):
    pass


class BatteryIdentityError(RuntimeError):
    pass


def read_env_budgets(env_file: Path) -> dict[str, Any]:
    values: dict[str, str] = {}
    for line in Path(env_file).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    out: dict[str, Any] = {}
    for key, name, cast in (
        ("advisor_model", "ELSPETH_WEB__COMPOSER_ADVISOR_MODEL", str),
        ("composition_turns", "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS", int),
        ("discovery_turns", "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS", int),
    ):
        if name not in values:
            raise ValueError(f"{env_file}: missing {name} — binding identity would be incomplete")
        out[key] = cast(values[name])
    out["_env_file_sha256"] = hashlib.sha256(
        Path(env_file).read_bytes()
    ).hexdigest()  # recorded identity: operator-asserted budgets are at least visible as a delta
    return out


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _local_skill_hash() -> str | None:
    """SHA-256 of the checkout's pipeline_composer.md — the same function the server uses for its audit rows."""
    try:
        from elspeth.web.composer.skills import load_skill_with_hash

        return load_skill_with_hash("pipeline_composer")[1]
    except Exception:  # recorded, not binding; absence is honest
        return None


def _write_operation_capture(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(path.name + "." + str(uuid4()) + ".tmp")
    temporary.write_text(json.dumps(value, indent=2))
    temporary.replace(path)


def run_dir_is_complete(run_dir: Path) -> bool:
    if (run_dir / "composer_request.json").exists() and not (run_dir / "composer_terminal.json").exists():
        return False
    for name in ("messages.json", "meta.json", "reviews.json"):
        p = run_dir / name
        if not p.exists():
            return False
        try:
            json.loads(p.read_text())
        except ValueError:
            return False
    return True


# ── the driver ─────────────────────────────────────────────────────────────


class Battery:
    def __init__(
        self,
        client: HttpClient,
        *,
        base: str,
        round_name: str,
        runs_dir: Path,
        corpus_version: int | None,
        env_budgets: Mapping[str, Any],
        resume: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.base = base
        self.round = round_name
        self.round_dir = Path(runs_dir) / round_name
        self.corpus_version = corpus_version
        self.env = dict(env_budgets)
        self.resume = resume
        self._sleep = sleep
        self._clock = clock
        self._status: dict[str, Any] | None = None
        self.env_file_sha256: str | None = self.env.get("_env_file_sha256")
        self.local_skill_hash: str | None = _local_skill_hash()

    # -- auth / identity --
    def login(self, username: str, password: str) -> None:
        r = self.client.request("POST", "/api/auth/login", json={"username": username, "password": password}, timeout=30)
        token = (r.body or {}).get("access_token") if isinstance(r.body, dict) else None
        if r.status_code != 200 or not token:
            raise BatteryAuthError(f"login failed (HTTP {r.status_code}); refusing to continue — never register from the battery")
        self.client.set_token(token)

    def system_status(self) -> dict[str, Any]:
        if self._status is None:
            r = self.client.request("GET", "/api/system/status", timeout=30)
            if r.status_code != 200 or not isinstance(r.body, dict):
                raise BatteryIdentityError(
                    f"/api/system/status returned {r.status_code}; binding identity would be incomplete — refusing to fire"
                )
            for key in ("composer_model", "composer_timeout_seconds"):
                if r.body.get(key) in (None, ""):
                    raise BatteryIdentityError(
                        f"/api/system/status carries no {key}; binding identity would be incomplete — refusing to fire"
                    )
            self._status = r.body
        return self._status

    def _prime_status(self) -> None:
        """Use server identity when available to direct capture callers."""
        if self._status is None:
            with contextlib.suppress(Exception):
                self.system_status()

    def _planner_binding(self) -> dict[str, Any]:
        status = self._status or {}
        return {
            "substrate": self.base,
            "composer_model": status.get("composer_model"),
            "composer_timeout_seconds": status.get("composer_timeout_seconds"),
            "advisor_model": self.env["advisor_model"],
            "budgets": {"composition_turns": self.env["composition_turns"], "discovery_turns": self.env["discovery_turns"]},
        }

    def check_planner_binding(self, path: Path, retained: object) -> None:
        self.system_status()
        expected = self._planner_binding()
        if not isinstance(retained, dict) or any(retained.get(key) != value for key, value in expected.items()):
            raise BatteryIdentityError(f"{path}: stored planner configuration differs or is incomplete; choose a new --round")

    # -- one run --
    def run_prompt(self, *, label: str, prompt: str, run_dir: Path, case: str, repeat: int, capture_proposals: bool = False) -> str | None:
        self._prime_status()
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        http: list[dict[str, Any]] = []
        instrument = {
            "truncated": False,
            "read_integrity": None,
            "http_unrecovered": None,
            "auth_failed": False,
            "review_rounds_exhausted": False,
        }
        terminal: dict[str, Any] = {"budget_exhausted": None, "reason": None, "source": "none"}

        def step(name: str, method: str, path: str, **kw: Any) -> HttpResponse | None:
            t0 = self._clock()
            try:
                r = self.client.request(method, path, **kw)
            except HttpTimeout:
                http.append({"step": name, "status": None, "elapsed_ms": int((self._clock() - t0) * 1000), "detail": "client timeout"})
                return None
            except HttpTransportError as exc:
                http.append({"step": name, "status": None, "elapsed_ms": int((self._clock() - t0) * 1000), "detail": f"transport: {exc}"})
                instrument["http_unrecovered"] = instrument["http_unrecovered"] or f"{name}: transport error ({exc})"
                return None
            http.append({"step": name, "status": r.status_code, "elapsed_ms": int((self._clock() - t0) * 1000), "detail": None})
            if r.status_code == 429:
                instrument["http_unrecovered"] = instrument["http_unrecovered"] or f"429 rate limited at {name}"
            return r

        # An interrupted submitted action resumes its original session and body.
        request_capture = run_dir / "composer_request.json"
        retained = json.loads(request_capture.read_text()) if request_capture.exists() else None
        if retained is not None and not self.resume:
            raise ValueError("Retained Composer action requires an explicit resume")
        if retained is not None and (retained["base"] != self.base or retained["request"]["content"] != prompt):
            raise ValueError("Retained Composer action differs from this substrate or prompt")
        if retained is not None:
            self.check_planner_binding(request_capture, retained.get("binding"))
        # 1. session: the local carrier avoids fabricating a second HTTP creation.
        r = (
            HttpResponse(201, {"id": retained["session_id"]})
            if retained is not None
            else step("create_session", "POST", "/api/sessions", json={}, timeout=30)
        )
        if r is None or r.status_code != 201:
            instrument["http_unrecovered"] = f"POST /api/sessions {r.status_code if r else 'timeout'}"
            (run_dir / "reviews.json").write_text("[]")
            self._write_meta(
                run_dir,
                case=case,
                repeat=repeat,
                label=label,
                prompt=prompt,
                session_id=None,
                state_id=None,
                http=http,
                terminal=terminal,
                instrument=instrument,
                messages=[],
            )
            (run_dir / "messages.json").write_text("[]")
            return path_from_disk(run_dir).excluded
        sid = str(r.body["id"])
        # 2. title BEFORE any message — suppresses the unaudited auto-title provider call
        tr = step("patch_title", "PATCH", f"/api/sessions/{sid}", json={"title": label}, timeout=30)
        if tr is None or tr.status_code != 200:
            instrument["http_unrecovered"] = instrument["http_unrecovered"] or f"PATCH title {tr.status_code if tr else 'timeout'}"
        step("patch_preferences", "PATCH", f"/api/sessions/{sid}/composer/preferences", json=dict(PINNED_PREFERENCES), timeout=30)
        pr_ = step("get_preferences", "GET", f"/api/sessions/{sid}/composer/preferences", timeout=30)
        preferences: dict[str, Any] | None = None
        if pr_ is not None and pr_.status_code == 200 and isinstance(pr_.body, dict):
            preferences = {k: pr_.body.get(k) for k in PINNED_PREFERENCES}
        if preferences != dict(PINNED_PREFERENCES):
            instrument["http_unrecovered"] = instrument["http_unrecovered"] or f"preferences not pinned: read back {preferences!r}"
        # 3. Bind one action to the actual current head and retain that exact body.
        operation_id = retained["request"]["operation_id"] if retained is not None else str(uuid4())
        head = (
            HttpResponse(200, {"id": retained["request"]["state_id"]})
            if retained is not None
            else step("get_composition_head", "GET", f"/api/sessions/{sid}/state", timeout=30)
        )
        if head is None or head.status_code != 200:
            instrument["http_unrecovered"] = instrument["http_unrecovered"] or (
                "get_composition_head timeout" if head is None else f"get_composition_head {head.status_code}"
            )
            r = head
        else:
            request_body = (
                retained["request"]
                if retained is not None
                else {"content": prompt, "operation_id": operation_id, "state_id": head.body["id"] if head.body is not None else None}
            )
            if retained is None:
                _write_operation_capture(
                    request_capture, {"base": self.base, "session_id": sid, "request": request_body, "binding": self._planner_binding()}
                )
            operation_path = f"/api/sessions/{sid}/operations/{operation_id}"
            r = (
                None
                if retained is not None
                else step("post_message", "POST", f"/api/sessions/{sid}/messages", json=request_body, timeout=30)
            )
            if r is not None and r.status_code == 200:
                instrument["http_unrecovered"] = "Composer operation admission unexpectedly returned synchronous HTTP 200"
                r = HttpResponse(502, {"detail": "Composer operation admission did not return 202"}, "")
            if r is not None and 400 <= r.status_code < 500:
                _write_operation_capture(run_dir / "composer_terminal.json", {"admission_status": r.status_code, "body": r.body})
            ambiguous = r is None
            if ambiguous or r.status_code == 202:
                observation_deadline = self._clock() + CLIENT_TIMEOUT_S
                while self._clock() < observation_deadline:
                    observed = step("composer_operation", "GET", operation_path, timeout=30)
                    if observed is None:
                        self._sleep(1)
                        continue
                    if ambiguous and observed.status_code == 404 and observed.body == {"detail": "Operation not found"}:
                        replay = step("replay_message", "POST", f"/api/sessions/{sid}/messages", json=request_body, timeout=30)
                        if replay is not None and replay.status_code == 202:
                            ambiguous = False
                        self._sleep(1)
                        continue
                    if observed.status_code != 200:
                        r = observed
                        break
                    if observed.body["status"] == "completed":
                        _write_operation_capture(run_dir / "composer_terminal.json", observed.body)
                        result_body = observed.body["result"]
                        http[-1]["terminal_status"] = 200
                        r = HttpResponse(200, result_body, json.dumps(result_body))
                        break
                    if observed.body["status"] == "failed":
                        _write_operation_capture(run_dir / "composer_terminal.json", observed.body)
                        operation_error = observed.body["error"]
                        http[-1]["terminal_status"] = operation_error["http_status"]
                        r = HttpResponse(operation_error["http_status"], operation_error["body"], json.dumps(operation_error["body"]))
                        break
                    observation_deadline = min(observation_deadline, self._clock() + observed.body["deadline_remaining_ms"] / 1000 + 30)
                    self._sleep(observed.body["poll_after_ms"] / 1000)
                else:
                    step("cancel_composer_operation", "POST", f"{operation_path}/cancel", timeout=30)
                    r = None
        if r is None:
            # Progress and stable message counts cannot substitute for a durable terminal.
            terminal = {"budget_exhausted": None, "reason": None, "source": "none"}
            instrument["http_unrecovered"] = instrument["http_unrecovered"] or "composer operation terminal unresolved"
        elif r.status_code != 200:
            detail = r.body.get("detail") if isinstance(r.body, dict) else None
            http[-1]["detail"] = detail
            if r.status_code == 422 and isinstance(detail, dict):
                # `reason` is the compose loop's ComposerProgressReason; a PLANNER 422 (`policy_blocked`)
                # carries no `reason` and names its outcome in `planner_code` instead. Reading only the
                # former records a terminal whose `source` is set and whose content is empty — which reads
                # downstream as "terminal captured" while carrying nothing.
                terminal = {
                    "budget_exhausted": detail.get("budget_exhausted"),
                    "reason": detail.get("reason") or detail.get("planner_code"),
                    "source": "422_detail",
                }
            if r.status_code in (401, 403):
                instrument["auth_failed"] = True
            # A PLANNER terminal arrives as a 5xx, not only as a 422: `_handle_planner_failure` answers
            # MALFORMED_RESPONSE and its siblings with 502 carrying a structured `composer_planner_failure`
            # envelope. The planner reached a verdict and said why, so that is a PRODUCT outcome — the run is
            # observed and belongs in the denominator. Reading the status alone filed one completed planner
            # terminal alongside three edge-truncated runs as a planner regression (elspeth-ad5628ecda).
            planner_code = detail.get("planner_code") if isinstance(detail, dict) else None
            # Gated on 5xx so this cannot shadow the 422 branch above: `policy_blocked` is a 422 that ALSO
            # carries a planner envelope, and its `422_detail` terminal is the more specific classification.
            if (
                r.status_code >= 500
                and isinstance(detail, dict)
                and detail.get("error_type") == "composer_planner_failure"
                and planner_code
            ):
                terminal = {"budget_exhausted": None, "reason": str(planner_code), "source": "planner_5xx"}
            elif r.status_code >= 500:
                # Any OTHER 5xx has no verdict attached: the substrate faulted before it could produce one.
                # Exclude as an instrument error and let it feed the abort rule rather than scoring a dead
                # substrate as 95 product findings.
                instrument["http_unrecovered"] = instrument["http_unrecovered"] or f"post_message {r.status_code}"
            self._settle(sid, step)
        # 4. reviews
        reviews: list[dict[str, Any]] = []
        exhausted = True
        for rnd in range(1, MAX_REVIEW_ROUNDS + 1):
            lr = step("list_reviews", "GET", f"/api/sessions/{sid}/interpretations", params={"status": "pending"}, timeout=30)
            if lr is None or lr.status_code != 200 or not isinstance(lr.body, dict):
                instrument["http_unrecovered"] = instrument["http_unrecovered"] or f"list_reviews {lr.status_code if lr else 'timeout'}"
                exhausted = False
                break
            events = lr.body.get("events", [])
            if not events:
                exhausted = False
                break
            for ev in events:
                reviews.append({"round": rnd, "event": ev})
                body: dict[str, Any] = {"choice": "accepted_as_drafted"}
                if ev.get("kind") == "llm_prompt_template":
                    # A prompt card approves the stored snapshot it showed, named by its anchor.
                    pr = step("get_review_prompt", "GET", f"/api/sessions/{sid}/interpretations/{ev['id']}/prompt", timeout=30)
                    if pr is None or pr.status_code != 200 or not isinstance(pr.body, dict):
                        instrument["http_unrecovered"] = instrument["http_unrecovered"] or (
                            f"get_review_prompt {pr.status_code if pr else 'timeout'}"
                        )
                        continue
                    body["reviewed_anchor"] = pr.body["anchor"]
                step(
                    "resolve_review",
                    "POST",
                    f"/api/sessions/{sid}/interpretations/{ev['id']}/resolve",
                    json=body,
                    timeout=60,
                )
        instrument["review_rounds_exhausted"] = exhausted
        (run_dir / "reviews.json").write_text(json.dumps(reviews, indent=2))
        # 5. state + validate (pinned to state_id)
        state_id: str | None = None
        sr = step("get_state", "GET", f"/api/sessions/{sid}/state", timeout=30)
        if sr is None or sr.status_code != 200:
            # "no state yet" is 200 + a null body (composer/state.py get_current_state); only a non-200 — or a
            # client timeout, which ``step`` returns as None WITHOUT flagging (it only flags a transport
            # error) — is a fault. Without this the missing state.json would score as an empty final state, a
            # PRODUCT finding for a server outage; and a timeout also skips the validate call entirely
            # (state_id stays None), so the validate-side flag below cannot rescue it.
            instrument["http_unrecovered"] = instrument["http_unrecovered"] or f"get_state {sr.status_code if sr else 'timeout'}"
        if sr is not None and sr.status_code == 200 and isinstance(sr.body, dict):
            (run_dir / "state.json").write_text(json.dumps(sr.body, indent=2))
            state_id = str(sr.body.get("id"))
            vr = step("validate", "POST", f"/api/sessions/{sid}/validate", params={"state_id": state_id}, timeout=120)
            if vr is not None and vr.status_code == 200:
                (run_dir / "validate.json").write_text(json.dumps(vr.body, indent=2))
            else:
                # same reasoning: no validate.json reads as `not is_valid`, which is a product verdict the
                # capture never actually obtained.
                instrument["http_unrecovered"] = instrument["http_unrecovered"] or f"validate {vr.status_code if vr else 'timeout'}"
        # 6. paginated thread capture
        messages: list[dict[str, Any]] = []
        last_full = False
        for k in range(MAX_PAGES):
            params = {
                "include_tool_rows": "true",
                "include_llm_audit": "true",
                "include_raw_content": "true",
                "limit": PAGE,
                "offset": k * PAGE,
            }
            pr = step("get_messages", "GET", f"/api/sessions/{sid}/messages", params=params, timeout=120)
            if pr is None or pr.status_code != 200 or not isinstance(pr.body, list):
                status = pr.status_code if pr is not None else "timeout"
                if pr is not None and isinstance(pr.body, dict) and pr.body.get("error_type") == "audit_integrity_error":
                    instrument["read_integrity"] = str(pr.body.get("detail"))
                instrument["http_unrecovered"] = f"GET /messages {status} at offset {k * PAGE}"
                break
            messages.extend(pr.body)
            last_full = len(pr.body) == PAGE
            if not last_full:
                break
        else:
            last_full = True  # MAX_PAGES exhausted with full pages
        instrument["truncated"] = last_full
        (run_dir / "messages.json").write_text(json.dumps(messages, indent=2))
        # 7. The planner tripwires also inspect pending proposals.
        if capture_proposals:
            p1 = step("get_proposals", "GET", f"/api/sessions/{sid}/proposals", timeout=30)
            p2 = step("get_proposal_events", "GET", f"/api/sessions/{sid}/proposal-events", timeout=30)
            (run_dir / "proposals.json").write_text(
                json.dumps(
                    {
                        "proposals": p1.body if p1 and p1.status_code == 200 else None,
                        "events": p2.body if p2 and p2.status_code == 200 else None,
                    },
                    indent=2,
                )
            )
        # 8. meta
        self._write_meta(
            run_dir,
            case=case,
            repeat=repeat,
            label=label,
            prompt=prompt,
            session_id=sid,
            state_id=state_id,
            http=http,
            terminal=terminal,
            instrument=instrument,
            messages=messages,
            preferences=preferences,
            reviews=reviews,
        )
        return path_from_disk(run_dir).excluded

    def _settle(self, sid: str, step: Callable[..., HttpResponse | None]) -> None:
        """After a non-200 compose response server writes may still be in flight; wait for the audit-row count to hold
        across two reads. Record transport failures alongside the other capture steps."""
        prev = -1
        for _ in range(SETTLE_POLLS):
            r = step("settle", "GET", f"/api/sessions/{sid}/messages", params={"include_llm_audit": "true", "limit": PAGE}, timeout=60)
            n = len(r.body) if r is not None and isinstance(r.body, list) else -2
            if n == prev:
                return
            prev = n
            self._sleep(SETTLE_INTERVAL_S)

    def _identity(self, messages: list[dict[str, Any]], reviews: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Use the cached status so writing metadata works during a status outage."""
        st = self._status or {}
        review_hash = next(
            (
                rv["event"].get("composer_skill_hash")
                for rv in (reviews or [])
                if isinstance(rv.get("event"), dict) and rv["event"].get("composer_skill_hash")
            ),
            None,
        )
        first_call = None
        first_tool = None
        for m in messages:
            if m.get("role") != "audit":
                continue
            for env in m.get("tool_calls") or []:
                if isinstance(env, dict) and env.get("_kind") == "llm_call_audit":
                    c = env.get("call") or {}
                    first_call = first_call or c
                    if c.get("tools_spec_hash") and c.get("status") == "success" and first_tool is None:
                        first_tool = c
        ft = first_tool or {}
        return {
            "binding": {
                **self._planner_binding(),
                "model_returned": ft.get("model_returned"),
                "tools_spec_hash": ft.get("tools_spec_hash"),
                "temperature": ft.get("temperature"),
                "seed": ft.get("seed"),
            },
            "recorded": {
                "composer_skill_hash": review_hash,
                "composer_skill_hash_source": "review_payload" if review_hash else "null",
                "local_skill_file_sha256": self.local_skill_hash,
                "env_file_sha256": self.env_file_sha256,
                "first_call_messages_hash": (first_call or {}).get("messages_hash"),
                # no server_version: /api/system/status carries no version key, so recording one only ever
                # rendered a null. frontend_build is the real build fingerprint the endpoint does return.
                "frontend_build": st.get("frontend_build"),
            },
        }

    def _write_meta(
        self,
        run_dir: Path,
        *,
        case: str,
        repeat: int,
        label: str,
        prompt: str,
        session_id: str | None,
        state_id: str | None,
        http: list[dict[str, Any]],
        terminal: dict[str, Any],
        instrument: dict[str, Any],
        messages: list[dict[str, Any]],
        preferences: dict[str, Any] | None = None,
        reviews: list[dict[str, Any]] | None = None,
    ) -> None:
        meta = {
            "round": self.round,
            "case": case,
            "repeat": repeat,
            "corpus_version": self.corpus_version,
            "prompt_sha256": _sha(prompt),
            "session_id": session_id,
            "state_id": state_id,
            "label": label,
            "preferences": preferences,
            "http": http,
            "server_terminal": terminal,
            "instrument": Instrument(**instrument).to_dict(),
            "identity": self._identity(messages, reviews),
        }
        (run_dir / "meta.json").write_text(json.dumps(meta, indent=2))

    def resume_skip(self, run_dir: Path) -> bool:
        """Preserve complete tripwire captures when resuming."""
        return self.resume and run_dir_is_complete(run_dir)

    def _safe_request(self, method: str, path: str, **kw: Any) -> HttpResponse | None:
        """The step/error seam without a run to attach to: a timeout or transport failure is None, never a raise."""
        try:
            return self.client.request(method, path, **kw)
        except (HttpTimeout, HttpTransportError):
            return None

    def cleanup(self) -> list[str]:
        """Delete this round's sessions whose capture is complete — corpus runs (``<case>/<n>``) AND the
        tripwire/probe runs (``_tripwire/<fixture>/1``, ``_probe/<fixture>/<arm>``), which carry three path
        segments after the prefix. Paginates: the route defaults to 50 and caps at 200, so an unpaginated read
        left most of a 95-run round's sessions behind."""
        # Phase 1: read the whole listing BEFORE deleting anything. Deleting mid-pagination shrinks the table
        # the server's OFFSET applies to, so the rows that were at absolute 200..200+n slide down into the
        # page already consumed and are never seen — the same silent under-deletion I5 was filed for.
        rows: list[Mapping[str, Any]] = []
        offset = 0
        for _ in range(MAX_PAGES):
            r = self._safe_request("GET", "/api/sessions", params={"limit": SESSION_PAGE, "offset": offset}, timeout=60)
            if r is None or r.status_code != 200 or not isinstance(r.body, list):
                break  # a non-200 body is a dict: iterating it would yield strings, not sessions
            rows.extend(s for s in r.body if isinstance(s, Mapping) and s.get("id"))
            if len(r.body) < SESSION_PAGE:
                break
            offset += SESSION_PAGE
        # Phase 2: delete this round's complete captures.
        deleted: list[str] = []
        prefix = f"battery/{self.round}/"
        for s in rows:
            title = str(s.get("title") or "")
            if not title.startswith(prefix):
                continue
            rest = title[len(prefix) :].split("/")
            if len(rest) not in (2, 3) or any(part in ("", ".", "..") for part in rest):
                continue  # a title is server-supplied text: never let it address a directory of its choosing
            if not run_dir_is_complete(self.round_dir.joinpath(*rest)):
                continue
            d = self._safe_request("DELETE", f"/api/sessions/{s['id']}", timeout=30)
            if d is not None and d.status_code in (200, 204):
                deleted.append(str(s["id"]))
        return deleted


# ── CLI ────────────────────────────────────────────────────────────────────


def _load_credentials(state_dir: Path) -> tuple[str, str]:
    """Read operator credentials and report file configuration problems as ValueError."""
    p = state_dir / "credentials.json"
    if p.exists():
        if p.stat().st_mode & 0o077:
            raise ValueError(f"{p}: must be mode 600")
        try:
            doc = json.loads(p.read_text())
            return str(doc["username"]), str(doc["password"])
        except (json.JSONDecodeError, KeyError) as exc:
            raise ValueError(f"{p}: {exc}") from exc
    user = os.environ.get("ELSPETH_EVAL_USER", "battery_local")  # sibling-harness names (evals/lib/common.sh)
    pw = os.environ.get("ELSPETH_EVAL_PASS") or getpass.getpass(f"password for {user}: ")
    return user, pw


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = ap.add_mutually_exclusive_group(required=True)
    modes.add_argument("--tripwire", action="store_true", help="capture and score the three planner tripwires")
    modes.add_argument("--cleanup-only", action="store_true", help="delete this round's sessions with complete captures")
    ap.add_argument("--round", required=True)
    ap.add_argument(
        "--base",
        default=os.environ.get("ELSPETH_EVAL_BASE_URL"),
        help="substrate URL or unix:///absolute/socket/path (default $ELSPETH_EVAL_BASE_URL)",
    )
    ap.add_argument("--resume", action="store_true", help="skip complete captures when running the tripwires")
    ap.add_argument("--env-file", default=str(REPO / "deploy/elspeth-web.env"))
    ap.add_argument("--state-dir", default=str(Path.home() / ".elspeth-battery"))
    ap.add_argument("--runs-dir", default=str(REPO / "evals/composer-battery/runs"))
    ns = ap.parse_args(argv)

    if ns.resume and not ns.tripwire:
        ap.error("--resume requires --tripwire")
    if ns.round in ("", ".", "..") or Path(ns.round).name != ns.round:
        ap.error("--round must be one directory name")
    if not ns.base:
        print("config: --base or $ELSPETH_EVAL_BASE_URL is required (there is no default substrate)", file=sys.stderr)
        return 64
    retained_bindings: dict[Path, dict[str, Any]] = {}
    try:
        if ns.tripwire:
            from planner_probe import check_tripwire_directory

            retained_bindings = check_tripwire_directory(Path(ns.runs_dir) / ns.round / "_tripwire", base=ns.base, resume=ns.resume)
        user, pw = _load_credentials(Path(ns.state_dir))
        env_budgets = read_env_budgets(Path(ns.env_file)) if ns.tripwire else {}
    except (OSError, ValueError) as exc:
        print(f"config: {exc}", file=sys.stderr)
        return 64
    battery = Battery(
        build_client(ns.base),
        base=ns.base,
        round_name=ns.round,
        runs_dir=Path(ns.runs_dir),
        corpus_version=None,  # standalone tripwires use the parity fixtures
        env_budgets=env_budgets,
        resume=ns.resume,
    )
    try:
        battery.login(user, pw)
        if ns.cleanup_only:
            print(f"cleanup deleted {len(battery.cleanup())} sessions", file=sys.stderr)
            return 0
        status = battery.system_status()
        for path, binding in retained_bindings.items():
            battery.check_planner_binding(path, binding)
    except BatteryAuthError as exc:
        print(f"auth: {exc}", file=sys.stderr)
        return 70
    except BatteryIdentityError as exc:
        print(f"identity: {exc}", file=sys.stderr)
        return 64
    print(json.dumps({k: status.get(k) for k in ("composer_model", "composer_timeout_seconds", "frontend_build")}), file=sys.stderr)
    from planner_probe import run_tripwire

    try:
        table = run_tripwire(battery)
    except FileExistsError as exc:
        print(f"config: tripwire directory already exists: {exc.filename}", file=sys.stderr)
        return 64
    print(json.dumps(table, indent=2))
    return 0 if all(row["pass"] for row in table) else 1


if __name__ == "__main__":
    raise SystemExit(main())
