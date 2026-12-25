"""
Elspeth: Auditable Sense/Decide/Act pipelines for high-reliability systems.

A framework for building data processing workflows where every decision
must be traceable to its source.
"""

import os
from importlib.metadata import PackageNotFoundError, version

# On import litellm searches its install folder and every folder above it for a
# .env and loads what it finds, unless this mode says otherwise. Every entry
# point imports this package first, so no process of ours starts that search
# unless an operator exports the mode.
if "LITELLM_MODE" not in os.environ:
    os.environ["LITELLM_MODE"] = "PRODUCTION"

UNINSTALLED_VERSION = "UNKNOWN-dev-uninstalled"

try:
    __version__ = version("elspeth")
except PackageNotFoundError:
    # Dev-only: editable install not yet run. Production installs always have
    # metadata. "UNKNOWN-dev-uninstalled" in a dev audit trail is acceptable —
    # it honestly represents the state rather than crashing.
    __version__ = UNINSTALLED_VERSION
