"""Watch a registered command run again after an outage, without touching your Wi-Fi.

    python examples/outage_demo.py

A pretend network on 127.0.0.1 goes offline, comes back behind a captive portal,
and then works again. Everything else is the installed command line tools.
"""
from __future__ import annotations

import json
import pathlib
import shlex
import signal
import subprocess
import sys
import tempfile
import time

from fake_network import FakeNetwork

CLI = [sys.executable, "-m", "macos_roaming_resilience.cli"]


def say(text: str) -> None:
    print(text, flush=True)


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp, FakeNetwork() as net:
        work = pathlib.Path(tmp)
        net.write_config(work)

        def tool(*args: str) -> str:
            say("$ " + " ".join(shlex.quote(arg) for arg in args))
            done = subprocess.run(CLI + list(args), cwd=work, stdout=subprocess.PIPE, universal_newlines=True, check=True)
            return done.stdout

        def state() -> str:
            try:
                return json.loads((work / "guardian.json").read_text(encoding="utf-8"))["state"]
            except (OSError, ValueError):
                return ""

        def network(mode: str, expected: str) -> None:
            say("# the network is now: " + mode)
            net.set(mode)
            deadline = time.monotonic() + 60
            while state() != expected:
                if time.monotonic() > deadline or guardian.poll() is not None:
                    raise SystemExit("the guardian never reported " + expected)
                time.sleep(0.05)
            time.sleep(0.2)

        tool("resume-supervisor", "--journal", "tasks.json", "register", "upload", "--",
             "sh", "-c", "echo uploading; echo done >> uploads.txt")
        resume = ["resume-supervisor", "--journal", "tasks.json", "resume", "upload"]
        say("$ reconnect-guardian --config guardian_config.json --watch --interval 0.1 --on-recover '{}'".format(" ".join(resume)))
        net.set("online")
        guardian = subprocess.Popen(
            CLI + ["reconnect-guardian", "--config", "guardian_config.json", "--watch", "--interval", "0.1",
                   "--on-recover", " ".join(shlex.quote(part) for part in CLI + resume)],
            cwd=work, stderr=subprocess.DEVNULL)
        try:
            network("online", "online")
            network("offline", "offline")
            network("portal", "inet_only")
            network("online", "online")
            deadline = time.monotonic() + 60
            while json.loads((work / "guardian.json").read_text(encoding="utf-8"))["recovery_pending"]:
                if time.monotonic() > deadline:
                    raise SystemExit("the recovery command did not finish")
                time.sleep(0.05)
            time.sleep(1)  # more polls: the command must not run again
        finally:
            guardian.send_signal(signal.SIGTERM)
            guardian.wait()
        say("# stopped the guardian, exit code {}".format(guardian.returncode))
        task = json.loads(tool("resume-supervisor", "--journal", "tasks.json", "status"))["upload"]
        for key in ("state", "last_exit_code", "last_duration", "resume_count"):
            say("{}: {}".format(key, task[key]))
        runs = (work / "uploads.txt").read_text(encoding="utf-8").count("done")
        say("the command ran {} time(s)".format(runs))
        return 0 if runs == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
