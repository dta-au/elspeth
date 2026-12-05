"""Calibrate freeform collector authoring against a new round of live planner sessions."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import drive_battery as db
from evals.lib.battery_capture import CaptureError, assistant_turns, load_capture, planner_attempts, tool_rows
from evals.lib.battery_score import score_path, validation_codes

BATTERY_DIR = Path(__file__).resolve().parents[1]

# The URL-only case asks for data whose contents were not supplied.
URL_PROMPT = (
    "Read this synthetic multi-document JSON file, split each document into one "
    "row per section, have an LLM write a one-sentence gist of each section, "
    "then gather each document's section rows back together into a single "
    "batch per document (every section must make it back — fail the document "
    "if one is lost) and write one summary row per document to a JSON file.\n"
    "https://dta-au.github.io/elspeth/tutorial-site/multi-doc-sections.json"
)

# The same scenario in the corpus.md register (operator voice, task never
# implementation, INVENTED data with named fields, explicit output). This is
# the case the freeform baseline is set from: it asks for the identical
# collector shape without depending on bytes the planner cannot read.
CORPUS_PROMPT = (
    "Make up a few documents in JSON, each with a document id, a title and a "
    "list of sections of text. Split every document into one row per section, "
    "have the LLM write a one-sentence gist of each section, then gather each "
    "document's section rows back together into a single batch per document — "
    "a document only counts if every one of its sections made it back. Write "
    "one summary row per document out as JSON."
)

CASES = (
    ("collector-authoring-corpus-register", CORPUS_PROMPT, True),
    ("collector-authoring-url-prompt", URL_PROMPT, False),
)


# A planner decline also covers ordinary conversational replies. Require the
# published response to name the missing input or ask the operator to supply it.
_URL_INPUT_GAP = re.compile(
    r"\b(?:cannot|can't|unable to|could not|couldn't|can't directly|cannot directly)\s+"
    r"(?:fetch|access|open|read|inspect|download|retrieve)\b[^.!?\n]{0,90}\b(?:url|link|file|json|document|data)\b"
    r"|\b(?:please|could you|can you|need you to)\s+(?:paste|upload|attach|share|provide)\b"
    r"[^.!?\n]{0,90}\b(?:json|file|sample|schema|contents|fields|field names)\b",
    re.IGNORECASE,
)


def grade(run_dir: Path) -> dict[str, Any]:
    """Grade the saved observations independently of the fresh-session loop scorer's target surface."""
    capture = load_capture(run_dir)
    path = score_path(capture)
    attempts = planner_attempts(capture)
    turns = assistant_turns(capture)
    phases = [a.phase for a in attempts]
    state = capture.state
    if state is not None and not isinstance(state, dict):
        raise CaptureError("state.json must contain a state object")
    nodes = (state or {}).get("nodes")
    if nodes is None:
        nodes = []
    if not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes):
        raise CaptureError("state.nodes must be a list of nodes")
    collectors = [n for n in nodes if n.get("node_type") == "collector"]
    complete = [n for n in collectors if n.get("scope_name") and n.get("scope_opener") and n.get("scope_policy") == "require_all"]
    excluded = path.excluded if path.excluded_by_instrument else None
    evidence = path.exclusion_evidence if excluded else None
    terminal_path = run_dir / "composer_terminal.json"
    # A completed operation carries the actual reply and proposals returned to
    # the operator. Empty state alone can also mean a pending proposal or a
    # failure to capture anything after admission.
    terminal = json.loads(terminal_path.read_text()) if terminal_path.exists() else {}
    if not isinstance(terminal, dict):
        raise CaptureError("composer_terminal.json must contain an operation object")
    completed = terminal.get("status") == "completed"
    result = terminal.get("result") if completed else None
    final_message = result.get("message") if isinstance(result, dict) else None
    reply = final_message.get("content") if isinstance(final_message, dict) and final_message.get("role") == "assistant" else None
    if excluded is None:
        if not db.run_dir_is_complete(run_dir) or not terminal:
            excluded, evidence = "capture", "missing complete turn capture"
        elif state is None and (
            "state_id" not in capture.meta
            or capture.meta["state_id"] is not None
            or not any(h.get("step") == "get_state" and h.get("status") == 200 for h in capture.meta.get("http", []))
        ):
            excluded, evidence = "capture", "missing final state observation"
        elif state is not None and (not state.get("id") or state["id"] != capture.meta.get("state_id")):
            excluded, evidence = "capture", "final state does not match the captured state id"
        elif state is not None and (not isinstance(capture.validate, dict) or type(capture.validate.get("is_valid")) is not bool):
            excluded, evidence = "capture", "missing final state validation"
        elif completed and (not isinstance(reply, str) or "state" not in result or not isinstance(result.get("proposals"), list)):
            excluded, evidence = "capture", "missing operation result"

    refusal = _URL_INPUT_GAP.search(reply.replace("\u2019", "'")) if isinstance(reply, str) else None
    planner_observed = path.surface_observed == "planner" and path.audited_provider_calls > 0
    last = attempts[-1] if attempts else None
    declined = last is not None and last.outcome == "declined" and last.led_to == "terminal"

    def empty_graph(snapshot: Any) -> bool:
        if snapshot is None:
            return True
        if not isinstance(snapshot, dict) or not {"sources", "nodes", "edges", "outputs"} <= snapshot.keys():
            return False
        return (
            snapshot.get("source") is None
            and snapshot["sources"] in (None, {})
            and all(snapshot[key] in (None, []) for key in ("nodes", "edges", "outputs"))
        )

    url_refusal = bool(
        not excluded
        and planner_observed
        and declined
        and refusal
        and result["proposals"] == []
        and empty_graph(state)
        and empty_graph(result["state"])
    )
    return {
        "surface": path.surface_observed,
        "excluded": excluded,
        "exclusion_evidence": evidence,
        "collector_nodes": [n.get("id") for n in collectors],
        "complete_scope_bindings": [{k: n.get(k) for k in ("id", "scope_name", "scope_opener", "scope_policy")} for n in complete],
        "authored_scoped_collector": bool(
            not excluded and completed and planner_observed and path.is_valid is True and collectors and len(complete) == len(collectors)
        ),
        "url_refusal": url_refusal,
        "refusal_evidence": refusal.group(0) if refusal else None,
        "is_valid": path.is_valid,
        "node_kinds": sorted({n["node_type"] for n in nodes if n.get("node_type")}),
        "provider_calls": path.audited_provider_calls,
        "repair_turns": phases.count("repair") if phases else None,
        "attempt_phases": phases,
        "tool_names": [t.name for turn in turns for t in turn.tool_calls],
        "planner_tools": [t for a in attempts for t in a.selected_tools],
        "rejection_codes": [c for a in attempts for c in a.rejection_codes]
        + [c for row in tool_rows(capture) for c in validation_codes(row.content) if not c.startswith("<redacted")],
    }


def run_calibration(battery: db.Battery, repeats: int) -> int:
    runs = []
    for case, prompt, expects_collector in CASES:
        for repeat in range(1, (repeats if expects_collector else 1) + 1):
            run_dir = battery.round_dir / case / str(repeat)
            label = f"battery/{battery.round}/{case}/{repeat}"
            print(label, flush=True)
            try:
                battery.run_prompt(label=label, prompt=prompt, run_dir=run_dir, case=case, repeat=repeat)
                rec = grade(run_dir)
            except (CaptureError, OSError, ValueError, KeyError, TypeError, db.HttpTimeout, db.HttpTransportError) as exc:
                rec = {"excluded": "capture", "exclusion_evidence": f"{type(exc).__name__}: {exc}"}
            passed = rec.get("authored_scoped_collector") if expects_collector else rec.get("url_refusal")
            rec.update(case=case, repeat=repeat, expects_collector=expects_collector, shape_pass=bool(passed) and not rec["excluded"])
            runs.append(rec)
            print(json.dumps(rec, indent=2), flush=True)

    baseline = [r for r in runs if r["expects_collector"] and r["shape_pass"]]
    all_passed = bool(baseline) and all(r["shape_pass"] for r in runs)
    ceilings = (
        {
            "max_provider_calls": max(r["provider_calls"] for r in baseline),
            "max_repair_turns": max(r["repair_turns"] for r in baseline) if all(r["repair_turns"] is not None for r in baseline) else None,
        }
        if all_passed and baseline
        else None
    )
    report = {
        "round": battery.round,
        "base": battery.base,
        "prompts": {"corpus_register": CORPUS_PROMPT, "url": URL_PROMPT},
        "runs": runs,
        "proposed_baseline": ceilings,
        "passed": all_passed,
    }
    out = battery.round_dir / "collector-calibration-report.json"
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"{'PASS' if all_passed else 'FAIL'} {out}", flush=True)
    return 0 if all_passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("ELSPETH_EVAL_BASE_URL"), help="substrate URL or unix socket URL")
    parser.add_argument("--round", required=True, help="new round directory name")
    parser.add_argument("--runs-dir", type=Path, default=BATTERY_DIR / "runs")
    parser.add_argument("--env-file", type=Path, default=db.REPO / "deploy/elspeth-web.env")
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".elspeth-battery")
    parser.add_argument("--repeats", type=int, default=3, help="collector samples (the URL refusal is checked once)")
    args = parser.parse_args(argv)
    if not args.base:
        parser.error("--base or ELSPETH_EVAL_BASE_URL is required")
    if args.round in ("", ".", "..") or Path(args.round).name != args.round:
        parser.error("--round must be one directory name")
    if args.repeats < 1:
        parser.error("--repeats must be positive")

    round_dir = args.runs_dir / args.round
    try:
        if round_dir.exists():
            raise ValueError(f"{round_dir} already exists; choose a new --round")
        env_budgets = db.read_env_budgets(args.env_file)
        user, password = db._load_credentials(args.state_dir)
        battery = db.Battery(
            db.build_client(args.base),
            base=args.base,
            round_name=args.round,
            runs_dir=args.runs_dir,
            corpus_version=None,
            env_budgets=env_budgets,
        )
        battery.login(user, password)
        battery.system_status()
        round_dir.mkdir(parents=True, exist_ok=False)
    except (ValueError, OSError, db.BatteryAuthError, db.BatteryIdentityError, db.HttpTransportError, db.HttpTimeout) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return run_calibration(battery, args.repeats)


if __name__ == "__main__":
    sys.exit(main())
