"""The image scan trusts a result only when its controls and every target passed.

The fake below stands in for Docker, git and gh at the process boundary. The scanner
answers are recorded ones, cut to the fields that the script reads.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from scripts import scan_image_advisories as advisories

ROOT = Path(__file__).resolve().parents[4]
ANSWERS = json.loads((Path(__file__).parent / "fixtures/image_advisory_answers.json").read_bytes())
IGNORE = (ROOT / ".trivyignore.yaml").read_text(encoding="utf-8")
NOW = datetime(2027, 1, 3, 12, tzinfo=UTC)
CONTROLS = json.loads((advisories.CONTROLS / "controls.json").read_bytes())
ALL_FILES = {f"{name}.sarif" for name in (*advisories.CATEGORIES["released"], *advisories.CATEGORIES["next"])}
ACCEPTED = 8  # findings of the recorded main image, all named in IGNORE


class World:
    """Our registry, repository and scanner, as the script sees them through subprocess.run."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = copy.deepcopy(ANSWERS)
        self.updated = NOW - timedelta(hours=10)
        self.newest = "v0.8.22"
        self.branches = ["release/0.8.15-date", "release/0.8.19", "release/0.8.22", "release/0.8.23", "release/1.0.0-date", "release/queue"]
        self.ignored = {"v0.8.22": IGNORE, "release/0.8.23": IGNORE}
        self.broken: Callable[[list[str]], bool] = lambda command: False
        self.commands: list[list[str]] = []
        self.images: dict[str, str] = {}

    def run(self, command: tuple[str, ...], **options: Any) -> subprocess.CompletedProcess[bytes]:
        words = list(command)
        self.commands.append(words)
        assert options["capture_output"] and options["check"]
        assert ("GH_TOKEN" in options["env"]) == (words[0] == "gh")
        if self.broken(words):
            raise subprocess.CalledProcessError(1, words, b"", b"libxml2 CVE-2026-6653")
        reply = b""
        if words[0] == "gh":
            reply = self.github(words[-1]) if words[2] != "--paginate" else self.github(words[3])
        elif words[0] == "git":
            self.checkout(Path(words[-1]), words[words.index("--branch") + 1])
        elif words[1:3] == ["buildx", "imagetools"]:
            reply = self.index(words[-1])
        elif words[1:3] == ["buildx", "build"]:
            archive = Path(words[words.index("--output") + 1].removeprefix("type=docker,dest="))
            archive.write_text("gateway" if Path(words[-1]).name == "gateway" else "next-main")
        else:
            self.trivy(words)
        return subprocess.CompletedProcess(words, 0, reply, b"private diagnostic")

    def github(self, endpoint: str) -> bytes:
        if endpoint == "repos/dta-au/elspeth/releases/latest":
            return json.dumps({"tag_name": self.newest}).encode()
        assert endpoint == "repos/dta-au/elspeth/git/matching-refs/heads/release/"
        pages = [[{"ref": f"refs/heads/{name}"}] for name in self.branches] or [[]]
        return "\n".join(map(json.dumps, pages)).encode()

    def checkout(self, folder: Path, ref: str) -> None:
        (folder / "gateway").mkdir(parents=True)
        (folder / "Dockerfile").write_bytes((ROOT / "Dockerfile").read_bytes())
        if ref in self.ignored:
            (folder / ".trivyignore.yaml").write_text(self.ignored[ref], encoding="utf-8")

    def index(self, reference: str) -> bytes:
        repository = reference.partition(":")[0]
        rows = []
        for system, machine in (("linux", "amd64"), ("linux", "arm64"), ("unknown", "unknown")):
            digest = f"sha256:{hashlib.sha256((repository + machine).encode()).hexdigest()}"
            self.images[f"{repository}@{digest}"] = "main" if repository == advisories.IMAGES["main"] else "gateway"
            rows.append({"digest": digest, "platform": {"os": system, "architecture": machine}})
        return json.dumps({"manifests": rows}).encode()

    def trivy(self, words: list[str]) -> None:
        mounts = dict(reversed(re.findall(r"source=(.+),target=(.+)", word)[0]) for word in words if word.startswith("type=bind"))

        def path(name: str) -> Path:
            return Path(mounts["/work"]) / Path(name).name

        if "--download-db-only" in words:
            (Path(mounts["/work"]) / "cache/db").mkdir(parents=True)
            metadata = json.dumps({"UpdatedAt": self.updated.isoformat()})
            (Path(mounts["/work"]) / "cache/db/metadata.json").write_text(metadata)
        elif "image" in words:
            image = path(words[-1]).read_text() if "--input" in words else self.images[words[-1]]
            path(words[words.index("--output") + 1]).write_text(image)
        else:
            text = path(words[-1]).read_text()
            report = copy.deepcopy(self.answers[text if text in self.answers else Path(words[-1]).name.removesuffix(".cdx.json")])
            ignored = path(words[words.index("--ignorefile") + 1]).read_text() if "--ignorefile" in words else ""
            wanted = words[words.index("--severity") + 1].split(",") if "--severity" in words else list(advisories.SCORES)
            for result in report["Results"]:
                rows = [row for row in result["Vulnerabilities"] if row["VulnerabilityID"] not in ignored and row["Severity"] in wanted]
                result["Vulnerabilities"] = rows
            path(words[words.index("--output") + 1]).write_text(json.dumps(report))


class Runner:
    def __init__(self, folder: Path) -> None:
        self.world, self.results, self.work = World(), folder / "results", folder / "work"
        self.work.mkdir()

    def __call__(self, *arguments: str) -> int:
        command = ["scan", *arguments, "--work", str(self.work), "--results", str(self.results)]
        with patch.object(advisories.subprocess, "run", side_effect=self.world.run):
            return advisories.main(command, now=NOW)

    def findings(self, category: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = json.loads((self.results / f"{category}.sarif").read_bytes())["runs"][0]["results"]
        return found

    def refused(self) -> bool:
        """No result file, not even a partial one; the work folder stays for a look."""
        return [path.name for path in self.work.parent.iterdir()] == ["work"] and len(list(self.work.glob("*/error.log"))) == 1


@pytest.fixture
def scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Runner:
    monkeypatch.setenv("GH_TOKEN", "x")
    return Runner(tmp_path)


def test_full_scan_writes_every_file_and_cleans_up(scan: Runner) -> None:
    assert scan("--targets", "released,next") == 0
    assert {path.name for path in scan.results.iterdir()} == ALL_FILES
    assert list(scan.work.iterdir()) == []
    images = [words[-1] for words in scan.world.commands if "image" in words and "--input" not in words]
    assert len(set(images)) == 5  # two images on two platforms, and the database download
    for path in scan.results.iterdir():
        run = json.loads(path.read_bytes())["runs"][0]
        assert run["automationDetails"]["id"] == f"{path.stem}/"
        assert run["results"] == []


@pytest.mark.parametrize(
    ("without", "left"), [("v0.8.22", {"released-main-amd64", "released-main-arm64"}), ("release/0.8.23", {"next-main"})]
)
def test_exceptions_come_from_the_scanned_tree_and_never_reach_the_gateway(scan: Runner, without: str, left: set[str]) -> None:
    del scan.world.ignored[without]
    scan.world.answers["gateway"]["Results"][0]["Vulnerabilities"] = ANSWERS["main"]["Results"][0]["Vulnerabilities"]
    assert scan("--targets", "released,next") == 0
    counts = {path.stem: len(scan.findings(path.stem)) for path in scan.results.iterdir()}
    gateways = {"released-gateway-amd64", "released-gateway-arm64", "next-gateway"}
    assert counts == {name: ACCEPTED if name in left | gateways else 0 for name in counts}


CALLS = [f"{command} -{name.removesuffix('.sarif')}.cdx.json" for command in ("image", "sbom") for name in sorted(ALL_FILES)]


@pytest.mark.parametrize("call", [*CALLS, "gh", "git", "imagetools", "--no-cache", "--download-db-only"])
def test_one_failed_call_means_no_result(scan: Runner, call: str, capsys: pytest.CaptureFixture[str]) -> None:
    scan.world.broken = lambda words: all(any(part in word for word in words) for part in call.split())
    assert scan("--targets", "released,next") == 1
    assert scan.refused()
    assert "libxml2" not in "".join(capsys.readouterr())


def test_an_image_without_one_platform_means_no_result(scan: Runner) -> None:
    whole = scan.world.index
    with patch.object(scan.world, "index", lambda reference: whole(reference).replace(b'"arm64"', b'"other"')):
        assert scan("--targets", "released") == 1
    assert scan.refused()


def test_a_missing_target_or_an_unreadable_finding_means_no_result(tmp_path: Path, scan: Runner) -> None:
    with patch.object(advisories.Scan, "targets", return_value=iter(())):
        assert scan("--targets", "released") == 1
    assert scan.refused()
    unreadable = {"PkgName": "a", "VulnerabilityID": "CVE-1", "InstalledVersion": "1", "Severity": "HIGH", "Title": 5}
    scan.work = tmp_path / "work/second"
    scan.work.mkdir()
    scan.world.answers["gateway"]["Results"][0]["Vulnerabilities"] = [unreadable]
    assert scan("--targets", "released") == 1
    assert [path.name for path in tmp_path.iterdir()] == ["work"]


KNOWN = [
    (row["list"].removesuffix(".cdx.json"), package, advisory)
    for row in CONTROLS["controls"]
    for package, known in row["must_find"].items()
    for advisory in known
]


@pytest.mark.parametrize(("control", "package", "advisory"), KNOWN)
def test_control_without_one_known_finding(scan: Runner, control: str, package: str, advisory: str) -> None:
    for result in scan.world.answers[control]["Results"]:
        rows = result["Vulnerabilities"]
        result["Vulnerabilities"] = [row for row in rows if (row["PkgName"], row["VulnerabilityID"]) != (package, advisory)]
    assert scan("--targets", "released") == 1
    assert scan.refused()


def test_control_list_of_another_base_release_proves_nothing(scan: Runner) -> None:
    scan.world.answers["alpine-3.24"]["Metadata"]["OS"].update(Name="3.25.1")
    assert scan("--targets", "released") == 1
    assert scan.refused()


def test_results_that_cannot_be_finished_leave_nothing_behind(scan: Runner, tmp_path: Path) -> None:
    with patch.object(Path, "rename", side_effect=OSError("disk full")):
        assert scan("--targets", "released") == 1
    assert [path.name for path in tmp_path.iterdir()] == ["work"]


def test_control_that_expects_nothing_proves_nothing(scan: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    controls = shutil.copytree(advisories.CONTROLS, tmp_path / "work/controls")
    rows = [{**row, "must_find": {}} for row in CONTROLS["controls"]]
    (controls / "controls.json").write_text(json.dumps({**CONTROLS, "controls": rows}))
    monkeypatch.setattr(advisories, "CONTROLS", controls)
    assert scan("--targets", "released") == 1


@pytest.mark.parametrize(
    ("age", "code", "text"),
    [
        (timedelta(hours=35), 0, "UTC\n"),
        (timedelta(hours=36), 0, "36 hours old"),
        (timedelta(hours=96), 0, "96 hours old"),
        (timedelta(hours=96, seconds=1), 1, "96 hours"),
        (timedelta(seconds=-1), 1, "96 hours"),
    ],
)
def test_database_age(scan: Runner, age: timedelta, code: int, text: str, capsys: pytest.CaptureFixture[str]) -> None:
    scan.world.updated = NOW - age
    assert scan("--targets", "released") == code
    assert text in "".join(capsys.readouterr())
    assert scan.refused() == (code == 1)


DAMAGE: dict[str, Callable[[dict[str, Any]], None]] = {
    "other base release": lambda report: report["Metadata"]["OS"].update(Name="12.9"),
    "longer base release": lambda report: report["Metadata"]["OS"].update(Name="130.1"),
    "other system": lambda report: report["Metadata"]["OS"].update(Family="ubuntu"),
    "no system": lambda report: report["Metadata"].pop("OS"),
    "no system packages": lambda report: report["Results"][0].update(Packages=[]),
    "no python packages": lambda report: report["Results"].pop(),
}


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE.keys())
def test_unknown_or_empty_image_means_no_result(scan: Runner, damage: Callable[[dict[str, Any]], None]) -> None:
    damage(scan.world.answers["main"])
    assert scan("--targets", "released") == 1
    assert scan.refused()


@pytest.mark.parametrize("package", ["libxml2", "libxslt1.1", "liblzma5", "libgcrypt20", "libgpg-error0", "tini"])
def test_every_copied_debian_package_must_be_listed(scan: Runner, package: str) -> None:
    packages = scan.world.answers["next-main"]["Results"][0]["Packages"]
    packages.remove({"Name": package})
    assert scan("--targets", "next") == 1
    assert scan.refused()


def test_every_open_release_branch_is_scanned_and_main_only_without_one(scan: Runner, tmp_path: Path) -> None:
    def scanned() -> list[str]:
        return [words[words.index("--branch") + 1] for words in scan.world.commands if words[0] == "git"]

    scan.world.branches.append("release/0.9.0")
    assert scan("--targets", "next") == 0
    assert scanned() == ["release/0.8.23", "release/0.9.0"]
    found = scan.findings("next-main")  # only 0.9.0 has no exceptions
    assert len(found) == ACCEPTED
    assert all("release/0.9.0 (" in row["message"]["text"] and "release/0.8.23" not in row["message"]["text"] for row in found)
    scan.world.commands.clear()
    scan.world.branches = ["release/0.8.15-date", "release/0.8.22", "release/1.0.0-date"]
    scan.results = tmp_path / "second"
    assert scan("--targets", "next") == 0
    assert scanned() == ["main"]


@pytest.mark.parametrize("target", ["released", "next"])
def test_release_without_a_version_means_no_result(scan: Runner, target: str) -> None:
    scan.world.newest = "nightly"
    assert scan("--targets", target) == 1
    assert scan.refused()


def test_log_names_no_finding(scan: Runner, capsys: pytest.CaptureFixture[str]) -> None:
    scan.world.ignored.clear()
    assert scan("--targets", "released,next") == 0
    output = "".join(capsys.readouterr())
    assert "released-main-arm64 v0.8.22 sha256:" in output
    assert output.endswith("complete\n")
    rows = [row for report in ANSWERS.values() for result in report["Results"] for row in result["Vulnerabilities"]]
    assert not [word for row in rows for word in (row["VulnerabilityID"], row["PkgName"], row["InstalledVersion"]) if word in output]
    assert str(ACCEPTED) not in re.sub(r"sha256:\w+|0\.8\.2\d|[\d-]+ [\d:]+ UTC", "", output)


def test_local_tree(scan: Runner, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    scan.world.checkout(tmp_path / "work/tree", "v0.8.22")
    tree = ("--tree", str(tmp_path / "work/tree"))
    assert scan(*tree, "--fail-on-findings") == 0
    (tmp_path / "work/tree/.trivyignore.yaml").unlink()
    scan.results = tmp_path / "second"
    assert scan(*tree) == 0
    assert "CVE" not in capsys.readouterr().out
    scan.results = tmp_path / "third"
    assert scan(*tree, "--fail-on-findings", "--show-findings") == 3
    assert capsys.readouterr().out.count("CVE") == ACCEPTED


def test_severities_and_alert_grades(scan: Runner, tmp_path: Path) -> None:
    rows = scan.world.answers["gateway"]["Results"][0]["Vulnerabilities"]
    base = {"InstalledVersion": "1", "Title": "t", "VulnerabilityID": "CVE-1"}
    rows += [{**base, "PkgName": name, "Severity": grade} for name, grade in (("a", "CRITICAL"), ("b", "HIGH"), ("c", "MEDIUM"))]
    scan.world.checkout(tmp_path / "work/tree", "v0.8.22")
    assert scan("--tree", str(tmp_path / "work/tree")) == 0
    found = json.loads((scan.results / "next-gateway.sarif").read_bytes())["runs"][0]
    assert sorted(row["message"]["text"][0] for row in found["results"]) == ["a", "b"]
    assert len({row["partialFingerprints"]["primaryLocationLineHash"] for row in found["results"]}) == 2
    assert [float(rule["properties"]["security-severity"]) >= 9 for rule in found["tool"]["driver"]["rules"]] == [True]
    assert advisories.SCORES["CRITICAL"] >= 9 > advisories.SCORES["HIGH"] >= 7 > advisories.SCORES["MEDIUM"]
    scan.results = tmp_path / "second"
    assert scan("--tree", str(tmp_path / "work/tree"), "--all-severities") == 0
    assert len(scan.findings("next-gateway")) == 3


def test_scanner_and_builds_run_as_ordered(scan: Runner) -> None:
    assert scan("--targets", "released,next") == 0
    runs = [words for words in scan.world.commands if words[:2] == ["docker", "run"]]
    assert all(CONTROLS["scanner"] in words and words[words.index("--user") + 1] != "0:0" for words in runs)
    assert all("--skip-db-update" in words for words in runs if "--download-db-only" not in words)
    builds = [words for words in scan.world.commands if words[:3] == ["docker", "buildx", "build"]]
    assert len(builds) == 2
    assert all("--no-cache" in words for words in builds)


def test_control_lists_hold_packages_but_no_findings() -> None:
    assert re.fullmatch(r"aquasec/trivy@sha256:[0-9a-f]{64}", CONTROLS["scanner"])
    for row in CONTROLS["controls"]:
        path = advisories.CONTROLS / row["list"]
        bom = json.loads(path.read_bytes())
        assert "vulnerabilities" not in bom
        assert path.stat().st_size < 1000 * 1024
        names = {part["name"] for part in bom["components"]}
        assert {row["family"], *row["must_find"]} <= names


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (" AS runtime\n", "\n"),
        ("WORKDIR /app\n", "WORKDIR /app\nFROM --platform=linux/amd64 scratch\n"),
        (" AS builder\n", " AS other\n"),
        ("for pkg in libxml2", "for item in libxml2"),
        ("status.d/tini", "status.d/tini; cp x /runtime-root/var/lib/dpkg/status.d/other"),
        ("WORKDIR /app\n", "WORKDIR /app\nFROM scratch\n"),
        ("@sha256:c366", "@sha256:"),
        ("WORKDIR /app\n", "WORKDIR /app\nRUN apt-get update && apt-get install -y other\n"),
        ("WORKDIR /app\n", "WORKDIR /app\nRUN apt-get upgrade -y\n"),
        ("apt-get install", "apt install"),
    ],
)
def test_a_changed_dockerfile_is_refused(old: str, new: str) -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    build, _packages = advisories.next_main_build(text)
    last = [line for line in text.splitlines() if line.startswith("FROM ")][-1]
    assert build.splitlines()[-2] == last.removesuffix(" AS runtime")
    # The packages come from the same instruction as in the real image, so they have the same versions.
    install = build[build.index("RUN ") : build.index("\nRUN mkdir")]
    assert "apt-get install" in install
    assert f"\n{install}\n" in text
    assert build.count("apt-get") == install.count("apt-get")
    assert old in text
    with pytest.raises(advisories.Untrusted):
        advisories.next_main_build(text.replace(old, new))


USAGE = ["scan", "scan --targets other --results new", "scan --targets next", "scan --targets next --tree . --results new"]
USAGE += [
    "scan --targets next --results new --show-findings",
    "scan --tree . --results .",
    "scan --tree absent",
    "other",
]


@pytest.mark.parametrize("arguments", USAGE)
def test_bad_usage(arguments: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    with patch.object(advisories.subprocess, "run") as run, pytest.raises(SystemExit) as stop:
        advisories.main(arguments.split())
    assert stop.value.code == 2
    run.assert_not_called()


def test_no_work_folder_is_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TMPDIR", raising=False)
    with patch.object(advisories.subprocess, "run", side_effect=AssertionError), pytest.raises(SystemExit) as stop:
        advisories.main(["scan", "--tree", "."])
    assert stop.value.code == 2


RUNS = "actions/workflows/advisory-scan.yaml/runs?branch=main&per_page=100"
JOBS = "actions/runs/12/jobs?filter=all&per_page=100"
HIGH = "code-scanning/alerts?ref=main&state=open&severity=high&per_page=100"
CRITICAL = "code-scanning/alerts?ref=main&state=open&severity=critical&per_page=100"


def replies(age: timedelta = timedelta(hours=2)) -> dict[str, Any]:
    # External GitHub API pages, including a workflow with a failed notification.
    return {
        RUNS: [{"workflow_runs": [{"id": 12, "updated_at": NOW.isoformat(), "conclusion": "failure"}]}],
        JOBS: [
            {
                "jobs": [
                    {"name": "scan", "conclusion": "success", "completed_at": (NOW - age).isoformat()},
                    {"name": "new-findings", "conclusion": "failure"},
                ]
            }
        ],
        HIGH: [[]],
        CRITICAL: [[]],
    }


def status(answers: dict[str, Any]) -> int:
    def read(command: tuple[str, ...], **options: object) -> subprocess.CompletedProcess[bytes]:
        assert command[:3] == ("gh", "api", "--paginate")
        assert options["capture_output"] is True
        assert options["check"] is True
        reply = answers[command[3].removeprefix("repos/dta-au/elspeth/")]
        if isinstance(reply, Exception):
            raise reply
        # gh prints the pages one after the other.
        data = reply if isinstance(reply, bytes) else "\n".join(map(json.dumps, reply)).encode()
        return subprocess.CompletedProcess(command, 0, data, b"private diagnostic")

    with patch.object(advisories.subprocess, "run", side_effect=read):
        return advisories.main(["status"], now=NOW)


@pytest.mark.parametrize(("seconds", "expected"), [(0, 0), (1, 1)])
def test_age_of_successful_job_even_when_notification_failed(seconds: int, expected: int, capsys: pytest.CaptureFixture[str]) -> None:
    assert status(replies(timedelta(hours=48, seconds=seconds))) == expected
    output = capsys.readouterr()
    assert "2880 minutes ago" in output.out
    assert ("older than 48 hours" in output.out) == (expected == 1)
    assert output.err == ""


def test_successful_notification_does_not_count_as_scan() -> None:
    answers = replies()
    answers[JOBS] = [
        {
            "jobs": [
                {"name": "scan", "conclusion": "failure"},
                {"name": "new-findings", "conclusion": "success", "completed_at": NOW.isoformat()},
            ]
        }
    ]
    assert status(answers) == 1


def test_no_run_is_stale() -> None:
    answers = replies()
    answers[RUNS] = [{"workflow_runs": []}]
    assert status(answers) == 1


def test_latest_success_across_pages_and_reruns() -> None:
    answers = replies(timedelta(days=4))
    answers[RUNS] = [{"workflow_runs": [{"id": n, "updated_at": NOW.isoformat()}]} for n in (12, 11)]
    answers["actions/runs/11/jobs?filter=all&per_page=100"] = [
        {"jobs": [{"name": "scan", "conclusion": "failure"}]},
        {"jobs": [{"name": "scan", "conclusion": "success", "completed_at": NOW.isoformat()}]},
    ]
    assert status(answers) == 0


@pytest.mark.parametrize("endpoint", [HIGH, CRITICAL])
@pytest.mark.parametrize(
    "category",
    ["released-main-amd64", "released-main-arm64", "released-gateway-amd64", "released-gateway-arm64", "next-main", "next-gateway"],
)
def test_image_alert_on_later_page_is_private(endpoint: str, category: str, capsys: pytest.CaptureFixture[str]) -> None:
    answers = replies()
    answers[endpoint] = [
        [{"most_recent_instance": {"category": "unrelated"}}],
        [{"most_recent_instance": {"category": category}, "rule": {"id": "private-rule", "description": "private package"}}],
    ]
    assert status(answers) == 1
    output = capsys.readouterr()
    assert output.out == "Last successful scan was 120 minutes ago.\nReview open image alerts.\n"
    assert output.err == ""


def test_unrelated_category_does_not_count() -> None:
    answers = replies()
    answers[HIGH] = [[{"most_recent_instance": {"category": "next-main-extra"}}]]
    assert status(answers) == 0


def test_partial_alert_response_is_unreadable() -> None:
    answers = replies()
    answers[HIGH] = [[{"most_recent_instance": {"category": "next-main"}}]]
    answers[CRITICAL] = [[{"most_recent_instance": {}}]]
    assert status(answers) == 2


@pytest.mark.parametrize("endpoint", [RUNS, JOBS, HIGH, CRITICAL])
@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError(),
        subprocess.CalledProcessError(1, "gh", stderr=b"private"),
        subprocess.TimeoutExpired("gh", 60),
        b"invalid",
        [],
        [{}],
    ],
)
def test_unreadable_status_is_never_good(endpoint: str, error: object, capsys: pytest.CaptureFixture[str]) -> None:
    answers = replies()
    answers[endpoint] = error
    assert status(answers) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "Cannot read advisory status from GitHub.\n"


@pytest.mark.parametrize("timestamp", [None, "unreadable", "2027-01-03", "2027-01-04T00:00:00Z"])
def test_invalid_completion_time(timestamp: str | None) -> None:
    answers = replies()
    answers[JOBS] = [{"jobs": [{"name": "scan", "conclusion": "success", "completed_at": timestamp}]}]
    assert status(answers) == 2
