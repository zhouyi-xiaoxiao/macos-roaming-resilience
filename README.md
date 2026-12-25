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

The demo starts a pretend network on 127.0.0.1 and takes it offline, and a job that needs the
network fails. Then the network comes back, first behind a captive portal and then for real, and the
guardian runs the job again. This is the output of one run on macOS with Python 3.13:

```text
$ resume-supervisor --journal tasks.json register upload -- python upload.py 127.0.0.1:61978
$ reconnect-guardian --config guardian_config.json --watch --interval 0.1 --on-recover 'resume-supervisor --journal tasks.json resume upload'
# the network is now: online
{"action": "none", "hooks": [], "latency": 0.0011143330484628677, "probe": "online", "state": "unknown", "time": "2026-12-24T11:04:35Z"}
{"action": "none", "hooks": [], "latency": 0.0002727499231696129, "probe": "online", "state": "online", "time": "2026-12-24T11:04:35Z"}
# the network is now: offline
{"action": "none", "hooks": [], "latency": null, "probe": "offline", "state": "offline", "time": "2026-12-24T11:04:45Z"}
$ resume-supervisor --journal tasks.json resume upload
upload failed: timed out
# exit code 1
# the network is now: portal
{"action": "none", "hooks": [], "latency": 0.0001700829016044736, "probe": "inet_only", "state": "inet_only", "time": "2026-12-24T11:05:03Z"}
# the network is now: online
uploaded
{"action": "succeeded", "hooks": [], "latency": 0.00024933298118412495, "probe": "online", "state": "online", "time": "2026-12-24T11:05:10Z"}
# stopped the guardian, exit code 0
$ resume-supervisor --journal tasks.json status
state: succeeded
last_exit_code: 0
last_duration: 0.602
resume_count: 2
the pretend network received 1 upload(s)
```

## Run a command again after an outage

Register the job. Everything after `--` is the command:

```sh
resume-supervisor register demo-job -- sh -c 'echo working; date >> demo.log'
```

Run it now. If it fails or is cut off, it stays in the journal as unfinished:

```sh
resume-supervisor resume demo-job
```

Leave the guardian running. After an outage it starts the job again unless the job has already
succeeded:

```sh
reconnect-guardian --watch --on-recover 'resume-supervisor resume demo-job --if-needed'
```

Look at the journal:

```sh
resume-supervisor status
```

## reconnect-guardian

Each poll looks up a host name, opens a TCP connection and, if that works, sends an HTTP request that
must return the expected status. The result is `online` when the HTTP request passes, `inet_only`
when only DNS or TCP works (behind a captive portal, for example), and `offline` when nothing does.

One poll does not decide much. A new guardian starts at `unknown`. By default the state becomes
`online` after two `online` results in a row, and it takes two other results in a row to leave
`online` or to become `offline`. A state that is not `online` becomes `inet_only` after one such
result.

```sh
reconnect-guardian --dry-run
reconnect-guardian
reconnect-guardian
```

Without `--watch` it polls once and exits. The counts are kept in the state file, so you can call it
from a scheduler. With `--watch` it waits 30 seconds between polls, or `--interval` seconds, and
prints a line when something changes. SIGTERM, SIGINT and SIGHUP end it cleanly, after the check in
progress. The state file is `guardian.json` in `~/.local/state/macos-roaming-resilience/`, next to a
lock file that keeps a second guardian out.

How `--on-recover` behaves:

- It runs once per recovery, which means going from `offline` or `inet_only` to `online`. Starting on
  a working network is not a recovery. Starting offline or behind a captive portal and then getting
  through is one.
- It is split into arguments and started directly. There is no shell, so `&&`, `|`, `$VAR` and `~`
  do not work; put such steps in a script. A lone `|` or `&&` is refused even in quotes; if the program
  needs one as an argument, use `on_recover` in the config file. The program must be on the `PATH` or
  be given with its path, which is checked at the start. Nothing received from the network is passed
  to it.
- Two starts are at least `--cooldown` seconds apart (default 300). A recovery inside that time
  waits; it is not dropped. Several of them share one run.
- An exit code other than 0 is a failure. The command is tried again after the cooldown, until it has
  failed `--max-failures` times for the same recovery (default 3).
- The guardian does not poll while the command runs. There is no time limit unless you set
  `--action-timeout`.
- If the guardian is stopped, it stops the command too, and the recovery stays due. If the guardian
  is killed, the next one waits for the old command to end, counts it as a failed attempt because the
  result is unknown, and tries again if attempts are left.
- If the job from the example above is still running when the network returns, `resume` starts nothing
  and exits with 2. The guardian counts that as a failed attempt and asks again after the cooldown.

`--dry-run` runs nothing and does not change the state file.

A single poll exits with 0 even when the network is down; the output has the state. It exits with 1 if
the recovery command failed or was given up on, with 2 for bad settings, with 3 if another guardian
holds the lock or the state file cannot be read or written, and with 128 + n after signal n. If the
command ran but the state could not be saved, the message says so.

A damaged state file does not change the exit code. It is renamed to `guardian.json.corrupt-<time>`,
a note goes to standard error, and the guardian starts again at `unknown`. A recovery that was still
due is forgotten.

Settings can also come from `--config FILE`; see `examples/guardian_config.example.json`. Options on
the command line win. In the file, `on_recover` is a list of arguments. The `probe` section chooses
the hosts and the URL to check, and `"dns_host": null` skips the DNS check.

```sh
reconnect-guardian --config examples/guardian_config.example.json --dry-run
```

## resume-supervisor

`register` saves the argument list, the current directory (or `--cwd`) and how many times the task may
be started (`--max-resumes`, default 3). They go into the journal, which is `tasks.json` in
`~/.local/state/macos-roaming-resilience/`. To use another file, put `--journal FILE` before
`register` and the other subcommands.

**The arguments are written to the journal in plain text.** Pass secrets through the environment,
which is not saved. `register` refuses arguments that look like secrets, but it only knows a few
common patterns.

`resume` runs the command in that directory with your current environment and no standard input. The
exit code decides whether the task is `succeeded` or `failed`; the code and the duration are saved.
The command's output is passed through, and the final record goes to standard error.

To run a finished task again, to change its command, or to go on after the last allowed start,
register it again with `--replace`. `status` prints the journal. `reconcile` marks runs that died as
`interrupted`; `resume` does that by itself for the task it is given, if it has starts left.

| Exit code | Meaning |
| --- | --- |
| 0 | The command ran and exited with 0. With `--if-needed`, also when it had already succeeded. |
| 1 | The command ran and failed, or could not be started. |
| 2 | Nothing was started: unknown task, no command, finished, running, or no starts left. |
| 3 | The journal is damaged, cannot be read or written, or is from a newer version. If the command ran but its result could not be saved, the message says so. |
| 128 + n | `resume` received signal n, stopped the command and marked the task `interrupted`. |

Limits worth knowing:

- Only one process can run a task at a time. If `resume` itself is killed, its command may live on; the
  task then counts as running until that command ends. How it ended is not known, so the next
  `resume` runs the task again.
- Do not register a command that moves its work to the background. The task ends when the command you
  registered exits, and what it left behind is not tracked.
- A task is not guaranteed to run exactly once. If the machine loses power after the command finished
  but before the result was saved, the next `resume` runs it again. Use commands that can be repeated.
- A damaged journal is renamed to `tasks.json.corrupt-<time>`, and the command exits with 3. The
  tasks in it have to be recovered from that copy or registered again. A command that was running at
  that moment is not known to the new journal, so let it end first.
- Keep the journal on a local disk. The locks are not reliable on every network file system.

## net-retry-run and lid-nosleep

```sh
net-retry-run --attempts 4 -- python -c 'print("work")'
lid-nosleep --dry-run
```

`net-retry-run` looks for words such as "timeout" or "connection" in the output of a failed command.
If it finds one, it tries again after a random delay whose upper limit doubles each time, up to
`--max-delay` seconds (default 60). Other failures are returned at once. Only the output of the last
attempt is shown, after it ends.

## Library

The same parts can be used from Python: `ConnectivityProbe` and `FakeProbe`, `NetworkGuardian` with
callables as hooks, `ResumeSupervisor`, and `run_with_retries`. What changed between versions is in
`CHANGELOG.md`. For security reports, see `SECURITY.md`.

## Related Repositories & Author

- Author and person profile: [zhouyixiaoxiao.com](https://zhouyixiaoxiao.com/) · [GitHub](https://github.com/zhouyi-xiaoxiao) · [LinkedIn](https://www.linkedin.com/in/zhouyixiaoxiao/)
- Related repositories: [macos-schedule-registry](https://github.com/zhouyi-xiaoxiao/macos-schedule-registry), [apple-silicon-memory-governor](https://github.com/zhouyi-xiaoxiao/apple-silicon-memory-governor), [oss-portfolio-guardian](https://github.com/zhouyi-xiaoxiao/oss-portfolio-guardian), [tana-audit-harness](https://github.com/zhouyi-xiaoxiao/tana-audit-harness)
