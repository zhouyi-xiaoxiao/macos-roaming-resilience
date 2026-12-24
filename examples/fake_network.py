"""A pretend network on 127.0.0.1, for the demo and the end-to-end tests.

``online`` answers 204, ``portal`` answers with a redirect to a login page the
way a hotel network does, and ``offline`` accepts no connections. ``uploads``
counts the POST requests that arrived while online. Nothing here touches the real
network settings.
"""
from __future__ import annotations

import http.server
import json
import pathlib
import socket
import threading


class _Handler(http.server.BaseHTTPRequestHandler):
    mode = "online"
    uploads = 0

    def do_GET(self) -> None:
        if type(self).mode == "online":
            self.send_response(204)
        else:
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1/login")
            self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        if type(self).mode == "online":
            type(self).uploads += 1
        self.do_GET()

    def log_message(self, *_args) -> None:
        pass


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        super().server_bind()


class FakeNetwork:
    def __init__(self) -> None:
        self._handler = type("Handler", (_Handler,), {})
        self._server = None
        # Bound but never listening: keeps the port ours while "offline".
        self._reserved = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._reserved.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._reserved.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        self._reserved.bind(("127.0.0.1", 0))
        self.port = self._reserved.getsockname()[1]

    def __enter__(self) -> "FakeNetwork":
        return self

    def __exit__(self, *_exc) -> None:
        self.set("offline")
        self._reserved.close()

    @property
    def uploads(self) -> int:
        return self._handler.uploads

    def set(self, mode: str) -> None:
        if mode not in ("online", "portal", "offline"):
            raise ValueError(mode)
        self._handler.mode = mode
        if mode == "offline":
            if self._server is not None:
                self._server.shutdown()
                self._server.server_close()
                self._server = None
        elif self._server is None:
            self._server = _Server(("127.0.0.1", self.port), self._handler)
            threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def write_config(self, directory, **extra) -> pathlib.Path:
        """Write a guardian config that probes this network instead of the internet."""
        directory = pathlib.Path(directory)
        config = {
            "lock_path": str(directory / "guardian.lock"),
            "state_path": str(directory / "guardian.json"),
            "hook_cooldown": 0,
            "probe": {
                "dns_host": None,
                "tcp_host": "127.0.0.1",
                "tcp_port": self.port,
                "http_url": "http://127.0.0.1:{}/generate_204".format(self.port),
            },
        }
        config.update(extra)
        path = directory / "guardian_config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return path
