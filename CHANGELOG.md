# Changelog

## 0.2.0 - 2026-12-24

### Fixed

- `reconnect-guardian` could never report `online` from the command line. Each run took one
  observation, two in a row are needed, and the count was not saved. The counts are now in the
  state file.
- `resume-supervisor resume` ran nothing and recorded the task as `succeeded`. It now runs the
  registered command, and the exit code decides the result. A task without a command is an error,
  also when 0.1.0 marked it `succeeded`: nothing had run. Register such tasks again with a command
  and `--replace`.
- Two processes could resume the same task at once or overwrite each other's records. Every
  state change now happens under the journal lock.
- A damaged journal was read as empty and lost at the next write. It is now renamed to
  `<name>.corrupt-<time>`, and the command exits with status 3. A damaged guardian state file was
  overwritten without a word. It is now renamed too, with a note on standard error, and the guardian
  starts again at `unknown`.
- `reconcile` marked any run older than five minutes as interrupted, even if it was still
  working. Runs started by `resume` are now checked for life instead.
- `reconnect-guardian --dry-run` wrote the state file and could use up a recovery.
- One failed HTTP check while online counted as an outage. It now takes `consecutive_offline`
  failed checks in a row.
- A recovery that fell inside the cooldown was dropped. It now waits for the cooldown to end.
- A reply that is not valid HTTP, as some captive portals send, crashed the probe.

### Added

- `reconnect-guardian --watch`, `--interval`, `--on-recover`, `--cooldown`, `--max-failures` and
  `--action-timeout`.
- `probe`, `on_recover`, `interval` and `action_timeout` in the guardian config file.
- `resume-supervisor register TASK -- COMMAND...` with `--cwd`, `--replace` and
  `--allow-secret-args`, and `resume --if-needed`.
- `examples/outage_demo.py`: on a pretend network, a job fails during an outage and runs again
  afterwards.

### Changed

- The failure limit now applies to each recovery. Before, a hook that reached it was never tried
  again.
- `reconnect-guardian` output has two more fields, `time` and `action`.
- `resume-supervisor` exit codes are 0 for success, 1 when the command ran and failed, 2 when
  nothing was started, and 3 when the journal cannot be used.
- `resume-supervisor resume` prints the task's record on standard error. Standard output has only
  what the command printed.
- In the library, `ResumeSupervisor.resume` raises `NotRunError`, a `RuntimeError`, when a task
  cannot be started, and `ResumeJournal.load` raises `JournalDamagedError` for a damaged file.

## 0.1.0 - 2026-12-13

- First release.
