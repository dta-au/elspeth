"""Stage the CSV fixtures in the same Landscape that will expand them."""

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

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE_DIR = ROOT / "examples" / "blob_transforms"
INPUT_DIR = EXAMPLE_DIR / "input"


def prepare(kind: str, files: tuple[str, ...], cli: str | None) -> None:
    """Hold the inputs until the consumer has acquired its own verified references."""
    stem = "offline" if kind == "csv" else f"{kind}_blob"
    root = EXAMPLE_DIR / "runs" / "payloads" / stem
    url = f"sqlite:///{EXAMPLE_DIR / 'runs' / (stem + '_audit.db')}"
    manifest = INPUT_DIR / f"{kind}_blob_manifest.csv"
    fields = ["manifest_index", "source_name", "source_url", "blob_ref"]
    if kind == "json":
        fields.append("blob_content_type")

    with LandscapeDB.checked_existing_or_empty(url) as existing:
        preflight_payload_root(existing, root)
    with LandscapeDB.from_url(url) as db:
        stage = RunPayloadContext.stage(db, root=root, run_id=uuid4().hex)
        with manifest.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for index, name in enumerate(files):
                path = INPUT_DIR / name
                row = {
                    "manifest_index": index,
                    "source_name": path.stem,
                    "source_url": path.as_posix() if kind == "csv" else path.relative_to(ROOT).as_posix(),
                    "blob_ref": stage.store.store(path.read_bytes()),
                }
                if kind == "json":
                    row["blob_content_type"] = "application/json"
                writer.writerow(row)
        sys.stdout.write(f"Wrote {manifest.relative_to(ROOT)} ({len(files)} blobs)\n")
        sys.stdout.flush()

        # A manual preparation leaves the normal direct staging lease in place.
        # The launcher can release it immediately after successful consumption.
        if cli is not None:
            settings = EXAMPLE_DIR / f"settings_expand_{kind}_blobs.yaml"
            result = subprocess.run([cli, "run", "--settings", str(settings), "--execute"], cwd=ROOT, check=False)
            if result.returncode:
                raise SystemExit(result.returncode)
            stage.retire_staging()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute-with", metavar="ELSPETH")
    args = parser.parse_args()
    prepare("csv", ("feed_a.csv", "feed_b.csv"), args.execute_with)


if __name__ == "__main__":
    main()
