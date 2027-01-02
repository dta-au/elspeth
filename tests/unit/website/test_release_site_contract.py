"""Release-facing contracts for the standalone ELSPETH project website."""

from __future__ import annotations

import tomllib
from datetime import date
from pathlib import Path

from bs4 import BeautifulSoup

from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH
from elspeth.web.sessions.models import SESSION_SCHEMA_EPOCH

ROOT = Path(__file__).resolve().parents[3]
CURRENT_VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
WEBSITE = ROOT / "website"
PAGES = {
    "index.html": "index.html",
    "authoring.html": "authoring.html",
    "assurance.html": "assurance.html",
    "use-cases.html": "use-cases.html",
    "get-started.html": "get-started.html",
}


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _soup(name: str) -> BeautifulSoup:
    return BeautifulSoup(_text(WEBSITE / name), "html.parser")


def test_pages_upload_action_is_recursively_sha_pinned() -> None:
    workflow = _text(ROOT / ".github/workflows/pages.yaml")

    assert "actions/upload-pages-artifact@fc324d3547104276b827a68afc52ff2a11cc49c9  # v5.0.0" in workflow
    assert "actions/upload-pages-artifact@56afc609e74202658d3ffba0e8f6dda462b719fa" not in workflow


def test_changelog_describes_release_boundaries_precisely() -> None:
    changelog = _text(ROOT / "CHANGELOG.md")
    release = changelog.split("## 0.7.0", maxsplit=1)[0]

    assert "before external publication" in release
    assert "before I/O" not in release
    assert "shared proposal and validation contract" in release
    assert "elspeth export-resume <run-id> --execute" in release
    assert "sink-effect-v1" not in release


def test_changelog_preserves_historical_epochs_and_documents_current_compatibility() -> None:
    changelog = _text(ROOT / "CHANGELOG.md")
    candidate = changelog.split("\n## 0.8.21 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    upgrade = " ".join(candidate.split("### Upgrade notes", maxsplit=1)[1].split("\n### ", maxsplit=1)[0].split())
    assert "With the original release and settings, preview any interrupted work" in upgrade
    assert "Leave unfinished work in the old store" in upgrade
    assert (
        "Keep a consistent backup of the old databases, payloads, change journals and Web data with the application that wrote them"
        in upgrade
    )
    assert "There is no automatic migration. Do not restamp a store or open the new stores with an earlier release" in upgrade
    assert "From 0.8.20 replace **Sessions epoch 79 with 85** and **Landscape epoch 51 with 57**" in upgrade
    assert "Replace Landscape epochs 52\u201356, the payload folder and Sessions epochs 80\u201385 together" in upgrade
    assert "Choose empty stores and a separate empty or absent payload directory for each Landscape database" in upgrade
    assert "Remove `landscape.export.serialization_version` or set it to `audit-export-v4`" in upgrade
    assert "`default_requests_per_minute`" in upgrade
    assert "`default_limiter_wait_seconds`" in upgrade
    assert "Before stopping Web, export readable drafts that pass export checks" in upgrade
    assert "import the YAML in a new session, recreate proposals and answer any reopened review cards" in upgrade
    current_heading = f"\n## {CURRENT_VERSION} - "
    assert changelog.count(current_heading) == 1
    current_release = changelog.split(current_heading, maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0820 = changelog.split("\n## 0.8.20 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0819 = changelog.split("\n## 0.8.19 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0818 = changelog.split("\n## 0.8.18 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0817 = changelog.split("\n## 0.8.17 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0816 = changelog.split("\n## 0.8.16 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0815 = changelog.split("\n## 0.8.15 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0814 = changelog.split("\n## 0.8.14 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0813 = changelog.split("\n## 0.8.13 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0812 = changelog.split("\n## 0.8.12 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_0810 = changelog.split("\n## 0.8.10 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_086 = changelog.split("\n## 0.8.6 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_085 = changelog.split("\n## 0.8.5 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_084 = changelog.split("\n## 0.8.4 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_082 = changelog.split("\n## 0.8.2 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_081 = changelog.split("\n## 0.8.1 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_080 = changelog.split("\n## 0.8.0 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    release_071 = changelog.split("\n## 0.7.1 - ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]

    current_text = " ".join(current_release.split())
    release_date = current_release.splitlines()[0].strip()
    assert date.fromisoformat(release_date).isoformat() == release_date
    assert release_date == "2027-01-02"
    assert "The last published version was 0.8.19" in current_text
    assert "[0.8.20](#0820---2026-12-01) and [0.8.21](#0821---2026-12-28)" in current_text
    assert "Runs cannot be continued across the upgrade" in current_text
    assert "Provision a new Landscape database (epoch 59), an empty payload directory" in current_text
    assert "for the Web, a new Sessions database (epoch 89)" in current_text
    # The next release brings the number of this tree.
    next_release = " ".join(changelog.split("\n## 0.8.23 ", maxsplit=1)[1].split("\n## ", maxsplit=1)[0].split())
    assert f"Provision a new Sessions database for the Web (epoch {SESSION_SCHEMA_EPOCH})" in next_release
    assert (
        f"The Landscape database now uses epoch {SQLITE_SCHEMA_EPOCH} and ELSPETH refuses earlier databases without changing them."
        in next_release
    )
    assert "Earlier stores are refused, and there is no migration" in current_text
    assert "`declared_order` on states, `is_unfinished` on versions, `omitted_ids` on reviews and `model_wait`" in current_text

    text_0821 = " ".join(candidate.split())
    assert candidate.splitlines()[0].strip() == "2026-12-28"
    assert "Upgrading from 0.8.20 requires new databases and a new payload directory" in text_0821
    assert "`composer.private-tool-evidence.v2`" in text_0821
    assert "`admission_reference`" in text_0821
    assert "CREATE INDEX " not in upgrade
    assert "If coming from 0.8.19 or earlier, follow the intervening upgrade notes first" in text_0821
    assert "Automatic image publication from main remains on hold" in text_0821
    assert "Tagging and publication follow required checks and the protected merge" in text_0821
    # 0.8.20 is history, pinned against its own section.
    text_0820 = " ".join(release_0820.split())
    assert release_0820.splitlines()[0].strip() == "2026-12-01"
    assert "The session epoch stays at 79 and the Landscape epoch at 51" in text_0820
    assert "0.8.19 session and Landscape stores open unchanged" in text_0820
    assert "**Upgrading from 0.8.18 or earlier: apply the 0.8.19 and 0.8.18 upgrade notes first.**" in text_0820
    assert "**Finish or abandon interrupted runs before upgrading.** Resuming a run across a release is not supported" in text_0820
    assert "**Breaking: the `/validate` response no longer carries `known_costs`.**" in text_0820
    assert "This authorizes no migration, reset, restamping or downgrade" in text_0820
    assert "The 0.8.20 tag and container publication follow successful required checks and the protected merge" in text_0820
    # 0.8.19 is history, pinned against its own section.
    text_0819 = " ".join(release_0819.split())
    assert release_0819.splitlines()[0].strip() == "2026-11-30"
    assert "The session epoch stays at 79 and the Landscape epoch at 51" in text_0819
    assert "0.8.18 session and Landscape stores open unchanged" in text_0819
    assert "**Upgrading from 0.8.17 or earlier: apply the 0.8.18 and 0.8.17 upgrade notes first.**" in text_0819
    assert "**Finish or abandon interrupted runs before upgrading.** Resuming a run across a release is not supported" in text_0819
    assert "This authorizes no migration, reset, restamping or downgrade" in text_0819
    assert "The 0.8.19 tag and container publication follow successful required checks and the protected merge" in text_0819
    # 0.8.18 is history, pinned against its own section.
    text_0818 = " ".join(release_0818.split())
    assert release_0818.splitlines()[0].strip() == "2026-11-26"
    assert "The session epoch stays at 79 and the Landscape epoch at 51" in text_0818
    assert "0.8.17 session and Landscape stores open unchanged" in text_0818
    assert "**Upgrading from 0.8.16 or earlier: apply the 0.8.17 and 0.8.16 upgrade notes first.**" in text_0818
    assert "sha256-rfc8785-v2" in text_0818
    assert "canonical_version_changed" in text_0818
    assert "This authorizes no migration, reset, restamping or downgrade" in text_0818
    assert "The 0.8.18 tag and container publication follow successful required checks and the protected merge" in text_0818
    # The 0.8.17 hotfix is history, pinned against its own section.
    text_0817 = " ".join(release_0817.split())
    assert release_0817.splitlines()[0].strip() == "2026-11-23"
    assert "The session epoch stays at 79 and the Landscape epoch at 51, so 0.8.16 session and Landscape stores open unchanged" in text_0817
    assert "No schema epoch changed and no stored data is migrated, reset or rewritten" in text_0817
    assert "Existing 0.8.16 session and Landscape stores need no action" in text_0817
    assert "**Upgrading from 0.8.15 or earlier: apply the 0.8.16 upgrade notes first.**" in text_0817
    assert "This authorizes no migration, reset, restamping or downgrade" in text_0817
    assert "A hotfix for 0.8.16: three Web Composer fixes" in text_0817
    assert "The 0.8.17 tag and container publication follow successful required checks and the protected merge" in text_0817
    # 0.8.16 is history, pinned against its own section.
    text_0816 = " ".join(release_0816.split())
    assert release_0816.splitlines()[0].strip() == "2026-11-22"
    assert (
        "Session epoch 79 and Landscape epoch 51 are unchanged from the previous release; "
        "this release adds no schema-epoch cutover" in text_0816
    )
    assert "Existing 0.8.15 session and Landscape stores need no action" in text_0816
    assert "**Upgrading from 0.8.14 or earlier: apply the 0.8.15 upgrade notes first.**" in text_0816
    assert "This authorizes no migration, reset, restamping or downgrade" in text_0816
    assert "**Web runs admitted under 0.8.15 do not resume.**" in text_0816
    assert "**Long inline prompts belong in files.**" in text_0816
    assert "The 0.8.16 tag and container publication follow successful required checks and the protected merge" in text_0816
    # The 0.8.15 cutover is history, pinned against its own section.
    text_0815 = " ".join(release_0815.split())
    assert release_0815.splitlines()[0].strip() == "2026-11-17"
    assert "0.8.15 supersedes 0.8.14, which was tagged but never published" in text_0815
    assert "**Upgrading from 0.8.13 or earlier: apply the 0.8.14 upgrade notes first.**" in text_0815
    assert "ELSPETH now requires and runs on Python 3.14 only" in text_0815
    assert "Session epoch advances from 78 to 79; Landscape advances from epoch 50 to 51" in text_0815
    assert "`prompt_review_snapshots`" in text_0815 and "`prompt_file_approvals`" in text_0815
    assert "the Landscape store adds `run_prompt_inputs`" in text_0815
    assert "Configure an explicitly new epoch-79 session target and an explicitly new epoch-51 Landscape target" in text_0815
    assert "Preserve epoch-78 session stores and epoch-50 Landscape stores" in text_0815
    assert "This authorizes no migration, reset, restamping or downgrade" in text_0815
    assert "this release adds no schema-epoch cutover" not in text_0815
    assert "The 0.8.15 tag and container publication follow successful required checks and the protected merge" in text_0815
    # 0.8.14 is history (tagged, never published), pinned against its own section.
    text_0814 = " ".join(release_0814.split())
    assert release_0814.splitlines()[0].strip() == "2026-11-15"
    assert "ELSPETH now requires and runs on Python 3.14 only" in text_0814
    assert "**Python 3.14 is required**" in text_0814
    assert "**Startup refuses `JSON_LOGS=true`.**" in text_0814
    assert "a run checkpointed under 3.13 refuses to resume under 3.14" in text_0814
    assert "`gcr.io/distroless/cc-debian13:debug-nonroot`" in text_0814
    assert "the repository ruleset must be updated to match" in text_0814
    assert "Existing 0.8.13 session and Landscape stores need no action" in text_0814
    assert "The 0.8.14 tag and container publication follow successful required checks and the protected merge" in text_0814
    # 0.8.13 is history, pinned against its own section.
    text_0813 = " ".join(release_0813.split())
    assert release_0813.splitlines()[0].strip() == "2026-11-11"
    assert "Composer context budget" in text_0813
    assert "`ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` is required" in text_0813
    assert "is now 960 KiB" in text_0813
    assert "Advisor and review calls are not yet bounded by the context budget (dta-au/elspeth#364)" in text_0813
    assert "Existing 0.8.12 session and Landscape stores need no action" in text_0813
    assert "This authorizes no migration, reset, restamping or downgrade" in text_0813
    assert "The 0.8.13 tag and container publication follow successful required checks and the protected merge" in text_0813
    # 0.8.12 is history, pinned against its own section.
    text_0812 = " ".join(release_0812.split())
    assert release_0812.splitlines()[0].strip() == "2026-11-10"
    assert "Composer tool remediation" in text_0812
    assert "Existing 0.8.10 session and Landscape stores need no action" in text_0812
    assert "This authorizes no migration, reset, restamping or downgrade" in text_0812
    assert "The 0.8.12 tag and container publication follow successful required checks and the protected merge" in text_0812
    # The 0.8.10 cutover is history, pinned against its own section.
    assert "Session epoch advances from 77 to 78" in release_0810
    assert "Landscape advances from epoch 49 to 50" in release_0810
    assert "immutable graph snapshots" in release_0810
    assert "both distinct epoch-76" in release_0810
    assert "cannot share session stores or replicas" in release_0810
    assert "Preserve epoch-75 stores" in release_0810
    assert "epoch-77 session stores and epoch-49 Landscape stores" in " ".join(release_0810.split())
    assert "new epoch-78 target" in release_0810
    assert "Drain and isolate old/new deployments" in release_0810
    assert "no migration,\nreset, restamping or downgrade" in release_0810
    assert "Automatic image publication from main remains held" in " ".join(release_0810.split())
    assert "The 0.8.10 tag and container publication follow successful required checks and the protected merge" in " ".join(
        release_0810.split()
    )
    assert "Composer correctness and recovery" in release_086
    assert "Reply admission does not clear graph" in release_086
    assert "Session epoch advances from 75 to 76" in release_086
    assert "explicitly new epoch-76 target" in release_086
    assert "LLM compatibility and Composer recovery" in release_085
    assert "Omitted LLM temperature uses the provider default" in release_085
    assert "Session epoch 72 adds durable Composer jobs" in release_084
    assert "Landscape epoch 49 remains unchanged" in release_084
    assert "A Landscape database already at epoch 49 remains usable" in " ".join(release_084.split())

    assert "Session epoch 71 and Landscape epoch 49" in release_082
    assert "unchanged from 0.8.1; this release adds no schema-epoch cutover" in " ".join(release_082.split())

    assert "SESSION_SCHEMA_EPOCH` advances from 53\nto 71" in release_081
    assert "SQLITE_SCHEMA_EPOCH` advances from 38 to 49" in release_081
    assert "Session epoch 71 removes mode-specific operation state" in release_081
    assert "install 0.8.1" in " ".join(release_081.split())

    assert "SESSION_SCHEMA_EPOCH` advances from 35\nto 53" in release_080
    assert "SQLITE_SCHEMA_EPOCH` advances from 29 to 38" in release_080
    assert "retryable" in release_080 and "blob deletion" in release_080.lower()
    assert "install 0.8.0" in " ".join(release_080.split())

    assert "SESSION_SCHEMA_EPOCH` advances from 26\nto 35" in release_071
    assert "install\n0.7.1" in release_071
    assert "Blob deletion cleanup remains retryable" not in release_071


def test_every_page_has_description_favicon_and_current_navigation() -> None:
    favicon = WEBSITE / "favicon.svg"
    assert favicon.is_file()

    for name, current_href in PAGES.items():
        soup = _soup(name)
        description = soup.find("meta", attrs={"name": "description"})
        icon = soup.find("link", attrs={"rel": "icon"})
        current_links = soup.find_all("a", attrs={"aria-current": "page"})

        assert description is not None and description.get("content", "").strip(), name
        assert icon is not None and icon.get("href") == "favicon.svg", name
        assert len(current_links) == 2, name
        assert all(link.get("href") == current_href for link in current_links), name


def test_every_page_advertises_current_release() -> None:
    for name in PAGES:
        html = _text(WEBSITE / name)
        assert f"Changelog · v{CURRENT_VERSION}" in html, name
        assert f"ELSPETH {CURRENT_VERSION}" in html, name


def test_home_surfaces_current_and_predecessor_releases_without_invented_counts() -> None:
    html = _text(WEBSITE / "index.html")

    assert f"Current version: {CURRENT_VERSION}" in html
    assert "0.7.0" in html and "LLM-primary" in html
    assert "0.7.1" in html and "recoverable publication" in html.lower()
    assert "0.8.0" in html and "unified lineage" in html.lower()
    assert "240 rows" not in html
    assert "pre-1.0" in html


def test_authoring_describes_current_staged_and_structural_capabilities() -> None:
    html = _text(WEBSITE / "authoring.html")

    assert "Freeform — one open conversation to build and revise the pipeline" in html
    assert "source → transforms → sink → wire" not in html
    assert "LLM-primary" in html
    assert "candidate remains separate" in html.lower()
    assert "structural queues, fork, and coalesce nodes" in html
    assert "require_all" in html
    assert "The freeform Web Composer uses an LLM" in html
    assert "In the bundled" not in html
    assert "38ac0f55" not in html and "098ec06d" not in html
    for capability in ("structural queue", "fork", "coalesce", "text source", "text sink"):
        assert capability in html.lower()


def test_assurance_explains_recovery_without_claiming_bundled_evidence() -> None:
    html = _text(WEBSITE / "assurance.html")

    assert "Recoverable publication" in html
    assert "before external publication" in html
    assert "elspeth export-resume &lt;run-id&gt; --execute" in html
    assert "sink-effect-recovery.md" in html
    assert "bundled run" not in html.lower()
    assert "examples/*/runs/audit.db" not in html


def test_use_cases_are_illustrative_and_distinguish_extension_work() -> None:
    html = _text(WEBSITE / "use-cases.html")

    assert "Illustrative workflow patterns" in html
    assert "Built in" in html
    assert "custom plugins" in html
    assert "sub-second streaming engine" in html

    soup = _soup("use-cases.html")
    tables = soup.select(".table-scroll")
    assert tables
    assert all(table.get("tabindex") == "0" for table in tables)
    assert all(table.get("role") == "region" for table in tables)
    assert all(table.get("aria-label") for table in tables)


def test_get_started_has_runnable_cli_and_complete_composer_paths() -> None:
    html = _text(WEBSITE / "get-started.html")

    assert "uv sync --frozen\n" in html
    assert "uv sync --frozen --extra webui" in html
    assert "examples/threshold_gate/settings.yaml" in html
    assert "data/submissions.csv" not in html
    assert "npm --prefix src/elspeth/web/frontend ci" in html
    assert "npm --prefix src/elspeth/web/frontend run build" in html
    assert "ELSPETH_WEB__SECRET_KEY" in html
    assert "elspeth composer users add" in html and "--password" in html
    soup = _soup("get-started.html")
    assert len(soup.select(f'[data-release="{CURRENT_VERSION}"]')) == 1
    [candidate] = soup.select('[data-release="0.8.22"]')
    assert candidate.get_text(" ", strip=True) == (
        "Before upgrading to 0.8.22, finish or abandon open runs, export pipelines and save uploaded files. "
        "Preserve the old installation and its files. Provision a fresh Sessions store at epoch 89, "
        "a fresh Landscape database at epoch 59 and an empty payload folder together. There is no migration."
    )
    current = soup.select('[data-release="0.8.21"]')
    assert len(current) == 1
    current_text = current[0].get_text(" ", strip=True)
    assert "From 0.8.0 to 0.8.21" in current_text
    assert "Before upgrading to 0.8.21, use the earlier application to finish interrupted runs and export what you need" in current_text
    assert "refuses Sessions stores from earlier releases on open" in current_text
    assert "Preserve the old store" in current_text
    assert "There is no migration" in current_text
    assert "Sessions epoch 85 records the version of the credential check as 3" in current_text
    assert "Epoch 84 introduced a record of the operation that every completed web Composer tool call was admitted as" in current_text
    assert "Epoch 83 introduced a record of the tools required by each post-call hint" in current_text
    assert "Epoch 82 introduced records of shared pipeline imports, their files and publication attempts" in current_text
    assert "two indexed keys for replaying private Composer evidence introduced in epoch 81" in current_text
    assert "retains the Composer tool effect receipt table introduced in epoch 80" in current_text
    assert "refuses epoch-80, epoch-81, epoch-82, epoch-83 and epoch-84 stores from earlier 0.8.21 builds" in current_text
    assert "Landscape epoch 57" in current_text
    assert "Qualification uses explicitly new compatible stores" in current_text
    assert "explicitly new epoch-57 Landscape target" in current_text
    assert "epoch-51 Landscape stores" in current_text
    assert "audit-export-v4" in current_text
    assert "epoch-50 Landscape stores with compatible prior application access" in current_text
    assert "epoch-77 and epoch-78 Sessions stores" in current_text
    assert "preserved and refused before incompatible writes" in current_text
    assert "Do not recreate, delete, restamp or migrate them" in current_text
    assert "ordinary freeform composition" in current_text
    assert "older readers ignored those completion blockers" in current_text
    assert "Preserve epoch-75 stores" in current_text
    assert "explicitly new epoch-85 target" in current_text
    assert "both distinct epoch-76 contracts" in current_text
    assert "Quota API quantities are exact signed-64-bit decimal strings" in current_text
    assert "Proxy deployments must explicitly configure their trusted forwarding peers" in current_text
    release_086 = soup.select('[data-release="0.8.6"]')
    assert len(release_086) == 1
    assert "Sessions epoch 76" in release_086[0].get_text(" ", strip=True)
    assert "do not share session stores" in current_text
    release_082 = soup.select('[data-release="0.8.2"]')
    assert len(release_082) == 1
    historical_082_text = release_082[0].get_text(" ", strip=True)
    assert "Sessions epoch 71" in historical_082_text and "Landscape epoch 49" in historical_082_text
    assert "Upgrades from 0.8.1 kept both database epochs unchanged" in historical_082_text
    predecessor = soup.select('[data-release="0.8.1"]')
    assert len(predecessor) == 1
    predecessor_text = predecessor[0].get_text(" ", strip=True)
    assert "From 0.8.0 to 0.8.1" in predecessor_text
    assert "Sessions epoch 71" in predecessor_text and "Landscape epoch 49" in predecessor_text
    historical = soup.select('[data-release="0.8.0"]')
    assert len(historical) == 1
    historical_text = historical[0].get_text(" ", strip=True)
    assert "from 0.7.1 to 0.8.0" in historical_text
    assert "both database schemas" in historical_text and "coordinated recreation" in historical_text
    assert f"before installing {CURRENT_VERSION}" in html
    assert "If upgrading from 0.8.0 or earlier" in html
    assert "aws-ecs-deployment.md" in html


def test_theme_toggle_rerenders_replaced_lucide_icon() -> None:
    script = _text(WEBSITE / "site.js")
    set_icon = script.split("function setIcon()", maxsplit=1)[1].split("// --- copy", maxsplit=1)[0]

    assert "window.lucide.createIcons" in set_icon


def test_assurance_proof_uses_semantic_figure_markup() -> None:
    soup = _soup("assurance.html")
    proof = soup.find("figure", class_="term")

    assert proof is not None
    assert proof.find("figcaption") is not None
    assert not soup.find_all("h4")
