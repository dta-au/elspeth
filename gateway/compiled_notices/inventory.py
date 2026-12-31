"""Inventory installed ELF files and embedded Rust paths in either release image."""

import base64
import csv
import io
import json
import mmap
import platform
import re
import stat
import sys
from dataclasses import asdict, dataclass
from hashlib import sha256
from importlib import metadata
from pathlib import Path, PurePosixPath

_CRATE = re.compile(rb"(?:index\.crates\.io|github\.com)-[0-9a-f]{12,}/([A-Za-z0-9_+-]+-\d+\.\d+\.\d+(?:[-+][.A-Za-z0-9+-]+)?)/")
_RUST = re.compile(rb"/rustc/([a-f0-9]{40})/")
_NOTICE = re.compile(r"(?:^|[-_. ])(?:licen[cs]es?|notices?|copying)(?:$|[-_. ])", re.I)


@dataclass(frozen=True)
class Binary:
    crates: tuple[str, ...]
    rust: tuple[str, ...]


@dataclass(frozen=True)
class Wheel:
    version: str
    notices: tuple[str, ...]
    elf: dict[str, Binary]


def inventory() -> dict[str, Wheel]:
    """Return native wheels only. Embedded paths are evidence, not a complete dependency graph."""
    wheels: dict[str, Wheel] = {}
    for dist in metadata.distributions():
        name = re.sub(r"[-_.]+", "-", dist.name.lower())
        # Distribution.files silently filters out missing paths on Python 3.14.
        record = dist.read_text("RECORD")
        if not record or not record.strip():
            raise ValueError(f"Missing RECORD for {name}")
        notices: set[str] = set()
        elf: dict[str, Binary] = {}
        for relative, checksum, _ in csv.reader(io.StringIO(record), strict=True):
            path = PurePosixPath(relative)
            if path.is_absolute() or not path.name:
                raise ValueError(f"Invalid RECORD path for {name}: {relative!r}")
            installed = dist.locate_file(relative)
            if not isinstance(installed, Path):
                raise ValueError(f"Expected an unpacked wheel for {name}")
            if any(part.lower() in {"licenses", "licences"} for part in path.parts[:-1]) or (
                _NOTICE.search(path.name) and path.suffix.lower() not in {".py", ".pyi", ".pyc"}
            ):
                text = installed.read_bytes()
                digest = base64.urlsafe_b64encode(sha256(text).digest()).decode("ascii").rstrip("=")
                if not text.strip() or checksum != f"sha256={digest}":
                    raise ValueError(f"Missing or changed installed notice for {name}: {relative}")
                notices.add(relative)
            # Console tools need not have any suffix, and shared libraries can be versioned.
            with installed.open("rb") as stream:
                if stream.read(4) != b"\x7fELF":
                    continue
                with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    crates = tuple(sorted({value.decode("ascii") for value in _CRATE.findall(data)}))
                    rust = tuple(sorted({value.decode("ascii") for value in _RUST.findall(data)}))
                    elf[relative] = Binary(crates, rust)
        if elf:
            if name in wheels:
                raise ValueError(f"Duplicate native wheel {name}")
            wheels[name] = Wheel(dist.version, tuple(sorted(notices)), dict(sorted(elf.items())))
    return dict(sorted(wheels.items()))


def _require(path: Path, mode: int) -> None:
    found = path.lstat()
    if (found.st_uid, found.st_gid, found.st_mode) != (0, 0, mode):
        raise ValueError(f"{path} is {found.st_uid}:{found.st_gid}:{found.st_mode:o}, expected 0:0:{mode:o}")


def file_digests(root: Path) -> dict[str, str]:
    """Read every installed text as the image user, rejecting links and unexpected directories."""
    for parent in reversed(root.parents):
        if not stat.S_ISDIR(parent.lstat().st_mode):
            raise ValueError(f"Expected directory at {parent}")
    files: dict[str, str] = {}
    texts = root / "texts"
    for directory in (root, texts):
        _require(directory, stat.S_IFDIR | 0o755)
        for path in directory.iterdir():
            if path == texts:
                continue
            _require(path, stat.S_IFREG | 0o444)
            files[path.relative_to(root).as_posix()] = sha256(path.read_bytes()).hexdigest()
    return files


if __name__ == "__main__":
    json.dump(
        {
            "architecture": platform.machine(),
            "wheels": {name: asdict(wheel) for name, wheel in inventory().items()},
            "files": file_digests(Path("/usr/share/doc/elspeth/compiled")),
        },
        sys.stdout,
    )
