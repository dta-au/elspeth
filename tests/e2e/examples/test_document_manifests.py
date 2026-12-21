"""Exercise document fixtures in private copies without contacting AWS."""

import csv
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import yaml

from elspeth.core.landscape import LandscapeDB
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from tests.fixtures.run_payload_admission import active_run_payload

EXAMPLES = Path(__file__).resolve().parents[3] / "examples"


def test_pdf_launcher_adopts_both_documents_and_retires_staging(tmp_path: Path) -> None:
    example = tmp_path / "examples/pdf_rasterize"
    for name in ("run.sh", "settings.yaml", "scripts/prepare_pdf_manifest.py", "input/report.pdf", "input/broken.pdf"):
        (example / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(EXAMPLES / "pdf_rasterize" / name, example / name)
    result = subprocess.run(
        [str(example / "run.sh")],
        cwd=tmp_path,
        env={
            **os.environ,
            "ELSPETH_PDF_RASTERIZE_PYTHON_BIN": sys.executable,
            "ELSPETH_PDF_RASTERIZE_CLI_BIN": str(Path(sys.executable).with_name("elspeth")),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result
    assert (example / "runs/audit.db").is_file(), result
    with closing(sqlite3.connect(example / "runs/audit.db")) as db:
        ((run_id, status),) = db.execute("SELECT run_id, status FROM runs").fetchall()
        assert status == "completed_with_failures", result
        assert db.execute("SELECT state FROM payload_holders ORDER BY state").fetchall() == [("ACTIVE",), ("RETIRED",)]
    root = example / "payloads/offline"
    assert root.stat().st_mode & 0o777 == 0o700
    with LandscapeDB.from_url(f"sqlite:///{example / 'runs/audit.db'}", create_tables=False, read_only=True) as landscape:
        reader = DiagnosticPayloadStore(landscape, root, run_id=run_id)
        with (example / "input/pdf_manifest.csv").open(encoding="utf-8") as manifest:
            for row in csv.DictReader(manifest):
                assert reader.retrieve(row["blob_ref"]) == (example / "input" / (row["document_name"] + ".pdf")).read_bytes()
    pages = [json.loads(line) for line in (example / "output/pages.jsonl").read_text().splitlines()]
    assert sorted(page["page_text"] for page in pages) == ["Page 1", "Page 2", "Page 3"]
    assert json.loads((example / "output/quarantine.jsonl").read_text())["document_name"] == "broken"


def test_pdf_launcher_preserves_unregistered_payloads(tmp_path: Path) -> None:
    example = tmp_path / "examples/pdf_rasterize"
    (example / "scripts").mkdir(parents=True)
    for name in ("run.sh", "scripts/prepare_pdf_manifest.py"):
        shutil.copy2(EXAMPLES / "pdf_rasterize" / name, example / name)
    root = example / "payloads/offline"
    root.mkdir(mode=0o700, parents=True)
    sentinel = root / "unregistered"
    sentinel.write_bytes(b"preserve")
    result = subprocess.run(
        [str(example / "run.sh")],
        cwd=tmp_path,
        env={**os.environ, "ELSPETH_PDF_RASTERIZE_PYTHON_BIN": sys.executable},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0 and "no matching store identity" in result.stderr, result
    assert sentinel.read_bytes() == b"preserve"
    assert not (example / "runs/audit.db").exists()


def test_textract_preparation_leaves_an_adoptable_document(tmp_path: Path) -> None:
    example = tmp_path / "examples/textract_inline"
    script = example / "scripts/prepare_document_blobs.py"
    script.parent.mkdir(parents=True)
    shutil.copy2(EXAMPLES / "textract_inline/scripts" / script.name, script)
    (example / "input").mkdir()
    content = b"\x89PNG\r\n\x1a\nfixture"
    (example / "input/page.png").write_bytes(content)
    subprocess.run([sys.executable, str(script)], cwd=tmp_path, check=True)
    settings = yaml.safe_load((example / "settings.generated.yaml").read_text())
    (entry,) = settings["sources"]["documents"]["options"]["blobs"]
    assert entry["mime_type"] == "image/png"
    root = tmp_path / settings["payload_store"]["base_path"]
    with LandscapeDB.from_url(f"sqlite:///{example / 'runs/audit.db'}", create_tables=False) as db:
        require_ready_payload_root(db, root)
        consumer = active_run_payload(db, root, uuid4().hex)
        consumer.adopt(entry["payload_ref"])
        assert consumer.retrieve(entry["payload_ref"]) == content
