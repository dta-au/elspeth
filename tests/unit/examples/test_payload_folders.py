"""Every shipped example keeps its payloads beside its own audit database.

A Landscape database and its payload folder form a pair, and ELSPETH refuses a
folder that belongs to another database. Examples share one checkout, so each
config names its own folder, and whatever deletes a database deletes the folder
and the change journal of that database with it. Git ignores what a run writes and keeps the folders.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.engine import make_url

from elspeth.core.config import PayloadStoreSettings

_REPO_ROOT = Path(__file__).resolve().parents[3]

# Relative paths in a config resolve against the working directory. Examples
# run from the repository root, except for these.
_RUN_FROM_THEIR_OWN_DIRECTORY = frozenset({"azure_keyvault_secrets"})
# The container example mounts its directory here.
_CONTAINER_MOUNTS = {"threshold_gate_container": Path("/app/pipeline")}

# Launchers that start from a clean slate by deleting their audit databases.
_LAUNCHERS_THAT_DELETE_DATABASES = frozenset(
    {
        "ab_llm_experiment/run.sh",
        "chaosllm_endurance/run.sh",
        "chaosllm_sentiment/run.sh",
        "database_sink/run.sh",
        "document_review_panel/run.sh",
        "join_refused/run.sh",
        "multi_worker/run.sh",
        "multi_worker_showcase/run.sh",
        "reference_join_fork_llm/run.sh",
        "replay_verify/run.sh",
    }
)


@dataclass(frozen=True)
class _Config:
    name: str
    example: str
    database: Path
    payloads: Path
    names_its_folder: bool
    outputs: tuple[Path, ...]
    journals: tuple[Path, ...]


def _in_tree(root: Path, example: str, path: Path) -> Path:
    directory = root / "examples" / example
    if example in _CONTAINER_MOUNTS:
        return directory / path.relative_to(_CONTAINER_MOUNTS[example])
    base = directory if example in _RUN_FROM_THEIR_OWN_DIRECTORY else root
    return Path(os.path.normpath(base / path))


def _journal_files(landscape: dict[str, Any], database: Path) -> tuple[Path, ...]:
    """The change journals beside ``database``; a derived name has one more for each joined worker."""
    if not landscape.get("dump_to_jsonl", False):
        return ()
    if "dump_to_jsonl_path" in landscape:
        return (database.parent / landscape["dump_to_jsonl_path"],)
    return (database.with_suffix(".journal.jsonl"), database.with_suffix(".journal.0a1b.jsonl"))


def _output_files(sinks: dict[str, Any]) -> list[Path]:
    """The local files that the sinks of one config write."""
    files = []
    for sink in sinks.values():
        options = sink["options"]
        if "path" in options:
            files.append(Path(options["path"]))
        elif "url" in options and (database := make_url(options["url"]).database) is not None:
            files.append(Path(database))
    return files


def _shipped_configs(root: Path) -> list[_Config]:
    """Read every top-level example YAML that defines a pipeline."""
    configs = []
    for path in sorted((root / "examples").glob("*/*.y*ml")):
        settings = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(settings, dict) or "sinks" not in settings:
            continue
        example = path.parent.name
        database = make_url(settings["landscape"]["url"]).database
        assert database is not None, path
        database_file = _in_tree(root, example, Path(database))
        store = settings.get("payload_store", {})
        configs.append(
            _Config(
                name=f"{example}/{path.name}",
                example=example,
                database=database_file,
                payloads=_in_tree(root, example, Path(store["base_path"]))
                if "base_path" in store
                else root / PayloadStoreSettings().base_path,
                names_its_folder="base_path" in store,
                outputs=tuple(_in_tree(root, example, path) for path in _output_files(settings["sinks"])),
                journals=_journal_files(settings["landscape"], database_file),
            )
        )
    return configs


def test_every_config_names_a_payload_folder() -> None:
    configs = _shipped_configs(_REPO_ROOT)
    assert len(configs) > 100

    missing = [config.name for config in configs if not config.names_its_folder]

    assert not missing, (
        "These example configs use the default payload folder, which belongs to the first database that uses it. "
        "Add payload_store.base_path: examples/<example>/runs/payloads for an example with one database, "
        f"or examples/<example>/runs/payloads/<database> for one with several: {missing}"
    )


def test_payload_folder_lies_beside_its_database() -> None:
    for config in _shipped_configs(_REPO_ROOT):
        runs = config.database.parent
        assert runs.is_relative_to(_REPO_ROOT / "examples" / config.example), f"{config.name}: {config.database}"
        assert runs in config.payloads.parents, (
            f"{config.name}: payload_store.base_path must be a folder under {runs}, beside the database; it is {config.payloads}"
        )


def test_configs_share_a_payload_folder_exactly_when_they_share_a_database() -> None:
    folders: defaultdict[Path, set[Path]] = defaultdict(set)
    databases: defaultdict[Path, set[Path]] = defaultdict(set)
    for config in _shipped_configs(_REPO_ROOT):
        folders[config.database].add(config.payloads)
        databases[config.payloads].add(config.database)

    assert {db: used for db, used in folders.items() if len(used) > 1} == {}, "one database with several payload folders"
    assert {folder: used for folder, used in databases.items() if len(used) > 1} == {}, "one payload folder for several databases"
    nested = [(inner, outer) for inner in databases for outer in databases if outer in inner.parents]
    assert nested == [], "one payload folder inside another"


def _git(*arguments: str, paths: list[str] | None = None) -> set[str]:
    # No personal ignore file may stand in for the repository's own.
    command = ["git", "-c", "core.excludesFile=/dev/null", *arguments]
    result = subprocess.run(
        command, cwd=_REPO_ROOT, input=None if paths is None else "\n".join(paths), capture_output=True, text=True, check=False
    )
    assert result.returncode == 0 or (paths is not None and result.returncode == 1), result.stderr
    return set(result.stdout.splitlines())


def test_git_ignores_what_a_run_writes_and_keeps_its_folders() -> None:
    configs = _shipped_configs(_REPO_ROOT)
    written = sorted(
        {
            str(path.relative_to(_REPO_ROOT))
            for config in configs
            for path in (
                *(Path(f"{config.database}{suffix}") for suffix in ("", "-wal", "-shm")),
                config.payloads / ".elspeth-payload-identity",
                config.payloads / "ab" / "content",
                *config.outputs,
                *config.journals,
            )
        }
    )
    tracked = _git("ls-files", "examples")
    payloads = {config.payloads.relative_to(_REPO_ROOT) for config in configs}
    folders = {path.parent.relative_to(_REPO_ROOT) for config in configs for path in (config.database, *config.outputs)}

    assert set(written) - _git("check-ignore", "--no-index", "--stdin", paths=written) == set(), "not ignored by git"
    assert [path for path in tracked if path.endswith((".db", ".db-wal", ".db-shm"))] == []
    assert [path for path in tracked if payloads & set(Path(path).parents)] == [], "tracked files in a payload folder"
    assert sorted(str(folder) for folder in folders if f"{folder}/.gitkeep" not in tracked) == [], "folders without a tracked .gitkeep"


def _deleted_databases(configs: list[_Config], output: str) -> set[str]:
    """Configs whose database is gone, once each payload folder and journal shared its fate."""
    for config in configs:
        for owned in (config.payloads, *config.journals):
            assert owned.exists() == config.database.exists(), f"{config.name}: {owned}\n{output}"
    return {config.name for config in configs if not config.database.exists()}


def _plant_runs(configs: list[_Config]) -> list[Path]:
    """Create each config's database and payload folder, and files that no reset owns."""
    bystanders = []
    for config in configs:
        config.payloads.mkdir(parents=True, exist_ok=True)
        (config.payloads / "stored").write_text("payload", encoding="utf-8")
        config.database.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            Path(f"{config.database}{suffix}").write_text("database", encoding="utf-8")
        for journal in config.journals:
            journal.write_text("journal", encoding="utf-8")
        runs = config.database.parent
        for bystander in (runs / ".gitkeep", runs / "payloads-of-mine" / "kept", runs.parent / "kept"):
            bystander.parent.mkdir(exist_ok=True)
            bystander.write_text("kept", encoding="utf-8")
            bystanders.append(bystander)
    return bystanders


def test_reset_deletes_each_database_with_its_payload_folder(tmp_path: Path) -> None:
    shutil.copytree(_REPO_ROOT / "examples", tmp_path / "examples", ignore=shutil.ignore_patterns("runs*", "output*", "payloads", "input*"))
    configs = _shipped_configs(tmp_path)
    bystanders = _plant_runs(configs)

    result = subprocess.run(["bash", str(tmp_path / "examples" / "reset.sh")], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stdout + result.stderr
    deleted = _deleted_databases(configs, result.stdout)
    assert {"threshold_gate/settings.yaml", "ab_llm_experiment/settings_models.yaml", "pdf_rasterize/settings.yaml"} <= deleted
    assert {config.name for config in configs if config.journals} <= deleted
    assert all(path.exists() for path in bystanders)


def _stub(path: Path, status: int) -> None:
    path.write_text(f"#!/usr/bin/env bash\nexit {status}\n", encoding="utf-8")
    path.chmod(0o755)


def test_launchers_delete_each_database_with_its_payload_folder(tmp_path: Path) -> None:
    """Run every launcher up to its first real command and compare what it deleted."""
    deleting = set()
    for launcher in sorted((_REPO_ROOT / "examples").glob("*/*.sh")):
        example = launcher.parent.name
        name = f"{example}/{launcher.name}"
        root = tmp_path / f"{example}-{launcher.stem}"
        shutil.copytree(launcher.parent, root / "examples" / example, ignore=shutil.ignore_patterns("runs*", "output*", "payloads"))
        shutil.copy(_REPO_ROOT / "examples" / "chaosllm_env.sh", root / "examples")
        tools = root / ".venv" / "bin"
        tools.mkdir(parents=True)
        for tool, status in {"python": 0, "sqlite3": 0, "sleep": 0, "curl": 1, "elspeth": 1, "chaosllm": 1}.items():
            _stub(tools / tool, status)
        configs = _shipped_configs(root)
        bystanders = _plant_runs(configs)

        result = subprocess.run(
            ["bash", str(root / "examples" / example / launcher.name)],
            cwd=root,
            env={"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(root), "ELSPETH_FINGERPRINT_KEY": "example-launcher-test"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )

        output = f"{name}\n{result.stdout}{result.stderr}"
        gone = _deleted_databases(configs, output)
        assert all(path.exists() for path in bystanders), output
        if gone:
            deleting.add(name)

    assert deleting == _LAUNCHERS_THAT_DELETE_DATABASES
