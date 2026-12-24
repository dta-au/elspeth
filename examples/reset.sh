#!/usr/bin/env bash
# Reset every shipped example to a clean baseline: remove the local audit
# trails that accumulate across runs, each with the payload folder and the change
# journal that belong to it.
#
# ELSPETH is pre-1.0 and does NOT migrate audit databases in place, so a stale
# runs/audit.db written under an earlier schema epoch makes a bare `elspeth run`
# fail with SchemaCompatibilityError. Run this after upgrading ELSPETH, or any
# time you want a fresh baseline. A payload folder and a change journal belong to
# one database and are refused with another, so all go together. Every removed
# path is a gitignored artifact.
#
# Usage:
#   ./examples/reset.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Per-example audit trails (the SchemaCompatibilityError culprit). An example
# with one folder for each variant names them runs_<variant>.
find . -type d \( -name runs -o -name 'runs_*' \) -prune -print0 | while IFS= read -r -d '' d; do
  rm -f "$d"/*.db "$d"/*.db-wal "$d"/*.db-shm "$d"/*.journal.jsonl "$d"/*.journal.*.jsonl
  rm -rf "$d/payloads"
done
# This example keeps a second store beside the first.
rm -rf fixed_web_search/runs/abn_payloads

echo "Examples reset: cleared runs/*.db* with their payload folders and journals under $SCRIPT_DIR"
