import tests
import subprocess
import unittest
from unittest import mock

from macos_roaming_resilience.retry import RetryPolicy, classify_transient, run_with_retries, sanitized_command


class RetryTests(unittest.TestCase):
    def test_delay_without_jitter_is_exponential_and_capped(self):
        policy = RetryPolicy(5, 2, 5, False)
        self.assertEqual([policy.delay(i) for i in range(1, 5)], [2, 4, 5, 5])

    def test_jitter_is_bounded(self):
        policy = RetryPolicy(4, 2, 20, True)
        for attempt in range(1, 5):
            self.assertGreaterEqual(policy.delay(attempt, lambda: 0.0), 0)
            self.assertLessEqual(policy.delay(attempt, lambda: 1.0), min(20, 2 * 2 ** (attempt - 1)))

    def test_invalid_policy(self):
        with self.assertRaises(ValueError): RetryPolicy(0)
        with self.assertRaises(ValueError): RetryPolicy(1, 2, 1)
        with self.assertRaises(ValueError): RetryPolicy(1, -1, 1)

    def test_classifier(self):
        self.assertFalse(classify_transient(0, "network error"))
        self.assertTrue(classify_transient(1, "connection reset by peer"))
        self.assertTrue(classify_transient(1, "HTTP 503"))
        self.assertFalse(classify_transient(2, "invalid argument"))

    def test_success_does_not_retry(self):
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "ok", ""))
        result = run_with_retries(["echo", "ok"], runner=runner, sleep=mock.Mock())
        self.assertEqual(result.stdout, "ok")
        runner.assert_called_once()

    def test_transient_retries_then_succeeds(self):
        runner = mock.Mock(side_effect=[
            subprocess.CompletedProcess([], 1, "", "connection reset"),
            subprocess.CompletedProcess([], 0, "done", "warning"),
        ])
        sleeper = mock.Mock()
        result = run_with_retries(["x"], policy=RetryPolicy(3, 1, 3, False), runner=runner, sleep=sleeper)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(runner.call_count, 2)
        sleeper.assert_called_once_with(1)

    def test_fatal_error_is_not_retried(self):
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 7, "", "bad input"))
        result = run_with_retries(["x"], runner=runner, sleep=mock.Mock())
        self.assertEqual(result.returncode, 7)
        runner.assert_called_once()

    def test_exhaustion_returns_last_result(self):
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 1, "last", "timeout"))
        result = run_with_retries(["x"], policy=RetryPolicy(3, 1, 1, False), runner=runner, sleep=mock.Mock())
        self.assertEqual(result.stdout, "last")
        self.assertEqual(runner.call_count, 3)

    def test_empty_command_rejected(self):
        with self.assertRaises(ValueError): run_with_retries([])

    def test_secret_redaction(self):
        self.assertEqual(sanitized_command(["x", "token=abc", "ghp-abcdefghijklmnop"])[1:], ["<redacted>", "<redacted>"])
