# macOS Roaming Resilience

Four small command line tools for a laptop that keeps changing networks. They can run a command
again when the network comes back, and they keep a record of jobs that were cut off. Python 3.9 or
later, standard library only. They run on macOS and other POSIX systems; `lid-nosleep` needs the
macOS `caffeinate` command.

| Command | What it does |
| --- | --- |
| `reconnect-guardian` | Checks the network, and runs a command of your choice once after an outage ends. |
| `resume-supervisor` | Saves commands in a journal and runs the unfinished ones again. |
| `net-retry-run` | Runs one command and retries it when the failure looks like a network problem. |
| `lid-nosleep` | Runs `caffeinate`, or prints the command it would run. |

## Install

```sh
git clone https://github.com/zhouyi-xiaoxiao/macos-roaming-resilience
cd macos-roaming-resilience
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

## See it work without touching your Wi-Fi

```sh
python examples/outage_demo.py
```

The demo starts a pretend network on 127.0.0.1, takes it offline, brings it back behind a captive
portal, and then lets it work again. This is the output of one run on macOS with Python 3.13:

```text
$ resume-supervisor --journal tasks.json register upload -- sh -c 'echo uploading; echo done >> uploads.txt'
$ reconnect-guardian --config guardian_config.json --watch --interval 0.1 --on-recover 'resume-supervisor --journal tasks.json resume upload'
# the network is now: online
{"action": "none", "hooks": [], "latency": 0.0015023340238258243, "probe": "online", "state": "unknown", "time": "2026-12-24T07:21:05Z"}
{"action": "none", "hooks": [], "latency": 0.0003097499720752239, "probe": "online", "state": "online", "time": "2026-12-24T07:21:06Z"}
# the network is now: offline
{"action": "none", "hooks": [], "latency": null, "probe": "offline", "state": "offline", "time": "2026-12-24T07:21:12Z"}
# the network is now: portal
{"action": "none", "hooks": [], "latency": 0.14702254091389477, "probe": "inet_only", "state": "inet_only", "time": "2026-12-24T07:21:12Z"}
# the network is now: online
uploading
{"action": "succeeded", "hooks": [], "latency": 0.0007859589532017708, "probe": "online", "state": "online", "time": "2026-12-24T07:21:13Z"}
# stopped the guardian, exit code 0
$ resume-supervisor --journal tasks.json status
state: succeeded
last_exit_code: 0
last_duration: 0.104
resume_count: 1
the command ran 1 time(s)
```

## Run a command again after an outage

Register the job. Everything after `--` is the command:

```sh
resume-supervisor --journal ./tasks.json register demo-job -- sh -c 'echo working; date >> demo.log'
```

Run it now. If it fails or is cut off, it stays in the journal as unfinished:

```sh
resume-supervisor --journal ./tasks.json resume demo-job
```

Leave the guardian running. After an outage it starts the job again unless the job has already
succeeded:

```sh
reconnect-guardian --watch --on-recover 'resume-supervisor --journal ./tasks.json resume demo-job --if-needed'
```

Look at the journal:

```sh
resume-supervisor --journal ./tasks.json status
```

## reconnect-guardian

Each poll makes three checks: DNS, a TCP connection, and an HTTP request that must return the
expected status. The result is `online` when the HTTP check passes, `inet_only` when only DNS or TCP
works (a captive portal, for example), and `offline` when nothing does. By default two polls in a
row must agree before the state becomes `online` or `offline`, or leaves `online`. Until then a new
guardian reports `unknown`. The one exception is `inet_only`: unless the state is `online`, a single
poll is enough.

```sh
reconnect-guardian --dry-run
reconnect-guardian
reconnect-guardian
```

Without `--watch` it polls once and exits. The counts are kept in the state file, so you can call it
from a scheduler. With `--watch` it polls every 30 seconds, or every `--interval` seconds, prints a
line when something changes, and stops cleanly on SIGTERM, SIGINT or SIGHUP.

How `--on-recover` behaves:

- It runs once per recovery, which means going from `offline` or `inet_only` to `online`. Starting on
  a working network is not a recovery. Starting offline or behind a captive portal and then getting
  through is one.
- It is split into arguments and started directly. There is no shell, so `&&`, `|`, `$VAR` and `~`
  do not work; put such steps in a script. Nothing received from the network is passed to it.
- Two starts are at least `--cooldown` seconds apart (default 300). A recovery inside that time
  waits; it is not dropped.
- An exit code other than 0 is a failure. The command is tried again after the cooldown, up to
  `--max-failures` times per recovery (default 3).
- The guardian does not poll while the command runs. There is no time limit unless you set
  `--action-timeout`.
- If the guardian is stopped, it stops the command too, and the recovery stays due. If the guardian
  is killed, the next one waits for the old command to end, counts it as a failed attempt because the
  result is unknown, and tries again if attempts are left.
- If the job from the example above is still running when the network returns, `resume` starts nothing
  and exits with 2. The guardian counts that as a failed attempt and asks again after the cooldown.

`--dry-run` runs nothing and does not change the state file.

A single poll exits with 0, with 1 if the recovery command failed or was given up on, with 2 for bad settings,
and with 3 if another guardian is using the same state file or the file cannot be used.

Settings can also come from `--config FILE`; see `examples/guardian_config.example.json`. There
`on_recover` is a list of arguments. The `probe` section chooses the hosts and the URL to check, and
`"dns_host": null` skips the DNS check.

```sh
reconnect-guardian --config examples/guardian_config.example.json --dry-run
```

## resume-supervisor

`register` saves the argument list, the current directory (or `--cwd`) and the resume cap
(`--max-resumes`, default 3). **The arguments are written to the journal in plain text.** Pass
secrets through the environment, which is not saved. `register` refuses arguments that look like
secrets, but it only knows a few common patterns.

`resume` runs the command in that directory with your current environment and no standard input. The
exit code decides whether the task is `succeeded` or `failed`; the code and the duration are saved.
The command's output is passed through, and the final record goes to standard error.

| Exit code | Meaning |
| --- | --- |
| 0 | The command ran and exited with 0. With `--if-needed`, also when it had already succeeded. |
| 1 | The command ran and failed, or could not be started. |
| 2 | Nothing was started: unknown task, no command, finished, running, or resume cap reached. |
| 3 | The journal is damaged, cannot be read or written, or is from a newer version. If the command ran but its result could not be saved, the message says so. |
| 128 + n | `resume` received signal n, stopped the command and marked the task `interrupted`. |

Limits worth knowing:

- Only one process can run a task at a time. If `resume` itself is killed, its command may live on;
  the task then counts as running until that command ends.
- Do not register a command that moves its work to the background. The task ends when the command you
  registered exits, and what it left behind is not tracked.
- A task is not guaranteed to run exactly once. If the machine loses power after the command
  finished but before the result was saved, the task runs again. Use commands that can be repeated.
- A damaged journal is renamed to `tasks.json.corrupt-<time>`, and the command exits with 3. The
  tasks in it have to be recovered from that copy or registered again.
- Keep the journal on a local disk. The locks are not reliable on every network file system.

## net-retry-run and lid-nosleep

```sh
net-retry-run --attempts 4 -- python -c 'print("work")'
lid-nosleep --dry-run
```

`net-retry-run` looks for words such as "timeout" or "connection" in the output of a failed command
and retries with a random, growing delay. Other failures are returned at once. Output is shown when
the command ends.

## Library

The same parts can be used from Python: `ConnectivityProbe` and `FakeProbe`, `NetworkGuardian` with
callables as hooks, `ResumeSupervisor`, and `run_with_retries`. What changed between versions is in
`CHANGELOG.md`. For security reports, see `SECURITY.md`.

## Related Repositories & Author

- Author and person profile: [zhouyixiaoxiao.com](https://zhouyixiaoxiao.com/) · [GitHub](https://github.com/zhouyi-xiaoxiao) · [LinkedIn](https://www.linkedin.com/in/zhouyixiaoxiao/)
- Related repositories: [macos-schedule-registry](https://github.com/zhouyi-xiaoxiao/macos-schedule-registry), [apple-silicon-memory-governor](https://github.com/zhouyi-xiaoxiao/apple-silicon-memory-governor), [oss-portfolio-guardian](https://github.com/zhouyi-xiaoxiao/oss-portfolio-guardian), [tana-audit-harness](https://github.com/zhouyi-xiaoxiao/tana-audit-harness)
