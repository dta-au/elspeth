#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
EXAMPLE_DIR="$PROJECT_ROOT/examples/pdf_rasterize"

PYTHON_BIN="${ELSPETH_PDF_RASTERIZE_PYTHON_BIN:-$PROJECT_ROOT/.venv/bin/python}"
ELSPETH_BIN="${ELSPETH_PDF_RASTERIZE_CLI_BIN:-$PROJECT_ROOT/.venv/bin/elspeth}"

cd "$PROJECT_ROOT"
umask 0077
mkdir -p "$EXAMPLE_DIR/input" "$EXAMPLE_DIR/output" "$EXAMPLE_DIR/runs"
# Replace the generated outputs, keeping the audit database and its bound store together.
rm -f "$EXAMPLE_DIR/output/pages.jsonl" "$EXAMPLE_DIR/output/quarantine.jsonl"
echo "Staging mock PDFs into the payload store..."
"$PYTHON_BIN" "$EXAMPLE_DIR/scripts/prepare_pdf_manifest.py" --execute-with "$ELSPETH_BIN"

echo "Pages: examples/pdf_rasterize/output/pages.jsonl"
echo "Quarantine: examples/pdf_rasterize/output/quarantine.jsonl"
echo "Audit: examples/pdf_rasterize/runs/audit.db"
