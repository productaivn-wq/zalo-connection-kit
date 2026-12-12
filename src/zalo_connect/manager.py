"""
zalo_connect.manager — High-level Zalo connection orchestrator and environment doctor.

Provides a single entry point to inspect prerequisites across all 4 engines, connect,
re-authenticate, manage multi-account profiles, and inspect live health telemetry.
"""

from __future__ import annotations

import shutil
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zalo_connect.auth import ZaloSessionHarvester
from zalo_connect.client import DEFAULT_PORTS, ZaloConnectionClient, normalize_engine


@dataclass
class EngineHealthReport:
    """Truthful point-in-time connectivity report for one Zalo engine."""

    engine: str
    host: str
    port: int
    port_open: bool
    healthy: bool
    authenticated: bool
    login_state: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "host": self.host,
            "port": self.port,
            "port_open": self.port_open,
            "healthy": self.healthy,
            "authenticated": self.authenticated,
            "login_state": self.login_state,
            "details": self.details,
        }


def _tcp_probe(host: str, port: int, timeout: float = 0.25) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((host, int(port))) == 0
    except OSError:
        return False
    finally:
        sock.close()


class ZaloConnectionManager:
    """Orchestrates connection setup, health checks, and multi-engine diagnostics for Zalo."""

    def __init__(
        self,
        engine: str | None = None,
        account: str = "default",
        host: str = "127.0.0.1",
        port: int | None = None,
        session_dir: str | Path = "./data/zalo_session",
    ) -> None:
        self.engine = normalize_engine(engine)
        self.account = account
        self.host = host
        self.client = ZaloConnectionClient(engine=self.engine, host=host, port=port, account=account)
        self.harvester = ZaloSessionHarvester(session_dir=session_dir)

    def connect(self, auto_start: bool = True, timeout_sec: int = 12) -> dict[str, Any]:
        """Ensures the selected engine is running and returns its live authentication status."""
        if auto_start:
            self.client.ensure_running(timeout_sec=timeout_sec)

        if self.engine == "zca" and not self.client.is_authenticated():
            sess = self.harvester.load_session()
            if sess and sess.is_valid():
                self.client.login_session(sess)

        return self.client.get_status()

    def probe_engine(self, engine: str | None = None, account: str | None = None) -> EngineHealthReport:
        """Non-intrusive fast probe (<250ms if closed) of a specific Zalo engine."""
        eng = normalize_engine(engine or self.engine)
        acct = account or self.account
        cli = self.client if eng == self.engine and acct == self.account else ZaloConnectionClient(
            engine=eng, host=self.host, account=acct
        )
        port_open = _tcp_probe(cli.host, cli.port)
        if not port_open:
            return EngineHealthReport(
                engine=eng,
                host=cli.host,
                port=cli.port,
                port_open=False,
                healthy=False,
                authenticated=False,
                login_state="SIDECAR_NOT_RUNNING",
            )

        try:
            st = cli.get_status()
            auth = bool(st.get("authenticated"))
            login_state = str(st.get("loginState") or ("AUTHENTICATED" if auth else "UNAUTHENTICATED"))
            return EngineHealthReport(
                engine=eng,
                host=cli.host,
                port=cli.port,
                port_open=True,
                healthy=True,
                authenticated=auth,
                login_state=login_state,
                details=st,
            )
        except (OSError, ValueError, TypeError, RuntimeError, LookupError, AttributeError) as exc:
            return EngineHealthReport(
                engine=eng,
                host=cli.host,
                port=cli.port,
                port_open=True,
                healthy=False,
                authenticated=False,
                login_state="ERROR",
                details={"error": str(exc)},
            )

    def probe_all_engines(self) -> dict[str, dict[str, Any]]:
        """Probes all 4 Zalo engines (`web`, `desktop`, `android`, `zca`) without spawning daemons."""
        return {eng: self.probe_engine(eng).to_dict() for eng in DEFAULT_PORTS}

    def doctor(self) -> dict[str, Any]:
        """Checks host prerequisites (browser, Zalo.exe, Node.js, ADB) and live sidecar states."""
        from zalo_connect.sidecars.desktop_win32.server import get_zalo_exe_path
        from zalo_connect.sidecars.web_cdp.server import get_browser_exe_path

        browser_exe = get_browser_exe_path()
        zalo_exe = get_zalo_exe_path() if sys.platform == "win32" else None
        node_bin = shutil.which("node")
        adb_bin = shutil.which("adb")
        zca_pkg = self.client._default_sidecar_dir("zca") / "node_modules" / "zca-js"

        return {
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "prerequisites": {
                "web_browser_exe": str(browser_exe) if browser_exe else None,
                "zalo_desktop_exe": str(zalo_exe) if zalo_exe else None,
                "node_binary": node_bin,
                "zca_js_installed": zca_pkg.is_dir(),
                "adb_in_path": adb_bin,
            },
            "engines": self.probe_all_engines(),
        }
