"""The file that a SQLite connection opens, and its allocation."""

import os
from urllib.parse import unquote, unquote_to_bytes

from sqlalchemy.engine import URL


def sqlite_file(filename: str, *, uri: bool) -> tuple[str, tuple[str, ...]]:
    """Split what the driver is given into the file name and the parameters of a ``file:`` address."""
    if not uri or not filename.startswith("file:"):
        return filename, ()
    address, _, query = filename.partition("#")[0].partition("?")
    path = address.removeprefix("file:")
    if path.startswith(("///", "//localhost/")):
        path = "/" + path.removeprefix("//").partition("/")[2]
    return os.fsdecode(unquote_to_bytes(path)), tuple(part for part in query.split("&") if part)


def create_private_sqlite_file(url: URL) -> bool:
    """Exclusively allocate an absent SQLite file with mode 0600. SQLite itself reports a path it cannot use."""
    if url.get_backend_name() != "sqlite":
        return False
    arguments, options = url.get_dialect()().create_connect_args(url)
    name, parameters = sqlite_file(arguments[0], uri=bool(options.get("uri")))
    settings = dict(unquote(part).partition("=")[::2] for part in parameters)
    if name in ("", ":memory:") or settings.get("mode", "rwc") != "rwc" or "vfs" in settings:
        return False  # No file, or a mode that doesn't create one.
    try:
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        return False
    os.close(descriptor)
    return True
