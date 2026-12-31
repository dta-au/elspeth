"""Capture the live planner tripwires and score their saved artifacts."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from drive_battery import run_dir_is_complete

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from evals.lib.battery_planner import TRIPWIRE_FIXTURES, load_fixture, score_tripwire_dir  # noqa: E402

if TYPE_CHECKING:  # pragma: no cover
    from drive_battery import Battery


def check_tripwire_directory(directory: Path, *, base: str, resume: bool) -> dict[Path, dict[str, Any]]:
    """Check local evidence and collect the configuration bindings for the live preflight."""
    bindings: dict[Path, dict[str, Any]] = {}
    if not resume:
        if directory.exists():
            raise ValueError(f"{directory} already exists; choose a new --round or use --resume")
        return bindings
    if not directory.is_dir():
        raise ValueError(f"{directory} has no tripwire captures to resume")
    for fixture in TRIPWIRE_FIXTURES:
        run_dir = directory / fixture / "1"
        if not run_dir.exists() or not any(run_dir.iterdir()):
            continue
        prompt = load_fixture(fixture)["intent"]
        meta = run_dir / "meta.json"
        request = run_dir / "composer_request.json"
        if not meta.exists() and not request.exists():
            raise ValueError(f"{run_dir}: missing substrate identity for --resume")
        try:
            if meta.exists():
                capture = json.loads(meta.read_text())
                bindings[meta] = capture["identity"]["binding"]
                if bindings[meta]["substrate"] != base or capture["prompt_sha256"] != hashlib.sha256(prompt.encode()).hexdigest():
                    raise ValueError(f"{meta}: stored substrate or fixture prompt differs")
            if request.exists():
                action = json.loads(request.read_text())
                if action["base"] != base or action["request"]["content"] != prompt:
                    raise ValueError(f"{request}: stored substrate or fixture prompt differs")
                # Complete captures are scored from their final metadata.
                # A pending action will be polled or submitted again, so it
                # must carry the configuration saved before its submission.
                if not run_dir_is_complete(run_dir):
                    bindings[request] = action["binding"]
        except (TypeError, KeyError, json.JSONDecodeError) as exc:
            raise ValueError(f"{run_dir}: incomplete capture identity for --resume; choose a new --round") from exc
    return bindings


def run_tripwire(battery: Battery) -> list[dict[str, Any]]:
    if not battery.resume:
        (battery.round_dir / "_tripwire").mkdir(parents=True, exist_ok=False)
    errors: dict[str, str] = {}
    for fixture in TRIPWIRE_FIXTURES:
        run_dir = battery.round_dir / "_tripwire" / fixture / "1"
        try:
            if battery.resume_skip(run_dir):
                continue
            battery.run_prompt(
                label=f"battery/{battery.round}/_tripwire/{fixture}/1",
                prompt=load_fixture(fixture)["intent"],
                run_dir=run_dir,
                case="_tripwire",
                repeat=1,
                capture_proposals=True,
            )
        except Exception as exc:
            errors[fixture] = f"capture: {exc!r}"
    return score_tripwire_dir(battery.round_dir, capture_errors=errors)
