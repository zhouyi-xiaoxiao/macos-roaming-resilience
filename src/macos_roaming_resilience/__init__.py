"""Portable resilience primitives for developers working across changing networks."""

__version__ = "0.2.0"

from .probe import ConnectivityProbe, ProbeResult, FakeProbe
from .retry import RetryPolicy, run_with_retries, classify_transient
from .guardian import CommandHook, GuardianConfig, NetworkGuardian, NetworkState
from .resume import (
    JournalDamagedError, JournalError, NotRunError, ResumeJournal, ResumeSupervisor, TaskRecord, TaskState,
)

__all__ = [
    "__version__", "ConnectivityProbe", "ProbeResult", "FakeProbe",
    "RetryPolicy", "run_with_retries", "classify_transient",
    "CommandHook", "GuardianConfig", "NetworkGuardian", "NetworkState",
    "JournalDamagedError", "JournalError", "NotRunError",
    "ResumeJournal", "ResumeSupervisor", "TaskRecord", "TaskState",
]
