"""resume-supervisor through its real command line."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import tests
from tests.helpers import (
    PY, WAIT, child_pid, cli, cli_argv, cli_env, gone, kill_only, lines, popen, read_json, until, wait_for,
)


class ResumeCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(os.path.realpath(tmp.name))
        self.journal = self.dir / "tasks.json"
        self.out = self.dir / "out.txt"

    def rs(self, *args, **kwargs):
        return cli("resume-supervisor", "--journal", self.journal, *args, **kwargs)

    def task(self, name="job"):
        return read_json(self.journal)["tasks"][name]

    def append(self, text="ran", then="", first=""):
        return [PY, "-c", "import sys,os,time\n{}\nopen({!r},'a').write({!r}+'\\n')\n{}".format(first, str(self.out), text, then)]

    def child(self):
        return child_pid(self.dir / (self.task()["run_lock"] or "none"))

    def register(self, command, *options, name="job", **kwargs):
        result = self.rs("register", name, *options, "--", *command, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    # -- nothing may be reported as done unless it ran -------------------

    def test_task_without_command_is_never_a_success(self):
        self.assertEqual(self.rs("register", "job").returncode, 0)
        result = self.rs("resume", "job")
        self.assertEqual(result.returncode, 2)
        self.assertIn("no command", result.stderr)
        self.assertEqual(self.task()["state"], "pending")
        self.assertEqual(self.task()["resume_count"], 0)

    def test_resume_runs_the_command_in_its_directory(self):
        work = self.dir / "work dir"
        work.mkdir()
        self.register([PY, "-c", "import os; open('here','w').write(os.getcwd())"], cwd=str(work))
        result = self.rs("resume", "job", cwd=str(self.dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((work / "here").read_text(), str(work))
        record = self.task()
        self.assertEqual((record["state"], record["last_exit_code"]), ("succeeded", 0))
        self.assertGreater(record["last_duration"], 0)

    def test_nonzero_exit_is_a_failure_then_a_retry_can_succeed(self):
        flag = self.dir / "flag"
        self.register([PY, "-c", "import os,sys; sys.exit(0 if os.path.exists({!r}) else 7)".format(str(flag))])
        self.assertEqual(self.rs("resume", "job").returncode, 1)
        self.assertEqual((self.task()["state"], self.task()["last_exit_code"]), ("failed", 7))
        flag.touch()
        self.assertEqual(self.rs("resume", "job").returncode, 0)
        self.assertEqual((self.task()["state"], self.task()["resume_count"]), ("succeeded", 2))

    def test_death_by_signal_is_a_failure(self):
        self.register([PY, "-c", "import os,signal; os.kill(os.getpid(), signal.SIGKILL)"])
        self.assertEqual(self.rs("resume", "job").returncode, 1)
        self.assertEqual((self.task()["state"], self.task()["last_exit_code"]), ("failed", -9))

    def test_exit_code_is_known_even_if_our_parent_ignored_sigchld(self):
        self.register([PY, "-c", "raise SystemExit(4)"])
        proc = subprocess.run(cli_argv("resume-supervisor", "--journal", self.journal, "resume", "job"), env=cli_env(),
                              stderr=subprocess.DEVNULL, preexec_fn=lambda: signal.signal(signal.SIGCHLD, signal.SIG_IGN))
        self.assertEqual(proc.returncode, 1)
        self.assertEqual((self.task()["state"], self.task()["last_exit_code"]), ("failed", 4))

    def test_missing_program_and_missing_directory_are_failures(self):
        self.register(["/nonexistent/program"])
        self.assertEqual(self.rs("resume", "job").returncode, 1)
        self.assertEqual(self.task()["state"], "failed")
        gone = self.dir / "gone"
        gone.mkdir()
        self.register(self.append(), "--cwd", gone, name="b")
        gone.rmdir()
        self.assertEqual(self.rs("resume", "b").returncode, 1)
        self.assertEqual(self.task("b")["state"], "failed")
        self.assertEqual(lines(self.out), [])

    def test_arguments_are_not_seen_by_a_shell(self):
        nasty = ["$(touch pwned)", "; touch pwned", "a b", "", "--", "--dry-run", "*"]
        self.register([PY, "-c", "import sys,json; json.dump(sys.argv[1:], open('argv','w'))"] + nasty, cwd=str(self.dir))
        self.assertEqual(self.rs("resume", "job").returncode, 0)
        self.assertEqual(read_json(self.dir / "argv"), nasty)
        self.assertFalse((self.dir / "pwned").exists())

    def test_finished_task_is_not_run_again(self):
        self.register(self.append())
        self.assertEqual(self.rs("resume", "job").returncode, 0)
        self.assertEqual(self.rs("resume", "job").returncode, 2)
        needed = self.rs("resume", "job", "--if-needed")
        self.assertEqual(needed.returncode, 0)
        self.assertEqual(json.loads(needed.stdout), {"ran": False, "state": "succeeded", "task_id": "job"})
        self.assertEqual(lines(self.out), ["ran"])

    def test_if_needed_does_not_hide_real_problems(self):
        self.assertEqual(self.rs("resume", "nope", "--if-needed").returncode, 2)
        self.register([PY, "-c", "raise SystemExit(1)"], "--max-resumes", "1")
        self.assertEqual(self.rs("resume", "job", "--if-needed").returncode, 1)
        self.assertEqual(self.rs("resume", "job", "--if-needed").returncode, 2)

    def test_dry_run_changes_nothing(self):
        self.register(self.append())
        before = self.journal.read_bytes()
        result = self.rs("resume", "job", "--dry-run")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)["ran"])
        self.assertEqual(self.journal.read_bytes(), before)
        self.assertEqual(lines(self.out), [])

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_unsaved_result_says_that_the_command_ran(self):
        folder = self.dir / "ro"
        folder.mkdir()
        self.journal = folder / "tasks.json"
        self.addCleanup(folder.chmod, 0o700)
        self.register(self.append(then="os.chmod({!r}, 0o500)".format(str(folder))))
        result = self.rs("resume", "job")
        self.assertEqual(result.returncode, 3)
        self.assertIn("(succeeded) could not be saved", result.stderr)

    def test_journal_changed_during_the_run_says_that_the_command_ran(self):
        for change, reason in (("open({!r},'w').write('x')", "damaged"), ("os.unlink({!r})", "changed")):
            self.register(self.append(then=change.format(str(self.journal))))
            result = self.rs("resume", "job")
            self.assertEqual(result.returncode, 3)
            self.assertIn("(succeeded) could not be saved", result.stderr)
            self.assertIn(reason, result.stderr)

    # -- register ---------------------------------------------------------

    def test_options_before_the_separator_are_options(self):
        self.register(["true", "--max-resumes", "9"], "--max-resumes", "5")
        self.assertEqual(self.task()["max_resumes"], 5)
        self.assertEqual(self.task()["command"], ["true", "--max-resumes", "9"])

    def test_register_conflict_is_an_error_and_replace_starts_over(self):
        self.register(["true"])
        self.register(["true"])
        refused = self.rs("register", "job", "--", "false")
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(self.task()["command"], ["true"])
        self.rs("resume", "job")
        self.register(["false"], "--replace")
        self.assertEqual((self.task()["state"], self.task()["resume_count"]), ("pending", 0))

    def test_bad_registrations_are_rejected(self):
        for args in (["job", "--"], ["job", "--max-resumes", "-1", "--", "true"], ["", "--", "true"],
                     ["job", "--cwd", self.dir / "none", "--", "true"], ["job", "--", ""]):
            self.assertEqual(self.rs("register", *args).returncode, 2, args)
        self.assertFalse(self.journal.exists())
        self.assertEqual(cli("resume-supervisor", "--journal", "", "status", cwd=self.dir).returncode, 3)

    def test_secret_looking_arguments_are_refused(self):
        secret = "API_" + "TOKEN=abc123"
        result = self.rs("register", "job", "--", "env", secret, "true")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("abc123", result.stderr + result.stdout)
        self.assertFalse(self.journal.exists())
        self.register(["env", secret, "true"], "--allow-secret-args")

    def test_journal_is_private(self):
        self.register(["true"])
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)

    # -- damage -----------------------------------------------------------

    def test_damaged_journal_is_kept_and_reported(self):
        good = '{"version": 1, "tasks": {}}'
        for content in ('{"tasks": {"a"', "", "[]", '{"version": 1}', '{"version":1,"tasks":{"a":{"task_id":"a","state":"zzz"}}}',
                        '{"version":1,"tasks":{"a":3}}', "\xff\xfe"):
            for action in (["register", "new", "--", "true"], ["resume", "a"], ["status"], ["reconcile"]):
                with self.subTest(content=content, action=action[0]):
                    self.journal.write_bytes(content.encode("latin-1"))
                    result = self.rs(*action)
                    self.assertEqual(result.returncode, 3, result.stderr)
                    kept = list(self.dir.glob("tasks.json.corrupt-*"))
                    self.assertEqual(len(kept), 1)
                    self.assertEqual(kept[0].read_bytes(), content.encode("latin-1"))
                    self.assertFalse(self.journal.exists())
                    kept[0].unlink()
        self.journal.write_text(good)
        self.assertEqual(self.rs("status").returncode, 0)

    def test_later_commands_keep_mentioning_the_damaged_copy(self):
        self.journal.write_text("{")
        self.assertEqual(self.rs("status").returncode, 3)
        again = self.rs("status")
        self.assertEqual(again.returncode, 0)
        self.assertIn("corrupt-", again.stderr)

    def test_newer_journal_version_is_left_alone(self):
        self.journal.write_text('{"version": 99, "tasks": {}}')
        self.assertEqual(self.rs("register", "x", "--", "true").returncode, 3)
        self.assertEqual(self.journal.read_text(), '{"version": 99, "tasks": {}}')

    def test_task_from_0_1_0_is_an_error_even_if_marked_succeeded(self):
        """0.1.0 marked tasks succeeded without running anything."""
        for state in ("failed", "succeeded"):
            self.journal.write_text(json.dumps({"version": 1, "tasks": {"old": {
                "task_id": "old", "state": state, "resume_count": 1, "max_resumes": 3, "checkpoint": {"s": 1},
                "updated_at": 5.0, "error": "", "metadata": {}}}}))
            before = self.journal.read_bytes()
            self.assertEqual(json.loads(self.rs("status").stdout)["old"]["checkpoint"], {"s": 1})
            for options in ([], ["--if-needed"], ["--if-needed", "--dry-run"]):
                result = self.rs("resume", "old", *options)
                self.assertEqual((result.returncode, result.stdout), (2, ""), (state, options))
                self.assertIn("no command", result.stderr)
            self.assertEqual(self.journal.read_bytes(), before)

    # -- concurrency and crashes -----------------------------------------

    def test_two_processes_race_for_one_task(self):
        self.register(self.append(then="time.sleep(1)"))
        racers = [popen("resume-supervisor", "--journal", self.journal, "resume", "job") for _ in range(4)]
        codes = []
        for racer in racers:
            racer.communicate(timeout=WAIT)
            codes.append(racer.returncode)
        self.assertEqual(sorted(codes), [0, 2, 2, 2])
        self.assertEqual(lines(self.out), ["ran"])
        self.assertEqual((self.task()["state"], self.task()["resume_count"]), ("succeeded", 1))

    def test_a_link_to_the_journal_is_the_same_journal(self):
        self.register(self.append())
        link = self.dir / "link.json"
        link.symlink_to(self.journal)
        codes = [cli("resume-supervisor", "--journal", path, "resume", "job").returncode for path in (link, self.journal)]
        self.assertEqual(codes, [0, 2])
        self.assertEqual(lines(self.out), ["ran"])
        self.assertTrue(link.is_symlink())

    def test_parallel_tasks_do_not_overwrite_each_other(self):
        names = ["t{}".format(i) for i in range(6)]
        with ThreadPoolExecutor(6) as pool:
            for r in pool.map(lambda n: self.rs("register", n, "--", *self.append(n)), names):
                self.assertEqual(r.returncode, 0, r.stderr)
            for r in pool.map(lambda n: self.rs("resume", n), names):
                self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual({k: v["state"] for k, v in read_json(self.journal)["tasks"].items()}, {n: "succeeded" for n in names})
        self.assertEqual(sorted(lines(self.out)), names)

    def start_and_kill_supervisor(self, first=""):
        self.go = self.dir / "go"
        self.register(self.append(then=until(self.go) + "open({!r},'a').write('end\\n')".format(str(self.out)), first=first))
        proc = popen("resume-supervisor", "--journal", self.journal, "resume", "job")
        self.pid = wait_for(lambda: lines(self.out) and self.child(), "the task to start")
        kill_only(proc)

    def test_killed_supervisor_with_live_child_is_not_run_twice(self):
        # ssh, for one, closes the files it inherits, so the lock is gone and only the process id is left.
        for first in ("", "os.closerange(3, 64)"):
            with self.subTest(first=first):
                self.check_live_child_is_left_alone(first)
                for path in (self.out, self.go, self.journal):
                    path.unlink()

    def check_live_child_is_left_alone(self, first):
        self.start_and_kill_supervisor(first)
        self.assertEqual(self.rs("resume", "job", "--if-needed").returncode, 2)
        self.assertEqual(json.loads(self.rs("reconcile", "--stale-after", "0").stdout), {"reconciled": []})
        self.assertEqual(self.task()["state"], "running")
        self.assertEqual(self.rs("register", "job", "--replace", "--", "true").returncode, 2)
        self.go.touch()
        wait_for(lambda: gone(self.pid), "the orphan to end")
        self.assertEqual(lines(self.out), ["ran", "end"])
        self.register(["true"], "--replace")
        self.assertEqual(list(self.dir.glob("*.run-*")), [])

    def test_crashed_run_can_be_resumed_without_waiting(self):
        self.start_and_kill_supervisor()
        os.killpg(self.pid, signal.SIGKILL)
        self.register(self.append("second"), "--replace", name="other")
        wait_for(lambda: json.loads(self.rs("reconcile").stdout)["reconciled"] == ["job"], "reconcile")
        self.assertEqual(self.task()["state"], "interrupted")

    def test_resume_itself_picks_up_a_dead_run(self):
        self.start_and_kill_supervisor()
        os.killpg(self.pid, signal.SIGKILL)
        wait_for(lambda: gone(self.pid), "the command to end")
        again = popen("resume-supervisor", "--journal", self.journal, "resume", "job")
        wait_for(lambda: lines(self.out) == ["ran", "ran"], "the second run")
        again.send_signal(signal.SIGTERM)
        again.communicate(timeout=WAIT)
        self.assertEqual(again.returncode, 143)
        self.assertEqual((self.task()["state"], self.task()["resume_count"]), ("interrupted", 2))

    def test_sigterm_stops_the_child_and_records_an_interruption(self):
        self.register(self.append(then="time.sleep(300)"))
        proc = popen("resume-supervisor", "--journal", self.journal, "resume", "job")
        child = wait_for(lambda: lines(self.out) and self.child(), "the task to start")
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=WAIT)
        self.assertEqual(proc.returncode, 143)
        self.assertEqual(self.task()["state"], "interrupted")
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        self.assertEqual(list(self.dir.glob("*.run-*")), [])


if __name__ == "__main__":
    unittest.main()
