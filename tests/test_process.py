"""Starting, stopping and recognising child processes."""
import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tests
from macos_roaming_resilience.process import RunLock, process_started, run_command, run_is_alive
from tests.helpers import PY, gone, wait_for


class ProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_timeout_also_ends_children_that_ignore_sigterm(self):
        pid_file = self.dir / "pid"
        child = "import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open({!r},'w').write(str(os.getpid())); time.sleep(300)".format(str(pid_file))
        parent = "import subprocess,sys; subprocess.run([sys.executable, '-c', {!r}])".format(child)
        result = run_command([PY, "-c", parent], timeout=3, grace=0.3)
        self.assertFalse(result.ok)
        self.assertIn("timed out", result.error)
        if pid_file.exists() and pid_file.read_text():
            pid = int(pid_file.read_text())
            wait_for(lambda: gone(pid), "the child to end")

    def test_lock_is_held_until_released(self):
        lock = RunLock.beside(self.dir / "x")
        self.assertTrue(run_is_alive(lock.path))
        lock.release()
        self.assertFalse(run_is_alive(lock.path))

    def test_command_starts_with_its_id_in_the_lock_file(self):
        class SlowParent(subprocess.Popen):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                time.sleep(0.5)  # it could also have been killed here

        lock = RunLock.beside(self.dir / "x")
        self.addCleanup(lock.release)
        with mock.patch("subprocess.Popen", SlowParent):
            result = run_command(["sh", "-c", 'read -r pid < "$1" && [ "$pid" = "$$" ]', "sh", str(lock.path)], lock=lock)
        self.assertEqual(result.error, "")

    def test_command_is_not_started_when_its_id_cannot_be_written(self):
        lock = RunLock.beside(self.dir / "x")
        self.addCleanup(lock.release)
        with mock.patch.object(RunLock, "note_own_pid", side_effect=OSError("disk full")):
            result = run_command(["touch", str(self.dir / "ran")], lock=lock)
        self.assertIn("could not start", result.error)
        self.assertFalse((self.dir / "ran").exists())

    def test_command_is_refused_when_its_exit_code_would_be_lost(self):
        """With SIGCHLD ignored, Python reports 0 for every child."""
        self.addCleanup(signal.signal, signal.SIGCHLD, signal.signal(signal.SIGCHLD, signal.SIG_IGN))
        result = run_command(["touch", str(self.dir / "ran")])
        self.assertFalse(result.ok)
        self.assertIn("could not start", result.error)
        self.assertFalse((self.dir / "ran").exists())

    def test_what_a_lock_file_without_a_holder_says(self):
        started = process_started(os.getpid())
        self.assertLess(abs(started - time.time()), 3600)
        me = "{}\n".format(os.getpid())
        # Two calls of ps for one process can differ by a second when the clock is being adjusted.
        for noted, alive in ((me + "{}\n".format(started), True), (me + "{}\n".format(started + 1), True),
                             (me + "{}\n".format(started - 60), False), (me, True), (me + "\n", True),
                             ("", False), ("0\n", False), ("junk\n", False), ("9" * 30 + "\n", False)):
            path = self.dir / "x"
            path.write_text(noted, encoding="ascii")
            self.assertEqual(run_is_alive(path), alive, noted)


if __name__ == "__main__":
    unittest.main()
