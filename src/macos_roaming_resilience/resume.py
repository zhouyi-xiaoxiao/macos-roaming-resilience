"""Durable task records, and running a task at most once at a time."""
from __future__ import annotations

import contextlib
import dataclasses
import enum
import fcntl
import json
import os
import pathlib
import time
from typing import Callable, Optional, Sequence, Union

from .files import set_aside, write_json
from .process import CommandResult, RunLock, StopSignals, checked_run, run_command, run_is_alive

JOURNAL_VERSION = 1


class JournalError(RuntimeError):
    """The journal cannot be used; nothing was changed in it."""


class JournalDamagedError(JournalError):
    """The journal was unreadable and has been renamed to ``kept``."""

    def __init__(self, path: pathlib.Path, kept: pathlib.Path, reason: str) -> None:
        super().__init__("journal {} is damaged ({}); the original was kept as {}".format(path, reason, kept))
        self.kept = kept


class NotRunError(RuntimeError):
    """The task was not started. ``state`` is what the journal says about it."""

    def __init__(self, message: str, state: "TaskState") -> None:
        super().__init__(message)
        self.state = state


class TaskState(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


RESUMABLE = (TaskState.PENDING, TaskState.INTERRUPTED, TaskState.FAILED)


@dataclasses.dataclass
class TaskRecord:
    task_id: str
    state: TaskState = TaskState.PENDING
    resume_count: int = 0
    max_resumes: int = 3
    checkpoint: object = None
    updated_at: float = 0.0
    error: str = ""
    metadata: dict[str, object] = dataclasses.field(default_factory=dict)
    command: list[str] = dataclasses.field(default_factory=list)
    cwd: str = ""
    last_exit_code: Optional[int] = None
    last_duration: Optional[float] = None
    # Set only while a run is in progress, or was when its supervisor died.
    run_lock: str = ""
    pid: Optional[int] = None
    pid_started: str = ""

    def to_dict(self) -> dict[str, object]:
        return {**dataclasses.asdict(self), "state": self.state.value}

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "TaskRecord":
        command = data.get("command") or []
        if not isinstance(command, list) or not all(isinstance(part, str) for part in command):
            raise ValueError("command must be a list of strings")
        code, duration = data.get("last_exit_code"), data.get("last_duration")
        run_lock, pid = checked_run(data["run_lock"], data.get("pid")) if data.get("run_lock") else ("", None)
        return cls(
            task_id=str(data.get("task_id", "")),
            state=TaskState(str(data.get("state", TaskState.PENDING.value))),
            resume_count=int(data.get("resume_count", 0)),
            max_resumes=int(data.get("max_resumes", 3)),
            checkpoint=data.get("checkpoint"),
            updated_at=float(data.get("updated_at", 0.0)),
            error=str(data.get("error", "")),
            metadata=dict(data.get("metadata") or {}),
            command=list(command),
            cwd=str(data.get("cwd") or ""),
            last_exit_code=None if code is None else int(code),
            last_duration=None if duration is None else float(duration),
            run_lock=run_lock,
            pid=pid,
            pid_started=str(data.get("pid_started") or ""),
        )


class ResumeJournal:
    """JSON journal with atomic writes and advisory locking."""

    def __init__(self, path: Union[os.PathLike[str], str]) -> None:
        self.path = pathlib.Path(path).expanduser()
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextlib.contextmanager
    def _lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self) -> dict[str, TaskRecord]:
        """Parse the file. Raises ValueError when the content makes no sense."""
        try:
            raw = json.loads(self.path.read_bytes().decode("utf-8"))
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise JournalError("cannot read journal {}: {}".format(self.path, exc)) from exc
        except RecursionError as exc:
            raise ValueError("nested too deeply") from exc
        if not isinstance(raw, dict):
            raise ValueError("not a JSON object")
        version = raw.get("version", JOURNAL_VERSION)
        if version != JOURNAL_VERSION:
            raise JournalError("journal {} has unsupported version {!r}; left unchanged".format(self.path, version))
        if not isinstance(raw.get("tasks"), dict):
            raise ValueError("no task table")
        tasks: dict[str, TaskRecord] = {}
        for key, value in raw["tasks"].items():
            if not isinstance(value, dict):
                raise ValueError("task {!r} is not an object".format(key))
            try:
                tasks[key] = TaskRecord.from_dict(value)
            except (ValueError, TypeError, OverflowError) as exc:
                raise ValueError("task {!r}: {}".format(key, exc)) from exc
        return tasks

    def _load_locked(self) -> dict[str, TaskRecord]:
        try:
            return self._read()
        except ValueError as exc:
            raise JournalDamagedError(self.path, set_aside(self.path), str(exc)) from exc

    def load(self) -> dict[str, TaskRecord]:
        """Return all tasks. A damaged file is renamed and reported, never ignored."""
        try:
            return self._read()
        except ValueError:
            with self._lock():
                return self._load_locked()

    @contextlib.contextmanager
    def transaction(self):
        """Hold the lock across read, change and write. Nothing is written on error."""
        with self._lock():
            tasks = self._load_locked()
            yield tasks
            self._save_unlocked(tasks)

    def save(self, tasks: dict[str, TaskRecord]) -> None:
        """Replace every record. Prefer ``transaction``, which cannot lose updates."""
        with self._lock():
            self._load_locked()
            self._save_unlocked(tasks)

    def _save_unlocked(self, tasks: dict[str, TaskRecord]) -> None:
        write_json(self.path, {"version": JOURNAL_VERSION, "tasks": {k: r.to_dict() for k, r in tasks.items()}})

    def update(self, task_id: str, updater: Callable[[Optional[TaskRecord]], Optional[TaskRecord]]) -> Optional[TaskRecord]:
        with self.transaction() as tasks:
            record = updater(tasks.get(task_id))
            if record is None:
                tasks.pop(task_id, None)
            else:
                tasks[task_id] = record
            return record


class ResumeSupervisor:
    """Track jobs and re-run only work that is unfinished and not running."""

    def __init__(self, journal: ResumeJournal, *, clock: Callable[[], float] = time.time) -> None:
        self.journal = journal
        self.clock = clock

    def register(
        self,
        task_id: str,
        *,
        max_resumes: int = 3,
        metadata: Optional[dict[str, object]] = None,
        command: Optional[Sequence[str]] = None,
        cwd: Optional[str] = None,
        replace: bool = False,
    ) -> TaskRecord:
        """Add a task. Registering the same command again returns the existing record."""
        if not task_id or max_resumes < 0:
            raise ValueError("task_id is required and max_resumes cannot be negative")
        argv = [os.fspath(part) for part in command] if command is not None else []
        if command is not None and (not argv or not argv[0]):
            raise ValueError("the command is empty")
        if any("\0" in part for part in argv):
            raise ValueError("the command contains a NUL character")
        directory = ""
        if argv:
            directory = os.path.abspath(cwd or os.getcwd())
            if not os.path.isdir(directory):
                raise ValueError("not a directory: {}".format(directory))
        record = TaskRecord(task_id=task_id, max_resumes=max_resumes, updated_at=self.clock(),
                            metadata=metadata or {}, command=argv, cwd=directory)
        with self.journal.transaction() as tasks:
            existing = tasks.get(task_id)
            if existing is not None and not replace:
                same = (existing.command, existing.cwd, existing.max_resumes) == (argv, directory, max_resumes)
                if argv and not same:
                    raise ValueError("task {!r} is already registered differently; use replace to overwrite it".format(task_id))
                return existing
            if existing is not None and self._may_be_running(existing):
                raise ValueError("task {!r} is running and cannot be replaced".format(task_id))
            tasks[task_id] = record
        return record

    def checkpoint(self, task_id: str, checkpoint: object) -> TaskRecord:
        with self.journal.transaction() as tasks:
            record = tasks[task_id]
            record.checkpoint = checkpoint
            record.updated_at = self.clock()
        return record

    def mark(self, task_id: str, state: TaskState, *, error: str = "") -> TaskRecord:
        with self.journal.transaction() as tasks:
            record = tasks[task_id]
            record.state = TaskState(state)
            record.error = error
            record.updated_at = self.clock()
        return record

    def _lock_path(self, record: TaskRecord) -> pathlib.Path:
        return self.journal.path.with_name(record.run_lock)

    def _is_dead(self, record: TaskRecord) -> bool:
        """True only when a run started by ``resume`` provably no longer exists."""
        return bool(record.run_lock) and not run_is_alive(self._lock_path(record), record.pid, record.pid_started)

    def _may_be_running(self, record: TaskRecord) -> bool:
        return not self._is_dead(record) if record.run_lock else record.state == TaskState.RUNNING

    def _mark_dead(self, record: TaskRecord, reason: str) -> None:
        if record.run_lock:
            with contextlib.suppress(OSError):
                os.unlink(self._lock_path(record))
        record.state = TaskState.INTERRUPTED
        record.error = reason
        record.run_lock, record.pid, record.pid_started = "", None, ""
        record.updated_at = self.clock()

    def reconcile_stale(self, *, stale_after: float = 300.0) -> list[str]:
        """Mark runs that are gone as interrupted.

        Runs started by ``resume`` are checked for life, however long they take.
        ``stale_after`` applies only to records an application marked as running.
        """
        changed: list[str] = []
        with self.journal.transaction() as tasks:
            for task_id, record in tasks.items():
                if record.state != TaskState.RUNNING:
                    continue
                if record.run_lock:
                    if self._is_dead(record):
                        self._mark_dead(record, "the run ended without reporting a result")
                        changed.append(task_id)
                elif self.clock() - record.updated_at >= stale_after:
                    self._mark_dead(record, "stale running record reconciled")
                    changed.append(task_id)
        return changed

    def eligible(self) -> list[TaskRecord]:
        return [r for r in self.journal.load().values() if r.state in RESUMABLE and r.resume_count < r.max_resumes]

    def _check(self, record: TaskRecord, needs_command: bool) -> None:
        state = record.state
        if record.run_lock:  # whatever the state says, a run that is still alive wins
            state = TaskState.INTERRUPTED if self._is_dead(record) else TaskState.RUNNING
        if state not in RESUMABLE:
            raise NotRunError("task {!r} is not resumable: it is {}".format(record.task_id, state.value), state)
        if needs_command and not record.command:
            raise NotRunError("task {!r} has no command; register it again with one".format(record.task_id), state)
        if record.resume_count >= record.max_resumes:
            raise NotRunError("task {!r} reached its resume cap ({})".format(record.task_id, record.max_resumes), state)

    def resume(
        self,
        task_id: str,
        runner: Optional[Callable[[TaskRecord], object]] = None,
        *,
        dry_run: bool = False,
        stop: Optional[StopSignals] = None,
    ) -> TaskRecord:
        """Run a task: its registered command, or ``runner`` when one is given.

        Raises KeyError or NotRunError when nothing was started. Otherwise the
        returned record says how the run ended.
        """
        if dry_run:
            record = self.journal.load()[task_id]
            self._check(record, runner is None)
            return record
        lock: Optional[RunLock] = None
        try:
            with self.journal.transaction() as tasks:
                record = tasks[task_id]
                self._check(record, runner is None)
                if record.run_lock:
                    self._mark_dead(record, "the run ended without reporting a result")
                lock = RunLock.beside(self.journal.path)
                record.state = TaskState.RUNNING
                record.resume_count += 1
                record.run_lock = lock.path.name
                record.updated_at = self.clock()
        except BaseException:
            if lock is not None:
                lock.release()
            raise

        started = time.monotonic()
        result = CommandResult(None, 0.0, "the run was aborted", 0)
        try:
            if runner is None:
                result = run_command(record.command, cwd=record.cwd, lock=lock, stop=stop,
                                     on_start=lambda pid, begun: self._note_pid(task_id, lock, pid, begun))
            else:
                try:
                    runner(record)
                    result = CommandResult(0, time.monotonic() - started)
                except Exception as exc:
                    result = CommandResult(None, time.monotonic() - started, str(exc) or type(exc).__name__)
        finally:
            final = self._finish(task_id, lock, result, is_command=runner is None)
        return final

    def _note_pid(self, task_id: str, lock: RunLock, pid: int, started: str) -> None:
        with self.journal.transaction() as tasks:
            record = tasks.get(task_id)
            if record is not None and record.run_lock == lock.path.name:
                record.pid, record.pid_started = pid, started

    def _finish(self, task_id: str, lock: RunLock, result: CommandResult, *, is_command: bool) -> TaskRecord:
        try:
            with self.journal.transaction() as tasks:
                record = tasks.get(task_id)
                if record is None or record.run_lock != lock.path.name:
                    raise JournalError("the record of task {!r} was changed by someone else during the run; "
                                       "its result ({}) was not saved".format(task_id, result.error or "succeeded"))
                if result.stopped_by is not None:
                    record.state = TaskState.INTERRUPTED
                else:
                    record.state = TaskState.SUCCEEDED if result.ok else TaskState.FAILED
                record.error = result.error
                record.last_exit_code = result.returncode if is_command else None
                record.last_duration = round(result.duration, 3)
                record.run_lock, record.pid, record.pid_started = "", None, ""
                record.updated_at = self.clock()
            return record
        except OSError as exc:
            raise JournalError("task {!r} was run ({}), but the result could not be saved: {}".format(
                task_id, result.error or "succeeded", exc)) from exc
        finally:
            lock.release()
