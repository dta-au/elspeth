"""Stage the shipped mock PDFs for the pdf_rasterize example."""

from __future__ import annotations

import argparse
import csv
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from elspeth.core.landscape import LandscapeDB
from elspeth.core.payload_ledger.provisioning import preflight_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadContext

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from examples.prepare_payloads import register_inputs

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE_DIR = ROOT / "examples" / "pdf_rasterize"
PAYLOAD_DIR = EXAMPLE_DIR / "runs" / "payloads"
MANIFEST_PATH = EXAMPLE_DIR / "input" / "pdf_manifest.csv"

INPUTS = (
    ("report", EXAMPLE_DIR / "input" / "report.pdf"),
    ("broken", EXAMPLE_DIR / "input" / "broken.pdf"),
)


def write_manifest(stage: RunPayloadContext) -> None:
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)

    with MANIFEST_PATH.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=("manifest_index", "document_name", "blob_ref"))
        writer.writeheader()
        for manifest_index, (document_name, path) in enumerate(INPUTS):
            content = path.read_bytes()
            blob_ref = stage.store.store_as(content, field_name=path.name, critical=True)
            writer.writerow(
                {
                    "manifest_index": manifest_index,
                    "document_name": document_name,
                    "blob_ref": blob_ref,
                }
            )

    register_inputs(stage, example=EXAMPLE_DIR.name)
    sys.stdout.write(f"Wrote {MANIFEST_PATH.relative_to(ROOT)}\n")
    sys.stdout.write(f"Staged {len(INPUTS)} document(s) in {PAYLOAD_DIR.relative_to(ROOT)}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-with", metavar="ELSPETH")
    args = parser.parse_args()
    audit = EXAMPLE_DIR / "runs" / "audit.db"
    audit.parent.mkdir(parents=True, exist_ok=True)
    url = f"sqlite:///{audit}"
    with LandscapeDB.checked_existing_or_empty(url) as existing:
        preflight_payload_root(existing, PAYLOAD_DIR)
    with LandscapeDB.from_url(url) as db:
        stage = RunPayloadContext.stage(db, root=PAYLOAD_DIR, run_id=uuid4().hex)
        write_manifest(stage)
    if args.execute_with is not None:
        sys.stdout.write("Executing pdf_rasterize pipeline...\n")
        sys.stdout.flush()
        result = subprocess.run(
            [args.execute_with, "run", "--settings", "examples/pdf_rasterize/settings.yaml", "--execute"], cwd=ROOT, check=False
        )
        raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
