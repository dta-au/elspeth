"""Regression checks for the public README release surface."""

from __future__ import annotations

import re
from pathlib import Path

from elspeth.contracts.audit_export import AUDIT_EXPORT_PORTABLE_RECORDS_NAME, AUDIT_EXPORT_SERIALIZATION_VERSION
from elspeth.contracts.credential_material import CREDENTIAL_DETECTOR_VERSION
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH
from elspeth.web.sessions.models import SESSION_SCHEMA_EPOCH

REPO_ROOT = Path(__file__).resolve().parents[3]
README = REPO_ROOT / "README.md"


def _readme_text() -> str:
    return README.read_text(encoding="utf-8")


def _section(readme: str, heading: str) -> str:
    assert readme.count(heading) == 1, heading
    section = readme.split(heading, maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    return " ".join(section.split())


UPGRADING_HEADING = "\n## Upgrading from earlier releases\n"


def _upgrade_notes(readme: str, release: str) -> str:
    """One release's entry inside the README's upgrading section.

    Earlier releases no longer have a README section each: the section holds
    one ``###`` entry per release with only what an operator must do or know.
    Scoping each pin to its own entry keeps a fact from being satisfied by a
    different release's text.
    """
    assert readme.count(UPGRADING_HEADING) == 1, UPGRADING_HEADING
    upgrading = readme.split(UPGRADING_HEADING, maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    heading = f"\n### {release}\n"
    assert upgrading.count(heading) == 1, heading
    entry = upgrading.split(heading, maxsplit=1)[1].split("\n### ", maxsplit=1)[0]
    return " ".join(entry.split())


def test_readme_upgrading_section_states_the_standing_policy() -> None:
    """The preamble states the order of application and the no-migration policy once."""
    readme = _readme_text()
    preamble = " ".join(readme.split(UPGRADING_HEADING, maxsplit=1)[1].split("\n### ", maxsplit=1)[0].split())

    assert "Apply each release's upgrade actions in order, oldest first" in preamble
    assert "There is no backwards compatibility before 1.0. Version 1.0 will carry full backwards compatibility" in preamble
    assert "None of these releases authorizes an in-place migration, reset or downgrade" in preamble
    assert "Provision stores only once, for 0.8.22" in preamble
    assert "](CHANGELOG.md)" in preamble


def test_readme_operational_cutover_states_the_live_schema_epochs() -> None:
    text = _upgrade_notes(_readme_text(), "0.8.23 (unreleased)")
    assert "](CHANGELOG.md#0823-unreleased)" in text
    assert "Finish or abandon interrupted runs" in text
    assert "Export pipelines and save uploaded files with the old application before upgrading" in text
    assert "Preserve that installation with its databases and files." in text
    assert "Earlier stores are refused. There is no migration." in text
    assert f"Provision a fresh Landscape database (epoch {SQLITE_SCHEMA_EPOCH}) and an empty payload folder" in text
    assert f"For the Web, also provision a fresh Sessions store (epoch {SESSION_SCHEMA_EPOCH})" in text
    assert f"Audit exports use `{AUDIT_EXPORT_SERIALIZATION_VERSION}`" in text
    assert f"The portable records file is `{AUDIT_EXPORT_PORTABLE_RECORDS_NAME}`" in text


def test_readme_0822_cutover_keeps_its_own_epochs() -> None:
    text = _upgrade_notes(_readme_text(), "0.8.22")
    assert "](CHANGELOG.md#0822---2027-01-02)" in text
    assert "Finish or abandon interrupted runs" in text
    assert "Export pipelines and save uploaded files with the old application before upgrading" in text
    assert "Preserve that installation with its databases and files." in text
    assert "Provision a fresh Landscape database (epoch 59) and an empty payload folder" in text
    assert "For the Web, also provision a fresh Sessions store (epoch 90)" in text
    assert "Earlier stores are refused. There is no migration." in text


def test_current_schema_details_stay_in_the_operator_references() -> None:
    # The README lists actions. Keep the schema history pinned where it is explained.
    staging = (REPO_ROOT / "docs/runbooks/staging-session-db-recreation.md").read_text(encoding="utf-8")
    current = _section(
        staging, f"\n## Current Cutover: 0.8.23 candidate (session epoch {SESSION_SCHEMA_EPOCH}, Landscape epoch {SQLITE_SCHEMA_EPOCH})\n"
    )
    assert f"Sessions epoch {SESSION_SCHEMA_EPOCH} preserves declaration order in Composer results and prompt inputs" in current
    assert "distinguishes automatic source decisions from user answers" in current
    assert f"retains the published pipeline version and uses credential detector version {CREDENTIAL_DETECTOR_VERSION}" in current
    assert "If the input path changes, review the decision again." in current
    architecture = " ".join((REPO_ROOT / "docs/architecture/landscape.md").read_text(encoding="utf-8").split())
    assert "Sessions records the current version separately from unfinished Composer edits" in architecture
    assert "Epoch 58 records the order in which a step emits siblings." in architecture
    assert "Epoch 59 records each declared secret access." in architecture
    assert "Epoch 60 records which reading of a source produced each row" in architecture
    assert f"Epoch {SQLITE_SCHEMA_EPOCH} numbers the attempts of each output effect in their order." in architecture


def test_readme_current_release_covers_the_last_published_upgrade() -> None:
    text = _section(_readme_text(), "\n## What changed in 0.8.22\n")
    assert "Composer lists what each edit changed" in text
    assert "A refused edit leaves the pipeline unchanged" in text
    assert "0.8.19, the last published version" in text
    assert "removal of `known_costs` from `/validate` in 0.8.20" in text
    assert "Since 0.8.21 every gate needs an error route" in text
    assert "Add any prompt shield and content check your deployment requires. Composer refuses edits that omit them" in text
    assert "ELSPETH keeps stored payload files" in text
    assert "docs/runbooks/database-maintenance.md#payload-retention" in text
    assert "`audit-export-v4`" in text
    assert "docs/reference/remote-desktop-api/0.8.22.md" in text
    assert "Package metadata is 0.8.22" in text
    assert "The package version alone does not establish qualification or image publication" in text
    assert "Automatic image publication from main is held" in text
    assert "Verify the release tag and image digest" in text


def test_readme_0821_cutover_keeps_its_own_epochs() -> None:
    text = _upgrade_notes(_readme_text(), "0.8.21")
    assert "Finish pending imports and audit exports with the old application" in text
    assert "Keep it to verify existing bundles" in text
    assert "](CHANGELOG.md#0821---2026-12-28)" in text
    assert "fresh stores (Sessions epoch 85 and Landscape epoch 57) and an empty payload folder" in text
    assert "Reissue review links and republish library entries" in text
    assert "Package metadata is" not in text

    staging = (REPO_ROOT / "docs/runbooks/staging-session-db-recreation.md").read_text(encoding="utf-8")
    history = _section(staging, "\n## Prior Cutover: 0.8.21 candidate (session epoch 85, Landscape epoch 57)\n")
    assert "earlier builds of Sessions epoch 85, where `shared_imports` had a different layout" in history
    assert "Sessions epoch 85 records the version of the credential check as 3" in history
    assert "Epoch 84 records the operation that every completed web Composer tool call was admitted as" in history
    assert "Epoch 83 records the tools required by each post-call hint" in history
    assert "Epoch 82 records shared pipeline imports, their files and publication attempts" in history
    assert "Composer tool effect receipts from epoch 80 and the private replay indexes from epoch 81" in history

    release = _section((REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), "\n## 0.8.21 - 2026-12-28\n")
    assert "If coming from 0.8.19 or earlier, follow the intervening upgrade notes first" in release
    assert "From 0.8.20 replace **Sessions epoch 79 with 85** and **Landscape epoch 51 with 57**" in release
    assert "Replace Landscape epochs 52\u201356, the payload folder and Sessions epochs 80\u201385 together" in release
    assert "Do not restamp a store or open the new stores with an earlier release" in release
    assert "There is no automatic migration" in release
    assert "Ask the planner for every required prompt shield and content safety step" in release
    assert "`audit-export-v4`" in release


def test_readme_keeps_the_0_8_20_upgrade_actions_as_a_historical_pin() -> None:
    """The 0.8.20 entry keeps its run and validate-response guidance."""
    text = _upgrade_notes(_readme_text(), "0.8.20")

    assert "0.8.20 changed no schema epoch; 0.8.19 session and Landscape stores open unchanged" in text
    assert "Finish or abandon interrupted runs before upgrading" in text
    assert "every interrupted web run is refused on resume, and so is a CLI run with an LLM step" in text
    assert "Upgrading from 0.8.18 or earlier means applying the 0.8.19 and 0.8.18 upgrade notes first" in text
    assert "The `/validate` response no longer carries `known_costs`" in text
    assert "Package metadata is" not in text


def test_readme_keeps_the_0_8_19_upgrade_actions_as_a_historical_pin() -> None:
    """The 0.8.19 entry keeps its run, settlement and prompt-guard guidance."""
    text = _upgrade_notes(_readme_text(), "0.8.19")

    assert "0.8.19 changed no schema epoch; 0.8.18 session and Landscape stores open unchanged" in text
    assert "Finish or abandon interrupted runs before upgrading" in text
    assert "Upgrading from 0.8.17 or earlier means applying the 0.8.18 and 0.8.17 upgrade notes first" in text
    assert "`settlement: stopped_by_system`" in text
    assert "a custom `PromptGuardClient` subclass must implement `plan_calls`, `inspect_call` and `request_context`" in text
    assert "Package metadata is" not in text


def test_readme_keeps_the_0_8_18_upgrade_actions_as_a_historical_pin() -> None:
    """The 0.8.18 entry keeps its run, Chroma and connection-sizing guidance."""
    text = _upgrade_notes(_readme_text(), "0.8.18")

    assert "0.8.18 changed no schema epoch; 0.8.17 session and Landscape stores open unchanged" in text
    assert "Finish CLI runs and interrupted web runs before upgrading" in text
    assert "a run recorded before canonical version `sha256-rfc8785-v2` cannot be continued" in text
    assert "Upgrading from 0.8.16 or earlier means applying the 0.8.17 and 0.8.16 upgrade notes first" in text
    assert "Chroma support is removed" in text
    assert "size `max_connections` for 12 session-database connections per web process" in text
    assert "Package metadata is" not in text


def test_readme_sends_older_upgrades_to_the_complete_changelog() -> None:
    """The README stops at 0.8.18; the changelog keeps every older release."""
    upgrading = _readme_text().split(UPGRADING_HEADING, maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    entries = re.findall(r"^### (.+)$", upgrading, re.MULTILINE)
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    assert entries[-2:] == ["0.8.18", "0.8.17 and earlier"]
    assert "](CHANGELOG.md)" in _upgrade_notes(_readme_text(), "0.8.17 and earlier")
    for release in ("0.8.17", "0.8.16", "0.8.15", "0.8.14", "0.8.13", "0.8.12", "0.8.10", "0.8.1", "0.8.0"):
        assert f"\n## {release} - " in changelog, release


def test_readme_has_no_per_release_history_sections() -> None:
    """Earlier releases live in the upgrading section and the changelog, not in a section each."""
    assert "\n## Previously in " not in _readme_text()


def test_readme_release_links_resolve() -> None:
    text = _readme_text()
    linked_paths = set(re.findall(r"\]\((docs/release/[^)#]+)", text))

    assert linked_paths, "README should reference at least one docs/release/ document"
    for relative_path in linked_paths:
        assert (REPO_ROOT / relative_path).exists(), relative_path
