"""Collect notice evidence from exact crates.io releases, without invoking Cargo."""

import hashlib
import io
import json
import re
import tarfile
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class CrateNotice:
    name: str
    version: str
    url: str
    sha256: str
    license: str
    authors: tuple[str, ...]
    texts: dict[str, str]
    review: tuple[str, ...]


def _download(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "ELSPETH third-party notices"})
    with urlopen(request, timeout=60) as response:
        data: bytes = response.read()
        return data


def _registry_digest(name: str, version: str, fetch: Callable[[str], bytes]) -> str:
    # https://doc.rust-lang.org/cargo/reference/registry-index.html#index-files
    key = name.lower()
    if len(key) <= 2:
        prefix = str(len(key))
    elif len(key) == 3:
        prefix = f"3/{key[0]}"
    else:
        prefix = f"{key[:2]}/{key[2:4]}"
    rows = fetch(f"https://index.crates.io/{prefix}/{key}").splitlines()
    matches = [row["cksum"] for row in map(json.loads, rows) if row["name"] == name and row["vers"] == version]
    if len(matches) != 1 or not isinstance(matches[0], str):
        raise ValueError(f"Expected one registry checksum for {name} {version}")
    return matches[0]


_LICENSE = re.compile(r"(?:unlicen[cs]e|licen[cs]es?|copying)(?:[-_. ].*)?", re.I)
_ATTRIBUTION = re.compile(r"(?:notices?|authors?|copyrights?|attributions?|third[-_ ]party[-_ ]notices?)(?:[-_. ].*)?", re.I)


def _read(archive: tarfile.TarFile, member: tarfile.TarInfo) -> str:
    if not member.isfile() or member.size > 4 * 1024 * 1024:
        raise ValueError(f"Expected a regular text file up to 4 MiB at {member.name}")
    stream = archive.extractfile(member)
    if stream is None:
        raise ValueError(f"Cannot read {member.name}")
    with stream:
        return stream.read().decode("utf-8")


def _inspect(name: str, version: str, url: str, digest: str, data: bytes) -> CrateNotice:
    root = f"{name}-{version}"
    texts: dict[str, str] = {}
    review: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        # Only read file contents in memory. Relative names identify their origin.
        members: dict[str, tarfile.TarInfo] = {}
        for member in archive:
            if member.isdir():
                continue
            relative = PurePosixPath(member.name).relative_to(root)
            if not relative.parts or ".." in relative.parts or str(relative) in members:
                raise ValueError(f"Invalid or duplicate archive path {member.name}")
            members[str(relative)] = member
        manifest = tomllib.loads(_read(archive, members["Cargo.toml"]))["package"]
        if manifest["name"] != name or manifest["version"] != version:
            raise ValueError(f"Cargo.toml identity mismatch for {root}")
        license_id = manifest.get("license", "")
        authors = manifest.get("authors", [])
        declared = manifest.get("license-file", "")
        if not isinstance(license_id, str) or not isinstance(declared, str):
            raise ValueError(f"Invalid license metadata for {root}")
        if not isinstance(authors, list) or not all(isinstance(author, str) for author in authors):
            raise ValueError(f"Invalid authors for {root}")
        if declared:
            declared = str(PurePosixPath(declared))
        elif not license_id.strip():
            review.append("No license or license-file declaration")

        # A vendored project's COPYING (e.g. Oniguruma) must be retained,
        # but does not establish the licence of the enclosing crate.
        has_license = False
        for path, member in sorted(members.items()):
            entry = PurePosixPath(path)
            in_licenses = any(part.lower() in {"licenses", "licences", "license", "licence"} for part in entry.parts[:-1])
            license_file = _LICENSE.fullmatch(entry.name) or in_licenses or path == declared
            if not license_file and not _ATTRIBUTION.fullmatch(entry.name):
                continue
            text = _read(archive, member)
            if not text.strip():
                review.append(f"Empty notice file {path}")
                continue
            texts[path] = text
            if license_file and (len(entry.parts) == 1 or (in_licenses and len(entry.parts) == 2) or path == declared):
                has_license = True
        if declared and declared not in texts:
            review.append(f"Missing declared license-file {declared}")
        if not has_license:
            review.append("No crate license text")
    return CrateNotice(name, version, url, digest, license_id, tuple(authors), texts, tuple(review))


def collect_crate(
    name: str,
    version: str,
    *,
    cache: Path | None = None,
    sha256: str | None = None,
    fetch: Callable[[str], bytes] = _download,
) -> CrateNotice:
    """Verify the archive against a supplied pin or the official sparse index.

    A pinned digest and populated archive cache suffice for offline regeneration.
    Callers must resolve review items before publishing and check the resulting
    texts for sufficiency. File names alone cannot establish licence compliance.
    """
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", name) or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?", version
    ):
        raise ValueError(f"Invalid crate identity {name} {version}")
    digest = _registry_digest(name, version, fetch) if sha256 is None else sha256
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError(f"Invalid SHA-256 for {name} {version}")
    filename = f"{name}-{version}.crate"
    url = f"https://static.crates.io/crates/{name}/{filename}"
    cached = cache / filename if cache is not None else None
    hit = cached is not None and cached.is_file()
    data = cached.read_bytes() if cached is not None and hit else fetch(url)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"SHA-256 mismatch for {filename}")
    if cached is not None and not hit:
        cached.parent.mkdir(parents=True, exist_ok=True)
        with cached.open("xb") as destination:
            destination.write(data)
    return _inspect(name, version, url, digest, data)
