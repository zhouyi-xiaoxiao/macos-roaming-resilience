"""Command-line entry points for the resilience toolkit."""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from typing import Optional, Sequence

from .guardian import GuardianConfig, NetworkGuardian
from .power import run_caffeinate
from .probe import ConnectivityProbe
from .resume import ResumeJournal, ResumeSupervisor, TaskState
from .retry import RetryPolicy, run_with_retries


def _add_common_probe(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=pathlib.Path, help="JSON config file")
    parser.add_argument("--dry-run", action="store_true", help="observe and print actions without running hooks")


def cmd_retry(args: argparse.Namespace) -> int:
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("provide a command after --", file=sys.stderr)
        return 2
    result = run_with_retries(command, policy=RetryPolicy(args.attempts, args.base_delay, args.max_delay, not args.no_jitter), cwd=args.cwd)
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        sys.stderr.write(result.stderr)
    return int(result.returncode)


def _load_guardian_config(path: Optional[pathlib.Path]) -> GuardianConfig:
    if path is None:
        return GuardianConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("invalid config: {}".format(exc))
    if not isinstance(raw, dict):
        raise ValueError("config must be a JSON object")
    allowed = {"consecutive_online", "consecutive_offline", "hook_cooldown", "failure_budget", "lock_path", "state_path"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError("unknown config keys: {}".format(", ".join(sorted(unknown))))
    return GuardianConfig(**raw)


def cmd_guardian(args: argparse.Namespace) -> int:
    try:
        config = _load_guardian_config(args.config)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    guardian = NetworkGuardian(ConnectivityProbe(timeout=args.timeout), config=config)
    try:
        state, result, hooks = guardian.poll(dry_run=args.dry_run)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    print(json.dumps({"state": state.value, "probe": result.state, "latency": result.latency, "hooks": hooks}, sort_keys=True))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    supervisor = ResumeSupervisor(ResumeJournal(args.journal))
    if args.action == "status":
        print(json.dumps({key: record.to_dict() for key, record in supervisor.journal.load().items()}, indent=2, sort_keys=True))
        return 0
    if args.action == "reconcile":
        print(json.dumps({"reconciled": supervisor.reconcile_stale(stale_after=args.stale_after)}))
        return 0
    if args.action == "register":
        record = supervisor.register(args.task_id, max_resumes=args.max_resumes)
        print(json.dumps(record.to_dict(), sort_keys=True))
        return 0
    if args.action == "resume":
        try:
            record = supervisor.resume(args.task_id, lambda _record: None, dry_run=args.dry_run)
        except (KeyError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(record.to_dict(), sort_keys=True))
        return 0
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="macos-roaming-resilience", description="Portable resilience tools for changing networks")
    subs = parser.add_subparsers(dest="command_name", required=True)

    retry = subs.add_parser("net-retry-run", help="retry a transiently failing command")
    retry.add_argument("--attempts", type=int, default=5)
    retry.add_argument("--base-delay", type=float, default=1.0)
    retry.add_argument("--max-delay", type=float, default=60.0)
    retry.add_argument("--no-jitter", action="store_true")
    retry.add_argument("--cwd")
    retry.add_argument("command", nargs=argparse.REMAINDER)
    retry.set_defaults(func=cmd_retry)

    guardian = subs.add_parser("reconnect-guardian", help="debounce connectivity and report recovery")
    guardian.add_argument("--config", type=pathlib.Path)
    guardian.add_argument("--timeout", type=float, default=3.0)
    guardian.add_argument("--dry-run", action="store_true")
    guardian.set_defaults(func=cmd_guardian)

    resume = subs.add_parser("resume-supervisor", help="inspect and resume durable task records")
    resume.add_argument("--journal", type=pathlib.Path, default=pathlib.Path("~/.local/state/macos-roaming-resilience/tasks.json"))
    resume_subs = resume.add_subparsers(dest="action", required=True)
    resume_subs.add_parser("status")
    rec = resume_subs.add_parser("reconcile")
    rec.add_argument("--stale-after", type=float, default=300.0)
    reg = resume_subs.add_parser("register")
    reg.add_argument("task_id")
    reg.add_argument("--max-resumes", type=int, default=3)
    run = resume_subs.add_parser("resume")
    run.add_argument("task_id")
    run.add_argument("--dry-run", action="store_true")
    resume.set_defaults(func=cmd_resume)

    power = subs.add_parser("lid-nosleep", help="build or run a caffeinate command")
    power.add_argument("--flags", default="dimsu")
    power.add_argument("--dry-run", action="store_true")
    power.add_argument("command", nargs=argparse.REMAINDER)
    power.set_defaults(func=lambda args: run_caffeinate(flags=args.flags, command=args.command or None, dry_run=args.dry_run))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


def entry_retry() -> int:
    return main(["net-retry-run"] + sys.argv[1:])


def entry_guardian() -> int:
    return main(["reconnect-guardian"] + sys.argv[1:])


def entry_resume() -> int:
    return main(["resume-supervisor"] + sys.argv[1:])


def entry_power() -> int:
    return main(["lid-nosleep"] + sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
