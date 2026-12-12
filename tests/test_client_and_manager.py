"""Tests for ZaloConnectionClient and ZaloConnectionManager using real loopback HTTP."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from zalo_connect.client import (
    DEFAULT_PORTS,
    ZaloConnectionClient,
    normalize_engine,
    resolve_engine_port,
)
from zalo_connect.exceptions import (
    EgressGateViolationError,
    SidecarUnavailableError,
    TargetNotFoundError,
)
from zalo_connect.manager import ZaloConnectionManager


class _StubSidecarHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.startswith("/health"):
            self._send(200, {"status": "ok", "engine": "zalo_web_sidecar", "authenticated": True})
        elif self.path.startswith("/status"):
            self._send(200, {"status": "ok", "authenticated": True, "loginState": "AUTHENTICATED"})
        else:
            self._send(404, {"error": "NOT_FOUND", "message": "unknown path"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if self.path.startswith("/send"):
            target = body.get("target", "")
            if target == "blocked":
                self._send(403, {"error": "EGRESS_GATE_VIOLATION", "message": "blocked target"})
            elif target == "missing":
                self._send(404, {"error": "TARGET_NOT_FOUND", "message": "no such conversation"})
            elif target == "mismatch":
                self._send(409, {"error": "RECIPIENT_LOCK_MISMATCH", "message": "type mismatch"})
            else:
                self._send(200, {"success": True, "target": target, "message": body.get("message", "")})
        elif self.path.startswith("/shutdown"):
            self._send(200, {"success": True})
        else:
            self._send(404, {"error": "NOT_FOUND"})


def test_engine_normalization_and_port_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    assert normalize_engine("web") == "web"
    assert normalize_engine("zalo_web_sidecar") == "web"
    assert normalize_engine("desktop") == "desktop"
    assert normalize_engine("mobile") == "android"
    assert normalize_engine("zca_node") == "zca"

    with pytest.raises(ValueError):
        normalize_engine("unsupported_engine")

    monkeypatch.setenv("ZALO_WEB_PORT", "55194")
    assert resolve_engine_port("web") == 55194
    assert resolve_engine_port("web", explicit_port=59999) == 59999
    assert DEFAULT_PORTS["desktop"] == 52199


def test_client_http_roundtrip_and_error_mapping() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubSidecarHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cli = ZaloConnectionClient(engine="web", host="127.0.0.1", port=port, account="default")
        assert cli.is_healthy() is True
        assert cli.is_authenticated() is True

        ok = cli.send_message(target="Cloud của tôi", message="hello", is_test=True)
        assert ok["success"] is True

        with pytest.raises(EgressGateViolationError):
            cli.send_message(target="blocked", message="nope")

        with pytest.raises(TargetNotFoundError):
            cli.send_message(target="missing", message="nope")

        with pytest.raises(TargetNotFoundError):
            cli.send_message(target="mismatch", message="nope")

        mgr = ZaloConnectionManager(engine="web", host="127.0.0.1", port=port, account="default")
        report = mgr.probe_engine("web")
        assert report.port_open is True
        assert report.authenticated is True
        assert report.login_state == "AUTHENTICATED"
    finally:
        server.shutdown()
        server.server_close()


def test_client_closed_port_raises_sidecar_unavailable() -> None:
    # Bind and immediately close an ephemeral socket to get an unused port
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    unused_port = s.getsockname()[1]
    s.close()

    cli = ZaloConnectionClient(engine="web", host="127.0.0.1", port=unused_port, timeout=1)
    assert cli.is_healthy() is False
    with pytest.raises(SidecarUnavailableError):
        cli.get_status()
