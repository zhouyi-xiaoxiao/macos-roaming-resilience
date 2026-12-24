import tests
import os
import signal
import tempfile
import unittest
from pathlib import Path

from macos_roaming_resilience.guardian import CommandHook, GuardianConfig, NetworkGuardian, NetworkState
from macos_roaming_resilience.probe import FakeProbe, ProbeResult
from macos_roaming_resilience.process import StopSignals


ONLINE = ProbeResult(dns_ok=True, tcp_ok=True, http_ok=True)
OFFLINE = ProbeResult()
INET = ProbeResult(dns_ok=True, tcp_ok=True, http_ok=False)


class GuardianTests(unittest.TestCase):
    def make(self, results, hooks=None, **kwargs):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = GuardianConfig(lock_path=Path(self.tmp.name) / "lock", state_path=Path(self.tmp.name) / "state.json", **kwargs)
        now = [100.0]
        guardian = NetworkGuardian(FakeProbe(results), hooks=hooks, config=cfg, clock=lambda: now[0])
        return guardian, now

    def test_online_debounce(self):
        guardian, _ = self.make([ONLINE, ONLINE], consecutive_online=2)
        state, _, _ = guardian.poll()
        self.assertEqual(state, NetworkState.UNKNOWN)
        state, _, _ = guardian.poll()
        self.assertEqual(state, NetworkState.ONLINE)

    def test_offline_debounce_and_recovery_edge(self):
        calls = []
        guardian, now = self.make([ONLINE, ONLINE, OFFLINE, OFFLINE, ONLINE, ONLINE], hooks=[lambda result: calls.append(result.state)], consecutive_online=2, consecutive_offline=2, hook_cooldown=0)
        for _ in range(2): guardian.poll()
        self.assertEqual(guardian.state, NetworkState.ONLINE)
        guardian.poll(); self.assertEqual(guardian.state, NetworkState.ONLINE)
        guardian.poll(); self.assertEqual(guardian.state, NetworkState.OFFLINE)
        guardian.poll(); self.assertEqual(guardian.state, NetworkState.OFFLINE)
        now[0] += 1; state, _, _ = guardian.poll(); self.assertEqual(state, NetworkState.ONLINE)
        self.assertEqual(calls, ["online"])

    def test_inet_only_is_not_online(self):
        guardian, _ = self.make([INET], consecutive_online=1)
        state, result, _ = guardian.poll()
        self.assertEqual(state, NetworkState.INET_ONLY)
        self.assertEqual(result.state, "inet_only")

    def test_hook_cooldown(self):
        calls = []
        guardian, now = self.make([OFFLINE, ONLINE, ONLINE, OFFLINE, ONLINE, ONLINE], hooks=[lambda _: calls.append(1)], consecutive_online=1, consecutive_offline=1, hook_cooldown=10)
        guardian.poll(); guardian.poll(); guardian.poll()
        now[0] += 1
        guardian.poll(); guardian.poll(); guardian.poll()
        self.assertEqual(len(calls), 1)

    def test_hook_failure_budget(self):
        def fail(_): raise RuntimeError("bad")
        guardian, now = self.make([OFFLINE, ONLINE, OFFLINE, ONLINE, OFFLINE, ONLINE], hooks=[fail], consecutive_online=1, consecutive_offline=1, hook_cooldown=0, failure_budget=1)
        guardian.poll(); guardian.poll(); guardian.poll(); guardian.poll(); guardian.poll(); guardian.poll()
        self.assertEqual(guardian._hook_failures, 1)

    def test_state_persists(self):
        guardian, _ = self.make([ONLINE], consecutive_online=1)
        guardian.poll()
        other = NetworkGuardian(FakeProbe([ONLINE]), config=guardian.config)
        self.assertEqual(other.state, NetworkState.ONLINE)

    def test_single_instance_lock(self):
        guardian, _ = self.make([ONLINE], consecutive_online=1)
        with guardian.instance_lock():
            with self.assertRaises(RuntimeError):
                with guardian.instance_lock(): pass

    def test_clock_set_back_does_not_block_the_action(self):
        calls = []
        guardian, now = self.make([OFFLINE, ONLINE, OFFLINE, ONLINE], hooks=[lambda _: calls.append(1)], consecutive_online=1, consecutive_offline=1, hook_cooldown=50)
        guardian.poll(); guardian.poll()
        now[0] = 5
        guardian.poll(); guardian.poll()
        self.assertEqual(calls, [1, 1])

    def test_crash_during_the_action_is_noticed_and_counted(self):
        def crash(_result): raise KeyboardInterrupt
        guardian, now = self.make([OFFLINE, ONLINE], hooks=[crash], consecutive_online=1, consecutive_offline=1, hook_cooldown=10)
        guardian.poll()
        with self.assertRaises(KeyboardInterrupt): guardian.poll()
        calls = []
        later = NetworkGuardian(FakeProbe([ONLINE]), hooks=[lambda _: calls.append(1)], config=guardian.config, clock=lambda: now[0])
        later.poll()
        self.assertEqual((later.last_action, later._hook_failures, calls), ("cooldown", 1, []))
        now[0] += 10
        later.poll()
        self.assertEqual((later.last_action, calls), ("succeeded", [1]))

    def test_second_poller_sees_what_the_first_one_saved(self):
        first, _ = self.make([ONLINE], consecutive_online=2)
        second = NetworkGuardian(FakeProbe([ONLINE]), config=first.config)
        first.poll()
        self.assertEqual(second.poll()[0], NetworkState.ONLINE)

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_unsaved_state_says_that_the_action_ran(self):
        def lock_folder(_result):
            os.chmod(self.tmp.name, 0o500)
        guardian, _ = self.make([OFFLINE, ONLINE], hooks=[lock_folder], consecutive_online=1, consecutive_offline=1)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chmod, self.tmp.name, 0o700)
        guardian.poll()
        with self.assertRaisesRegex(RuntimeError, r"was run \(succeeded\)"):
            guardian.poll()

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_unsaved_state_does_not_claim_a_run_that_did_not_happen(self):
        def crash(_result): raise KeyboardInterrupt
        guardian, _ = self.make([OFFLINE, ONLINE], hooks=[crash], consecutive_online=1, consecutive_offline=1, failure_budget=1)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chmod, self.tmp.name, 0o700)
        guardian.poll()
        with self.assertRaises(KeyboardInterrupt): guardian.poll()
        os.chmod(self.tmp.name, 0o500)
        with self.assertRaises(PermissionError):  # gives up on the lost run without starting anything
            guardian.poll()

    def test_stop_before_the_action_starts_does_not_use_the_cooldown(self):
        stop = StopSignals()
        stop.__enter__()
        self.addCleanup(stop.__exit__)
        hook = CommandHook(["true"], stop=stop)
        guardian, _ = self.make([OFFLINE, ONLINE], hooks=[hook], consecutive_online=1, consecutive_offline=1, hook_cooldown=300)
        guardian.poll()
        stop.signum = signal.SIGTERM  # arrived during the check
        guardian.poll()
        self.assertEqual(guardian.last_action, "stopped")
        stop.signum = None
        guardian.poll()
        self.assertEqual(guardian.last_action, "succeeded")
