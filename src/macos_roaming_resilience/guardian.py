"""Debounced connectivity guardian with safe, pluggable recovery hooks."""
from __future__ import annotations

import contextlib
import dataclasses
import enum
import fcntl
import json
import os
import pathlib
import time
from typing import Callable, Iterable, Optional

from .probe import ProbeResult


class NetworkState(str, enum.Enum):
    UNKNOWN = "unknown"
    ONLINE = "online"
    INET_ONLY = "inet_only"
    OFFLINE = "offline"
    RECOVERED = "recovered"


@dataclasses.dataclass(frozen=True)
class GuardianConfig:
    consecutive_online: int = 2
    consecutive_offline: int = 2
    hook_cooldown: float = 300.0
    failure_budget: int = 3
    lock_path: pathlib.Path = pathlib.Path("~/.local/state/macos-roaming-resilience/guardian.lock")
    state_path: pathlib.Path = pathlib.Path("~/.local/state/macos-roaming-resilience/guardian.json")

    def __post_init__(self) -> None:
        if self.consecutive_online < 1 or self.consecutive_offline < 1:
            raise ValueError("debounce counts must be at least 1")
        if self.hook_cooldown < 0 or self.failure_budget < 1:
            raise ValueError("cooldown and failure budget must be non-negative/positive")

    def expanded(self, path: pathlib.Path) -> pathlib.Path:
        return pathlib.Path(os.path.expanduser(str(path)))


class NetworkGuardian:
    """Poll a probe and run recovery hooks once per debounced recovery edge."""

    def __init__(
        self,
        probe,
        *,
        hooks: Optional[Iterable[Callable[[ProbeResult], object]]] = None,
        config: GuardianConfig = GuardianConfig(),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.probe = probe
        self.hooks = list(hooks or [])
        self.config = config
        self.clock = clock
        self.state = NetworkState.UNKNOWN
        self._online_streak = 0
        self._offline_streak = 0
        self._last_hook_at = 0.0
        self._hook_failures = 0
        self._lock_fd: Optional[int] = None
        self._load_state()

    @property
    def lock_path(self) -> pathlib.Path:
        return self.config.expanded(self.config.lock_path)

    @property
    def state_path(self) -> pathlib.Path:
        return self.config.expanded(self.config.state_path)

    def _load_state(self) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.state = NetworkState(str(data.get("state", "unknown")))
            self._last_hook_at = float(data.get("last_hook_at", 0.0))
            self._hook_failures = int(data.get("hook_failures", 0))
        except (OSError, ValueError, TypeError):
            self.state = NetworkState.UNKNOWN

    def _save_state(self) -> None:
        path = self.state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "state": self.state.value,
            "last_hook_at": self._last_hook_at,
            "hook_failures": self._hook_failures,
            "saved_at": self.clock(),
        }
        tmp = path.with_name("." + path.name + ".tmp-{}".format(os.getpid()))
        tmp.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
        with tmp.open("r+") as fh:
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    @contextlib.contextmanager
    def instance_lock(self):
        """Hold a non-blocking advisory lock for one polling cycle."""
        path = self.lock_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("another guardian instance is already running")
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode("ascii"))
            self._lock_fd = fd
            yield
        finally:
            self._lock_fd = None
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _candidate_state(self, observed: str) -> NetworkState:
        if observed == "online":
            self._online_streak += 1
            self._offline_streak = 0
            if self.state in (NetworkState.OFFLINE, NetworkState.INET_ONLY) and self._online_streak >= self.config.consecutive_online:
                return NetworkState.RECOVERED
            return NetworkState.ONLINE if self._online_streak >= self.config.consecutive_online else self.state
        if observed == "offline":
            self._offline_streak += 1
            self._online_streak = 0
            return NetworkState.OFFLINE if self._offline_streak >= self.config.consecutive_offline else self.state
        self._online_streak = 0
        self._offline_streak = 0
        return NetworkState.INET_ONLY

    def _run_hooks(self, result: ProbeResult, dry_run: bool) -> list[str]:
        if dry_run or not self.hooks:
            return []
        now = self.clock()
        if now - self._last_hook_at < self.config.hook_cooldown:
            return ["cooldown"]
        if self._hook_failures >= self.config.failure_budget:
            return ["failure-budget"]
        failures: list[str] = []
        for hook in self.hooks:
            try:
                hook(result)
            except Exception as exc:  # hooks are isolated from the guardian loop
                failures.append(str(exc))
        self._last_hook_at = now
        if failures:
            self._hook_failures += 1
        else:
            self._hook_failures = 0
        return failures

    def poll(self, *, dry_run: bool = False) -> tuple[NetworkState, ProbeResult, list[str]]:
        """Take one observation, persist state, and run recovery hooks if due."""
        with self.instance_lock():
            result = self.probe.probe()
            previous = self.state
            next_state = self._candidate_state(result.state)
            hooks: list[str] = []
            if next_state == NetworkState.RECOVERED:
                hooks = self._run_hooks(result, dry_run)
                self.state = NetworkState.ONLINE
            else:
                self.state = next_state
            self._save_state()
            if previous == NetworkState.UNKNOWN and self.state == NetworkState.ONLINE:
                self._last_hook_at = self._last_hook_at
            return self.state, result, hooks
