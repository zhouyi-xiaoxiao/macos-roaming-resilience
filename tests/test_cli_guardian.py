"""reconnect-guardian through its real command line, against a fake network."""
import contextlib
import io
import json
import os
import shlex
import signal
import tempfile
import unittest
from pathlib import Path

import tests
from macos_roaming_resilience.cli import main
from tests.helpers import (
    PY, ROOT, WAIT, FakeNetwork, child_pid, cli, cli_argv, kill_only, lines, popen, read_json, until, wait_for,
)


class GuardianCliCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(os.path.realpath(tmp.name))
        self.out = self.dir / "out.txt"
        self.net = FakeNetwork()
        self.addCleanup(self.net.__exit__)
        self.config = self.net.write_config(self.dir)

    def append(self, then=""):
        return " ".join(shlex.quote(p) for p in [
            PY, "-c", "import sys,time\nopen({!r},'a').write('ran\\n')\n{}".format(str(self.out), then)])

    def poll(self, *args, mode=None, code=0):
        if mode:
            self.net.set(mode)
        result = cli("reconnect-guardian", "--config", self.config, *args)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout) if result.stdout else {}


class SingleShotTests(GuardianCliCase):
    def test_second_separate_run_reports_online(self):
        self.assertEqual(self.poll(mode="online")["state"], "unknown")
        self.assertEqual(self.poll()["state"], "online")

    def test_outage_then_recovery_across_separate_runs_acts_once(self):
        action = ["--on-recover", self.append()]
        seen = [self.poll(*action, mode=m)["state"] for m in
                ("online", "online", "offline", "offline", "portal", "online", "online", "online")]
        self.assertEqual(seen, ["unknown", "online", "online", "offline", "inet_only", "inet_only", "online", "online"])
        self.assertEqual(lines(self.out), ["ran"])

    def test_one_failed_check_is_not_an_outage(self):
        action = ["--on-recover", self.append()]
        for mode in ("online", "online", "portal", "online", "online", "offline", "online", "online"):
            self.poll(*action, mode=mode)
        self.assertEqual(lines(self.out), [])

    def almost_recover(self, *args):
        """Three polls inside this process, so that the next one completes a recovery."""
        for mode in ("offline", "offline", "online"):
            self.net.set(mode)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["reconnect-guardian", "--config", str(self.config), *args]), 0)

    def recover(self, *args, code=0):
        self.almost_recover(*args)
        return self.poll(*args, code=code)

    def test_dry_run_does_not_use_up_the_recovery(self):
        action = ["--on-recover", self.append()]
        self.almost_recover(*action)
        before = (self.dir / "guardian.json").read_bytes()
        self.assertEqual(self.poll(*action, "--dry-run")["action"], "would-run")
        self.assertEqual((self.dir / "guardian.json").read_bytes(), before)
        self.assertEqual(lines(self.out), [])
        self.assertEqual(self.poll(*action)["action"], "succeeded")
        self.assertEqual(lines(self.out), ["ran"])

    def test_plain_run_does_not_use_up_the_recovery(self):
        action = ["--on-recover", self.append()]
        self.almost_recover(*action)
        self.assertEqual(self.poll()["action"], "not-configured")
        self.assertEqual(self.poll(*action)["action"], "succeeded")

    def test_failing_action_is_reported_retried_and_capped(self):
        action = ["--on-recover", self.append("sys.exit(4)"), "--max-failures", "2"]
        first = self.recover(*action, code=1)
        self.assertEqual(first["action"], "failed")
        self.assertIn("4", " ".join(first["hooks"]))
        self.assertEqual(self.poll(*action, code=1)["action"], "gave-up")
        self.assertEqual(self.poll(*action)["action"], "none")
        self.assertEqual(lines(self.out), ["ran", "ran"])
        self.recover(*action, code=1)  # a new outage gets a fresh allowance
        self.assertEqual(lines(self.out), ["ran"] * 3)

    def test_cooldown_postpones_but_does_not_drop(self):
        slow = ["--on-recover", self.append(), "--cooldown", "3600"]
        self.assertEqual(self.recover(*slow)["action"], "succeeded")
        self.assertEqual(self.recover(*slow)["action"], "cooldown")
        self.assertEqual(lines(self.out), ["ran"])
        self.assertEqual(self.poll("--on-recover", self.append(), "--cooldown", "0")["action"], "succeeded")
        self.assertEqual(lines(self.out), ["ran", "ran"])

    def test_action_timeout_is_a_failure(self):
        result = self.recover("--on-recover", self.append("time.sleep(300)"), "--action-timeout", "1", code=1)
        self.assertEqual(result["action"], "failed")
        self.assertIn("timed out", " ".join(result["hooks"]))

    def test_no_shell(self):
        marker = self.dir / "pwned"
        script = "import sys,json; json.dump(sys.argv[1:], open({!r},'w'))".format(str(self.out))
        action = "{} -c {} '$(touch {m})' '`touch {m}`' 'x; touch {m}' '&&' ".format(PY, shlex.quote(script), m=marker)
        config = json.loads(self.config.read_text())
        config["on_recover"] = shlex.split(action)
        self.config.write_text(json.dumps(config))
        self.assertEqual(self.recover()["action"], "succeeded")
        self.assertEqual(read_json(self.out), shlex.split(action)[3:])
        self.assertFalse(marker.exists())

    def test_unusable_settings_are_rejected_before_polling(self):
        self.net.set("online")
        for args in (["--on-recover", ""], ["--on-recover", "'"], ["--on-recover", "true && true"], ["--on-recover", "true | cat"],
                     ["--on-recover", "/nonexistent/x"], ["--cooldown", "-1"], ["--max-failures", "0"],
                     ["--watch", "--interval", "0"], ["--watch", "--interval", "nan"], ["--action-timeout", "0"]):
            self.assertEqual(cli("reconnect-guardian", "--config", self.config, *args).returncode, 2, args)
        for bad in ({"consecutive_online": "2"}, {"nope": 1}, {"on_recover": "true"}, {"on_recover": []},
                    {"probe": {"nope": 1}}, {"probe": 3}, {"interval": "x"}, {"interval": 1e10},
                    {"probe": {"http_url": "http://127.0.0.1:99999/"}}, {"probe": {"http_url": "ftp://x/"}},
                    {"probe": {"dns_host": "a..b"}}, {"probe": {"dns_host": ""}}, {"probe": {"tcp_port": 0}},
                    {"probe": {"http_statuses": "204"}}, {"probe": {"http_statuses": []}}):
            path = self.net.write_config(self.dir, **bad)
            self.assertEqual(cli("reconnect-guardian", "--config", path).returncode, 2, bad)
        self.assertFalse((self.dir / "guardian.json").exists())

    def test_damaged_state_file_is_kept(self):
        self.net.set("online")
        lock = "guardian.json.run-" + "0" * 32 + ".lock"
        for content in ("{oops", "[" * 200000, json.dumps({"running_action": lock, "online_streak": "x"}),
                        json.dumps({"running_action": "guardian_config.json"})):
            (self.dir / "guardian.json").write_text(content)
            result = cli("reconnect-guardian", "--config", self.config)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("corrupt-", result.stderr)
            kept = list(self.dir.glob("guardian.json.corrupt-*"))
            self.assertEqual([k.read_text() for k in kept], [content])
            kept[0].unlink()
        self.assertTrue(self.config.exists())

    def test_starting_offline_counts_as_an_outage(self):
        self.assertEqual(self.recover("--on-recover", self.append())["action"], "succeeded")


class WatchTests(GuardianCliCase):
    def watch(self, *args):
        proc = popen("reconnect-guardian", "--config", self.config, "--watch", "--interval", "0.05", *args)

        def stop():
            if not proc.stdout.closed:
                kill_only(proc)
        self.addCleanup(stop)
        return proc

    def state(self):
        try:
            return read_json(self.dir / "guardian.json")
        except (OSError, ValueError):
            return {}

    def go(self, mode, expected):
        self.net.set(mode)
        wait_for(lambda: self.state().get("state") == expected, expected)

    def test_job_that_failed_in_the_outage_runs_again_once(self):
        """online -> offline -> captive portal -> online, with the real resume command as the action."""
        journal = self.dir / "tasks.json"
        job = ["resume-supervisor", "--journal", journal, "resume", "job"]

        def task():
            record = read_json(journal)["tasks"]["job"]
            return record["state"], record["resume_count"]
        registered = cli("resume-supervisor", "--journal", journal, "register", "job", "--",
                         PY, ROOT / "examples" / "upload.py", "127.0.0.1:{}".format(self.net.port))
        self.assertEqual(registered.returncode, 0, registered.stderr)
        self.net.set("online")
        proc = self.watch("--on-recover", " ".join(shlex.quote(p) for p in cli_argv(*job)))
        self.go("online", "online")
        self.assertEqual(task(), ("pending", 0))
        self.go("offline", "offline")
        self.assertEqual(cli(*job).returncode, 1)
        self.go("portal", "inet_only")
        self.assertEqual(task(), ("failed", 1))
        self.go("online", "online")
        wait_for(lambda: self.state().get("recovery_pending") is False, "the action to finish")
        stamp = self.state()["saved_at"]
        wait_for(lambda: self.state().get("saved_at", 0) > stamp + 0.5, "several more polls")
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=WAIT)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(task(), ("succeeded", 2))
        self.assertEqual(self.net.uploads, 1)
        events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        self.assertEqual([e["state"] for e in events], ["unknown", "online", "offline", "inet_only", "online"])
        self.assertEqual([e["action"] for e in events], ["none"] * 4 + ["succeeded"])

    def test_signals_stop_an_idle_watch_at_once(self):
        self.net.set("online")
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            (self.dir / "guardian.json").unlink() if (self.dir / "guardian.json").exists() else None
            proc = self.watch("--interval", "3600")
            wait_for(self.state, "first poll")
            proc.send_signal(sig)
            _out, err = proc.communicate(timeout=WAIT)
            self.assertEqual((proc.returncode, err), (0, ""))

    def test_second_guardian_is_refused(self):
        self.net.set("online")
        self.watch()
        wait_for(self.state, "first poll")
        self.assertEqual(cli("reconnect-guardian", "--config", self.config).returncode, 3)
        self.assertEqual(cli("reconnect-guardian", "--config", self.config, "--dry-run").returncode, 0)

    def start_action(self, then):
        self.net.set("offline")
        action = self.append(then)
        proc = self.watch("--on-recover", action)
        self.go("offline", "offline")
        self.net.set("online")
        self.child = wait_for(lambda: lines(self.out) and child_pid(self.dir / (self.state().get("running_action") or "none")),
                              "the action to start")
        return proc, action

    def test_sigterm_during_the_action_stops_it_and_keeps_it_due(self):
        proc, action = self.start_action("time.sleep(300)")
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=WAIT)
        self.assertEqual(proc.returncode, 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(self.child, 0)
        self.assertTrue(self.state()["recovery_pending"])
        self.poll("--on-recover", self.append(), mode="online")
        self.assertEqual(self.poll("--on-recover", self.append())["state"], "online")
        self.assertEqual(lines(self.out), ["ran", "ran"])

    def test_killed_guardian_does_not_start_a_second_copy(self):
        go = self.dir / "go"
        self.addCleanup(go.touch)
        proc, action = self.start_action(until(go))
        kill_only(proc)
        self.assertEqual(self.poll("--on-recover", self.append())["action"], "still-running")
        self.assertEqual(lines(self.out), ["ran"])

    def test_dry_run_watch_writes_nothing(self):
        self.net.set("online")
        proc = self.watch("--dry-run")
        self.assertEqual(json.loads(proc.stdout.readline())["state"], "unknown")
        self.assertEqual(json.loads(proc.stdout.readline())["state"], "online")
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=WAIT)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["guardian_config.json"])


if __name__ == "__main__":
    unittest.main()
