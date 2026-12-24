import tests
import json
import tempfile
import unittest
from pathlib import Path

from macos_roaming_resilience.resume import JournalDamagedError, NotRunError, ResumeJournal, ResumeSupervisor, TaskState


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

    def test_live_run_is_protected_whatever_the_record_says(self):
        self.supervisor.register("job")
        starts = []

        def runner(_record):
            starts.append(1)
            self.clock_value[0] += 10000
            self.assertEqual(self.supervisor.reconcile_stale(stale_after=1), [])
            self.supervisor.mark("job", TaskState.INTERRUPTED)
            with self.assertRaises(NotRunError):
                self.supervisor.resume("job", runner)
        self.assertEqual(self.supervisor.resume("job", runner).state, TaskState.SUCCEEDED)
        self.assertEqual(starts, [1])

    def test_checkpoint_saved_during_the_run_survives(self):
        self.supervisor.register("job")
        self.supervisor.resume("job", lambda _: self.supervisor.checkpoint("job", {"step": 9}))
        self.assertEqual(self.journal.load()["job"].checkpoint, {"step": 9})

    def test_interrupt_inside_a_runner_is_recorded(self):
        self.supervisor.register("job")

        def runner(_record):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.supervisor.resume("job", runner)
        self.assertEqual(self.journal.load()["job"].state, TaskState.INTERRUPTED)
        self.assertEqual([p.name for p in Path(self.tmp.name).glob("*.run-*")], [])

    def test_save_does_not_replace_a_damaged_journal(self):
        self.journal.path.write_text("{")
        with self.assertRaises(JournalDamagedError) as cm:
            self.journal.save({})
        self.assertEqual(cm.exception.kept.read_text(), "{")

    def test_lock_name_cannot_point_outside_the_journal_directory(self):
        self.supervisor.register("job")
        outside = Path(self.tmp.name) / "sub"
        outside.mkdir()
        victim = outside / "keep"
        victim.write_text("x")
        raw = json.loads(self.journal.path.read_text())
        for bad in ({"run_lock": "sub/keep"}, {"run_lock": "keep"}, {"run_lock": "x.run-" + "0" * 32 + ".lock", "pid": 2 ** 70}):
            raw["tasks"]["job"].update(state="running", **bad)
            self.journal.path.write_text(json.dumps(raw))
            with self.assertRaises(JournalDamagedError):
                self.supervisor.reconcile_stale()
        self.assertTrue(victim.exists())
