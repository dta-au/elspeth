#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
EXAMPLE_DIR="$PROJECT_ROOT/examples/blob_transforms"

PYTHON_BIN="${ELSPETH_BLOB_TRANSFORMS_PYTHON_BIN:-$PROJECT_ROOT/.venv/bin/python}"
ELSPETH_BIN="${ELSPETH_BLOB_TRANSFORMS_CLI_BIN:-$PROJECT_ROOT/.venv/bin/elspeth}"

cd "$PROJECT_ROOT"

umask 0077
mkdir -p "$EXAMPLE_DIR/input" "$EXAMPLE_DIR/output" "$EXAMPLE_DIR/payloads" "$EXAMPLE_DIR/runs"

# Clear ONLY this example's generated offline artifacts. The list stays
# explicit rather than a glob so the opt-in hosted-fetch outputs, and anything
# an operator left in output/, survive a rerun.
rm -f \
  "$EXAMPLE_DIR/input/csv_blob_manifest.csv" \
  "$EXAMPLE_DIR/input/json_blob_manifest.csv" \
  "$EXAMPLE_DIR/input/text_blob_manifest.csv" \
  "$EXAMPLE_DIR/output/expanded_csv_rows.csv" \
  "$EXAMPLE_DIR/output/expansion_failures.jsonl" \
  "$EXAMPLE_DIR/output/expanded_json_rows.jsonl" \
  "$EXAMPLE_DIR/output/json_expansion_failures.jsonl" \
  "$EXAMPLE_DIR/output/expanded_text_lines.jsonl" \
  "$EXAMPLE_DIR/output/text_expansion_failures.jsonl" \
  "$EXAMPLE_DIR/output/expanded_inline_csv_rows.csv" \
  "$EXAMPLE_DIR/output/inline_csv_failures.jsonl" \
  "$EXAMPLE_DIR/output/expanded_inline_json_rows.jsonl" \
  "$EXAMPLE_DIR/output/inline_json_failures.jsonl"

# Expected exit code per config, never a blanket `-eq 0` — see the
# "Exit 0 is not the corpus gate" section of examples/AGENTS.md. All five
# offline configs are clean fixtures and are expected to end COMPLETED/0; a
# non-zero exit from any of them is a real defect, not a by-design partial.
run_config() {
  local label="$1" expected_exit="$2"
  shift 2
  echo
  echo "Executing $label..."
  local actual_exit=0
  "$@" || actual_exit=$?
  if [ "$actual_exit" -ne "$expected_exit" ]; then
    echo "FAIL: $label exited $actual_exit, expected $expected_exit" >&2
    return 1
  fi
  echo "OK: $label exited $actual_exit as expected"
}

run_config "CSV blob expansion (payload store)" 0 \
  "$PYTHON_BIN" "$EXAMPLE_DIR/scripts/prepare_csv_blob_manifest.py" --execute-with "$ELSPETH_BIN"
for kind in json text; do
  run_config "$kind blob expansion (payload store)" 0 \
    "$PYTHON_BIN" "$EXAMPLE_DIR/scripts/prepare_expander_blobs.py" --kind "$kind" --execute-with "$ELSPETH_BIN"
done
for kind in csv json; do
  run_config "inline $kind expansion (row field)" 0 \
    "$ELSPETH_BIN" run --settings "$EXAMPLE_DIR/settings_expand_inline_$kind.yaml" --execute
done

echo
echo "Outputs:"
echo "  examples/blob_transforms/output/expanded_csv_rows.csv           (200 rows)"
echo "  examples/blob_transforms/output/expanded_json_rows.jsonl        (3 rows)"
echo "  examples/blob_transforms/output/expanded_text_lines.jsonl       (5 rows)"
echo "  examples/blob_transforms/output/expanded_inline_csv_rows.csv    (5 rows)"
echo "  examples/blob_transforms/output/expanded_inline_json_rows.jsonl (3 rows)"
echo "Audit databases: examples/blob_transforms/runs/*.db"
