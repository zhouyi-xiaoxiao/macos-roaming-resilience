"""Run one command without a shell, and know later whether it is still alive."""
from __future__ import annotations

import calendar
import contextlib
import dataclasses
import fcntl
import os
import pathlib
import re
import select
import signal
import subprocess
import threading
import time
import uuid
from typing import Optional, Sequence

STOP_GRACE = 10.0
_LOCK_NAME = re.compile(r"[^/\0]+\.run-[0-9a-f]{32}\.lock")


class StopSignals:
    """Turn SIGTERM, SIGINT and SIGHUP into something a loop can wait on."""

    def __init__(self) -> None:
        self.signum: Optional[int] = None
        self._old: dict[int, object] = {}

    def __enter__(self) -> "StopSignals":
        self._read, self._write = os.pipe()
        os.set_blocking(self._write, False)
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            # nohup and background shells ignore some signals on purpose.
            if signal.getsignal(signum) != signal.SIG_IGN:
                self._old[signum] = signal.signal(signum, self._handle)
        return self

    def __exit__(self, *_exc) -> None:
        for signum, old in self._old.items():
            signal.signal(signum, old)
        os.close(self._read)
        os.close(self._write)

    def _handle(self, signum: int, _frame: object) -> None:
        if self.signum is None:
            self.signum = signum
        with contextlib.suppress(OSError):
            os.write(self._write, b"x")

    def fileno(self) -> int:
        return self._read

    def wait(self, seconds: float) -> bool:
        """Sleep up to ``seconds``; return True as soon as a stop was requested."""
        select.select([self], [], [], max(0.0, seconds))
        return self.signum is not None


class RunLock:
    """A lock file that the child process holds too.

    The kernel drops the lock when the last holder is gone, so a supervisor that
    was killed cannot make a live child look finished, and a reboot cannot leave
    a stale lock behind. Some programs, ssh for one, close the files they inherit.
    For their sake the file also has the child's process id and start time.
    The child writes its id itself, before it becomes the command, so there is
    no moment at which a killed supervisor leaves a command nobody knows about.
    """

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @classmethod
    def beside(cls, path: pathlib.Path) -> "RunLock":
        path.parent.mkdir(parents=True, exist_ok=True)
        return cls(path.with_name("{}.run-{}.lock".format(path.name, uuid.uuid4().hex)))

    def note_own_pid(self) -> None:
        os.write(self.fd, "{}\n".format(os.getpid()).encode("ascii"))

    def note_start_time(self, pid: int) -> None:
        os.write(self.fd, "{}\n".format(process_started(pid) or "").encode("ascii"))

    def release(self) -> None:
        with contextlib.suppress(OSError):
            os.unlink(self.path)
        os.close(self.fd)


def checked_lock_name(name: object) -> str:
    """The lock file name of an earlier run, as read from disk. ValueError if we never wrote it."""
    if not isinstance(name, str) or not _LOCK_NAME.fullmatch(name):
        raise ValueError("bad run lock name")
    return name


def process_started(pid: int) -> Optional[int]:
    """When a process started, in seconds since 1970, or None when unknown."""
    try:
        done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, check=False)
        return calendar.timegm(time.strptime(done.stdout.decode("ascii").strip(), "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError):
        return None


def run_is_alive(lock_path: pathlib.Path) -> bool:
    """Is the run with this lock file still going, with or without its supervisor?"""
    try:
        fd = os.open(lock_path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        # Shared, so that two processes checking at once do not mistake each other for the run.
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        noted = os.read(fd, 200).decode("ascii", "replace")
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    first, _, second = noted.partition("\n")
    try:
        pid, started = int(first), int(second.strip() or 0)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (ValueError, ProcessLookupError, OverflowError):
        return False  # nothing was started, or it is gone
    except PermissionError:
        pass
    # The id may belong to a later process by now. When that is unclear, the run counts as alive.
    now = process_started(pid)
    return not started or now is None or abs(now - started) <= 2  # ps can be a second off on Linux


@dataclasses.dataclass(frozen=True)
class CommandResult:
    returncode: Optional[int]
    duration: float
    error: str = ""
    stopped_by: Optional[int] = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.error and self.stopped_by is None


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _stop_group(proc: subprocess.Popen, done_fd: int, grace: float) -> None:
    """SIGTERM the command and its children, then SIGKILL whatever is left."""
    deadline = time.monotonic() + grace
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    select.select([done_fd], [], [], grace)
    while proc.returncode is not None and _group_exists(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.returncode is None or _group_exists(proc.pid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def run_command(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    lock: Optional[RunLock] = None,
    stop: Optional[StopSignals] = None,
    grace: float = STOP_GRACE,
) -> CommandResult:
    """Run ``argv`` to the end. Its output goes wherever ours goes."""
    begun = time.monotonic()
    if stop is not None and stop.signum is not None:
        return CommandResult(None, 0.0, "stopped before it started", stop.signum)
    if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        # Python would report 0 for every child, whatever happened to it.
        return CommandResult(None, 0.0, "could not start: SIGCHLD is ignored, so the exit code would be lost")
    try:
        proc = subprocess.Popen(list(argv), cwd=cwd, stdin=subprocess.DEVNULL, start_new_session=True,
                                pass_fds=(lock.fd,) if lock else (), preexec_fn=lock.note_own_pid if lock else None)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return CommandResult(None, time.monotonic() - begun, "could not start: {}".format(exc))

    done_read, done_write = os.pipe()

    def reap() -> None:
        proc.wait()
        os.close(done_write)

    reaper = threading.Thread(target=reap, daemon=True)
    reaper.start()
    stopped_by = None
    error = ""
    try:
        if lock is not None:
            lock.note_start_time(proc.pid)
        waiting = [done_read] + ([stop] if stop is not None else [])
        ready, _, _ = select.select(waiting, [], [], timeout)
        if done_read not in ready:
            if stop is not None and stop.signum is not None:
                stopped_by = stop.signum
                error = "stopped by {}".format(signal.Signals(stopped_by).name)
            else:
                error = "timed out after {:g}s".format(timeout or 0)
            _stop_group(proc, done_read, grace)
    except BaseException:
        _stop_group(proc, done_read, grace)
        raise
    finally:
        reaper.join()
        os.close(done_read)
    if not error and proc.returncode:
        code = proc.returncode
        error = "killed by signal {}".format(-code) if code < 0 else "exit code {}".format(code)
    return CommandResult(proc.returncode, time.monotonic() - begun, error, stopped_by)
