"""Private, atomic JSON files, and keeping damaged ones instead of losing them."""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import time


def write_json(path: pathlib.Path, data: object) -> None:
    """Replace ``path`` in one step, readable only by the current user."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".{}.tmp-{}".format(path.name, os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    # Make the rename itself durable; some filesystems refuse to sync a directory.
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def set_aside(path: pathlib.Path) -> pathlib.Path:
    """Rename a damaged file so nothing overwrites it. Call with its lock held."""
    base = "{}.corrupt-{}".format(path.name, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
    kept = path.with_name(base)
    number = 1
    while kept.exists():
        number += 1
        kept = path.with_name("{}-{}".format(base, number))
    os.rename(path, kept)
    return kept


def damaged_copies(path: pathlib.Path) -> list[pathlib.Path]:
    prefix = path.name + ".corrupt-"
    try:
        return sorted(p for p in path.parent.iterdir() if p.name.startswith(prefix))
    except OSError:
        return []
