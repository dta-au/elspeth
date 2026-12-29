"""A local transport receives the request and holds the worker until SIGKILL."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table, node_states_table, runs_table
from tests.e2e.recovery.harness import spawn_database_process_with_pause
from tests.fixtures.generation import completion, generation_settings
from tests.fixtures.landscape import expire_leader_seat
from tests.unit.plugins.transforms.azure.test_content_understanding import _DOC, BASE, OP, _succeeded
from tests.unit.plugins.transforms.test_web_scrape import _base_config

_NOTICE = "Outstanding external queries that had not settled at time of shutdown will need to be retransmitted."


def _settings(root, service, url):
    config = generation_settings(root).model_dump(mode="json", exclude_unset=True)
    config.update(
        landscape={"url": url},
        payload_store={"base_path": str(root / "payloads")},
        concurrency={"max_workers": 1},
        checkpoint={"enabled": True, "frequency": "every_row"},
    )
    source = config["sources"]["primary"]
    if service != "model":
        page = "https://example.org/document"
        data = root / "in.json"
        data.write_text(json.dumps([{"doc_url": page, "url": page, "body": {"q": "test"}}]))
        source.update(plugin="json", options={"schema": {"mode": "observed"}, "on_validation_failure": "discard", "path": str(data)})
        step = config["transforms"][0]
        if service == "analysis":
            step.update(plugin="azure_content_understanding", options=BASE)
        else:
            step.update(plugin="web_scrape", options=_base_config(method="POST", request_json_field="body"))
    source["options"]["snapshot_for_resume"] = True
    output = config["sinks"]["output"]
    output["plugin"] = "csv"
    output["options"]["path"] = str(root / "out.csv")
    (root / "settings.yaml").write_text(yaml.safe_dump(config))


def _invoke(root, service, run_id, *, pause=None, check=False):
    def receive(request):
        if request.method == "GET":
            assert service == "analysis"
            return httpx.Response(200, json=_succeeded(_DOC))
        assert request.method == "POST"
        if service == "model" and b"pre-flight smoke test" in request.content:
            return completion("ready")
        with (root / "requests").open("a") as receipt:
            print(request.url, file=receipt)
        if pause is not None:
            pause()
        if service == "model":
            return completion('{"score": 3}')
        if service == "analysis":
            return httpx.Response(202, headers={"operation-location": OP})
        return httpx.Response(200, text="<html><body>Page</body></html>", headers={"content-type": "text/html"})

    args = ["run"] if run_id is None else ["resume", run_id]
    if not check:
        args.append("--execute")
    with (
        patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]),
        respx.mock(assert_all_called=False) as router,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        router.route().mock(side_effect=receive)
        return worker.submit(
            CliRunner().invoke, app, ["--no-dotenv", *args, "--settings", str(root / "settings.yaml"), "--format", "json"]
        ).result()


def _stop(db, pause, root, service, run_id):
    if service == "answered":
        from elspeth.plugins.transforms.web_scrape import WebScrapeTransform

        fetch = WebScrapeTransform._fetch_url

        def after_answer(*args, **kwargs):
            reply = fetch(*args, **kwargs)
            pause()
            return reply

        with patch.object(WebScrapeTransform, "_fetch_url", after_answer):
            result = _invoke(Path(root), service, run_id)
    else:
        result = _invoke(Path(root), service, run_id, pause=pause)
    raise AssertionError(result.output)


@pytest.mark.parametrize("service", ["model", "web", "analysis", "answered"])
def test_take_up_an_external_query(tmp_path, monkeypatch, service):
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "query-test-key")
    url = f"sqlite:///{tmp_path / 'landscape.db'}"
    _settings(tmp_path, service, url)
    with LandscapeDB(url):
        pass
    run_id = None
    previous = []
    expected_status = "success" if service == "answered" else "sent"
    for turn in range(2):
        with spawn_database_process_with_pause(
            database_url=url, seam=f"{service}-{turn}", action=_stop, action_args=(str(tmp_path), service, run_id)
        ) as child:
            child.wait_until_ready(timeout=45)
            child.kill()
            assert child.wait_for_exit(timeout=20).was_killed
        with LandscapeDB.from_url(url, create_tables=False) as db:
            with db.read_only_connection() as conn:
                run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
                previous.append(
                    conn.scalars(
                        select(calls_table.c.call_id)
                        .join(node_states_table)
                        .where(calls_table.c.status == expected_status)
                        .order_by(node_states_table.c.attempt.desc(), calls_table.c.call_index)
                    ).all()
                )
                assert len(previous[-1]) == (turn + 1) * (2 if service == "model" else 1)
            expire_leader_seat(db, run_id)
    check = _invoke(tmp_path, service, run_id, check=True)
    assert check.exit_code == 0, check.output
    result = _invoke(tmp_path, service, run_id)
    assert result.exit_code == 0, result.output
    assert len((tmp_path / "requests").read_text().splitlines()) == 3
    with LandscapeDB.from_url(url, create_tables=False) as db, db.read_only_connection() as conn:
        recorded = set(conn.scalars(select(calls_table.c.call_id).join(node_states_table).where(calls_table.c.status == expected_status)))
        assert previous[-1] and set(previous[-1]) <= recorded
        assert len(recorded) == len(previous[-1]) + int(service == "answered")
        contexts = conn.scalars(
            select(node_states_table.c.context_before_json)
            .where(node_states_table.c.context_before_json.is_not(None))
            .order_by(node_states_table.c.attempt)
        ).all()
        assert [json.loads(c)["repeat_call_ids"] for c in contexts] == [previous[0], previous[1][: len(previous[0])]]
    for response in (check, result):
        assert json.loads(response.stderr.splitlines()[0])["resume_notice"] == _NOTICE
        documents = response.stdout.strip()
        while documents:
            document, end = json.JSONDecoder().raw_decode(documents)
            documents = documents[end:].lstrip()
            if documents:
                assert document["event"] == "run_completed"
        assert document["resume_notice"] == _NOTICE
