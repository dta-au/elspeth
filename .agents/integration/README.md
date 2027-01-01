# Integration tools

Two checks that keep private text out of this public repository. They serve the
maintainer's own integration work, which the
[integration book](../../docs/maintainer/integration-book.md) describes. Neither
is part of the product: `.dockerignore` keeps this folder out of the image, and
the default `pytest tests/` selection does not reach it.

| Check | What it does |
|---|---|
| `verbatim_scan.py` | Compares a commit with a private log of quotes, given with `--log PATH`. By default it warns at 7 to 9 equal words in a row and fails at 10 or more. It reports places and dates, never the text. |
| `tests/test_private_text.py` | Fails when a tracked file here or under `docs/maintainer` names a home folder or a concrete lane or worktree folder. |

Run the tests with:

```bash
python -m pytest .agents/integration/tests -n 0
```

`test_verbatim_scan.py` runs the tool's control cases and then its mutants. Both
lists of names come from the files themselves, so a case that errors or is skipped
fails the test. `print` is allowed in this folder (ruff T20), because it is how
these tools report.
