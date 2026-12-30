"""Environment for tests that launch their own pytest or Ruff process."""

import os


def child_environment(**overrides: str) -> dict[str, str]:
    """Keep coverage and import paths, but let the child choose its own tools' options."""
    controls = {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PYTEST_WORKERS"}
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in controls and not name.startswith(("PYTEST_XDIST_", "XDIST_", "RUFF_"))
    }
    environment.update(overrides)
    return environment
