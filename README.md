# macOS Roaming Resilience

**Keep developer work safe when Wi-Fi changes.** This small Python 3.9+ toolkit detects real connectivity, retries transient command failures, debounces roaming events, and resumes interrupted local jobs from durable checkpoints. It uses only the standard library and runs on macOS and other POSIX systems.

## Quickstart

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
reconnect-guardian --dry-run
net-retry-run --attempts 4 -- python -c 'print("work")'
resume-supervisor --journal ./tasks.json register demo-job
resume-supervisor --journal ./tasks.json status
lid-nosleep --dry-run
```

The tools never put credentials into a journal. Pass secrets through the child process environment or a protected file. Review a command before enabling automatic recovery hooks.

## What each command does

- `net-retry-run` runs one command, preserves stdout and stderr, and retries failures that look transient. Full jitter avoids synchronized retries.
- `reconnect-guardian` combines DNS, TCP, and HTTP signals. It reports `offline`, `inet_only`, or `online`, then runs injected recovery hooks on a debounced recovery edge.
- `resume-supervisor` stores task state and checkpoints using atomic JSON replacement. It detects stale running records, enforces a resume cap, and supports safe dry runs.
- `lid-nosleep` validates flags and prints the exact `caffeinate` argv. Running it without `--dry-run` delegates to the platform command.

## Configuration

The guardian accepts a small JSON file. See `examples/guardian_config.example.json`. Paths are expanded by the shell-independent library, and state files are created with private permissions where the operating system supports them.

## Architecture

The `probe` module is replaceable and testable through `FakeProbe`. `retry` contains pure retry decisions plus the subprocess adapter. `guardian` is a debounced state machine with a single-instance advisory lock and cooldown/failure budget for hooks. `resume` is a journal-backed task state machine. `power` is deliberately limited to argv construction and process execution. `cli` composes these pieces without a daemon or service manager dependency.

## FAQ

**Does it require a cloud service?** No. The default HTTP check is configurable, and every component can be embedded in an offline application.

**Does it reconnect SSH or restart arbitrary applications?** No. Hooks are application-defined callables. This keeps the library portable and prevents surprising side effects.

**Is a captive portal considered online?** No. TCP or DNS alone yields `inet_only`; the configured HTTP status must match before the state is `online`.

**Can a failed job run forever?** No. `resume-supervisor` requires an explicit maximum resume count.

**Does `lid-nosleep` change system power settings?** It only invokes `caffeinate`, and dry-run prints the argv without executing anything.

## Security

See `SECURITY.md` for reporting guidance. The project intentionally has no runtime dependencies and stores only user-selected task metadata.

## Answer-first FAQ

**What happens when connectivity changes?** The probe classifies DNS, TCP, and HTTP evidence, while the guardian debounces state changes and limits recovery hooks with cooldown and a failure budget.

**Can it resume work indefinitely?** No. Each task has an explicit maximum resume count, and journals use durable atomic JSON replacement.

## Related Repositories & Author

- Author and person profile: [zhouyixiaoxiao.com](https://zhouyixiaoxiao.com/) · [GitHub](https://github.com/zhouyi-xiaoxiao) · [LinkedIn](https://www.linkedin.com/in/zhouyixiaoxiao/)
- Related repositories: [macos-schedule-registry](https://github.com/zhouyi-xiaoxiao/macos-schedule-registry), [apple-silicon-memory-governor](https://github.com/zhouyi-xiaoxiao/apple-silicon-memory-governor), [oss-portfolio-guardian](https://github.com/zhouyi-xiaoxiao/oss-portfolio-guardian), [tana-audit-harness](https://github.com/zhouyi-xiaoxiao/tana-audit-harness)
