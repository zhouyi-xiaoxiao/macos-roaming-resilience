"""Command-line entry points for the resilience toolkit."""
from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import shlex
import shutil
import signal
import sys
import time
import urllib.parse
from typing import Any, Optional, Sequence, TextIO

from .files import damaged_copies
from .guardian import CommandHook, GuardianConfig, NetworkGuardian, NetworkState
from .power import run_caffeinate
from .probe import ConnectivityProbe, ProbeResult
from .process import StopSignals
from .resume import JournalError, NotRunError, ResumeJournal, ResumeSupervisor, TaskRecord, TaskState
from .retry import RetryPolicy, run_with_retries, sanitized_command


# Shared by reconnect-guardian and resume-supervisor.
EXIT_FAILED = 1  # the command ran and failed
EXIT_NOT_RUN = 2  # bad arguments, or nothing was started
EXIT_UNUSABLE = 3  # state or journal is damaged, unreadable or locked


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


_CONFIG_KEYS = {field.name for field in dataclasses.fields(GuardianConfig)}
_PROBE_KEYS = {"dns_host", "tcp_host", "tcp_port", "http_url", "http_statuses"}
_COMMAND_LINE_KEYS = {"probe", "on_recover", "interval", "action_timeout"}
_SHELL_OPERATORS = {"&&", "||", ";", "|", "&", ">", ">>", "<", "2>", "2>&1"}


def _read_config(path: Optional[pathlib.Path]) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        raw = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("invalid config: {}".format(exc)) from exc
    if not isinstance(raw, dict):
        raise ValueError("config must be a JSON object")
    unknown = set(raw) - _CONFIG_KEYS - _COMMAND_LINE_KEYS
    if unknown:
        raise ValueError("unknown config keys: {}".format(", ".join(sorted(unknown))))
    return raw


def _build_probe(settings: object, timeout: float) -> ConnectivityProbe:
    if not isinstance(settings, dict):
        raise ValueError("probe must be a JSON object")
    unknown = set(settings) - _PROBE_KEYS
    if unknown:
        raise ValueError("unknown probe keys: {}".format(", ".join(sorted(unknown))))
    probe = ConnectivityProbe(timeout=_positive("timeout", timeout), **settings)
    url = urllib.parse.urlparse(probe.http_url)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("http_url must be an http or https URL")
    for port in (probe.tcp_port, url.port or 80):
        if not 0 < port < 65536:
            raise ValueError("port out of range: {}".format(port))
    if probe.dns_host == "" or not probe.tcp_host:
        raise ValueError("a host name is empty; null for dns_host skips the DNS check")
    for host in filter(None, (probe.dns_host, probe.tcp_host, url.hostname)):
        host.encode("idna")  # what the resolver will do; raises ValueError for a malformed name
    if not probe.http_statuses or not all(100 <= code < 600 for code in probe.http_statuses):
        raise ValueError("http_statuses must be a list of HTTP status codes")
    return probe


def _action_argv(option: Optional[str], configured: object) -> Optional[list[str]]:
    """Split the action into arguments. It is never handed to a shell."""
    if option is not None:
        argv = shlex.split(option)
        operators = sorted(_SHELL_OPERATORS.intersection(argv))
        if operators:
            raise ValueError("--on-recover does not use a shell, so {} would be passed as plain text; "
                             "put the steps in a script".format(" ".join(operators)))
    elif configured is None:
        return None
    elif isinstance(configured, list) and all(isinstance(part, str) for part in configured):
        argv = list(configured)
    else:
        raise ValueError("on_recover in the config must be a list of strings")
    if not argv or not argv[0]:
        raise ValueError("the recovery action is empty")
    if shutil.which(argv[0]) is None:
        raise ValueError("recovery action not found or not executable: {}".format(argv[0]))
    return argv


def _positive(name: str, value: object) -> float:
    number = float(value)  # type: ignore[arg-type]
    if not 0 < number <= 10_000_000:
        raise ValueError("{} must be more than 0 and at most 10000000 seconds".format(name))
    return number


def cmd_guardian(args: argparse.Namespace) -> int:
    try:
        raw = _read_config(args.config)
        fields = {key: raw[key] for key in _CONFIG_KEYS & set(raw)}
        if args.cooldown is not None:
            fields["hook_cooldown"] = args.cooldown
        if args.max_failures is not None:
            fields["failure_budget"] = args.max_failures
        config = GuardianConfig(**fields)
        probe = _build_probe(raw.get("probe", {}), args.timeout)
        argv = _action_argv(args.on_recover, raw.get("on_recover"))
        interval = _positive("interval", args.interval if args.interval is not None else raw.get("interval", 30))
        limit = args.action_timeout if args.action_timeout is not None else raw.get("action_timeout")
        if limit is not None:
            limit = _positive("action timeout", limit)
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
        print("bad settings: {}".format(exc), file=sys.stderr)
        return EXIT_NOT_RUN

    with StopSignals() as stop:
        hooks = [CommandHook(argv, timeout=limit, stop=stop)] if argv else []
        guardian = NetworkGuardian(probe, hooks=hooks, config=config)
        try:
            if args.watch:
                return _watch(guardian, interval, stop, args.dry_run)
            state, result, messages = guardian.poll(dry_run=args.dry_run)
        except (RuntimeError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            return EXIT_UNUSABLE
        _report(guardian, state, result, messages)
    if stop.signum is not None:
        return 128 + stop.signum
    return EXIT_FAILED if guardian.last_action in ("failed", "gave-up") else 0


def _report(guardian: NetworkGuardian, state: NetworkState, result: ProbeResult, messages: list[str]) -> None:
    for notice in guardian.notices:
        print(notice, file=sys.stderr)
    guardian.notices.clear()
    print(json.dumps({
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "state": state.value, "probe": result.state,
        "latency": result.latency, "action": guardian.last_action, "hooks": messages,
    }, sort_keys=True), flush=True)


def _watch(guardian: NetworkGuardian, interval: float, stop: StopSignals, dry_run: bool) -> int:
    """Print a line when the state changes or the action does something new."""
    shown = None
    for state, result, messages in guardian.watch(interval, stop, dry_run=dry_run):
        current = (state, guardian.last_action)
        ran = guardian.last_action in ("succeeded", "failed", "gave-up", "stopped")
        if ran or shown is None or state != shown[0] or (current != shown and guardian.last_action != "none"):
            _report(guardian, state, result, messages)
        shown = current
    return 0


def _print_record(record: TaskRecord, stream: TextIO, **extra: object) -> None:
    print(json.dumps({**record.to_dict(), **extra}, sort_keys=True), file=stream, flush=True)


def cmd_resume(args: argparse.Namespace) -> int:
    supervisor = ResumeSupervisor(ResumeJournal(args.journal))
    for kept in damaged_copies(supervisor.journal.path):
        print("note: a damaged journal was kept earlier as {}".format(kept), file=sys.stderr)
    try:
        return args.action_func(args, supervisor)
    except JournalError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_UNUSABLE
    except OSError as exc:
        print("cannot use journal {}: {}".format(supervisor.journal.path, exc), file=sys.stderr)
        return EXIT_UNUSABLE


def _resume_status(_args: argparse.Namespace, supervisor: ResumeSupervisor) -> int:
    print(json.dumps({key: record.to_dict() for key, record in supervisor.journal.load().items()}, indent=2, sort_keys=True))
    return 0


def _resume_reconcile(args: argparse.Namespace, supervisor: ResumeSupervisor) -> int:
    print(json.dumps({"reconciled": supervisor.reconcile_stale(stale_after=args.stale_after)}))
    return 0


def _resume_register(args: argparse.Namespace, supervisor: ResumeSupervisor) -> int:
    command = args.command_after_separator
    if command and not args.allow_secret_args and sanitized_command(command) != command:
        print("an argument looks like a secret and would be written to the journal; pass it through the environment, "
              "or use --allow-secret-args if it is not one", file=sys.stderr)
        return EXIT_NOT_RUN
    try:
        record = supervisor.register(args.task_id, max_resumes=args.max_resumes, command=command, cwd=args.cwd,
                                     replace=args.replace)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_NOT_RUN
    if not record.command:
        print("note: no command given after --, so resume will refuse this task", file=sys.stderr)
    _print_record(record, sys.stdout)
    return 0


def _resume_run(args: argparse.Namespace, supervisor: ResumeSupervisor) -> int:
    try:
        with StopSignals() as stop:
            record = supervisor.resume(args.task_id, dry_run=args.dry_run, stop=stop)
    except KeyError:
        print("no such task: {}".format(args.task_id), file=sys.stderr)
        return EXIT_NOT_RUN
    except NotRunError as exc:
        print(str(exc), file=sys.stderr)
        if args.if_needed and exc.state == TaskState.SUCCEEDED:
            print(json.dumps({"ran": False, "state": exc.state.value, "task_id": args.task_id}, sort_keys=True))
            return 0
        return EXIT_NOT_RUN
    if args.dry_run:
        _print_record(record, sys.stdout, ran=False)
        return 0
    # On stderr, so that stdout holds exactly what the command printed.
    _print_record(record, sys.stderr, ran=True)
    if record.state == TaskState.SUCCEEDED:
        return 0
    return 128 + stop.signum if stop.signum is not None else EXIT_FAILED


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

    guardian = subs.add_parser("reconnect-guardian", help="report connectivity and run a command after an outage")
    guardian.add_argument("--config", type=pathlib.Path, help="JSON config file")
    guardian.add_argument("--timeout", type=float, default=3.0,
                          help="limit in seconds for connecting and for each reply (default 3); DNS uses the system's own limit")
    guardian.add_argument("--watch", action="store_true", help="keep polling until SIGTERM, SIGINT or SIGHUP")
    guardian.add_argument("--interval", type=float, help="seconds between polls with --watch (default 30)")
    guardian.add_argument("--on-recover", metavar="COMMAND", help="run this once after an outage ends; split into arguments, no shell")
    guardian.add_argument("--cooldown", type=float, help="shortest time in seconds between two starts of the command (default 300)")
    guardian.add_argument("--max-failures", type=int, help="attempts per recovery before giving up (default 3)")
    guardian.add_argument("--action-timeout", type=float, help="stop the command after this many seconds (default: no limit)")
    guardian.add_argument("--dry-run", action="store_true", help="report only: run nothing and leave the state file alone")
    guardian.set_defaults(func=cmd_guardian)

    resume = subs.add_parser("resume-supervisor", help="register commands and re-run the unfinished ones")
    resume.add_argument("--journal", type=pathlib.Path, default=pathlib.Path("~/.local/state/macos-roaming-resilience/tasks.json"))
    resume_subs = resume.add_subparsers(dest="action", required=True)
    status = resume_subs.add_parser("status", help="print every task")
    status.set_defaults(action_func=_resume_status)
    rec = resume_subs.add_parser("reconcile", help="mark runs that died as interrupted")
    rec.add_argument("--stale-after", type=float, default=300.0,
                     help="age limit in seconds for records marked running by an application; runs started by resume are checked for life")
    rec.set_defaults(action_func=_resume_reconcile)
    reg = resume_subs.add_parser("register", usage="%(prog)s [options] task_id -- command [argument ...]",
                                 help="save a command; its arguments are written to the journal")
    reg.add_argument("task_id")
    reg.add_argument("--max-resumes", type=int, default=3, help="how many times the task may be started (default 3)")
    reg.add_argument("--cwd", help="directory to run in (default: the current one)")
    reg.add_argument("--replace", action="store_true", help="overwrite an existing task and start its counters at zero")
    reg.add_argument("--allow-secret-args", action="store_true", help="save arguments even if they look like secrets")
    reg.set_defaults(action_func=_resume_register)
    run = resume_subs.add_parser("resume", help="run a task's command unless it is finished, running or used up")
    run.add_argument("task_id")
    run.add_argument("--if-needed", action="store_true", help="exit 0 without running when the task already succeeded")
    run.add_argument("--dry-run", action="store_true", help="check that the task could run, without running it")
    run.set_defaults(action_func=_resume_run)
    resume.set_defaults(func=cmd_resume)

    power = subs.add_parser("lid-nosleep", help="build or run a caffeinate command")
    power.add_argument("--flags", default="dimsu")
    power.add_argument("--dry-run", action="store_true")
    power.add_argument("command", nargs=argparse.REMAINDER)
    power.set_defaults(func=lambda args: run_caffeinate(flags=args.flags, command=args.command or None, dry_run=args.dry_run))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Our parent may have ignored it, and then exit codes can get lost; see run_command.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    argv = list(sys.argv[1:] if argv is None else argv)
    command = None
    if argv[:1] == ["resume-supervisor"] and "--" in argv:
        # Split here: argparse would mix up our options with the command's own.
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1:]
    parser = build_parser()
    args = parser.parse_args(argv)
    if command is not None and args.action != "register":
        parser.error("only register takes a command after --")
    args.command_after_separator = command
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
