"""User-written YAML must not lose a value to a repeated key."""

from pathlib import Path

import pytest
import yaml

from elspeth.cli import _load_raw_yaml
from elspeth.core.config import TemplateFileError, _expand_template_files, load_bounded_pipeline_yaml
from elspeth.engine.dependency_resolver import _hash_settings_file, _load_depends_on


@pytest.mark.parametrize(
    "text", ["limit: 60\nlimit: 10\n", "group: &group\n  limit: 60\n  limit: 10\n", "key: &key limit\nlimit: 60\n*key: 10\n"]
)
def test_lookup_refusal_identifies_repeated_key(tmp_path: Path, text: str) -> None:
    (tmp_path / "prices.yaml").write_text(text)
    with pytest.raises(TemplateFileError) as caught:
        _expand_template_files({"lookup_file": "prices.yaml"}, tmp_path / "settings.yaml")
    message = str(caught.value)
    assert "prices.yaml" in message and "limit" in message and f"line {len(text.splitlines())}" in message
    assert message.endswith(f"prices.yaml: repeated key 'limit' on line {len(text.splitlines())}. Rename or remove it.")


def test_shared_readers_refuse_repeated_keys(tmp_path: Path) -> None:
    settings = tmp_path / "settings.yaml"
    text = "depends_on: []\ndepends_on: []\n"
    settings.write_text(text)
    for read in (_load_raw_yaml, _hash_settings_file, _load_depends_on):
        with pytest.raises((yaml.YAMLError, ValueError), match=r"(?s)depends_on.*line 2"):
            read(settings)
    with pytest.raises(ValueError, match="YAML parse failed"):
        load_bounded_pipeline_yaml(text)


def test_lookup_merge_allows_explicit_override(tmp_path: Path) -> None:
    path = tmp_path / "rates.yaml"
    path.write_text("base: &base {limit: 60, unit: kg}\ntier: {<<: *base, limit: 10, '<<': literal}\n")
    result = _expand_template_files({"lookup_file": path.name}, tmp_path / "settings.yaml")
    assert result["lookup"] == {"base": {"limit": 60, "unit": "kg"}, "tier": {"limit": 10, "unit": "kg", "<<": "literal"}}


def test_duplicate_merge_key_names_second_occurrence(tmp_path: Path) -> None:
    path = tmp_path / "rates.yaml"
    path.write_text("base: &base {limit: 60}\ntier:\n  <<: *base\n  <<: *base\n")
    with pytest.raises(TemplateFileError, match=r"rates\.yaml: repeated key '<<' on line 4"):
        _expand_template_files({"lookup_file": path.name}, tmp_path / "settings.yaml")
