"""verbatim_scan.py: its control harness and its mutants."""

from integration_harness import VERBATIM_SCAN, check


def test_verbatim_scan_controls(tmp_path):
    check("verbatim_scan_controls.py", ["--verbatim-scan", VERBATIM_SCAN], [], tmp_path, "PASS")


def test_verbatim_scan_mutants(tmp_path):
    check("mutants.py", ["--verbatim-scan", VERBATIM_SCAN], ["--tool", "verbatim-scan"], tmp_path, "KILLED")
