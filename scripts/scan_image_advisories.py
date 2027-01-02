"""Compare our published and our next container images with the public advisory database.

scan    Checks the database against old package lists with known findings, then every
        image. It writes all result files or none: an incomplete result would close
        alerts that are still true. Exit 0 trusted, 1 not trusted, 2 bad usage,
        3 trusted with findings (only with --fail-on-findings).
status  Reads the age of the last good scan and the open alerts from GitHub. Exit 0
        good and nothing open, 1 older than 48 hours or an open alert, 2 unreadable.

The log may be public. It names images and base releases, never a package, an advisory
or a count. Only the result files and --show-findings do.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPOSITORY = "dta-au/elspeth"
IMAGES = {"main": "ghcr.io/dta-au/elspeth", "gateway": "ghcr.io/dta-au/elspeth-llm-gateway"}
CONTROLS = Path(__file__).resolve().parent.parent / "config/cicd/image_advisory_controls"
MAX_AGE = timedelta(hours=48)
# The result files, which are also the alert categories on GitHub, and the file an alert points to.
CATEGORIES = {
    "released": {
        "released-main-amd64": "Dockerfile",
        "released-main-arm64": "Dockerfile",
        "released-gateway-amd64": "gateway/Dockerfile",
        "released-gateway-arm64": "gateway/Dockerfile",
    },
    "next": {"next-main": "Dockerfile", "next-gateway": "gateway/Dockerfile"},
}
OFFLINE = ("--skip-db-update", "--skip-version-check", "--cache-backend", "memory")
# GitHub grades an alert by this number: over 9.0 critical, from 7.0 high, from 4.0 medium.
SCORES = {"CRITICAL": 9.5, "HIGH": 8.0, "MEDIUM": 5.0, "LOW": 2.0, "UNKNOWN": 0.1}


class Untrusted(Exception):
    """The scan must not be used. The text is printed, so it never names a finding."""


class Outside:
    """Every call that leaves this process. Its output, diagnostics included, stays out of the log."""

    def run(self, *command: str, timeout: float | None = None) -> bytes:
        # Only gh gets the GitHub token. Builds, clones and the scanner work without one.
        keep = {name: value for name, value in os.environ.items() if command[0] == "gh" or name not in ("GH_TOKEN", "GITHUB_TOKEN")}
        return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=timeout, env=keep).stdout

    def github(self, endpoint: str, *options: str) -> list[Any]:
        """The pages of one answer. gh prints them one after the other."""
        text, pages = self.run("gh", "api", *options, f"repos/{REPOSITORY}/{endpoint}", timeout=60).decode().strip(), []
        while text:
            page, end = json.JSONDecoder().raw_decode(text)
            pages.append(page)
            text = text[end:].lstrip()
        if not pages:
            raise ValueError("Missing response")
        return pages

    def rows(self, endpoint: str, collection: str | None = None) -> Iterator[dict[str, Any]]:
        for page in self.github(endpoint, "--paginate"):
            rows = page if collection is None else page[collection]
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("Invalid response")
            yield from rows

    def newest_release(self) -> str:
        return str(self.github("releases/latest")[0]["tag_name"])

    def image_index(self, reference: str) -> bytes:
        return self.run("docker", "buildx", "imagetools", "inspect", "--raw", reference)

    def clone(self, ref: str, folder: Path) -> None:
        self.run("git", "clone", "--quiet", "--depth", "1", "--branch", ref, f"https://github.com/{REPOSITORY}.git", str(folder))

    def build(self, context: Path, dockerfile: Path, archive: Path, *arguments: str) -> None:
        # No cache: the package versions are resolved while the image is built.
        output = f"type=docker,dest={archive}"
        options = ("--no-cache", "--provenance=false", "--platform", "linux/amd64", "--file", str(dockerfile), "--output", output)
        self.run("docker", "buildx", "build", *options, *arguments, str(context))

    def trivy(self, scanner: str, work: Path, *arguments: str) -> None:
        options = ("--rm", "--user", f"{os.getuid()}:{os.getgid()}", "--mount", f"type=bind,source={work},target=/work")
        self.run("docker", "run", *options, scanner, "--cache-dir", "/work/cache", *arguments)


@dataclass(frozen=True)
class Target:
    category: str
    name: str
    source: tuple[str, ...]  # what Trivy reads: a registry reference or an archive
    exceptions: Path | None = None
    packages: frozenset[str] = frozenset()  # system packages that the list must contain
    python: bool = True  # the list must contain Python packages


def version(text: str, prefix: str) -> tuple[int, ...] | None:
    match = re.fullmatch(re.escape(prefix) + r"(\d+)\.(\d+)\.(\d+)", text)
    return tuple(map(int, match.groups())) if match else None


def next_main_build(dockerfile: str) -> tuple[str, frozenset[str]]:
    """A small build with the system packages of the next main image, and the names of the added ones.

    The main image is its runtime base plus the Debian packages whose records the
    builder stage copies. Both are read here, so no second list has to be kept.
    The install instruction is taken over as it stands: naming a package that the
    base already has would upgrade it, and the next image would not.
    """
    stages = re.findall(r"^FROM (\S+)(?: AS (\S+))?$", dockerfile, re.MULTILINE)
    bases = {name: base for base, name in stages if re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", base)}
    loops = re.findall(r"^ *for pkg in ([a-z0-9.+ -]+); do \\$", dockerfile, re.MULTILINE)
    records = re.findall(r'dpkg-query -s (\S+) > "?/runtime-root/var/lib/dpkg/status\.d/', dockerfile)
    installs = re.findall(r"^RUN (?:.*\\\n)*?.*\bapt-get install\b(?:.*\\\n)*.*$", dockerfile, re.MULTILINE)
    single = [name for name in records if re.fullmatch(r"[a-z0-9][a-z0-9.+-]+", name)]
    complete = len(stages) == len(re.findall(r"^\s*FROM\b", dockerfile, re.MULTILINE | re.IGNORECASE))
    complete = complete and len(records) == dockerfile.count("status.d/") == len(single) + 1 and '"$pkg"' in records
    complete = complete and len(installs) == 1 and installs[0].count("apt-get") == dockerfile.count("apt-get")
    if not complete or len(loops) != 1 or "builder" not in bases or "runtime" not in bases or stages[-1][1] != "runtime":
        raise Untrusted("the Dockerfile no longer has the lines this scan reads")
    names = [*single, *loops[0].split()]
    return (
        f"FROM {bases['builder']} AS packages\n"
        f"{installs[0]}\nRUN mkdir -p /out/var/lib/dpkg/status.d && "
        f'for name in {" ".join(names)}; do dpkg-query -s "$name" > "/out/var/lib/dpkg/status.d/$name" || exit 1; done\n'
        f"FROM {bases['runtime']}\nCOPY --from=packages /out/ /\n"
    ), frozenset(names)


def listed(report: dict[str, Any], kind: str) -> set[str]:
    results = [result for result in report.get("Results", []) if kind in (result["Class"], result["Type"])]
    return {package["Name"] for result in results for package in result.get("Packages", [])}


def found(report: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    rows = [row for result in report.get("Results", []) for row in result.get("Vulnerabilities", [])]
    return {(row["PkgName"], row["VulnerabilityID"]): row for row in rows}


class Scan:
    def __init__(self, outside: Outside, work: Path, now: datetime, *, all_severities: bool = False) -> None:
        self.outside, self.work, self.now, self.all_severities = outside, work, now, all_severities
        self.settings = json.loads((CONTROLS / "controls.json").read_bytes())
        self.step = "settings"
        self.number = itertools.count(1)
        self.findings: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}

    def trivy(self, *arguments: str) -> None:
        self.outside.trivy(self.settings["scanner"], self.work, *arguments)

    def open_database(self) -> None:
        self.step = "advisory database"
        self.trivy("image", "--download-db-only")
        updated = datetime.fromisoformat(json.loads((self.work / "cache/db/metadata.json").read_bytes())["UpdatedAt"])
        age, limits = self.now - updated, self.settings["database_age_hours"]
        if not timedelta() <= age <= timedelta(hours=limits["refuse"]):
            raise Untrusted(f"its date {updated:%Y-%m-%d %H:%M} is not within the last {limits['refuse']} hours")
        mention = f", {age // timedelta(hours=1)} hours old" if age >= timedelta(hours=limits["mention"]) else ""
        print(f"{self.step}: {updated:%Y-%m-%d %H:%M} UTC{mention}")

    def report(self, package_list: str, exceptions: Path | None = None) -> dict[str, Any]:
        """Compare one package list in the work folder with the database."""
        answer = f"{package_list}.found.json"
        options = [] if self.all_severities else ["--severity", "HIGH,CRITICAL"]
        if exceptions is not None:
            shutil.copyfile(exceptions, self.work / f"{package_list}.exceptions.yaml")
            options += ["--ignorefile", f"/work/{package_list}.exceptions.yaml"]
        self.trivy("sbom", *OFFLINE, *options, "--format", "json", "--output", f"/work/{answer}", f"/work/{package_list}")
        report: dict[str, Any] = json.loads((self.work / answer).read_bytes())
        return report

    def base_release(self, report: dict[str, Any]) -> tuple[str, str]:
        """The control row for the operating system of a report. All controls have passed before the first target."""
        system = report.get("Metadata", {}).get("OS")
        if not system or not listed(report, "os-pkgs"):
            raise Untrusted("no operating system or no system package recognised")
        parts = system["Name"].split(".")
        for row in self.settings["controls"]:
            wanted = row["release"].split(".")
            if row["family"] == system["Family"] and parts[: len(wanted)] == wanted:
                return row["family"], row["release"]
        raise Untrusted("no control row for this base release")

    def check_controls(self) -> None:
        for row in self.settings["controls"]:
            self.step = f"control {row['family']} {row['release']}"
            shutil.copyfile(CONTROLS / row["list"], self.work / row["list"])
            report = self.report(row["list"])
            expected = {(package, advisory) for package, advisories in row["must_find"].items() for advisory in advisories}
            base = self.base_release(report)
            if not expected or not expected <= found(report).keys() or base != (row["family"], row["release"]):
                raise Untrusted("the known findings were not found")
            print(f"{self.step}: passed")

    def released(self, tag: str) -> Iterator[Target]:
        self.step = f"release {tag}"
        tree = self.work / f"tree-{tag}"
        self.outside.clone(tag, tree)
        for image, repository in IMAGES.items():
            self.step = f"image index {image} {tag}"
            index = self.outside.image_index(f"{repository}:{tag}")
            digests = {(row["platform"]["os"], row["platform"]["architecture"]): row["digest"] for row in json.loads(index)["manifests"]}
            for machine in ("amd64", "arm64"):
                name = f"{tag} sha256:{hashlib.sha256(index).hexdigest()}"
                source = (f"{repository}@{digests['linux', machine]}",)
                yield Target(f"released-{image}-{machine}", name, source, self.exceptions(tree) if image == "main" else None)

    def next_images(self, tree: Path, name: str) -> Iterator[Target]:
        """What the tree would build today. Archives in the work folder, so nothing stays in Docker."""
        slug = name.replace("/", "-")
        self.step = f"next-main {name}"
        text, packages = next_main_build((tree / "Dockerfile").read_text(encoding="utf-8"))
        context = self.work / f"context-{slug}"
        context.mkdir()
        (context / "Dockerfile").write_text(text, encoding="utf-8")
        self.outside.build(context, context / "Dockerfile", self.work / f"main-{slug}.tar")
        source = ("--input", f"/work/main-{slug}.tar")
        yield Target("next-main", name, source, self.exceptions(tree), packages, python=False)
        self.step = f"next-gateway {name}"
        gateway = tree / "gateway"
        revision = ("--build-arg", "GATEWAY_REVISION=advisory-scan")
        self.outside.build(gateway, gateway / "Dockerfile", self.work / f"gateway-{slug}.tar", *revision)
        yield Target("next-gateway", name, ("--input", f"/work/gateway-{slug}.tar"))

    def targets(self, wanted: set[str], tree: Path | None) -> Iterator[Target]:
        if tree is not None:
            yield from self.next_images(tree, "tree")
            return
        self.step = "newest release"
        newest = self.outside.newest_release()
        if (last := version(newest, "v")) is None:
            raise Untrusted("this is not a release version")
        if "released" in wanted:
            yield from self.released(newest)
        if "next" in wanted:
            # Every open release branch above the newest release; main only when there is none.
            self.step = "release branches"
            names = [row["ref"].removeprefix("refs/heads/") for row in self.outside.rows("git/matching-refs/heads/release/")]
            for name in [name for name in names if (version(name, "release/") or last) > last] or ["main"]:
                folder = self.work / f"tree-{name.replace('/', '-')}"
                self.outside.clone(name, folder)
                yield from self.next_images(folder, name)

    @staticmethod
    def exceptions(tree: Path) -> Path | None:
        """The accepted findings of exactly this tree. They are for the main image only."""
        path = tree / ".trivyignore.yaml"
        return path if path.exists() else None

    def check(self, target: Target) -> None:
        self.step = f"{target.category} {target.name}"
        package_list = f"{next(self.number)}-{target.category}.cdx.json"
        self.trivy("image", *OFFLINE, "--format", "cyclonedx", "--output", f"/work/{package_list}", *target.source)
        report = self.report(package_list, target.exceptions)
        base = self.base_release(report)
        if not target.packages <= listed(report, "os-pkgs") or (target.python and not listed(report, "python-pkg")):
            raise Untrusted("the package list is incomplete")
        category = self.findings.setdefault(target.category, {})
        for key, row in found(report).items():
            category.setdefault(key, {**row, "where": []})["where"].append(f"{target.name} ({row['InstalledVersion']})")
        print(f"{self.step}: {' '.join(base)}, scanned")


def result_file(category: str, findings: dict[tuple[str, str], dict[str, Any]]) -> str:
    """One SARIF file, the format GitHub reads. An empty one closes the alerts of its category."""
    dockerfile = (CATEGORIES["released"] | CATEGORIES["next"])[category]
    region = {"startLine": 1, "startColumn": 1, "endLine": 1, "endColumn": 2}
    location = {"physicalLocation": {"artifactLocation": {"uri": dockerfile}, "region": region}}
    rules, results = {}, []
    # An advisory may be graded differently for two packages. The highest grade comes last and stays.
    for (package, advisory), row in sorted(findings.items(), key=lambda item: (SCORES[item[1]["Severity"]], item[0])):
        title = row.get("Title") or advisory
        rules[advisory] = {
            "id": advisory,
            "shortDescription": {"text": title[:1000]},
            "fullDescription": {"text": title[:1000]},
            "help": {"text": row.get("PrimaryURL") or advisory},
            "properties": {"security-severity": str(SCORES[row["Severity"]]), "tags": ["security", "vulnerability"]},
        }
        fixed = row.get("FixedVersion") or "no version yet"
        text = f"{package} in {', '.join(row['where'])}: {title}. Fixed in: {fixed}."
        # Package and advisory identify the alert, so a new version of either text keeps it open.
        identity = hashlib.sha256(f"{package} {advisory}".encode()).hexdigest()
        fingerprint = {"primaryLocationLineHash": identity}
        results.append(
            {"ruleId": advisory, "level": "error", "message": {"text": text}, "locations": [location], "partialFingerprints": fingerprint}
        )
    driver = {"name": "image-advisories", "rules": list(rules.values())}
    run = {"tool": {"driver": driver}, "automationDetails": {"id": f"{category}/"}, "results": results}
    return json.dumps({"$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0", "runs": [run]}, indent=1)


def write_results(folder: Path, findings: dict[str, dict[tuple[str, str], dict[str, Any]]]) -> None:
    """The folder appears with all files in it or not at all."""
    texts = {category: result_file(category, rows) for category, rows in findings.items()}
    with tempfile.TemporaryDirectory(prefix=f".{folder.name}-", dir=folder.parent) as outer:
        partial = Path(outer) / "results"
        partial.mkdir(mode=0o700)
        for category, text in texts.items():
            (partial / f"{category}.sarif").write_text(text, encoding="utf-8")
        partial.rename(folder)


def scan(args: argparse.Namespace, now: datetime) -> int:
    work = Path(tempfile.mkdtemp(prefix="advisory-scan-", dir=args.work)).resolve()
    run = None
    try:
        run = Scan(Outside(), work, now, all_severities=args.all_severities)
        run.open_database()
        run.check_controls()
        for target in run.targets(args.targets, args.tree):
            run.check(target)
        run.step = "results"
        if run.findings.keys() != {category for kind in args.targets for category in CATEGORIES[kind]}:
            raise Untrusted("a target is missing")
        if args.results is not None:
            write_results(args.results, run.findings)
    except Exception as error:  # Any failure means the same: do not use this scan.
        details = error.stderr.decode(errors="replace") if isinstance(error, subprocess.CalledProcessError) else ""
        (work / "error.log").write_text("".join(traceback.format_exception(error)) + details, encoding="utf-8")
        reason = str(error) if isinstance(error, Untrusted) else "this step failed"
        print(f"Not trusted, no result written. {run.step if run else 'start'}: {reason}. Details: {work / 'error.log'}", file=sys.stderr)
        return 1
    shutil.rmtree(work)
    if args.show_findings:
        for category, rows in run.findings.items():
            for (package, advisory), row in sorted(rows.items()):
                fixed = row.get("FixedVersion") or "-"
                print(f"{category}\t{row['Severity']}\t{package}\t{row['InstalledVersion']}\t{advisory}\tfixed: {fixed}")
    print("complete")
    return 3 if args.fail_on_findings and any(run.findings.values()) else 0


def last_completed(github: Outside) -> datetime | None:
    # The notification job has a separate conclusion. A workflow conclusion
    # alone cannot tell us whether the scan completed successfully.
    runs = github.rows("actions/workflows/advisory-scan.yaml/runs?branch=main&per_page=100", "workflow_runs")
    latest = None
    for run in runs:
        if latest is not None and datetime.fromisoformat(run["updated_at"]) <= latest:
            continue
        run_id = run["id"]
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("Invalid workflow run")
        for job in github.rows(f"actions/runs/{run_id}/jobs?filter=all&per_page=100", "jobs"):
            if job["name"] == "scan" and job["conclusion"] == "success":
                completed = datetime.fromisoformat(job["completed_at"])
                if completed.tzinfo is None:
                    raise ValueError("Missing time zone")
                if latest is None or completed > latest:
                    latest = completed
    return latest


def needs_review(github: Outside) -> bool:
    endpoints = [f"code-scanning/alerts?ref=main&state=open&severity={severity}&per_page=100" for severity in ("high", "critical")]
    categories = [alert["most_recent_instance"]["category"] for endpoint in endpoints for alert in github.rows(endpoint)]
    if not all(isinstance(category, str) and category for category in categories):
        raise ValueError("Missing alert category")
    return any(category in CATEGORIES["released"] | CATEGORIES["next"] for category in categories)


def status(now: datetime) -> int:
    github = Outside()
    try:
        completed = last_completed(github)
        review = needs_review(github)
        age = None if completed is None else now - completed
        if age is not None and age < timedelta():
            raise ValueError("Future completion")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        print("Cannot read advisory status from GitHub.", file=sys.stderr)
        return 2

    if age is None:
        print("No successful scan recorded.")
    else:
        print(f"Last successful scan was {age // timedelta(minutes=1)} minutes ago.")
        if age > MAX_AGE:
            print("The last successful scan is older than 48 hours.")
    print("Review open image alerts." if review else "No open high or critical image alerts.")
    return int(age is None or age > MAX_AGE or review)


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="age of the last good scan, and open alerts")
    command = commands.add_parser("scan", help="compare images with the advisory database")
    what = command.add_mutually_exclusive_group(required=True)
    what.add_argument("--targets", type=lambda text: set(text.split(",")), help="released, next or released,next")
    what.add_argument("--tree", type=Path, help="what this local tree would build today")
    command.add_argument("--results", type=Path, help="new folder for the result files; needed with --targets")
    command.add_argument(
        "--work", type=Path, default=os.environ.get("TMPDIR"), help="where the work folder goes (about 3 GB); default TMPDIR"
    )
    command.add_argument("--all-severities", action="store_true", help="with --tree: not only High and Critical")
    command.add_argument("--fail-on-findings", action="store_true", help="with --tree: exit 3 when there are findings")
    command.add_argument("--show-findings", action="store_true", help="with --tree: print them")
    args = parser.parse_args(argv)
    now = now or datetime.now(UTC)
    if args.command == "status":
        return status(now)
    if args.tree is None:
        if not args.targets <= CATEGORIES.keys() or args.results is None:
            command.error("--targets takes released, next or both, and needs --results")
        if args.all_severities or args.fail_on_findings or args.show_findings:
            command.error("the finding options are for --tree")
    if args.work is None or not args.work.is_dir() or (args.tree is not None and not args.tree.is_dir()):
        command.error("--work (or TMPDIR) and --tree must be folders")
    if args.results is not None and (args.results.exists() or not args.results.parent.is_dir()):
        command.error("--results must be a new folder in an existing one")
    args.targets = args.targets or {"next"}
    return scan(args, now)


if __name__ == "__main__":
    sys.exit(main())
