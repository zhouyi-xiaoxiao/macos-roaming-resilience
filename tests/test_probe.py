import tests
import socket
import unittest
from unittest import mock

from macos_roaming_resilience.probe import ConnectivityProbe, FakeProbe, ProbeResult


class ProbeTests(unittest.TestCase):
    def test_result_states(self):
        self.assertEqual(ProbeResult().state, "offline")
        self.assertEqual(ProbeResult(dns_ok=True).state, "inet_only")
        self.assertEqual(ProbeResult(tcp_ok=True).state, "inet_only")
        self.assertEqual(ProbeResult(http_ok=True).state, "online")

    def test_fake_probe_sequence_and_repeat(self):
        fake = FakeProbe([ProbeResult(dns_ok=True), ProbeResult(http_ok=True)])
        self.assertEqual(fake.probe().state, "inet_only")
        self.assertEqual(fake.probe().state, "online")
        self.assertEqual(fake.probe().state, "online")
        self.assertEqual(fake.calls, 3)

    def test_fake_probe_empty(self):
        self.assertEqual(FakeProbe([]).probe().state, "offline")

    def test_ipv4_addresses_are_preferred(self):
        probe = ConnectivityProbe()
        infos = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]
        with mock.patch("socket.getaddrinfo", return_value=infos):
            self.assertEqual(probe._addresses("example", 443)[0][0], socket.AF_INET)

    def test_invalid_http_url(self):
        probe = ConnectivityProbe(http_url="file:///tmp/x")
        self.assertEqual(probe.check_http(), (False, "unsupported URL"))

    def test_dns_failure(self):
        probe = ConnectivityProbe()
        with mock.patch.object(probe, "_addresses", side_effect=OSError("no")):
            self.assertFalse(probe.check_dns())

    def test_probe_without_tcp_does_not_attempt_http(self):
        probe = ConnectivityProbe()
        with mock.patch.object(probe, "check_dns", return_value=False), mock.patch.object(probe, "check_tcp", return_value=(False, None, "down")), mock.patch.object(probe, "check_http") as http:
            result = probe.probe()
        http.assert_not_called()
        self.assertEqual(result.state, "offline")
        self.assertEqual(result.error, "down")
