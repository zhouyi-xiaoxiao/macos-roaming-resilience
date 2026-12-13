import tests
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from macos_roaming_resilience.cli import build_parser, main
from macos_roaming_resilience.power import build_caffeinate_argv, run_caffeinate


class PowerAndCliTests(unittest.TestCase):
    def test_caffeinate_argv(self):
        self.assertEqual(build_caffeinate_argv("di"), ["caffeinate", "-di"])
        self.assertEqual(build_caffeinate_argv("u", ["echo", "ok"]), ["caffeinate", "-u", "echo", "ok"])
        with self.assertRaises(ValueError): build_caffeinate_argv("dd")
        with self.assertRaises(ValueError): build_caffeinate_argv("x")

    def test_power_dry_run(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(run_caffeinate(flags="di", dry_run=True), 0)
        self.assertIn("caffeinate -di", output.getvalue())

    def test_subcommand_help(self):
        for args in (["net-retry-run", "--help"], ["reconnect-guardian", "--help"], ["resume-supervisor", "--help"], ["lid-nosleep", "--help"]):
            with self.assertRaises(SystemExit) as cm:
                build_parser().parse_args(args)
            self.assertEqual(cm.exception.code, 0)

    def test_guardian_dry_run_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"lock_path": str(Path(directory) / "lock"), "state_path": str(Path(directory) / "state")}), encoding="utf-8")
            self.assertEqual(main(["reconnect-guardian", "--config", str(config), "--dry-run"]), 0)

    def test_resume_cli_register_status(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = str(Path(directory) / "tasks.json")
            self.assertEqual(main(["resume-supervisor", "--journal", journal, "register", "x"]), 0)
            self.assertEqual(main(["resume-supervisor", "--journal", journal, "status"]), 0)
