"""Exponential retry helpers and a safe subprocess wrapper."""
from __future__ import annotations

import dataclasses
import os
import random
import re
import subprocess
import sys
import time
from typing import Callable, Iterable, Optional, Sequence

_TRANSIENT = re.compile(
    r"(?i)(timed out|timeout|connection|temporar|network|dns|name resolution|"
    r"broken pipe|reset by peer|unreachable|econn|enotfound|eai_again|"
    r"http\s*5\d\d|status\s*[:=]?\s*429|too many requests|rate limit)"
)


def classify_transient(returncode: int, output: str = "") -> bool:
    """Classify a process failure as retryable without treating every error so."""
    if int(returncode) == 0:
        return False
    return bool(_TRANSIENT.search(output or ""))


@dataclasses.dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5
    base_delay: float = 1.0
    max_delay: float = 60.0
    jitter: bool = True

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("delays cannot be negative")
        if self.max_delay < self.base_delay:
            raise ValueError("max_delay must be >= base_delay")

    def delay(self, attempt: int, random_fn: Callable[[], float] = random.random) -> float:
        """Return full-jitter delay for one-based failed-attempt number."""
        if attempt < 1:
            raise ValueError("attempt must be one-based")
        ceiling = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        return random_fn() * ceiling if self.jitter else ceiling


def run_with_retries(
    command: Sequence[str],
    *,
    policy: RetryPolicy = RetryPolicy(),
    cwd: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
) -> subprocess.CompletedProcess:
    """Run a command, retrying transient failures while preserving output."""
    if not command:
        raise ValueError("command cannot be empty")
    last: Optional[subprocess.CompletedProcess] = None
    for attempt in range(1, policy.max_attempts + 1):
        last = runner(list(command), cwd=cwd, env=env, capture_output=True, text=True)
        if last.returncode == 0 or not classify_transient(last.returncode, (last.stdout or "") + (last.stderr or "")):
            return last
        if attempt < policy.max_attempts:
            sleep(policy.delay(attempt))
    assert last is not None
    return last


def sanitized_command(command: Iterable[str]) -> list[str]:
    """Redact common secret-bearing command-line values for journal/log use."""
    out: list[str] = []
    secret = re.compile(r"(?i)(?:api[_-]?key|token|secret|password|authorization)=")
    token = re.compile(r"\b(?:(?:sk|ghp|xoxb)-|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{12,}")
    for item in command:
        text = os.fspath(item)
        out.append("<redacted>" if secret.search(text) or token.search(text) else text)
    return out
