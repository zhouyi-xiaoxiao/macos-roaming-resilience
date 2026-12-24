"""Debounced connectivity guardian that runs a recovery action after an outage."""
from __future__ import annotations

import contextlib
import dataclasses
import enum
import fcntl
import json
import os
import pathlib
import time
from typing import Callable, Iterable, Iterator, Optional, Sequence

from .files import set_aside, write_json
from .probe import ProbeResult
from .process import CommandResult, RunLock, StopSignals, checked_run, run_command, run_is_alive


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
        if not self.hook_cooldown >= 0 or self.failure_budget < 1:
            raise ValueError("cooldown cannot be negative and the failure budget must be at least 1")

    def expanded(self, path: pathlib.Path) -> pathlib.Path:
        return pathlib.Path(os.path.expanduser(str(path)))


# resume-supervisor needs up to 10 seconds to stop its own command and save the result.
ACTION_STOP_GRACE = 15.0


class ActionStopped(Exception):
    """The action was cut short because the guardian itself was told to stop."""


class CommandHook:
    """Run an argument list as the recovery action. No shell is involved."""

    def __init__(self, argv: Sequence[str], *, timeout: Optional[float] = None, stop: Optional[StopSignals] = None) -> None:
        self.argv = list(argv)
        self.timeout = timeout
        self.stop = stop

    def __call__(self, _result: ProbeResult) -> None:
        self.run()

    def run(self, lock: Optional[RunLock] = None, on_start: Optional[Callable[[int, str], None]] = None) -> CommandResult:
        result = run_command(self.argv, timeout=self.timeout, lock=lock, stop=self.stop, on_start=on_start,
                             grace=ACTION_STOP_GRACE)
        if result.stopped_by is not None:
            raise ActionStopped(result.error)
        if not result.ok:
            raise RuntimeError(result.error)
        return result


class NetworkGuardian:
    """Poll a probe and run the recovery hooks once for each debounced recovery.

    A recovery stays due until the hooks succeed or use up ``failure_budget``.
    ``hook_cooldown`` is the shortest time between two starts. What happened in
    the last poll is in ``last_action``: none, not-configured, would-run,
    cooldown, still-running, stopped, succeeded, failed or gave-up.
    """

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
        self.last_action = "none"
        self.notices: list[str] = []
        self._clear()
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            self._read_state()

    @property
    def lock_path(self) -> pathlib.Path:
        return self.config.expanded(self.config.lock_path)

    @property
    def state_path(self) -> pathlib.Path:
        return self.config.expanded(self.config.state_path)

    def _clear(self) -> None:
        self.state = NetworkState.UNKNOWN
        self._online_streak = 0
        self._offline_streak = 0
        self._last_hook_at: Optional[float] = None
        self._hook_failures = 0
        self._pending = False
        self._hooks_used = False
        self._running: Optional[dict[str, object]] = None

    def _read_state(self) -> None:
        data = json.loads(self.state_path.read_bytes().decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        running = data.get("running_action")
        if running is not None:
            name, pid = checked_run(running["lock"], running.get("pid"))
            running = {"lock": name, "pid": pid, "pid_started": str(running.get("pid_started") or "")}
        last = data.get("last_hook_at")
        fields = (NetworkState(str(data.get("state", "unknown"))), int(data.get("online_streak", 0)),
                  int(data.get("offline_streak", 0)), float(last) if last else None, int(data.get("hook_failures", 0)),
                  bool(data.get("recovery_pending", False)), bool(data.get("hooks_used", False)), running)
        (self.state, self._online_streak, self._offline_streak, self._last_hook_at, self._hook_failures,
         self._pending, self._hooks_used, self._running) = fields

    def _load_state(self) -> None:
        """Re-read the file with the lock held: another process may have polled since."""
        try:
            self._read_state()
        except FileNotFoundError:
            self._clear()
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as exc:
            kept = set_aside(self.state_path)
            self.notices.append("state file was damaged ({}); kept as {} and starting from unknown".format(exc, kept))
            self._clear()

    def _save_state(self) -> None:
        write_json(self.state_path, {
            "state": self.state.value,
            "online_streak": self._online_streak,
            "offline_streak": self._offline_streak,
            "last_hook_at": self._last_hook_at,
            "hook_failures": self._hook_failures,
            "recovery_pending": self._pending,
            "hooks_used": self._hooks_used,
            "running_action": self._running,
            "saved_at": self.clock(),
        })

    @contextlib.contextmanager
    def instance_lock(self):
        """Hold the lock that keeps a second guardian away from the same state."""
        path = self.lock_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("another guardian instance is already running") from None
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode("ascii"))
            yield
        finally:
            os.close(fd)

    def _candidate_state(self, observed: str) -> NetworkState:
        if observed == "online":
            self._online_streak += 1
            self._offline_streak = 0
            if self._online_streak < self.config.consecutive_online:
                return self.state
            if self.state in (NetworkState.OFFLINE, NetworkState.INET_ONLY):
                return NetworkState.RECOVERED
            return NetworkState.ONLINE
        self._online_streak = 0
        self._offline_streak += 1
        confirmed = self._offline_streak >= self.config.consecutive_offline
        if observed == "offline":
            return NetworkState.OFFLINE if confirmed else self.state
        # One failed HTTP check must not turn a working connection into an outage.
        if self.state == NetworkState.ONLINE and not confirmed:
            return self.state
        return NetworkState.INET_ONLY

    def _previous_action_alive(self) -> bool:
        if self._running is None:
            return False
        path = self.state_path.with_name(str(self._running["lock"]))
        return run_is_alive(path, self._running["pid"], str(self._running["pid_started"]))  # type: ignore[arg-type]

    def _forget_running(self) -> None:
        if self._running is not None:
            with contextlib.suppress(OSError):
                os.unlink(self.state_path.with_name(str(self._running["lock"])))
        self._running = None

    def _count_failure(self) -> str:
        self._hook_failures += 1
        if self._hook_failures >= self.config.failure_budget:
            self._pending = False
            return "gave-up"
        return "failed"

    def _run_due_hooks(self, result: ProbeResult, dry_run: bool) -> list[str]:
        self.last_action = "none"
        if self._running is not None:
            if self._previous_action_alive():
                self.last_action = "still-running"
                return ["still-running"]
            if not dry_run:
                # The guardian died while the action ran, so its result is unknown.
                self._forget_running()
                if self._pending and self._count_failure() == "gave-up":
                    self.last_action = "gave-up"
                    return ["the last action ended without a result", "failure-budget"]
        if not self._pending or self.state != NetworkState.ONLINE or result.state != "online":
            return []
        if not self.hooks:
            self.last_action = "not-configured"
            return []
        now = self.clock()
        # A start time in the future means the clock was set back; do not wait for it.
        if self._last_hook_at is not None and 0 <= now - self._last_hook_at < self.config.hook_cooldown:
            self.last_action = "cooldown"
            return ["cooldown"]
        if dry_run:
            self.last_action = "would-run"
            self._pending = False
            return []
        return self._run_hooks(result, now)

    def _run_hooks(self, result: ProbeResult, now: float) -> list[str]:
        lock = RunLock.beside(self.state_path)
        self._running = {"lock": lock.path.name, "pid": None, "pid_started": ""}
        self._last_hook_at = now

        def on_start(pid: int, started: str) -> None:
            self._running = {"lock": lock.path.name, "pid": pid, "pid_started": started}
            self._save_state()

        failures: list[str] = []
        stopped = False
        try:
            # Saved before anything runs, so a crash from here on is noticed next time.
            self._save_state()
            for hook in self.hooks:
                try:
                    if isinstance(hook, CommandHook):
                        hook.run(lock, on_start)
                    else:
                        hook(result)
                except ActionStopped as exc:
                    failures.append(str(exc))
                    stopped = True
                    break
                except Exception as exc:  # one hook cannot take the guardian down
                    failures.append(str(exc) or type(exc).__name__)
        finally:
            lock.release()
        self._running = None
        if stopped:
            self.last_action = "stopped"  # still due: the next start runs it again
        elif failures:
            self.last_action = self._count_failure()
        else:
            self.last_action = "succeeded"
            self._pending = False
            self._hook_failures = 0
        return failures

    def _poll(self, dry_run: bool) -> tuple[NetworkState, ProbeResult, list[str]]:
        result = self.probe.probe()
        next_state = self._candidate_state(result.state)
        if next_state == NetworkState.RECOVERED:
            self.state = NetworkState.ONLINE
            # Remembered even when this run has no hooks, if other runs on this state do.
            if self.hooks or self._hooks_used:
                self._pending = True
                self._hook_failures = 0
        else:
            self.state = next_state
        self._hooks_used = self._hooks_used or bool(self.hooks)
        hooks = self._run_due_hooks(result, dry_run)
        if not dry_run:
            self._save_state()
        return self.state, result, hooks

    def poll(self, *, dry_run: bool = False) -> tuple[NetworkState, ProbeResult, list[str]]:
        """Take one observation and act on it. A dry run writes nothing and runs nothing."""
        if dry_run:
            return self._poll(True)
        with self.instance_lock():
            self._load_state()
            return self._poll(False)

    def watch(self, interval: float, stop: StopSignals, *, dry_run: bool = False) -> Iterator[tuple[NetworkState, ProbeResult, list[str]]]:
        """Poll until a stop is requested, holding the instance lock throughout."""
        with contextlib.nullcontext() if dry_run else self.instance_lock():
            if not dry_run:
                self._load_state()
            while stop.signum is None:
                yield self._poll(dry_run)
                if stop.wait(interval):
                    return
