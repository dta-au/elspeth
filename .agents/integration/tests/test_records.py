"""records.py: its controls, and mutants that each control must catch.

Each control runs the tool as a subprocess on files under tmp_path and returns (ok, detail). The real tool must pass
every control; each mutant (a copy of the tool with one change) must fail the control named beside it.

Run with: python -m pytest .agents/integration/tests -n 0"""

import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(os.path.dirname(HERE), "records.py")


def run(tool, *args):
    r = subprocess.run([sys.executable, tool, *args], capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


def ledger(d, body="- [2026-01-01 00:00:00] one\n- [2026-01-01 00:00:01] two\n"):
    p = d / "LEDGER.md"
    p.write_text(body)
    return p


def c_ledger_cite(tool, d):
    p = ledger(d)
    before = p.read_text().splitlines()
    code, out, _ = run(tool, "ledger", "--file", str(p), "--text", "RECORD (A): three")
    lines = p.read_text().splitlines()
    ok = (
        code == 0
        and out.strip() == "LEDGER.md:3"
        and len(lines) == 3
        and lines[:2] == before
        and lines[2].startswith("- [")
        and lines[2].endswith("] RECORD (A): three")
    )
    return ok, f"exit {code}, printed {out.strip()!r}, line 3 {lines[2:3]}"


def c_log_cite(tool, d):
    p = d / "LOG.md"
    p.write_text("# log\n\n## 2026-01-01 00:00:00 X [date call] — someone — topic\n> said this\n")
    code, out, _ = run(tool, "log", "--file", str(p), "--head", "someone — next (first-hand)", "--quote", "a  b", "--quote", "c")
    lines = p.read_text().splitlines()
    ok = (
        code == 0
        and out.strip() == "LOG.md:6-8"
        and lines[4] == ""
        and lines[5].startswith("## ")
        and lines[5].endswith("[date call] — someone — next (first-hand)")
        and lines[6:8] == ["> a  b", "> c"]
    )
    return ok, f"exit {code}, printed {out.strip()!r}, lines 5-8 {lines[4:8]}"


def c_prefix_refused(tool, d):
    """A file that does not end in a newline is refused before any write, with no cite (exit 3)."""
    p = ledger(d, "- [2026-01-01 00:00:00] one")
    before = p.read_bytes()
    code, out, _ = run(tool, "ledger", "--file", str(p), "--text", "RECORD (A): two")
    return code == 3 and out == "" and p.read_bytes() == before, f"exit {code}, printed {out!r}, changed={p.read_bytes() != before}"


def c_prefix_check_after_write(tool, d):
    """A rewrite of the old content between the read and the check is refused (exit 3, no cite)."""
    p = ledger(d)
    hook = d / "sitecustomize.py"
    # rewrites the file's first byte after the tool's append, as a non-append writer would
    hook.write_text(
        "import builtins, pathlib\n"
        "orig = pathlib.Path.read_bytes\n"
        "calls = []\n"
        "def rb(self):\n"
        "    data = orig(self)\n"
        "    if self.name == 'LEDGER.md':\n"
        "        calls.append(1)\n"
        "        if len(calls) == 2:\n"
        "            data = b'#' + data[1:]\n"
        "    return data\n"
        "pathlib.Path.read_bytes = rb\n"
    )
    env = dict(os.environ, PYTHONPATH=str(d))
    r = subprocess.run(
        [sys.executable, tool, "ledger", "--file", str(p), "--text", "RECORD (A): three"], capture_output=True, text=True, env=env
    )
    return (
        r.returncode == 3 and r.stdout == "" and "prefix check failed" in r.stderr,
        f"exit {r.returncode}, printed {r.stdout!r}, {r.stderr.strip()}",
    )


def c_embedded_note_refused(tool, d):
    p = ledger(d)
    before = p.read_bytes()
    code, _, err = run(tool, "ledger", "--file", str(p), "--text", "RULING (the lead): do it. RECORD (B, a check): done")
    unchanged = p.read_bytes() == before
    # the plain ruling goes to its own file, so it cannot disturb the unchanged check above
    plain = d / "PLAIN.md"
    plain.write_text("- [2026-01-01 00:00:00] one\n")
    ok_record = run(tool, "ledger", "--file", str(plain), "--text", "RECORD and RULING (the lead): do it")[0] == 0
    ok = code == 2 and unchanged and ok_record
    return ok, f"exit {code}, {err.strip()}, unchanged={unchanged}, plain ruling accepted={ok_record}"


def c_bad_text_refused(tool, d):
    p = ledger(d)
    before = p.read_bytes()
    codes = [run(tool, "ledger", "--file", str(p), "--text", t)[0] for t in ("", "a\nb", "a\rb")]
    missing = run(tool, "ledger", "--file", str(d / "absent.md"), "--text", "x")[0]
    return codes == [2, 2, 2] and missing == 3 and p.read_bytes() == before and not (
        d / "absent.md"
    ).exists(), f"{codes}, missing file {missing}"


def c_quote_exact(tool, d):
    p = d / "LOG.md"
    p.write_text("## h\n> start  imposing your own\n> other\n")
    code, out, _ = run(tool, "quote", "--file", str(p), "start  imposing")
    return code == 0 and out.strip() == "EXACT: LOG.md:2", f"exit {code}, {out.strip()!r}"


def c_quote_normalised_never_passes(tool, d):
    p = d / "LOG.md"
    p.write_text("## h\n> start  imposing your own\n")
    code, out, _ = run(tool, "quote", "--file", str(p), "start imposing")
    miss = run(tool, "quote", "--file", str(p), "not there")
    ok = code == 1 and "MATCHES ONLY WITH WHITESPACE NORMALISED" in out and "'> start  imposing your own'" in out
    return ok and miss[0] == 1 and "NO MATCH" in miss[1], f"exit {code}, {out.strip()!r}; miss {miss[0]}"


CONTROLS = {
    f.__name__: f
    for f in (
        c_ledger_cite,
        c_log_cite,
        c_prefix_refused,
        c_prefix_check_after_write,
        c_embedded_note_refused,
        c_bad_text_refused,
        c_quote_exact,
        c_quote_normalised_never_passes,
    )
}

MUTANTS = [
    ("cite off by one", '    return new.count(b"\\n", 0, at) + 1, note', '    return new.count(b"\\n", 0, at), note', "c_ledger_cite"),
    (
        "log cite skips the separator fix",
        'f"{args.file.name}:{first + 1}-{first + 1 + len(quotes)}"',
        'f"{args.file.name}:{first}-{first + len(quotes)}"',
        "c_log_cite",
    ),
    ("no newline-end check", '        if old and not old.endswith(b"\\n"):', "        if False:", "c_prefix_refused"),
    ("prefix check removed", "    if new[: len(old)] != old:", "    if False:", "c_prefix_check_after_write"),
    ("embedded note allowed", 'and "RECORD (" in text:', "and False:", "c_embedded_note_refused"),
    ("multi-line text allowed", '    if not value or any(c in value for c in "\\n\\r"):', "    if not value:", "c_bad_text_refused"),
    (
        "normalised match passes",
        '        return 1, [f"MATCHES ONLY',
        '        return 0, [f"MATCHES ONLY',
        "c_quote_normalised_never_passes",
    ),
    (
        "quote check ignores whitespace",
        "    exact = [i for i, line in enumerate(lines, 1) if text in line]",
        '    exact = [i for i, line in enumerate(lines, 1) if WS.sub(" ", text) in WS.sub(" ", line)]',
        "c_quote_normalised_never_passes",
    ),
]


@pytest.mark.parametrize("name", sorted(CONTROLS))
def test_control_passes_on_the_tool(name, tmp_path):
    ok, detail = CONTROLS[name](TOOL, tmp_path)
    assert ok, detail


@pytest.mark.parametrize("label,old,new,control", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(label, old, new, control, tmp_path):
    with open(TOOL) as f:
        src = f.read()
    assert src.count(old) == 1, f"mutation {label!r} must apply exactly once, applies {src.count(old)}x"
    mutant = tmp_path / "records.py"
    mutant.write_text(src.replace(old, new))
    work = tmp_path / "work"
    work.mkdir()
    ok, detail = CONTROLS[control](str(mutant), work)
    assert not ok, f"mutant {label!r} survived {control}: {detail}"
