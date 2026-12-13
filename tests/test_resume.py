import tests
import json
import tempfile
import unittest
from pathlib import Path

from macos_roaming_resilience.resume import ResumeJournal, ResumeSupervisor, TaskState


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock_value = [100.0]
        self.journal = ResumeJournal(Path(self.tmp.name) / "tasks.json")
        self.supervisor = ResumeSupervisor(self.journal, clock=lambda: self.clock_value[0])

    def test_atomic_journal_persistence(self):
        record = self.supervisor.register("job", max_resumes=2)
        self.supervisor.checkpoint("job", {"step": 4})
        self.assertEqual(self.journal.load()["job"].checkpoint, {"step": 4})
        self.assertTrue(self.journal.path.is_file())
        self.assertNotIn("tmp-", self.journal.path.read_text())
        raw = json.loads(self.journal.path.read_text())
        self.assertEqual(raw["version"], 1)
        self.assertEqual(record.task_id, "job")

    def test_resume_success_and_checkpoint_available(self):
        self.supervisor.register("job", max_resumes=2)
        seen = []
        result = self.supervisor.resume("job", lambda record: seen.append(record.checkpoint))
        self.assertEqual(result.state, TaskState.SUCCEEDED)
        self.assertEqual(result.resume_count, 1)
        self.assertEqual(seen, [None])

    def test_resume_failure_is_recorded(self):
        self.supervisor.register("job", max_resumes=2)
        result = self.supervisor.resume("job", lambda _: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertEqual(result.state, TaskState.FAILED)
        self.assertEqual(result.error, "boom")

    def test_max_resume_cap(self):
        self.supervisor.register("job", max_resumes=1)
        self.supervisor.resume("job", lambda _: None)
        with self.assertRaises(RuntimeError): self.supervisor.resume("job", lambda _: None)

    def test_dry_run_does_not_modify(self):
        self.supervisor.register("job", max_resumes=1)
        result = self.supervisor.resume("job", lambda _: (_ for _ in ()).throw(RuntimeError("must not run")), dry_run=True)
        self.assertEqual(result.state, TaskState.PENDING)
        self.assertEqual(self.journal.load()["job"].resume_count, 0)

    def test_reconcile_stale_running_job(self):
        self.supervisor.register("job")
        self.supervisor.mark("job", TaskState.RUNNING)
        self.clock_value[0] = 500
        self.assertEqual(self.supervisor.reconcile_stale(stale_after=100), ["job"])
        self.assertEqual(self.journal.load()["job"].state, TaskState.INTERRUPTED)

    def test_recent_running_job_is_not_reconciled(self):
        self.supervisor.register("job")
        self.supervisor.mark("job", TaskState.RUNNING)
        self.clock_value[0] = 150
        self.assertEqual(self.supervisor.reconcile_stale(stale_after=100), [])

    def test_resume_unknown_and_running_rejected(self):
        with self.assertRaises(KeyError): self.supervisor.resume("missing", lambda _: None)
        self.supervisor.register("job")
        self.supervisor.mark("job", TaskState.RUNNING)
        with self.assertRaises(RuntimeError): self.supervisor.resume("job", lambda _: None)

    def test_register_is_idempotent(self):
        first = self.supervisor.register("job", max_resumes=1)
        second = self.supervisor.register("job", max_resumes=9)
        self.assertEqual(first.to_dict(), second.to_dict())
