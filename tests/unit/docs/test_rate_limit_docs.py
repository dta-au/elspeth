"""Verify published rate limit examples against the settings used at runtime."""

from inspect import getfile
from pathlib import Path

import pytest
import yaml

from elspeth.core.config import RateLimitSettings
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.transforms import aws

ROOT = Path(__file__).resolve().parents[3]


def _example(path: str, marker: str) -> RateLimitSettings:
    content = (ROOT / path).read_text(encoding="utf-8")
    assert content.count(marker) == 1
    example = content.split(marker, 1)[1].split("```yaml\n", 1)[1].split("```", 1)[0]
    return RateLimitSettings.model_validate(yaml.safe_load(example)["rate_limit"])


def test_rate_limit_example_resolves_each_service_setting_independently() -> None:
    settings = _example("docs/reference/configuration.md", "\n## Rate Limit Settings\n")
    assert RateLimitSettings().default_limiter_wait_seconds is None
    cap_only = settings.get_service_config("azure_openai")
    assert cap_only.requests_per_minute == settings.default_requests_per_minute == 120
    assert cap_only.limiter_wait_seconds == 10
    for name in ("azure_content_safety", "azure_prompt_shield"):
        rate_only = settings.get_service_config(name)
        assert rate_only.requests_per_minute == 50
        assert rate_only.limiter_wait_seconds == settings.default_limiter_wait_seconds == 30


@pytest.mark.parametrize(
    ("path", "marker"),
    [
        ("docs/contracts/plugin-protocol.md", "\n### Rate Limiting\n"),
        ("docs/guides/troubleshooting.md", "\n### Pipeline Hangs or Times Out\n"),
        ("docs/runbooks/incident-response.md", "**Adjust rate limits**"),
        ("examples/rate_limited_llm/README.md", "\n## Rate Limit Configuration\n"),
    ],
)
def test_rate_limit_snippet_is_valid_pipeline_configuration(path: str, marker: str) -> None:
    assert _example(path, marker).enabled


def test_aws_service_table_covers_registered_transforms() -> None:
    directory = Path(aws.__file__).parent
    plugins = {cls.name for cls in get_shared_plugin_manager().get_transforms() if Path(getfile(cls)).is_relative_to(directory)}
    assert plugins == {
        "aws_bedrock_content_safety",
        "aws_bedrock_prompt_shield",
        "aws_textract_inline_analysis",
        "aws_textract_document_analysis",
    }
    text = (ROOT / "docs/reference/configuration.md").read_text(encoding="utf-8")
    table = text.split("\n### Built-in Service Names\n")[1].split("\n\n| Service Name | Used By | Description |\n")[1].split("\n\n")[0]
    rows = [tuple(cell.strip() for cell in line.split("|")[1:3]) for line in table.splitlines()[1:]]
    for name in plugins:
        assert rows.count((f"`{name}`", f"`{name}`")) == 1
