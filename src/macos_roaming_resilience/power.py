"""Portable argv construction for macOS caffeinate."""
from __future__ import annotations

import os
import subprocess
from typing import Iterable, Optional, Sequence

_ALLOWED = frozenset("dimsu")


def build_caffeinate_argv(flags: Iterable[str] = ("d", "i", "m", "s", "u"), command: Optional[Sequence[str]] = None, executable: str = "caffeinate") -> list[str]:
    selected = "".join(flags)
    if not selected or any(char not in _ALLOWED for char in selected) or len(set(selected)) != len(selected):
        raise ValueError("flags must be unique caffeinate flags from dimsu")
    argv = [executable, "-" + selected]
    if command:
        if any(not str(part) for part in command):
            raise ValueError("command arguments must be non-empty")
        argv.extend(str(part) for part in command)
    return argv


def run_caffeinate(*, flags: Iterable[str] = ("d", "i", "m", "s", "u"), command: Optional[Sequence[str]] = None, dry_run: bool = False) -> int:
    argv = build_caffeinate_argv(flags, command)
    if dry_run:
        print(" ".join(argv))
        return 0
    if os.name != "posix":
        raise OSError("caffeinate is available on macOS/POSIX systems only")
    return subprocess.call(argv)
