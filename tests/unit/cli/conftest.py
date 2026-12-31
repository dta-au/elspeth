"""Keep the checkout's own ``.env`` out of the CLI tests in this folder."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _checkout_dotenv_is_not_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Many tests here start a command in the checkout root and compare its stderr exactly.

    A ``.env`` in that folder would be loaded and named on stderr. A test about
    ``.env`` loading removes this variable, which python-dotenv reads.
    """
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
