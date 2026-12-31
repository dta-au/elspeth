"""Regression checks for the public README release surface."""

from __future__ import annotations

import re
from pathlib import Path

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
    assert "There is no backwards compatibility before 1.0; 1.0 will carry full backwards compatibility" in preamble
    assert "None of these releases authorizes an in-place migration, reset or downgrade" in preamble
    assert "](CHANGELOG.md)" in preamble


def test_readme_operational_cutover_states_the_live_schema_epochs() -> None:
    text = _upgrade_notes(_readme_text(), "0.8.22")
    assert (
        f"Sessions epoch {SESSION_SCHEMA_EPOCH} records the published pipeline version separately from turn checkpoints "
        f"and uses credential detector version {CREDENTIAL_DETECTOR_VERSION}." in text
    )
    assert (
        "It preserves declaration order in Composer results and prompt inputs and distinguishes automatic source decisions from user answers."
        in text
    )
    assert "Landscape epoch 58 records the order in which a step emits siblings." in text
    assert f"Landscape epoch {SQLITE_SCHEMA_EPOCH} records declared secret value resolutions" in text
    assert "Finish interrupted runs and export pipelines with the old application before upgrading." in text
    assert "Preserve that installation with its databases and files." in text
    assert (
        f"Provision a fresh Sessions store (epoch {SESSION_SCHEMA_EPOCH}), a fresh Landscape database (epoch {SQLITE_SCHEMA_EPOCH}) "
        "and an empty payload folder together." in text
    )
    assert "The new application refuses earlier Sessions stores. There is no migration." in text


def test_readme_0821_cutover_keeps_its_own_epochs() -> None:
    version = "0.8.21"
    readme = _readme_text()
    text = _section(readme, f"\n## What changed in {version}\n")

    assert f"In {version} the Web Composer no longer adds a required prompt-shield or content-safety control for you" in text
    assert "ELSPETH removes no stored payload files in this release" in text
    assert "docs/runbooks/database-maintenance.md#payload-retention" in text
    assert "Before upgrading, use the earlier application to finish interrupted runs and export what you need" in text
    assert "Sessions epoch 85 records the version of the credential check as 3" in text
    assert "Epoch 84 records the operation that every completed web Composer tool call was admitted as" in text
    assert "Epoch 83 records the tools required by each post-call hint" in text
    assert "Epoch 82 records shared pipeline imports, their files and publication attempts" in text
    assert "two indexed keys for replaying private Composer evidence introduced in epoch 81" in text
    assert "retains the Composer tool effect receipt table introduced in epoch 80" in text
    assert "refuses Sessions stores from earlier releases on open" in text
    assert "refuses epoch-80, epoch-81, epoch-82, epoch-83 and epoch-84 stores from earlier 0.8.21 builds" in text
    assert "ELSPETH refuses epoch-51 Landscape stores, including those from 0.8.20" in text
    assert "refuses Landscape epochs 52 through 56 from earlier 0.8.21 builds" in text
    assert "Preserve the old installation with its databases and payload folder" in text
    assert (
        "Provision a fresh Landscape database (epoch 57), an empty payload folder and a fresh Sessions store (epoch 85) together"
    ) in text
    assert "earlier builds of Sessions epoch 85, where `shared_imports` had a different layout" in text
    assert "There is no migration" in text
    assert "Earlier releases refuse stores created by 0.8.21" in text
    assert "`audit-export-v4`" in text
    assert "Resuming a run across a release is not supported; finish or abandon interrupted runs before upgrading" in text
    assert "Upgrading from 0.8.19 or earlier means applying the 0.8.20 and 0.8.19 upgrade notes first" in text
    assert "There is no backwards compatibility before 1.0; 1.0 will carry full backwards compatibility" in text
    assert "This release authorizes no in-place migration, reset or downgrade" in text
    assert f"Package metadata is {version};" in text
    assert "the package version alone does not establish qualification or image publication" in text
    assert "Automatic image publication from main is held" in text
    assert "verify the release tag and image digest" in text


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


def test_readme_keeps_the_0_8_17_upgrade_actions_as_a_historical_pin() -> None:
    """The 0.8.17 entry keeps its store and prompt-pinning guidance."""
    text = _upgrade_notes(_readme_text(), "0.8.17")

    assert "0.8.17 changed no schema epoch; 0.8.16 session and Landscape stores open unchanged" in text
    assert "Existing stores need no action" in text
    assert "Upgrading from 0.8.15 or earlier means applying the 0.8.16 upgrade notes first" in text
    assert "`get_pipeline_state` tool description and the advisor's evidence header gained one sentence each" in text
    assert "Package metadata is" not in text


def test_readme_keeps_the_0_8_16_upgrade_actions_as_a_historical_pin() -> None:
    """The 0.8.16 entry keeps its run-resume and inline-prompt actions and no current-release claim."""
    text = _upgrade_notes(_readme_text(), "0.8.16")

    assert "0.8.16 changed no schema epoch; 0.8.15 session and Landscape stores open unchanged" in text
    assert "Web runs admitted under 0.8.15 do not resume, because the plugin policy hash changes" in text
    assert "finish interrupted web runs before upgrading, or run them again afterwards" in text
    assert "A run approval recorded under 0.8.15 must be given again" in text
    assert "Long inline prompts belong in files" in text
    assert "inline LLM prompt over 100 words or 1,000 characters is refused" in text
    assert "now makes the pipeline invalid; it used to be valid with a warning" in text
    assert "The advisor reply cap now defaults to 16384 tokens (was 8192)" in text
    assert "Package metadata is" not in text


def test_readme_keeps_the_0_8_15_cutover_as_a_historical_pin() -> None:
    """The 0.8.15 entry keeps its cutover and upgrade actions and no current-release claim."""
    text = _upgrade_notes(_readme_text(), "0.8.15")

    assert "It superseded 0.8.14, which was tagged but never published" in text
    assert "the 0.8.14 upgrade actions apply" in text
    assert "A run interrupted before upgrading to 0.8.15 cannot be resumed after it" in text
    assert "Session epoch 79 replaced session epoch 78" in text
    assert "Landscape epoch 51 replaced epoch 50" in text
    assert "`prompt_review_snapshots` and `prompt_file_approvals`" in text
    assert "the Landscape store added `run_prompt_inputs`" in text
    assert "Startup refuses the older stores; preserve them and use separately provisioned new ones" in text
    assert "API clients that approve prompt review cards must send `reviewed_anchor`" in text
    assert "Package metadata is" not in text


def test_readme_keeps_the_0_8_14_python_move_as_a_historical_pin() -> None:
    """The 0.8.14 entry keeps its upgrade actions and no current-release claim."""
    text = _upgrade_notes(_readme_text(), "0.8.14")

    assert "0.8.14 moves ELSPETH to Python 3.14" in text
    assert "It changed no schema epoch" in text
    assert "Python 3.14 is now required for `elspeth`, `elspeth-lints` and the LLM gateway" in text
    assert "3.12 and 3.13 are no longer supported or tested" in text
    assert "Startup refuses `JSON_LOGS=true`" in text
    assert "a run checkpointed under 3.13 refuses to resume under 3.14" in text
    assert "drain in-flight runs and pending approvals before upgrading" in text
    assert "Web runs admitted before the upgrade also refuse to resume" in text
    assert "it has no `/usr/bin/python3`" in text
    assert "insert `line_explode`" in text
    assert "New shares are stored under `shares/` in the payload store" in text
    assert "Library entries published earlier must be republished before they can be forked" in text
    assert "the repository ruleset must be updated to match" in text
    assert "Package metadata is" not in text


def test_readme_keeps_the_0_8_13_context_budget_as_a_historical_pin() -> None:
    """The 0.8.13 entry keeps its two breaking settings changes and no current-release claim.

    The entry no longer repeats 0.8.13's known limits (advisor and review calls
    outside the budget): they were a statement about that release, not an
    upgrade action, and the current release bounds advisor requests. The
    changelog's 0.8.13 section at the 0.8.19 tag still records them.
    """
    text = _upgrade_notes(_readme_text(), "0.8.13")

    assert "0.8.13 adds the Composer context budget" in text
    assert "`ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` is required and has no default" in text
    assert "the web server does not start without it" in text
    assert "The default of `ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES` drops from 2 MiB to 960 KiB" in text
    assert "Advisor and review calls are not yet covered" not in text
    assert "Package metadata is" not in text


def test_readme_keeps_the_0_8_12_remediation_as_a_historical_pin() -> None:
    """The 0.8.12 entry keeps what an operator or client must act on and no current-release claim."""
    text = _upgrade_notes(_readme_text(), "0.8.12")

    assert "0.8.12 is the Composer tool remediation" in text
    assert "MCP file paths are confined to the configured data directory" in text
    assert "Langfuse tracing now needs Langfuse Cloud or a self-hosted server at 4.59.0 or later" in text
    assert "a response carrying more than one mutation is refused whole" in text
    assert "Package metadata is" not in text


def test_readme_keeps_the_0_8_10_cutover_as_a_historical_pin() -> None:
    """The 0.8.10 entry keeps its own epoch cutover statements."""
    text = _upgrade_notes(_readme_text(), "0.8.10")

    assert "Session epoch 78 replaces session epoch 77" in text
    assert "retains its committed graph-review authority" in text
    assert "Landscape epoch 50 replaces epoch 49" in text
    assert "Preserve epoch 75, both epoch 76 session-store contracts, epoch 77 session stores and epoch 49 Landscape stores" in text
    assert "use a separately provisioned epoch 78 session store" in text
    assert "epoch 50 Landscape store" in text
    assert "Keep old workers isolated from the new stores" in text
    assert "Compatible stores still require exact schema admission" in text
    assert "unsupported stores are preserved and refused before incompatible writes" in text
    assert "Quota API quantities now use decimal strings for exact signed-64-bit values" in text
    assert "ELSPETH_WEB__TRUSTED_PROXY_HOSTS" in text
    assert "`ELSPETH_WEB__COMPOSER_*_REASONING_EFFORT=none` is refused at startup" in text


def test_readme_has_no_per_release_history_sections() -> None:
    """Earlier releases live in the upgrading section and the changelog, not in a section each."""
    assert "\n## Previously in " not in _readme_text()


def test_readme_release_links_resolve() -> None:
    text = _readme_text()
    linked_paths = set(re.findall(r"\]\((docs/release/[^)#]+)", text))

    assert linked_paths, "README should reference at least one docs/release/ document"
    for relative_path in linked_paths:
        assert (REPO_ROOT / relative_path).exists(), relative_path
