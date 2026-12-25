"""Watch a job that failed in an outage run again afterwards, without touching your Wi-Fi.

    python examples/outage_demo.py

A pretend network on 127.0.0.1 goes offline, comes back behind a captive portal,
and then works again. Everything else is the installed command line tools.
"""
from __future__ import annotations

import json
import pathlib
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from fake_network import FakeNetwork

CLI = [sys.executable, "-m", "macos_roaming_resilience.cli"]


def say(text: str) -> None:
    print(text, flush=True)


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp, FakeNetwork() as net:
        work = pathlib.Path(tmp)
        net.write_config(work)
        shutil.copy(pathlib.Path(__file__).with_name("upload.py"), work)

        def tool(*args: str, code: int = 0) -> subprocess.CompletedProcess:
            say("$ " + " ".join("python" if arg == sys.executable else shlex.quote(arg) for arg in args))
            done = subprocess.run(CLI + list(args), cwd=work, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True)
            if done.returncode != code:
                raise SystemExit("exit code {}: {}".format(done.returncode, done.stderr))
            return done

        def network(mode: str, expected: str) -> None:
            """Change the network, then pass on what the guardian prints until it reports ``expected``."""
            say("# the network is now: " + mode)
            net.set(mode)
            for line in guardian.stdout:
                say(line.rstrip("\n"))
                if line.startswith("{") and json.loads(line)["state"] == expected:
                    return
            raise SystemExit("the guardian never reported " + expected)

        tool("resume-supervisor", "--journal", "tasks.json", "register", "upload", "--",
             sys.executable, "upload.py", "127.0.0.1:{}".format(net.port))
        resume = ["resume-supervisor", "--journal", "tasks.json", "resume", "upload"]
        say("$ reconnect-guardian --config guardian_config.json --watch --interval 0.1 --on-recover '{}'".format(" ".join(resume)))
        net.set("online")
        guardian = subprocess.Popen(
            CLI + ["reconnect-guardian", "--config", "guardian_config.json", "--watch", "--interval", "0.1",
                   "--on-recover", " ".join(shlex.quote(part) for part in CLI + resume)],
            cwd=work, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
        limit = threading.Timer(300, guardian.kill)  # so that the demo cannot hang
        limit.start()
        try:
            network("online", "online")
            network("offline", "offline")
            failed = tool(*resume, code=1)
            say(failed.stderr.splitlines()[0])  # the next line is the task's record
            say("# exit code 1")
            network("portal", "inet_only")
            network("online", "online")
            time.sleep(1)  # more polls: the command must not run again
        finally:
            limit.cancel()
            guardian.send_signal(signal.SIGTERM)
            for line in guardian.communicate()[0].splitlines():
                say(line)  # there is something here only if the command ran again
        say("# stopped the guardian, exit code {}".format(guardian.returncode))
        task = json.loads(tool("resume-supervisor", "--journal", "tasks.json", "status").stdout)["upload"]
        for key in ("state", "last_exit_code", "last_duration", "resume_count"):
            say("{}: {}".format(key, task[key]))
        say("the pretend network received {} upload(s)".format(net.uploads))
        return 0 if (task["state"], task["resume_count"], net.uploads) == ("succeeded", 2, 1) else 1


if __name__ == "__main__":
    raise SystemExit(main())
