"""register_edit.py: its control harness and its mutants."""

from integration_harness import REGISTER_EDIT, check


def test_register_edit_controls(tmp_path):
    check("register_edit_controls.py", ["--register-edit", REGISTER_EDIT], [], tmp_path, "PASS")


def test_register_edit_mutants(tmp_path):
    check("mutants.py", ["--register-edit", REGISTER_EDIT], ["--tool", "register-edit"], tmp_path, "KILLED")
