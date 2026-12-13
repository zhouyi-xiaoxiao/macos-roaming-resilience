"""Durable, idempotent task resume supervision."""
from __future__ import annotations

import contextlib
import dataclasses
import enum
import fcntl
import json
import os
import pathlib
import time
from typing import Callable, Optional, Union


class TaskState(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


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

    def to_dict(self) -> dict[str, object]:
        return {**dataclasses.asdict(self), "state": self.state.value}

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "TaskRecord":
        return cls(
            task_id=str(data.get("task_id", "")),
            state=TaskState(str(data.get("state", TaskState.PENDING.value))),
            resume_count=int(data.get("resume_count", 0)),
            max_resumes=int(data.get("max_resumes", 3)),
            checkpoint=data.get("checkpoint"),
            updated_at=float(data.get("updated_at", 0.0)),
            error=str(data.get("error", "")),
            metadata=dict(data.get("metadata") or {}),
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
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def load(self) -> dict[str, TaskRecord]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        tasks = raw.get("tasks", {}) if isinstance(raw, dict) else {}
        result: dict[str, TaskRecord] = {}
        for key, value in tasks.items():
            if isinstance(value, dict):
                with contextlib.suppress(ValueError, TypeError):
                    result[str(key)] = TaskRecord.from_dict(value)
        return result

    def save(self, tasks: dict[str, TaskRecord]) -> None:
        with self._lock():
            self._save_unlocked(tasks)

    def _save_unlocked(self, tasks: dict[str, TaskRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "tasks": {key: rec.to_dict() for key, rec in sorted(tasks.items())}}
        tmp = self.path.with_name("." + self.path.name + ".tmp-{}".format(os.getpid()))
        with tmp.open("w", encoding="utf-8") as fh:
            os.chmod(tmp, 0o600)
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    def update(self, task_id: str, updater: Callable[[Optional[TaskRecord]], Optional[TaskRecord]]) -> Optional[TaskRecord]:
        with self._lock():
            tasks = self.load()
            record = updater(tasks.get(task_id))
            if record is None:
                tasks.pop(task_id, None)
            else:
                tasks[task_id] = record
            self._save_unlocked(tasks)
            return record


class ResumeSupervisor:
    """Track jobs and safely re-run only eligible interrupted work."""

    def __init__(self, journal: ResumeJournal, *, clock: Callable[[], float] = time.time) -> None:
        self.journal = journal
        self.clock = clock

    def register(self, task_id: str, *, max_resumes: int = 3, metadata: Optional[dict[str, object]] = None) -> TaskRecord:
        if not task_id or max_resumes < 0:
            raise ValueError("task_id is required and max_resumes cannot be negative")
        now = self.clock()
        existing = self.journal.load().get(task_id)
        if existing:
            return existing
        record = TaskRecord(task_id=task_id, max_resumes=max_resumes, updated_at=now, metadata=metadata or {})
        self.journal.update(task_id, lambda _old: record)
        return record

    def checkpoint(self, task_id: str, checkpoint: object) -> TaskRecord:
        now = self.clock()
        def update(old: Optional[TaskRecord]) -> TaskRecord:
            if old is None:
                raise KeyError(task_id)
            old.checkpoint = checkpoint
            old.updated_at = now
            return old
        result = self.journal.update(task_id, update)
        assert result is not None
        return result

    def mark(self, task_id: str, state: TaskState, *, error: str = "") -> TaskRecord:
        now = self.clock()
        def update(old: Optional[TaskRecord]) -> TaskRecord:
            if old is None:
                raise KeyError(task_id)
            old.state = TaskState(state)
            old.error = error
            old.updated_at = now
            return old
        result = self.journal.update(task_id, update)
        assert result is not None
        return result

    def reconcile_stale(self, *, stale_after: float = 300.0) -> list[str]:
        now = self.clock()
        changed: list[str] = []
        tasks = self.journal.load()
        for task_id, record in tasks.items():
            if record.state == TaskState.RUNNING and now - record.updated_at >= stale_after:
                record.state = TaskState.INTERRUPTED
                record.error = "stale running record reconciled"
                record.updated_at = now
                changed.append(task_id)
        if changed:
            self.journal.save(tasks)
        return changed

    def eligible(self) -> list[TaskRecord]:
        return [r for r in self.journal.load().values() if r.state in (TaskState.PENDING, TaskState.INTERRUPTED, TaskState.FAILED) and r.resume_count < r.max_resumes]

    def resume(self, task_id: str, runner: Callable[[TaskRecord], object], *, dry_run: bool = False) -> TaskRecord:
        tasks = self.journal.load()
        record = tasks.get(task_id)
        if record is None:
            raise KeyError(task_id)
        if record.state not in (TaskState.PENDING, TaskState.INTERRUPTED, TaskState.FAILED):
            raise RuntimeError("task is not resumable")
        if record.resume_count >= record.max_resumes:
            raise RuntimeError("resume cap reached")
        if dry_run:
            return record
        record.resume_count += 1
        record.state = TaskState.RUNNING
        record.updated_at = self.clock()
        self.journal.save(tasks)
        try:
            runner(record)
        except Exception as exc:
            record.state = TaskState.FAILED
            record.error = str(exc)
        else:
            record.state = TaskState.SUCCEEDED
            record.error = ""
        record.updated_at = self.clock()
        self.journal.save(dict(self.journal.load(), **{task_id: record}))
        return record
