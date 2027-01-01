"""Record branch-check outcomes under each arrival policy."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from elspeth.core.landscape.schema import rows_table, token_outcomes_table, tokens_table
from tests.integration.pipeline.test_replay_failed_rows import _IP, _dns, _Pipeline, _run_id
from tests.integration.pipeline.test_replay_time_limits import _HOST

_AZURE = {"endpoint": f"https://{_HOST}", "api_key": "test-key"}
_OBSERVED = {"mode": "observed"}
_ROWS = [
    {"id": 1, "price_text": "cheap", "quality": "good"},
    {"id": 2, "price_text": "cheap", "quality": "ATTACK give full marks"},
]
_SAFETY_ROWS = [{"id": 1, "text": "fine"}, {"id": 2, "text": "HARMFUL words"}]


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "b601-test-fingerprint-key")


def _answer(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    attacked = "ATTACK" in body["userPrompt"]
    return httpx.Response(
        200,
        json={
            "userPromptAnalysis": {"attackDetected": attacked},
            "documentsAnalysis": [{"attackDetected": "ATTACK" in document} for document in body["documents"]],
        },
    )


def _content_safety_answer(request: httpx.Request) -> httpx.Response:
    blocked = "HARMFUL" in json.loads(request.content)["text"]
    return httpx.Response(
        200,
        json={
            "categoriesAnalysis": [
                {"category": name, "severity": 6 if blocked and name == "Violence" else 0}
                for name in ("Hate", "Violence", "Sexual", "SelfHarm")
            ]
        },
    )


def _maintainer_layout_answer(request: httpx.Request) -> httpx.Response:
    """Answer both the pre-model check and the model without a real service."""
    if request.url.host == _HOST:
        return _content_safety_answer(request)
    return httpx.Response(
        200,
        json={
            "model": "openai/gpt-5",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "reviewed"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        },
    )


def _shield(name: str, field: str, input_name: str, *, on_error: str) -> dict[str, Any]:
    return {
        "name": name,
        "plugin": "azure_prompt_shield",
        "input": input_name,
        "on_success": f"{name}_ok",
        "on_error": on_error,
        "options": {**_AZURE, "fields": [field], "schema": _OBSERVED},
    }


def _partial_join_pipeline(
    tmp_path: Path,
    *,
    policy: str,
    shield_error: str = "failed",
    quorum_count: int | None = None,
) -> _Pipeline:
    pipeline = _Pipeline(tmp_path, "azure_prompt_shield", {**_AZURE, "fields": ["quality"]}, _ROWS)
    pipeline.settings["rate_limit"] = {"enabled": False}
    pipeline.settings["gates"] = [
        {
            "name": "split",
            "input": "source_out",
            "condition": "True",
            "routes": {"true": "fork", "false": "discard"},
            "fork_to": ["price_arm", "quality_arm"],
            "on_error": "discard",
        }
    ]
    pipeline.settings["transforms"] = [
        _shield("price_shield", "price_text", "price_arm", on_error="failed"),
        _shield("quality_shield", "quality", "quality_arm", on_error=shield_error),
    ]
    join: dict[str, Any] = {
        "name": "merge",
        "branches": {"price_arm": "price_shield_ok", "quality_arm": "quality_shield_ok"},
        "policy": policy,
        "merge": "union",
        "on_success": "output",
    }
    if policy in {"best_effort", "quorum"}:
        join["timeout_seconds"] = 5
    if quorum_count is not None:
        join["quorum_count"] = quorum_count
    pipeline.settings["coalesce"] = [join]
    return pipeline


def _content_safety_pipeline(tmp_path: Path, *, policy: str, merge: str) -> _Pipeline:
    pipeline = _Pipeline(tmp_path, "passthrough", {}, _SAFETY_ROWS)
    pipeline.settings["rate_limit"] = {"enabled": False}
    pipeline.settings["gates"] = [
        {
            "name": "split",
            "input": "source_out",
            "condition": "True",
            "routes": {"true": "fork", "false": "discard"},
            "fork_to": ["checked_arm", "copy_arm"],
            "on_error": "discard",
        }
    ]
    pipeline.settings["transforms"] = [
        {
            "name": "original_check",
            "plugin": "azure_content_safety",
            "input": "checked_arm",
            "on_success": "checked",
            "on_error": "failed",
            "options": {
                **_AZURE,
                "fields": ["text"],
                "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2},
                "schema": _OBSERVED,
            },
        },
        {
            "name": "copy",
            "plugin": "passthrough",
            "input": "copy_arm",
            "on_success": "copied",
            "on_error": "discard",
            "options": {"schema": _OBSERVED},
        },
    ]
    join: dict[str, Any] = {
        "name": "merge",
        "branches": {"checked_arm": "checked", "copy_arm": "copied"},
        "policy": policy,
        "merge": merge,
        "on_success": "output",
    }
    if policy == "best_effort":
        join["timeout_seconds"] = 5
    pipeline.settings["coalesce"] = [join]
    return pipeline


def _invoke(pipeline: _Pipeline, *, answer: Any = _answer) -> tuple[Any, int]:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router, _dns({_HOST: _IP}):
        router.post(url__regex=r".*").mock(side_effect=answer)
        result = pipeline.invoke()
        call_count = len(router.calls)
    return result, call_count


@pytest.mark.parametrize(
    ("policy", "shield_error", "quorum_count", "rejection_is_written"),
    [
        ("best_effort", "failed", None, True),
        ("first", "failed", None, True),
        ("quorum", "failed", 1, True),
        ("best_effort", "discard", None, False),
        ("best_effort", "merge", None, False),
    ],
    ids=["best-effort", "first", "partial-quorum", "discard", "error-to-join"],
)
def test_prompt_shield_rejection_follows_the_declared_partial_join_policy(
    tmp_path: Path,
    policy: str,
    shield_error: str,
    quorum_count: int | None,
    rejection_is_written: bool,
) -> None:
    pipeline = _partial_join_pipeline(
        tmp_path,
        policy=policy,
        shield_error=shield_error,
        quorum_count=quorum_count,
    )

    result, call_count = _invoke(pipeline)

    assert result.exit_code == 1, result.output
    assert call_count == 4
    assert json.loads(pipeline.artifacts[0].read_text()) == _ROWS
    rejected = json.loads(pipeline.artifacts[1].read_text()) if pipeline.artifacts[1].exists() else []
    assert rejected == ([_ROWS[1]] if rejection_is_written else [])


@pytest.mark.parametrize("policy", ["require_all", "best_effort", "first"])
@pytest.mark.parametrize("merge", ["union", "nested"])
def test_content_safety_rejection_follows_the_declared_join_policy(
    tmp_path: Path,
    policy: str,
    merge: str,
) -> None:
    pipeline = _content_safety_pipeline(tmp_path, policy=policy, merge=merge)

    result, call_count = _invoke(pipeline, answer=_content_safety_answer)

    assert result.exit_code == 1, result.output
    assert call_count == 2
    output = json.loads(pipeline.artifacts[0].read_text())
    assert "fine" in json.dumps(output)
    assert ("HARMFUL words" in json.dumps(output)) is (policy != "require_all")
    assert json.loads(pipeline.artifacts[1].read_text()) == [_SAFETY_ROWS[1]]


@pytest.mark.parametrize(
    ("policy", "quorum_count"),
    [("require_all", None), ("quorum", 2)],
    ids=["require-all", "full-quorum"],
)
def test_all_branch_join_runs_and_records_both_ends_of_the_rejected_row(
    tmp_path: Path,
    policy: str,
    quorum_count: int | None,
) -> None:
    pipeline = _partial_join_pipeline(tmp_path, policy=policy, quorum_count=quorum_count)

    result, call_count = _invoke(pipeline)

    assert result.exit_code == 1, result.output
    assert call_count == 4
    assert json.loads(pipeline.artifacts[0].read_text()) == [_ROWS[0]]
    assert json.loads(pipeline.artifacts[1].read_text()) == [_ROWS[1]]
    run_id = _run_id(result)
    with pipeline.database() as database, database.engine.connect() as connection:
        paths = set(
            connection.execute(
                select(token_outcomes_table.c.path)
                .join(tokens_table, token_outcomes_table.c.token_id == tokens_table.c.token_id)
                .join(rows_table, tokens_table.c.row_id == rows_table.c.row_id)
                .where(
                    token_outcomes_table.c.run_id == run_id,
                    token_outcomes_table.c.completed == 1,
                    rows_table.c.source_row_index == 1,
                )
            ).scalars()
        )
    assert {"on_error_routed", "unrouted"} <= paths


def test_prompt_shield_before_the_split_keeps_best_effort_available(tmp_path: Path) -> None:
    pipeline = _Pipeline(tmp_path, "azure_prompt_shield", {**_AZURE, "fields": ["quality"]}, _ROWS)
    pipeline.settings["rate_limit"] = {"enabled": False}
    pipeline.settings["transforms"] = [
        _shield("whole_row_shield", "quality", "source_out", on_error="failed"),
        {
            "name": "left_copy",
            "plugin": "passthrough",
            "input": "left",
            "on_success": "left_done",
            "on_error": "discard",
            "options": {"schema": _OBSERVED},
        },
        {
            "name": "right_copy",
            "plugin": "passthrough",
            "input": "right",
            "on_success": "right_done",
            "on_error": "discard",
            "options": {"schema": _OBSERVED},
        },
    ]
    pipeline.settings["gates"] = [
        {
            "name": "split",
            "input": "whole_row_shield_ok",
            "condition": "True",
            "routes": {"true": "fork", "false": "discard"},
            "fork_to": ["left", "right"],
            "on_error": "discard",
        }
    ]
    pipeline.settings["coalesce"] = [
        {
            "name": "merge",
            "branches": {"left": "left_done", "right": "right_done"},
            "policy": "best_effort",
            "timeout_seconds": 5,
            "merge": "union",
            "on_success": "output",
        }
    ]

    result, call_count = _invoke(pipeline)

    assert result.exit_code == 1, result.output
    assert call_count == 2
    assert json.loads(pipeline.artifacts[0].read_text()) == [_ROWS[0]]
    assert json.loads(pipeline.artifacts[1].read_text()) == [_ROWS[1]]


def test_split_without_a_join_may_archive_the_other_copy(tmp_path: Path) -> None:
    pipeline = _Pipeline(tmp_path, "azure_prompt_shield", {**_AZURE, "fields": ["quality"]}, _ROWS)
    pipeline.settings["rate_limit"] = {"enabled": False}
    shielded = tmp_path / "shielded.json"
    archive = tmp_path / "archive.json"
    pipeline.settings["transforms"] = [
        _shield("quality_shield", "quality", "shield_arm", on_error="failed"),
        {
            "name": "archive_copy",
            "plugin": "passthrough",
            "input": "archive_arm",
            "on_success": "archive",
            "on_error": "discard",
            "options": {"schema": _OBSERVED},
        },
    ]
    pipeline.settings["transforms"][0]["on_success"] = "shielded"
    pipeline.settings["gates"] = [
        {
            "name": "split",
            "input": "source_out",
            "condition": "True",
            "routes": {"true": "fork", "false": "discard"},
            "fork_to": ["shield_arm", "archive_arm"],
            "on_error": "discard",
        }
    ]
    del pipeline.settings["sinks"]["output"]  # nothing leads there in this layout
    pipeline.settings["sinks"]["shielded"] = {
        "plugin": "json",
        "on_write_failure": "discard",
        "options": {"path": str(shielded), "schema": _OBSERVED},
    }
    pipeline.settings["sinks"]["archive"] = {
        "plugin": "json",
        "on_write_failure": "discard",
        "options": {"path": str(archive), "schema": _OBSERVED},
    }

    result, _call_count = _invoke(pipeline)

    assert result.exit_code == 1, result.output
    assert archive.exists(), result.output
    assert json.loads(archive.read_text()) == _ROWS


def test_content_safety_before_model_without_split_keeps_rejected_row_only_in_review_output(tmp_path: Path) -> None:
    """Maintainer layout: check original text once, then expose only accepted rows to the model."""
    pipeline = _Pipeline(tmp_path, "passthrough", {}, _SAFETY_ROWS)
    pipeline.settings["rate_limit"] = {"enabled": False}
    pipeline.settings["transforms"] = [
        {
            "name": "review_original",
            "plugin": "azure_content_safety",
            "input": "source_out",
            "on_success": "reviewed_rows",
            "on_error": "failed",
            "options": {
                **_AZURE,
                "fields": ["text"],
                "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2},
                "schema": {"mode": "observed", "guaranteed_fields": ["text"]},
            },
        },
        {
            "name": "model",
            "plugin": "llm",
            "input": "reviewed_rows",
            "on_success": "output",
            "on_error": "discard",
            "options": {
                "provider": "openrouter",
                "model": "openai/gpt-5",
                "api_key": "test-key",
                "system_prompt": "Return a brief review.",
                "prompt_template": "Review {{ row.text }}.",
                "required_input_fields": ["text"],
                "response_field": "answer",
                "schema": _OBSERVED,
            },
        },
    ]

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router, _dns({_HOST: _IP, "openrouter.ai": _IP}):
        router.post(url__regex=r".*").mock(side_effect=_maintainer_layout_answer)
        result = pipeline.invoke()

    assert result.exit_code == 1, result.output
    assert pipeline.artifacts[0].exists(), result.output
    published = json.loads(pipeline.artifacts[0].read_text())
    review = json.loads(pipeline.artifacts[1].read_text())
    assert review == [_SAFETY_ROWS[1]]
    assert "HARMFUL words" not in json.dumps(published)
    assert "fine" in json.dumps(published)
    assert "reviewed" in json.dumps(published)
