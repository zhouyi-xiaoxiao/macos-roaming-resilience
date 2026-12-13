"""Portable resilience primitives for developers working across changing networks."""

__version__ = "0.1.0"

from .probe import ConnectivityProbe, ProbeResult, FakeProbe
from .retry import RetryPolicy, run_with_retries, classify_transient
from .guardian import GuardianConfig, NetworkGuardian, NetworkState
from .resume import ResumeJournal, ResumeSupervisor, TaskRecord, TaskState

__all__ = [
    "__version__", "ConnectivityProbe", "ProbeResult", "FakeProbe",
    "RetryPolicy", "run_with_retries", "classify_transient",
    "GuardianConfig", "NetworkGuardian", "NetworkState",
    "ResumeJournal", "ResumeSupervisor", "TaskRecord", "TaskState",
]
