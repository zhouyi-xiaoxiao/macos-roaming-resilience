"""Shared helpers: run the real command line in a real child process."""
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples"))

from fake_network import FakeNetwork  # noqa: E402,F401

PY = sys.executable
WAIT = 60.0  # generous: only reached when something is broken


def cli_argv(*args):
    return [PY, "-m", "macos_roaming_resilience.cli"] + [str(a) for a in args]


def cli_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    return env


def cli(*args, cwd=None):
    return subprocess.run(cli_argv(*args), env=cli_env(), cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True, timeout=WAIT)


def _default_signals():
    # A background shell starts its jobs with SIGINT ignored, and children inherit that.
    for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(signum, signal.SIG_DFL)


def popen(*args):
    return subprocess.Popen(cli_argv(*args), env=cli_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, preexec_fn=_default_signals)


def kill_only(proc):
    """SIGKILL one process. Its orphaned child still has the pipes, so do not read to the end."""
    proc.kill()
    proc.wait()
    proc.stdout.close()
    proc.stderr.close()


def until(path):
    """Python source that waits for a file, so tests do not depend on sleep lengths."""
    return "\nfor _ in range(6000):\n    import os\n    if os.path.exists({!r}): break\n    time.sleep(0.02)\n".format(str(path))


def wait_for(predicate, message="condition", timeout=WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("timed out waiting for " + message)


def lines(path):
    try:
        return pathlib.Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
