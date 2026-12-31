"""Stage the JSON and text fixtures in their respective Landscape stores."""

from __future__ import annotations

import argparse

from prepare_csv_blob_manifest import prepare


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("json", "text"))
    parser.add_argument("--execute-with", metavar="ELSPETH")
    args = parser.parse_args()
    if args.kind in (None, "json"):
        prepare("json", ("catalog_a.json", "catalog_b.json"), args.execute_with)
    if args.kind in (None, "text"):
        prepare("text", ("prose_notes.txt", "release_notes.txt"), args.execute_with)


if __name__ == "__main__":
    main()
