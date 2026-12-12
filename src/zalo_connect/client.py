"""
zalo_connect.client — Unified HTTP REST client for all four local Zalo sidecar engines.

Supported engines:
  - `web`     (default, port 52194): Multi-account headless Chromium CDP + React-Redux/Fiber RPC
  - `desktop` (port 52199): Native Windows Zalo.exe (Electron CDP :52198 + Win32 UIA + WinRT OCR)
  - `android` (port 52196): Headless Android AVD (`com.zing.zalo`) over ADB + UIAutomator
  - `zca`     (port 52195): Node.js `zca-js` WebSocket/REST protocol daemon
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from zalo_connect.auth import ZaloSessionTuple
from zalo_connect.exceptions import (
    EgressGateViolationError,
    SidecarUnavailableError,
    TargetNotFoundError,
)

logger = logging.getLogger("zalo_connect.client")
_CLIENT_RUNTIME_ERRORS = (OSError, ValueError, TypeError, RuntimeError, LookupError, AttributeError)

ENGINE_CANONICAL_MAP: dict[str, str] = {
    "web": "web",
    "zalo_web_sidecar": "web",
    "web_cdp": "web",
    "desktop": "desktop",
    "zalo_desktop_sidecar": "desktop",
    "desktop_win32": "desktop",
    "android": "android",
    "mobile": "android",
    "zalo_android_sidecar": "android",
    "android_avd": "android",
    "zca": "zca",
    "zca_node": "zca",
    "zca_legacy": "zca",
    "zca_node_sidecar": "zca",
}

DEFAULT_PORTS: dict[str, int] = {
    "web": 52194,
    "zca": 52195,
    "android": 52196,
    "desktop": 52199,
}

PORT_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "web": ("ZALO_WEB_PORT", "OMNICHAT_ZALO_WEB_PORT"),
    "desktop": ("ZALO_DESKTOP_PORT", "OMNICHAT_ZALO_PORT"),
    "android": ("ZALO_ANDROID_PORT", "OMNICHAT_ZALO_MOBILE_PORT"),
    "zca": ("ZALO_ZCA_PORT", "OMNICHAT_ZALO_ZCA_PORT"),
}


def normalize_engine(engine: str | None) -> str:
    """Normalizes engine aliases to one of: 'web', 'desktop', 'android', 'zca'."""
    raw = (engine or os.environ.get("ZALO_ENGINE") or "web").strip().lower()
    if raw not in ENGINE_CANONICAL_MAP:
        supported = ", ".join(sorted(DEFAULT_PORTS))
        raise ValueError(f"Unsupported Zalo engine {engine!r}. Expected one of: {supported}")
    return ENGINE_CANONICAL_MAP[raw]


def resolve_engine_port(engine: str, explicit_port: int | None = None) -> int:
    """Resolves TCP port for a canonical engine from explicit argument, env vars, or defaults."""
    if explicit_port is not None:
        return int(explicit_port)
    for env_key in PORT_ENV_KEYS.get(engine, ()):
        val = os.environ.get(env_key)
        if val and val.strip().isdigit():
            return int(val.strip())
    return DEFAULT_PORTS[engine]


class ZaloConnectionClient:
    """
    Unified HTTP REST client & lifecycle controller for any local Zalo sidecar daemon.
    Zero third-party Python dependencies (pure stdlib `urllib` + `subprocess`).
    """

    def __init__(
        self,
        engine: str | None = None,
        host: str | None = None,
        port: int | None = None,
        account: str | None = None,
        sidecar_dir: Path | str | None = None,
        timeout: int = 15,
    ) -> None:
        self.engine = normalize_engine(engine)
        self.host = (host or os.environ.get("ZALO_HOST") or "127.0.0.1").strip()
        self.port = resolve_engine_port(self.engine, explicit_port=port)
        self.account = (account or os.environ.get("ZALO_ACCOUNT") or "default").strip() or "default"
        self.base_url = f"http://{self.host}:{self.port}"
        self.timeout = int(timeout)
        self.sidecar_dir = Path(sidecar_dir) if sidecar_dir else self._default_sidecar_dir(self.engine)
        self._process: subprocess.Popen[bytes] | None = None

    @staticmethod
    def _default_sidecar_dir(engine: str) -> Path:
        pkg_dir = Path(__file__).resolve().parent
        repo_root = pkg_dir.parent.parent
        mapping = {
            "web": pkg_dir / "sidecars" / "web_cdp",
            "desktop": pkg_dir / "sidecars" / "desktop_win32",
            "android": pkg_dir / "sidecars" / "android_avd",
            "zca": repo_root / "services" / "zca_node_sidecar",
        }
        return mapping[engine]

    def _http_request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        timeout: int | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)

        headers = {"Content-Type": "application/json"}
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        req_timeout = timeout or self.timeout

        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                resp_bytes = resp.read()
                if not resp_bytes:
                    return {"success": True}
                return json.loads(resp_bytes.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            err_msg = f"Sidecar HTTP {exc.code}: {err_body}"
            try:
                parsed = json.loads(err_body)
                if isinstance(parsed, dict):
                    err_code = parsed.get("error")
                    detail_msg = parsed.get("message") or parsed.get("details")
                    if err_code and detail_msg:
                        err_msg = f"{err_code}: {detail_msg}"
                    elif err_code:
                        err_msg = str(err_code)
            except json.JSONDecodeError:
                pass

            if exc.code == 403:
                raise EgressGateViolationError(err_msg) from exc
            if exc.code in (404, 409):
                raise TargetNotFoundError(err_msg) from exc
            raise RuntimeError(err_msg) from exc
        except urllib.error.URLError as exc:
            raise SidecarUnavailableError(
                f"Cannot connect to Zalo sidecar ({self.engine}) at {self.base_url}: {exc.reason}"
            ) from exc

    def is_healthy(self) -> bool:
        """Returns True if the local sidecar responds with HTTP 200 on `/health`."""
        try:
            query = {"account": self.account} if self.engine == "web" and self.account else None
            res = self._http_request("GET", "/health", query=query, timeout=2)
            return res.get("status") in ("ok", "qr_required")
        except _CLIENT_RUNTIME_ERRORS:
            return False

    def get_health(self) -> dict[str, Any]:
        """Returns the raw `/health` payload from the sidecar."""
        query = {"account": self.account} if self.engine == "web" and self.account else None
        return self._http_request("GET", "/health", query=query, timeout=3)

    def get_status(self) -> dict[str, Any]:
        """Fetches detailed daemon and session authentication telemetry from `/status`."""
        query = {"account": self.account} if self.engine == "web" and self.account else None
        return self._http_request("GET", "/status", query=query, timeout=5)

    def is_authenticated(self) -> bool:
        """Checks whether the sidecar holds an active authenticated Zalo session."""
        try:
            return bool(self.get_status().get("authenticated"))
        except _CLIENT_RUNTIME_ERRORS:
            return False

    def ensure_running(self, timeout_sec: int = 12) -> bool:
        """
        Verifies the sidecar daemon is reachable; if not, spawns it headlessly off-screen
        and polls `/health` until ready.
        """
        if self.is_healthy():
            return True

        if not self.sidecar_dir.exists():
            raise FileNotFoundError(f"Sidecar directory not found: {self.sidecar_dir}")

        if self.engine == "zca":
            entry_file = self.sidecar_dir / "server.mjs"
            if not entry_file.is_file():
                raise FileNotFoundError(f"Node.js sidecar entry point not found: {entry_file}")
            cmd = ["node", str(entry_file)]
        else:
            entry_file = self.sidecar_dir / "server.py"
            if not entry_file.is_file():
                raise FileNotFoundError(f"Python sidecar entry point not found: {entry_file}")
            cmd = [sys.executable, str(entry_file)]

        env = os.environ.copy()
        env["ZALO_HOST"] = self.host
        env["OMNICHAT_ZALO_HOST"] = self.host
        env["ZALO_PORT"] = str(self.port)
        env["OMNICHAT_ZALO_PORT"] = str(self.port)
        if self.engine == "web":
            env["ZALO_WEB_PORT"] = str(self.port)
            env["OMNICHAT_ZALO_WEB_PORT"] = str(self.port)
        elif self.engine == "android":
            env["ZALO_ANDROID_PORT"] = str(self.port)
            env["OMNICHAT_ZALO_MOBILE_PORT"] = str(self.port)

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        logger.info("[zalo_connect] Spawning %s sidecar from %s on %s:%s", self.engine, self.sidecar_dir, self.host, self.port)

        self._process = subprocess.Popen(
            cmd,
            cwd=str(self.sidecar_dir),
            env=env,
            creationflags=creation_flags,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        deadline = time.monotonic() + float(timeout_sec)
        while time.monotonic() < deadline:
            if self.is_healthy():
                return True
            if self._process.poll() is not None:
                stderr = self._process.stderr.read().decode("utf-8", errors="replace") if self._process.stderr else ""
                raise RuntimeError(
                    f"Zalo {self.engine} sidecar exited on startup (code {self._process.returncode}): {stderr}"
                )
            time.sleep(0.3)

        return False

    def register_account(self, account_id: str, label: str = "") -> dict[str, Any]:
        """Registers or resolves an isolated multi-account profile (Web CDP engine)."""
        self.ensure_running()
        return self._http_request("POST", "/accounts", body={"account": account_id, "label": label})

    def list_accounts(self) -> dict[str, Any]:
        """Lists all registered multi-account profiles and their live authentication states."""
        self.ensure_running()
        return self._http_request("GET", "/accounts")

    def export_qr(self) -> dict[str, Any]:
        """Exports a 1-time QR login PNG from the active sidecar (`GET /qr`)."""
        self.ensure_running()
        query = {"account": self.account} if self.engine == "web" and self.account else None
        return self._http_request("GET", "/qr", query=query, timeout=20)

    def login_session(self, session: ZaloSessionTuple, self_listen: bool = False) -> bool:
        """Authenticates the `zca` Node.js protocol sidecar using a harvested 3-tuple."""
        self.ensure_running()
        if not session.is_valid():
            raise ValueError("Invalid ZaloSessionTuple: missing zpw_sek cookie or imei")
        res = self._http_request(
            "POST",
            "/login",
            body={"credentials": session.to_dict(), "selfListen": bool(self_listen)},
            timeout=30,
        )
        return bool(res.get("success"))

    def login(self, interactive: bool = False, captcha: str | None = None) -> dict[str, Any]:
        """Triggers engine login or interactive QR onboarding (`POST /login`)."""
        self.ensure_running()
        body: dict[str, Any] = {"interactive": bool(interactive)}
        if self.account:
            body["account"] = self.account
        if captcha:
            body["captcha"] = captcha
        return self._http_request("POST", "/login", body=body, timeout=30)

    def get_friends(self) -> dict[str, Any]:
        """Fetches resolved friend directory from the active engine."""
        self.ensure_running()
        query = {"account": self.account} if self.engine == "web" and self.account else None
        return self._http_request("GET", "/friends", query=query)

    def get_groups(self) -> dict[str, Any]:
        """Fetches joined groups directory from the active engine."""
        self.ensure_running()
        query = {"account": self.account} if self.engine == "web" and self.account else None
        return self._http_request("GET", "/groups", query=query)

    def get_group_info(self, group_id: str) -> dict[str, Any]:
        """Fetches metadata for a specific Zalo group."""
        self.ensure_running()
        return self._http_request("GET", "/group-info", query={"groupId": group_id})

    def send_message(
        self,
        target: str,
        message: str = "",
        files: list[str] | None = None,
        thread_type: int | None = None,
        is_test: bool = False,
        expected_thread_type: str | None = None,
        expected_target_id: str | None = None,
        expected_display_name: str | None = None,
        mentions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Sends text and/or file attachments with recipient-lock and egress checks."""
        self.ensure_running()
        body: dict[str, Any] = {
            "target": target,
            "message": message,
            "isTest": bool(is_test),
            "is_test": bool(is_test),
        }
        if self.account:
            body["account"] = self.account
            body["account_id"] = self.account
        if files:
            body["files"] = files
        if thread_type is not None:
            body["type"] = thread_type
        if expected_thread_type is not None:
            body["expectedThreadType"] = expected_thread_type
            body["expected_thread_type"] = expected_thread_type
        if expected_target_id is not None:
            body["expectedTargetId"] = expected_target_id
            body["expected_target_id"] = expected_target_id
        if expected_display_name is not None:
            body["expectedDisplayName"] = expected_display_name
            body["expected_display_name"] = expected_display_name
        if mentions:
            body["mentions"] = mentions
        return self._http_request("POST", "/send", body=body)

    def recall_message(
        self,
        thread_id: str,
        msg_id: str,
        cli_msg_id: str | None = None,
        thread_type: int = 0,
    ) -> dict[str, Any]:
        """Recalls a previously sent message where supported by the engine."""
        self.ensure_running()
        return self._http_request(
            "POST",
            "/recall",
            body={
                "threadId": thread_id,
                "msgId": msg_id,
                "cliMsgId": cli_msg_id or msg_id,
                "type": int(thread_type),
            },
        )

    def get_chat_history(
        self,
        thread_id: str,
        count: int = 30,
        thread_type: int | None = None,
        unread_only: bool | None = None,
        top_n: int | None = None,
    ) -> dict[str, Any]:
        """Fetches recent messages for a conversation thread."""
        self.ensure_running()
        query: dict[str, str] = {"threadId": thread_id, "count": str(count)}
        if self.engine == "web" and self.account:
            query["account"] = self.account
        if thread_type is not None:
            query["type"] = str(thread_type)
        if unread_only is not None:
            query["unreadOnly"] = "true" if unread_only else "false"
        if top_n is not None:
            query["topN"] = str(top_n)
        return self._http_request("GET", "/history", query=query)

    def poll_events(self, since_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        """Polls buffered real-time inbound events from the sidecar."""
        self.ensure_running()
        query: dict[str, str] = {"sinceId": str(since_id), "limit": str(limit)}
        if self.engine == "web" and self.account:
            query["account"] = self.account
        res = self._http_request("GET", "/events/poll", query=query)
        return list(res.get("events", []))

    def shutdown(self) -> bool:
        """Requests graceful shutdown of the running sidecar daemon."""
        try:
            self._http_request("POST", "/shutdown", timeout=3)
            return True
        except _CLIENT_RUNTIME_ERRORS:
            return False
