"""Process policy for LiteLLM's import-time pricing catalogue."""

import os

from elspeth.contracts.http_header_values import is_httpx_header_value
from elspeth.core.provider_environment import EnvironmentRefusal, reject_provider_environment_header


def configure_litellm_pricing() -> None:
    """Use bundled pricing unless the operator explicitly allows remote fetch."""
    if "LITELLM_USER_AGENT" in os.environ and not is_httpx_header_value(os.environ["LITELLM_USER_AGENT"]):
        reject_provider_environment_header("LITELLM_USER_AGENT", EnvironmentRefusal.VALUE, header_name="User-Agent")
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
