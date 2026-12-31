"""Make an empty folder for the files of one CI test run.

The runner's work folder can carry a default ACL. The kernel then gives every
new folder below it the rights in that ACL and ignores the umask, so a plain
``mkdir`` makes a group-writable folder, which a payload store refuses. This
script makes the folder anew, takes the default ACL from it and from nothing
else, and checks the effect. Pytest deletes and makes its ``--basetemp``
itself, so ``--basetemp`` must be a folder inside this one.

It needs no package: a container image may have no ``setfacl``.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import sys
from pathlib import Path

DEFAULT_ACL = "system.posix_acl_default"


def prepare(folder: Path) -> str:
    """Make ``folder`` empty and without a default ACL, and return a sentence about it."""
    replaced = os.path.lexists(folder)
    if replaced:
        shutil.rmtree(folder)
    folder.mkdir(mode=0o700)
    try:
        os.getxattr(folder, DEFAULT_ACL)
    except OSError as exc:
        if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
            raise
        acl = "it had no default ACL"
    else:
        os.removexattr(folder, DEFAULT_ACL)
        acl = "took the default ACL from it"

    probe = folder / "probe"
    previous = os.umask(0o022)
    try:
        probe.mkdir()
    finally:
        os.umask(previous)
    mode = stat.S_IMODE(probe.stat().st_mode)
    probe.rmdir()
    if mode != 0o755:
        raise SystemExit(f"{folder}: a new folder has mode {mode:04o} under umask 0022, expected 0755")
    return f"{folder}: {'replaced an earlier folder' if replaced else 'new folder'}, {acl}; the umask applies"


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: ci_prepare_test_files.py FOLDER")
    print(prepare(Path(sys.argv[1])))
