"""Generate offline notices from the installed image and reviewed component data."""

from __future__ import annotations

import argparse
import gzip
import json
import platform
import re
import sys
from hashlib import sha256
from pathlib import Path
from typing import NotRequired, TypedDict

from .inventory import Wheel, inventory


class Profile(TypedDict):
    elf: list[str]
    notices: list[str]
    crates: list[str]
    rust: list[str]


class BuildGraph(TypedDict):
    url: str
    sha256: str
    lockfile: str
    lock_sha256: str
    features: list[str]


class Package(TypedDict):
    version: str
    profiles: dict[str, Profile]
    dependencies: list[str]
    supplements: list[str]
    upstream: str
    graph: NotRequired[BuildGraph]


class Source(TypedDict):
    url: str
    sha256: str
    files: dict[str, str]
    licence: str


class Catalogue(TypedDict):
    wheels: dict[str, Package]
    sources: dict[str, Source]


def evidence(wheel: Wheel) -> Profile:
    return {
        "elf": sorted(wheel.elf),
        "notices": sorted(wheel.notices),
        "crates": sorted({crate for binary in wheel.elf.values() for crate in binary.crates}),
        "rust": sorted({revision for binary in wheel.elf.values() for revision in binary.rust}),
    }


def _package(lines: list[str], name: str, wheel: Wheel, record: Package, architecture: str) -> set[str]:
    measured = evidence(wheel)
    if wheel.version != record["version"] or architecture not in record["profiles"] or measured != record["profiles"][architecture]:
        raise ValueError(f"Review native wheel or platform changes for {name} {wheel.version} ({architecture})")
    if not wheel.notices and not record["upstream"]:
        raise ValueError(f"Missing notice for {name} {wheel.version}")
    observed = {f"crate/{crate}" for crate in measured["crates"]}
    candidates = set(record["dependencies"])
    if not observed <= candidates:
        raise ValueError(f"Missing Rust sources for {name}: {sorted(observed - candidates)}")
    runtime = {f"rust/{revision}" for revision in measured["rust"]}
    lines.extend(("", f"{name} {wheel.version}"))
    if record["upstream"]:
        lines.append("  Upstream notice " + record["upstream"])
    if candidates:
        if "graph" not in record:
            raise ValueError(f"Missing build graph for {name}")
        graph = record["graph"]
        lines.extend(
            (
                f"  Build source  {graph['url']}",
                f"  Source SHA256  {graph['sha256']}",
                f"  Cargo lock  {graph['lockfile']}",
                f"  Lock SHA256  {graph['lock_sha256']}",
            )
        )
        if graph["features"]:
            lines.append("  Features  " + ", ".join(graph["features"]))
    for group, labels in (
        ("Installed notice", wheel.notices),
        ("ELF file", measured["elf"]),
        ("Embedded path", sorted(observed)),
        ("Rust library", sorted(runtime)),
        ("Additional candidate", sorted(candidates - observed)),
        ("Supplement", record["supplements"]),
    ):
        lines.extend(f"  {group}  {label}" for label in labels)
    return candidates | runtime | set(record["supplements"])


def render(catalogue: Path, wheels: dict[str, Wheel], *, architecture: str, full: bool) -> dict[str, bytes]:
    """Validate the measured profile, resolve all its texts and deduplicate identical bytes."""
    data: Catalogue = json.loads((catalogue / "catalogue.json").read_bytes())
    known = data["wheels"]
    missing, unexpected = known.keys() - wheels.keys(), wheels.keys() - known.keys()
    if not wheels or unexpected or (full and missing):
        raise ValueError(f"Review native wheels. Missing {sorted(missing)}, unexpected {sorted(unexpected)}")
    lines = [
        "Native dependencies and third-party notices",
        f"Linux {architecture}",
        "",
        "Installed paths are relative to the Python environment's site-packages directory.",
        "Embedded paths identify dependencies visible in the distributed files.",
        "Additional candidates include dependencies from published build graphs and",
        "reconstructed graphs where a lock is unavailable. Some may be unused.",
        "Supplementary notices cover bundled components across supported Linux builds.",
        "Source links and text paths follow the wheel inventory. Original terms apply.",
    ]
    required: set[str] = set()
    for name, wheel in sorted(wheels.items()):
        required.update(_package(lines, name, wheel, known[name], architecture))

    texts: dict[str, str] = json.loads(gzip.decompress((catalogue / "texts.json.gz").read_bytes()))
    contents: dict[str, bytes] = {}
    lines.extend(("", "Component sources and notice texts"))
    for label in sorted(required):
        if label not in data["sources"]:
            raise ValueError(f"Missing notice source for {label}")
        source = data["sources"][label]
        if not source["url"].startswith("https://") or not re.fullmatch("[0-9a-f]{64}", source["sha256"]) or not source["files"]:
            raise ValueError(f"Missing source details or notice for {label}")
        lines.extend(("", label, f"  {source['url']}", f"  Source SHA256  {source['sha256']}"))
        if source["licence"]:
            lines.append(f"  Declared licence  {source['licence']}")
        for member, digest in sorted(source["files"].items()):
            if digest not in texts or not texts[digest].strip() or sha256(texts[digest].encode()).hexdigest() != digest:
                raise ValueError(f"Missing or changed notice for {label} {member}")
            suffix = "html" if member.lower().endswith(".html") else "txt"
            path = f"texts/{digest}.{suffix}"
            contents[path] = texts[digest].encode()
            lines.append(f"  {member}  {path}")

    contents["INDEX.txt"] = ("\n".join(lines) + "\n").encode()
    return contents


def generate(catalogue: Path, output: Path, wheels: dict[str, Wheel], *, architecture: str, full: bool) -> None:
    contents = render(catalogue, wheels, architecture=architecture, full=full)
    output.mkdir(parents=True)
    (output / "texts").mkdir()
    for path, content in contents.items():
        (output / path).write_bytes(content)
    sys.stdout.write(f"Native notices for {len(wheels)} wheels, {len(contents) - 1} distinct texts\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalogue", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--extras", default="all")
    args = parser.parse_args()
    generate(args.catalogue, args.output, inventory(), architecture=platform.machine(), full="all" in args.extras.split())


if __name__ == "__main__":
    main()
