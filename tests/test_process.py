"""Starting, stopping and recognising child processes."""
import os
import tempfile
import time
import unittest
from pathlib import Path

import tests
from macos_roaming_resilience.process import RunLock, process_started, run_command, run_is_alive
from tests.helpers import PY, wait_for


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

            def gone():
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return True
                return False
            wait_for(gone, "the child to end")

    def test_lock_is_held_until_released(self):
        lock = RunLock.beside(self.dir / "x")
        self.assertTrue(run_is_alive(lock.path, None, ""))
        lock.release()
        self.assertFalse(run_is_alive(lock.path, None, ""))

    def test_reused_pid_is_not_mistaken_for_the_old_run(self):
        missing = self.dir / "none"
        started = process_started(os.getpid())
        self.assertTrue(started)
        self.assertTrue(run_is_alive(missing, os.getpid(), started))
        self.assertFalse(run_is_alive(missing, os.getpid(), "Thu Jan  1 00:00:00 1970"))

    def test_program_that_closes_inherited_files_is_still_seen(self):
        lock = RunLock.beside(self.dir / "x")
        seen = []

        def on_start(pid, started):
            time.sleep(1)
            os.close(lock.fd)
            seen.append(run_is_alive(lock.path, pid, started))
            lock.fd = os.open(os.devnull, os.O_RDONLY)
        run_command([PY, "-c", "import os,time; os.closerange(3, 50); time.sleep(4)"], lock=lock, on_start=on_start)
        self.assertEqual(seen, [True])
        self.assertFalse(run_is_alive(lock.path, None, ""))


if __name__ == "__main__":
    unittest.main()
