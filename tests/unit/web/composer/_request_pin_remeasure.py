"""Print REQUEST's base-first byte pins as ``<test id> <sha256>``."""

from __future__ import annotations

import hashlib
import sys
from importlib import import_module
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
FAMILIES = (
    import_module("unit.web.composer.test_request_bytes_request"),
    import_module("unit.web.composer.test_request_bytes_projections"),
    import_module("unit.web.composer.test_request_bytes_audit"),
    import_module("unit.web.composer.test_request_bytes_additional"),
    import_module("unit.web.composer.test_request_bytes_received"),
    import_module("unit.contracts.test_request_bytes_runtime"),
)


def main() -> None:
    for family in FAMILIES:
        for case_id, produce in family.CASES.items():
            print(case_id, hashlib.sha256(produce()).hexdigest())


if __name__ == "__main__":
    main()
