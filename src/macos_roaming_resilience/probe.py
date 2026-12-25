"""Small, dependency-free connectivity probes.

The probe deliberately uses several signals. A link can have a route and DNS
while still being behind a captive portal, so HTTP checks can be required.
"""
from __future__ import annotations

import dataclasses
import http.client
import socket
import time
import urllib.parse
from typing import Iterable, Optional


@dataclasses.dataclass(frozen=True)
class ProbeResult:
    """A point-in-time connectivity observation."""

    dns_ok: bool = False
    tcp_ok: bool = False
    http_ok: bool = False
    latency: Optional[float] = None
    error: str = ""
    endpoint: str = ""

    @property
    def state(self) -> str:
        if self.http_ok:
            return "online"
        if self.tcp_ok or self.dns_ok:
            return "inet_only"
        return "offline"


class ConnectivityProbe:
    """Probe DNS, TCP and HTTP with IPv4-preferred address selection."""

    def __init__(
        self,
        *,
        dns_host: Optional[str] = "example.com",
        tcp_host: str = "example.com",
        tcp_port: int = 443,
        http_url: str = "https://www.gstatic.com/generate_204",
        timeout: float = 3.0,
        http_statuses: Iterable[int] = (204,),
    ) -> None:
        self.dns_host = dns_host
        self.tcp_host = tcp_host
        self.tcp_port = int(tcp_port)
        self.http_url = http_url
        self.timeout = max(0.01, float(timeout))
        self.http_statuses = frozenset(int(x) for x in http_statuses)

    @staticmethod
    def _addresses(host: str, port: int) -> list[tuple[int, tuple]]:
        """Return IPv4 addresses first, preserving resolver order otherwise."""
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        infos.sort(key=lambda info: 0 if info[0] == socket.AF_INET else 1)
        return [(family, sockaddr) for family, _kind, _proto, _canon, sockaddr in infos]

    def check_dns(self) -> bool:
        """Resolve ``dns_host``; None skips the check and counts as no evidence."""
        if self.dns_host is None:
            return False
        try:
            self._addresses(self.dns_host, 443)
            return True
        except OSError:
            return False

    def check_tcp(self) -> tuple[bool, Optional[float], str]:
        started = time.monotonic()
        try:
            addresses = self._addresses(self.tcp_host, self.tcp_port)
        except OSError as exc:
            return False, None, str(exc)
        last_error = ""
        for family, sockaddr in addresses:
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            try:
                sock.connect(sockaddr)
                return True, time.monotonic() - started, ""
            except OSError as exc:
                last_error = str(exc)
            finally:
                sock.close()
        return False, None, last_error

    def check_http(self) -> tuple[bool, str]:
        parsed = urllib.parse.urlparse(self.http_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False, "unsupported URL"
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        conn = conn_cls(parsed.hostname, port, timeout=self.timeout)
        try:
            conn.request("GET", path, headers={"User-Agent": "macos-roaming-resilience/0.2"})
            response = conn.getresponse()
            ok = response.status in self.http_statuses
            return ok, "" if ok else "HTTP status {}".format(response.status)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # A captive portal may answer with something that is not HTTP at all.
            return False, str(exc) or type(exc).__name__
        finally:
            conn.close()

    def probe(self) -> ProbeResult:
        dns_ok = self.check_dns()
        tcp_ok, latency, tcp_error = self.check_tcp()
        http_ok, http_error = self.check_http() if tcp_ok else (False, "TCP unavailable")
        return ProbeResult(
            dns_ok=dns_ok,
            tcp_ok=tcp_ok,
            http_ok=http_ok,
            latency=latency,
            error=http_error if tcp_ok else tcp_error,
            endpoint=self.http_url,
        )


class FakeProbe:
    """Deterministic probe for tests and applications with their own telemetry."""

    def __init__(self, results: Iterable[ProbeResult], repeat_last: bool = True) -> None:
        self.results = list(results)
        self.repeat_last = repeat_last
        self.calls = 0

    def probe(self) -> ProbeResult:
        if not self.results:
            return ProbeResult()
        index = min(self.calls, len(self.results) - 1)
        self.calls += 1
        if not self.repeat_last and self.calls > len(self.results):
            return ProbeResult()
        return self.results[index]
