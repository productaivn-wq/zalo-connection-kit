"""
zalo_connect.sidecars.web_cdp.server — Persistent Headless Chromium Zalo Sidecar Daemon
with Multi-Account Profile Registry & In-Memory React-Redux/Fiber CDP RPC.

Default Endpoint: http://127.0.0.1:52194 (Per-account CDP ports: 52180 + slot)
Complies strictly with:
- Gate GW-HEADLESS-01: 100% off-screen `--headless=new` Chromium with CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
- Gate GW-RECIPIENT-LOCK-01: Mandatory in-memory React-Redux / DOM header verification before send
- Gate GW-EGRESS-01: Blocks protected contacts, non-self test targets, and localhost URLs
- CONTRACT-TELEMETRY-01: Truthful per-account status and QR bootstrap telemetry
"""

from __future__ import annotations

import base64
import contextlib
import json
import mimetypes
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

REPO_ROOT = Path(__file__).resolve().parents[4]
SRC_DIR = REPO_ROOT / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

HOST = os.environ.get("ZALO_HOST", os.environ.get("OMNICHAT_ZALO_HOST", "127.0.0.1"))
PORT = int(os.environ.get("ZALO_WEB_PORT", os.environ.get("OMNICHAT_ZALO_WEB_PORT", os.environ.get("ZALO_PORT", "52194"))))
BASE_CDP_PORT = int(os.environ.get("ZALO_WEB_CDP_BASE_PORT", os.environ.get("OMNICHAT_ZALO_WEB_CDP_BASE_PORT", "52180")))
ZALO_WEB_URL = os.environ.get("ZALO_WEB_URL", os.environ.get("OMNICHAT_ZALO_WEB_URL", "https://chat.zalo.me"))

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
HEADLESS_SPAWN_FLAGS = (CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP) if sys.platform == "win32" else 0

DEFAULT_PROFILES_ROOT = Path(
    os.environ.get("ZALO_PROFILES_DIR", os.environ.get("OMNICHAT_ZALO_PROFILES_DIR", str(REPO_ROOT / "data" / "zalo_profiles")))
)
LEGACY_DEFAULT_SESSION_DIR = Path(os.environ["ZALO_LEGACY_SESSION_DIR"]) if os.environ.get("ZALO_LEGACY_SESSION_DIR") else None
PROOF_DIR = REPO_ROOT / "downloads" / "zalo_proofs"

def _parse_csv_env(key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


SELF_CLOUD_CANONICAL = "Cloud của tôi"
DEFAULT_SELF_CLOUD_ID = (
    _parse_csv_env("ZALO_SELF_CLOUD_IDS")[0]
    if _parse_csv_env("ZALO_SELF_CLOUD_IDS")
    else os.environ.get("ZALO_SELF_CLOUD_ID", "self_cloud")
)
SELF_CLOUD_IDENTIFIERS = {
    "cloud cua toi",
    "my cloud",
    "zalo cloud",
    "my documents",
    "self_cloud",
    "self_loopback",
    "bot_sandbox",
    *[x.lower() for x in _parse_csv_env("ZALO_SELF_CLOUD_IDS")],
}

FORBIDDEN_SANDBOX_TARGETS = _parse_csv_env(
    "ZALO_BLOCKED_TARGETS",
    default=("do_not_probe",),
)

_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_RUNTIME_ERRORS = (OSError, ValueError, TypeError, RuntimeError, LookupError, AttributeError)


def _strip_accents_lower(text: str) -> str:
    """Normalizes Vietnamese diacritics (including đ/Đ -> d) to ASCII lowercase."""
    s = unicodedata.normalize("NFC", str(text or "")).strip().lower()
    s = s.replace("đ", "d").replace("Đ", "d")
    decomposed = unicodedata.normalize("NFKD", s)
    cleaned = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", cleaned).strip()


def is_self_cloud_target(target: str) -> bool:
    """Returns True when target refers to Zalo 'Cloud của tôi' / 'My Documents' self-loopback."""
    norm = _strip_accents_lower(target)
    return norm in SELF_CLOUD_IDENTIFIERS


def _normalize_mentions(raw_mentions: Any, message: str, is_group: bool) -> list[dict[str, Any]]:
    """Validates and normalizes group @mention descriptors against UTF-16 message bounds."""
    if not is_group or not isinstance(raw_mentions, list) or not message:
        return []
    msg_utf16_len = len(message.encode("utf-16-le")) // 2
    out: list[dict[str, Any]] = []
    for item in raw_mentions:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("uid") or "").strip()
        if not uid:
            continue
        try:
            pos = int(item.get("pos", -1))
            length = int(item.get("len", 0))
        except (TypeError, ValueError):
            continue
        if pos < 0 or length <= 0 or (pos + length) > msg_utf16_len:
            continue
        out.append(
            {
                "uid": uid,
                "pos": pos,
                "len": length,
                "type": 1 if uid == "-1" else 0,
            }
        )
    return out


def validate_web_egress(
    target: str,
    message: str = "",
    is_test: bool = False,
    allow_localhost: bool = False,
    authorized: bool = False,
) -> tuple[bool, int, str, str]:
    """
    Deterministic Gate GW-EGRESS-01 & GW-SANDBOX-01 validator for Headless Web Zalo.
    Returns (allowed, http_status, error_code, detail_message).
    """
    norm_target = _strip_accents_lower(target)
    if not norm_target:
        return False, 400, "EMPTY_TARGET", "Target conversation name or ID is required."

    digits = re.sub(r"\D", "", target or "")
    if not is_self_cloud_target(target) and (is_test or not authorized):
        for forbidden in FORBIDDEN_SANDBOX_TARGETS:
            f_norm = _strip_accents_lower(forbidden)
            if f_norm and f_norm in norm_target:
                return (
                    False,
                    403,
                    "GW-EGRESS-01_FORBIDDEN_TARGET",
                    f"[GW-EGRESS-01] Target '{target}' is a protected DO-NOT-PROBE contact.",
                )
            f_digits = re.sub(r"\D", "", forbidden)
            if f_digits and len(f_digits) >= 9 and digits.endswith(f_digits[-9:]):
                return (
                    False,
                    403,
                    "GW-EGRESS-01_FORBIDDEN_TARGET",
                    f"[GW-EGRESS-01] Target '{target}' matches a protected phone/UID block.",
                )

    if is_test and not is_self_cloud_target(target):
        return (
            False,
            403,
            "GW-EGRESS-01_SANDBOX_VIOLATION",
            f"[GW-EGRESS-01] Test dispatches (is_test=True) are restricted exclusively to 'Cloud của tôi'; blocked '{target}'.",
        )

    if not allow_localhost and message and re.search(
        r"(?:https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0)\b|file:///)", message, re.IGNORECASE
    ):
        return (
            False,
            403,
            "GW-EGRESS-01_LOCALHOST_URL",
            "[GW-EGRESS-01] Outgoing message contains an unresolvable localhost/file URL.",
        )

    return True, 200, "", ""


def verify_header_match(expected_targets: list[str], actual_header: str) -> bool:
    """Enforces Gate GW-RECIPIENT-LOCK-01 active conversation title parity."""
    actual_norm = _strip_accents_lower(actual_header)
    if not actual_norm:
        return False
    actual_lines = [_strip_accents_lower(ln) for ln in (actual_header or "").splitlines() if ln.strip()]
    for cand in expected_targets or []:
        c_norm = _strip_accents_lower(cand)
        if not c_norm:
            continue
        if is_self_cloud_target(c_norm) and any(
            is_self_cloud_target(ln) or "cloud cua toi" in ln or "my documents" in ln for ln in actual_lines
        ):
            return True
        c_tokens = c_norm.split()
        for ln in actual_lines:
            if ln == c_norm or ln == f"ten cu: {c_norm}" or (len(c_norm) >= 4 and ln.startswith(c_norm)):
                return True
            ln_tokens = ln.split()
            if len(ln_tokens) >= 2 and len(c_tokens) >= 2 and (
                all(t in c_tokens for t in ln_tokens) or all(t in ln_tokens for t in c_tokens)
            ):
                return True
    return False


def get_browser_exe_path() -> Path | None:
    """Discovers installed Chromium, Google Chrome, or Microsoft Edge binary for --headless=new."""
    env_exe = os.environ.get("ZALO_BROWSER_EXE") or os.environ.get("OMNICHAT_ZALO_BROWSER_EXE")
    if env_exe and Path(env_exe).is_file():
        return Path(env_exe)

    for cmd_name in ("chrome", "google-chrome", "chromium", "chromium-browser", "msedge"):
        found = shutil.which(cmd_name)
        if found and Path(found).is_file():
            return Path(found)

    candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


class ZaloAccountProfileRegistry:
    """
    Manages isolated multi-account Chromium `--user-data-dir` profiles and deterministic CDP ports.
    Persists registry state in `<profiles_root>/profiles_registry.json`.
    """

    def __init__(self, profiles_root: str | Path | None = None, base_cdp_port: int = BASE_CDP_PORT) -> None:
        self.profiles_root = Path(profiles_root) if profiles_root else DEFAULT_PROFILES_ROOT
        self.base_cdp_port = int(base_cdp_port)
        self._lock = threading.Lock()
        self.profiles_root.mkdir(parents=True, exist_ok=True)
        self.registry_file = self.profiles_root / "profiles_registry.json"
        self._entries: dict[str, dict[str, Any]] = {}
        self._load()
        if "default" not in self._entries:
            self.resolve_profile("default", label="Default Zalo Account")

    @staticmethod
    def validate_account_id(account: str | None) -> str:
        raw = str(account if account is not None else "default").strip()
        if not raw or ".." in raw or "/" in raw or "\\" in raw or not _ACCOUNT_ID_RE.match(raw):
            raise ValueError(f"INVALID_ACCOUNT_ID: Account identifier {account!r} is malformed or unsafe.")
        return raw.lower()

    def _load(self) -> None:
        if not self.registry_file.is_file():
            return
        try:
            data = json.loads(self.registry_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), dict):
                self._entries = dict(data["accounts"])
        except _RUNTIME_ERRORS:
            self._entries = {}

    def _save(self) -> None:
        payload = {"version": "1.0.0", "base_cdp_port": self.base_cdp_port, "accounts": self._entries}
        with contextlib.suppress(*_RUNTIME_ERRORS):
            self.registry_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    def resolve_profile(self, account: str | None = "default", label: str = "") -> dict[str, Any]:
        acct = self.validate_account_id(account)
        with self._lock:
            existing = self._entries.get(acct)
            if existing:
                if label and label != existing.get("label"):
                    existing["label"] = label
                    self._save()
                Path(existing["profile_dir"]).mkdir(parents=True, exist_ok=True)
                return dict(existing)

            used_slots = {int(v.get("slot", -1)) for v in self._entries.values() if isinstance(v, dict)}
            slot = 0
            while slot in used_slots:
                slot += 1

            cdp_port = self.base_cdp_port + slot
            if (
                acct == "default"
                and self.profiles_root.resolve() == DEFAULT_PROFILES_ROOT.resolve()
                and LEGACY_DEFAULT_SESSION_DIR is not None and LEGACY_DEFAULT_SESSION_DIR.is_dir()
            ):
                prof_dir = LEGACY_DEFAULT_SESSION_DIR
            else:
                prof_dir = self.profiles_root / acct
            prof_dir.mkdir(parents=True, exist_ok=True)

            entry = {
                "account_id": acct,
                "label": label or (f"Zalo Account ({acct})"),
                "slot": slot,
                "cdp_port": cdp_port,
                "profile_dir": str(prof_dir.resolve()),
                "created_at": int(time.time()),
            }
            self._entries[acct] = entry
            self._save()
            return dict(entry)

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(v) for v in self._entries.values()]
        items.sort(key=lambda x: int(x.get("slot", 0)))
        return items

    list_accounts = list_profiles


class _WebCDPSession:
    """Zero-dependency RFC 6455 WebSocket client for headless Chromium DevTools Protocol."""

    def __init__(self, ws_url: str, timeout: float = 6.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or BASE_CDP_PORT
        path = parsed.path or "/"
        self._sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(handshake.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket handshake closed unexpectedly")
            resp += chunk
        self._msg_id = 0

    def _recv_exact(self, count: int) -> bytes:
        buf = b""
        while len(buf) < count:
            chunk = self._sock.recv(count - len(buf))
            if not chunk:
                raise ConnectionError("CDP WebSocket EOF")
            buf += chunk
        return buf

    def _read_frame(self) -> str:
        hdr = self._recv_exact(2)
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        if hdr[1] & 0x80:
            mask = self._recv_exact(4)
            raw = bytearray(self._recv_exact(length))
            for i in range(length):
                raw[i] ^= mask[i % 4]
            return raw.decode("utf-8", errors="replace")
        return self._recv_exact(length).decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._msg_id += 1
        req_id = self._msg_id
        payload = json.dumps({"id": req_id, "method": method, "params": params or {}}).encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytearray(payload)
        for i in range(n):
            masked[i] ^= mask[i % 4]
        self._sock.sendall(header + masked)

        while True:
            msg = json.loads(self._read_frame())
            if msg.get("id") == req_id:
                return msg

    def eval_js(self, expression: str, await_promise: bool = True) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        return res.get("result", {}).get("result", {}).get("value")

    def close(self) -> None:
        with contextlib.suppress(*_RUNTIME_ERRORS):
            self._sock.close()


class ZaloWebController:
    """
    Multi-Account Headless Chromium Controller for https://chat.zalo.me.
    Operates 100% via CDP WebSocket & React-Redux/Fiber V8 Service RPC with zero Win32 UI touch.
    """

    _REGISTRY: ClassVar[ZaloAccountProfileRegistry | None] = None
    _PROCESSES: ClassVar[dict[str, subprocess.Popen[Any]]] = {}
    _ACCOUNT_STATE: ClassVar[dict[str, dict[str, Any]]] = {}
    _DIR_CACHE_TTL: ClassVar[float] = 600.0
    _LOCK: ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    def get_registry(cls) -> ZaloAccountProfileRegistry:
        if cls._REGISTRY is None:
            cls._REGISTRY = ZaloAccountProfileRegistry()
        return cls._REGISTRY

    @classmethod
    def set_registry(cls, registry: ZaloAccountProfileRegistry) -> None:
        cls._REGISTRY = registry

    @classmethod
    def reset_runtime_state(cls) -> None:
        with cls._LOCK:
            cls._ACCOUNT_STATE.clear()

    @classmethod
    def _acct_bucket(cls, account: str = "default") -> dict[str, Any]:
        acct = cls.get_registry().validate_account_id(account)
        with cls._LOCK:
            if acct not in cls._ACCOUNT_STATE:
                cls._ACCOUNT_STATE[acct] = {
                    "own_id": "",
                    "groups": {},
                    "friends": {},
                    "conv_name_map": {},
                    "cache_ts": 0.0,
                    "events": [],
                    "next_event_id": 1,
                }
            return cls._ACCOUNT_STATE[acct]

    @classmethod
    def seed_account_directory(
        cls,
        account: str,
        own_id: str,
        groups: list[dict[str, Any]],
        friends: list[dict[str, Any]],
    ) -> None:
        """Seeds in-memory directory cache for an account (used by tests and warm hydration)."""
        bucket = cls._acct_bucket(account)
        bucket["own_id"] = str(own_id or "")
        bucket["groups"] = {str(g["id"]): g for g in groups if isinstance(g, dict) and g.get("id")}
        bucket["friends"] = {str(f["id"]): f for f in friends if isinstance(f, dict) and f.get("id")}
        name_map: dict[str, str] = {}
        for g in groups:
            cid = str(g.get("convId") or f"g{g.get('id')}")
            nm = _strip_accents_lower(str(g.get("name") or ""))
            if nm:
                name_map[nm] = cid
        for f in friends:
            cid = str(f.get("convId") or f.get("id") or "")
            for k in ("displayName", "zaloName", "name"):
                nm = _strip_accents_lower(str(f.get(k) or ""))
                if nm:
                    name_map[nm] = cid
        bucket["conv_name_map"] = name_map
        bucket["cache_ts"] = time.monotonic()

    @classmethod
    def record_event(cls, account: str, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        bucket = cls._acct_bucket(account)
        with cls._LOCK:
            ev = {
                "id": bucket["next_event_id"],
                "account": account,
                "type": event_type,
                "timestamp": int(time.time() * 1000),
                "data": data,
            }
            bucket["next_event_id"] += 1
            bucket["events"].append(ev)
            if len(bucket["events"]) > 500:
                bucket["events"] = bucket["events"][-500:]
            return ev

    @classmethod
    def poll_events(cls, account: str = "default", since_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        bucket = cls._acct_bucket(account)
        with cls._LOCK:
            filtered = [e for e in bucket["events"] if int(e.get("id", 0)) > int(since_id)]
            return filtered[: max(1, int(limit))]

    @classmethod
    def probe_cdp(cls, cdp_port: int) -> dict[str, Any]:
        """Probes headless Chromium DevTools JSON target list on 127.0.0.1:<cdp_port>."""
        url = f"http://127.0.0.1:{int(cdp_port)}/json/list"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
        except _RUNTIME_ERRORS:
            return {"available": False, "port": cdp_port}

        if not isinstance(targets, list):
            return {"available": False, "port": cdp_port}

        zalo_ws = ""
        page_url = ""
        page_title = ""
        for t in targets:
            if not isinstance(t, dict) or t.get("type") != "page":
                continue
            t_url = str(t.get("url") or "")
            ws = str(t.get("webSocketDebuggerUrl") or "")
            if "zalo.me" in t_url and ws:
                zalo_ws = ws
                page_url = t_url
                page_title = str(t.get("title") or "")
                break
            if not zalo_ws and ws:
                zalo_ws = ws
                page_url = t_url
                page_title = str(t.get("title") or "")

        if not zalo_ws:
            return {"available": True, "port": cdp_port, "hasWorkspaceHtml": False, "hasLoginHtml": False}

        has_workspace = False
        has_login = "id.zalo.me" in page_url.lower()
        try:
            sess = _WebCDPSession(zalo_ws, timeout=3.0)
            try:
                dom_probe = sess.eval_js(
                    """(() => {
                        const u = String(location.href || '');
                        const hasMain = Boolean(
                            document.querySelector('#main-tab, #contact-search-input, .conv-item, #richInput, #conversationListId')
                        );
                        const hasQr = Boolean(
                            document.querySelector('.qrcode, .za-qr, .qr-container, img[alt*="QR" i]')
                        ) || u.includes('id.zalo.me');
                        return { hasMain, hasQr, href: u, title: document.title || '' };
                    })()"""
                )
                if isinstance(dom_probe, dict):
                    has_workspace = bool(dom_probe.get("hasMain"))
                    has_login = bool(dom_probe.get("hasQr")) and not has_workspace
                    page_url = str(dom_probe.get("href") or page_url)
                    page_title = str(dom_probe.get("title") or page_title)
            finally:
                sess.close()
        except _RUNTIME_ERRORS:
            pass

        return {
            "available": True,
            "port": cdp_port,
            "workspaceWsUrl": zalo_ws,
            "url": page_url,
            "title": page_title,
            "hasWorkspaceHtml": has_workspace,
            "hasLoginHtml": has_login,
        }

    @classmethod
    def ensure_headless_browser(cls, account: str = "default", timeout_sec: float = 8.0) -> dict[str, Any]:
        """Spawns or attaches to an isolated `--headless=new` Chromium process for `account`."""
        profile = cls.get_registry().resolve_profile(account)
        acct = profile["account_id"]
        cdp_port = int(profile["cdp_port"])
        profile_dir = Path(profile["profile_dir"])
        profile_dir.mkdir(parents=True, exist_ok=True)

        cdp_now = cls.probe_cdp(cdp_port)
        if cdp_now.get("available"):
            return cdp_now

        browser_exe = get_browser_exe_path()
        if browser_exe is None:
            return {"available": False, "port": cdp_port, "error": "BROWSER_MISSING"}

        cmd = [
            str(browser_exe),
            "--headless=new",
            f"--remote-debugging-port={cdp_port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={profile_dir}",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--window-size=1440,900",
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            ZALO_WEB_URL,
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=HEADLESS_SPAWN_FLAGS,
            )
            cls._PROCESSES[acct] = proc
        except _RUNTIME_ERRORS as exc:
            return {"available": False, "port": cdp_port, "error": str(exc)}

        t0 = time.monotonic()
        last_probe: dict[str, Any] = {"available": False, "port": cdp_port}
        while (time.monotonic() - t0) < timeout_sec:
            time.sleep(0.3)
            probe = cls.probe_cdp(cdp_port)
            last_probe = probe
            if (
                probe.get("available")
                and probe.get("workspaceWsUrl")
                and str(probe.get("url") or "") not in ("", "about:blank")
                and (probe.get("hasWorkspaceHtml") or probe.get("hasLoginHtml"))
            ):
                return probe
        return last_probe

    @classmethod
    def detect_auth_state(cls, account: str = "default", auto_spawn: bool = False) -> dict[str, Any]:
        """Determines per-account headless browser Zalo authentication state (`CONTRACT-TELEMETRY-01`)."""
        profile = cls.get_registry().resolve_profile(account)
        acct = profile["account_id"]
        cdp_port = int(profile["cdp_port"])
        browser_exe = get_browser_exe_path()

        cdp = cls.probe_cdp(cdp_port)
        if not cdp.get("available") and auto_spawn and browser_exe is not None:
            cdp = cls.ensure_headless_browser(acct)

        authenticated = bool(cdp.get("available") and cdp.get("hasWorkspaceHtml"))
        if authenticated:
            login_state = "AUTHENTICATED"
            socket_state = "CONNECTED"
        elif browser_exe is None:
            login_state = "BROWSER_MISSING"
            socket_state = "DISCONNECTED"
        elif not cdp.get("available"):
            login_state = "BROWSER_NOT_RUNNING"
            socket_state = "DISCONNECTED"
        else:
            login_state = "QR_LOGIN_REQUIRED"
            socket_state = "QR_PENDING"

        return {
            "status": "ok" if authenticated else ("qr_required" if cdp.get("available") else "offline"),
            "healthy": authenticated,
            "authenticated": authenticated,
            "engine": "zalo_web_sidecar",
            "mode": "headless_chromium_cdp",
            "transport_binding": f"zalo_web_cdp_{PORT}",
            "account": acct,
            "cdpPort": cdp_port,
            "profileDir": profile["profile_dir"],
            "browserExe": str(browser_exe) if browser_exe else None,
            "loginState": login_state,
            "socketState": socket_state,
            "zeroWin32Touch": True,
            "zero_win32_touch": True,
            "contract": "CONTRACT-TELEMETRY-01",
            "cdp": cdp,
        }

    @classmethod
    def export_bootstrap_qr(cls, account: str = "default") -> dict[str, Any]:
        """Exports a 1-time QR login image from headless Chromium on https://chat.zalo.me (`GET /qr`)."""
        st = cls.detect_auth_state(account=account, auto_spawn=True)
        if st.get("authenticated"):
            return {"success": True, "authenticated": True, "account": st["account"], "loginState": "AUTHENTICATED"}

        ws_url = str((st.get("cdp") or {}).get("workspaceWsUrl") or "")
        if not ws_url:
            return {"success": False, "account": st["account"], "error": "CDP_UNAVAILABLE", **st}

        PROOF_DIR.mkdir(parents=True, exist_ok=True)
        qr_file = PROOF_DIR / f"zalo_web_qr_{st['account']}.png"
        try:
            sess = _WebCDPSession(ws_url, timeout=8.0)
            try:
                b64_img = ""
                t_qr = time.monotonic()
                while (time.monotonic() - t_qr) < 6.0:
                    cand = sess.eval_js(
                        """(() => {
                            const dismissRe = /^(đã hiểu|đóng|ok|got it)$/i;
                            const dismissBtns = Array.from(document.querySelectorAll('a, button, span, div')).filter(el => {
                                const txt = (el.innerText || '').trim();
                                if (!dismissRe.test(txt)) return false;
                                return !Array.from(el.children).some(ch => dismissRe.test((ch.innerText || '').trim()));
                            });
                            for (const b of dismissBtns) {
                                try { b.click(); } catch (_e) {}
                            }
                            const expEl = document.querySelector('.qrcode-expired, .expired');
                            const expVisible = Boolean(expEl && (expEl.offsetParent !== null || expEl.getBoundingClientRect().height > 0));
                            const bodyTxt = (document.body && document.body.innerText) || '';
                            const isExpired = expVisible || /mã\\s*qr\\s*(đã\\s*)?hết\\s*hạn/i.test(bodyTxt);
                            if (isExpired) {
                                const state = (window.__omniQrRefreshState = window.__omniQrRefreshState || { clickedAt: 0, reloadedAt: 0 });
                                const now = Date.now();
                                const retryRe = /^(lấy mã mới|tải lại mã mới|thử lại|reload|refresh)$/i;
                                const scopedBtn = document.querySelector('.qrcode-expired a, .qrcode-expired button, .expired a, .expired button');
                                const leafBtn = scopedBtn || Array.from(document.querySelectorAll('a, button, div, span')).find(el => {
                                    const txt = (el.innerText || '').trim();
                                    if (!retryRe.test(txt)) return false;
                                    return !Array.from(el.children).some(ch => retryRe.test((ch.innerText || '').trim()));
                                });
                                if (now - state.clickedAt > 2500) {
                                    if (leafBtn) {
                                        try { leafBtn.click(); } catch (_e) {}
                                    }
                                    state.clickedAt = now;
                                    return '';
                                }
                                if (now - state.clickedAt > 2000 && now - state.reloadedAt > 5000) {
                                    state.reloadedAt = now;
                                    try { location.reload(); } catch (_e) {}
                                    return '';
                                }
                                return '';
                            }
                            const imgs = Array.from(document.querySelectorAll('.qrcode img, .za-qr img, img[src^="data:image/"]'));
                            for (const img of imgs) {
                                const w = img.naturalWidth || img.width || 0;
                                const h = img.naturalHeight || img.height || 0;
                                if (w >= 140 && h >= 140 && img.src && img.src.includes('base64,')) {
                                    window.__omniQrRefreshState = null;
                                    return img.src.split('base64,')[1];
                                }
                            }
                            const cvs = Array.from(document.querySelectorAll('canvas'));
                            for (const cv of cvs) {
                                if ((cv.width || 0) >= 140 && (cv.height || 0) >= 140 && typeof cv.toDataURL === 'function') {
                                    const d = cv.toDataURL('image/png');
                                    if (d.includes('base64,')) {
                                        window.__omniQrRefreshState = null;
                                        return d.split('base64,')[1];
                                    }
                                }
                            }
                            const svgs = Array.from(document.querySelectorAll('.qrcode svg, .za-qr svg, .qr-container svg'));
                            for (const svg of svgs) {
                                const rect = svg.getBoundingClientRect();
                                if (rect.width >= 140 && rect.height >= 140) {
                                    window.__omniQrRefreshState = null;
                                    const box = (svg.closest('.qr-container, .qrcode') || svg).getBoundingClientRect();
                                    return {
                                        svgReady: true,
                                        clip: {
                                            x: Math.max(0, Math.floor(box.left - 16)),
                                            y: Math.max(0, Math.floor(box.top - 16)),
                                            width: Math.ceil(box.width + 32),
                                            height: Math.ceil(box.height + 32),
                                            scale: 2,
                                        },
                                    };
                                }
                            }
                            return '';
                        })()"""
                    )
                    if isinstance(cand, dict) and cand.get("svgReady"):
                        shot_params: dict[str, Any] = {"format": "png"}
                        if isinstance(cand.get("clip"), dict):
                            shot_params["clip"] = cand["clip"]
                        shot = sess.call("Page.captureScreenshot", shot_params)
                        b64_img = str((shot.get("result") or {}).get("data") or "")
                        if b64_img:
                            break
                    elif isinstance(cand, str) and cand:
                        b64_img = cand
                        break
                    time.sleep(0.2)
                if not b64_img:
                    shot = sess.call("Page.captureScreenshot", {"format": "png"})
                    b64_img = str(shot.get("result", {}).get("data") or "")
                if b64_img:
                    qr_file.write_bytes(base64.b64decode(b64_img))
                    return {
                        "success": True,
                        "account": st["account"],
                        "loginState": "QR_LOGIN_REQUIRED",
                        "qrBase64": b64_img,
                        "qrImagePath": str(qr_file),
                    }
            finally:
                sess.close()
        except _RUNTIME_ERRORS as exc:
            return {"success": False, "account": st["account"], "error": f"QR_EXPORT_ERROR: {exc}", **st}

        return {"success": False, "account": st["account"], "error": "QR_NOT_FOUND", **st}

    @classmethod
    def refresh_directory_cache(
        cls,
        account: str = "default",
        ws_url: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Hydrates per-account Group & Friend directory from chat.zalo.me React-Redux store over CDP."""
        bucket = cls._acct_bucket(account)
        now = time.monotonic()
        if (
            not force
            and (bucket["groups"] or bucket["friends"])
            and (now - float(bucket["cache_ts"])) < cls._DIR_CACHE_TTL
        ):
            return {
                "account": account,
                "ownId": bucket["own_id"],
                "groups": list(bucket["groups"].values()),
                "friends": list(bucket["friends"].values()),
            }

        if not ws_url:
            profile = cls.get_registry().resolve_profile(account)
            cdp = cls.probe_cdp(int(profile["cdp_port"]))
            ws_url = str(cdp.get("workspaceWsUrl") or "")
        if not ws_url:
            return {
                "account": account,
                "ownId": bucket["own_id"],
                "groups": list(bucket["groups"].values()),
                "friends": list(bucket["friends"].values()),
            }

        try:
            sess = _WebCDPSession(ws_url, timeout=6.0)
        except _RUNTIME_ERRORS:
            return {
                "account": account,
                "ownId": bucket["own_id"],
                "groups": list(bucket["groups"].values()),
                "friends": list(bucket["friends"].values()),
            }

        try:
            data = sess.eval_js(
                """(() => {
                    const getFiber = (el) => {
                        if (!el) return null;
                        const k = Object.keys(el).find(x => x.startsWith('__reactFiber') || x.startsWith('__reactInternalInstance'));
                        return k ? el[k] : null;
                    };
                    let f = getFiber(document.querySelector('.msg-item, .conv-item') || document.querySelector('#richInput'));
                    let connectFiber = null;
                    let clc = null;
                    let store = null;
                    while (f) {
                        const p = f.memoizedProps || {};
                        if (p.convlistController && !clc) clc = p.convlistController;
                        if (p.value && p.value.store && typeof p.value.store.getState === 'function') store = p.value.store;
                        if (typeof f.type === 'function' && f.type.toString().includes('reactReduxForwardedRef') && !connectFiber) {
                            connectFiber = f;
                        }
                        f = f.return;
                    }
                    if (!store || !clc) return null;

                    const pm = clc.previewManager;
                    if (pm && !window.__omnichatPreviewHooked && typeof pm.onReceiveNewMessage === 'function') {
                        window.__omnichatPreviewHooked = true;
                        window.__omnichatEventQueue = window.__omnichatEventQueue || [];
                        const origRecv = pm.onReceiveNewMessage.bind(pm);
                        pm.onReceiveNewMessage = function(...args) {
                            try {
                                const msg = args[0];
                                if (msg && typeof msg === 'object') {
                                    window.__omnichatEventQueue.push({
                                        msgId: String(msg.msgId || ''),
                                        cliMsgId: String(msg.cliMsgId || ''),
                                        convId: String(msg.convId || msg.toUid || msg.fromUid || ''),
                                        dName: String(msg.dName || ''),
                                        content: typeof msg.message === 'string' ? msg.message : String(msg.computedMessage || ''),
                                        timestamp: Number(msg.messageTime || msg.sendDttm || Date.now()),
                                        fromUid: String(msg.fromUid || ''),
                                        toUid: String(msg.toUid || ''),
                                        isGroup: Boolean(msg.isGroup)
                                    });
                                    if (window.__omnichatEventQueue.length > 200) window.__omnichatEventQueue.shift();
                                }
                            } catch {}
                            return origRecv(...args);
                        };
                    }
                    const queuedEvents = Array.isArray(window.__omnichatEventQueue) ? window.__omnichatEventQueue.splice(0, 100) : [];

                    let selectorFn = null;
                    if (connectFiber) {
                        let h = connectFiber.memoizedState;
                        while (h) {
                            const ms = h.memoizedState;
                            const val = Array.isArray(ms) ? ms[0] : ms;
                            if (typeof val === 'function') { selectorFn = val; break; }
                            h = h.next;
                        }
                    }

                    const state = store.getState() || {};
                    const ownId = (state.user && state.user.userId) ? String(state.user.userId) : '';
                    const baseProps = connectFiber ? (connectFiber.memoizedProps || {}) : {};
                    const cdm = clc.convDataManager;
                    const allConvs = (cdm && typeof cdm.getAllConvSync === 'function') ? (cdm.getAllConvSync() || {}) : {};
                    const convArr = Array.isArray(allConvs) ? allConvs : Object.values(allConvs);

                    const groups = [];
                    const friends = [];
                    if (selectorFn) {
                        for (const c of convArr) {
                            if (!c || !c.userId) continue;
                            try {
                                const out = selectorFn(state, { ...baseProps, id: c.userId, conversation: c });
                                if (out && out.displayName) {
                                    const rawId = String(c.userId);
                                    const isGrp = Boolean(out.isGroup || rawId.startsWith('g'));
                                    const cleanId = rawId.replace(/^g/, '');
                                    const dName = String(out.displayName).trim();
                                    if (isGrp) {
                                        groups.push({
                                            id: cleanId,
                                            convId: rawId.startsWith('g') ? rawId : ('g' + cleanId),
                                            name: dName,
                                            totalMember: Number(out.totalMember || 0),
                                            type: 1
                                        });
                                    } else {
                                        friends.push({
                                            id: cleanId,
                                            convId: cleanId,
                                            displayName: dName,
                                            zaloName: dName,
                                            name: dName,
                                            type: 0
                                        });
                                    }
                                }
                            } catch {}
                        }
                    }
                    return { ownId, groups, friends, queuedEvents };
                })()"""
            )
            if isinstance(data, dict):
                for ev in data.get("queuedEvents") or []:
                    if isinstance(ev, dict):
                        cls.record_event(account, "message", ev)
                cls.seed_account_directory(
                    account=account,
                    own_id=str(data.get("ownId") or ""),
                    groups=data.get("groups") or [],
                    friends=data.get("friends") or [],
                )
        except _RUNTIME_ERRORS:
            pass
        finally:
            sess.close()

        return {
            "account": account,
            "ownId": bucket["own_id"],
            "groups": list(bucket["groups"].values()),
            "friends": list(bucket["friends"].values()),
        }

    @staticmethod
    def _parse_thread_type_hint(value: Any) -> int | None:
        if value is None:
            return None
        s = str(value).strip().lower()
        if s in ("group", "1"):
            return 1
        if s in ("user", "dm", "direct", "self", "0"):
            return 0
        return None

    @classmethod
    def resolve_target_from_directory(
        cls,
        target: str,
        account: str = "default",
        ws_url: str = "",
        expected_thread_type: Any = None,
        expected_target_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolves a target display name or ID against the account's isolated directory cache."""
        exp_type = cls._parse_thread_type_hint(expected_thread_type)
        exp_tid_raw = str(expected_target_id or "").strip()
        exp_tid_num = exp_tid_raw[1:] if exp_tid_raw.startswith("g") and exp_tid_raw[1:].isdigit() else exp_tid_raw

        if is_self_cloud_target(target):
            if exp_type is not None and exp_type != 0:
                return {
                    "convId": None,
                    "resolvedName": None,
                    "error": "RECIPIENT_LOCK_MISMATCH",
                    "statusCode": 409,
                    "message": f"Self-cloud target is user (0), expected {expected_thread_type!r}",
                }
            return {"convId": DEFAULT_SELF_CLOUD_ID, "resolvedName": SELF_CLOUD_CANONICAL, "type": 0}

        cls.refresh_directory_cache(account=account, ws_url=ws_url, force=False)
        bucket = cls._acct_bucket(account)

        clean_t = str(target or "").strip()
        resolved_rec: dict[str, Any] | None = None

        if clean_t.startswith("g") and clean_t[1:] in bucket["groups"]:
            g = bucket["groups"][clean_t[1:]]
            cid = str(g.get("convId") or clean_t)
            if not cid.startswith("g"):
                cid = f"g{cid}"
            resolved_rec = {"convId": cid, "resolvedName": g.get("name"), "type": 1}
        elif clean_t in bucket["groups"] and (exp_type == 1 or clean_t not in bucket["friends"]):
            g = bucket["groups"][clean_t]
            cid = str(g.get("convId") or f"g{clean_t}")
            if not cid.startswith("g"):
                cid = f"g{cid}"
            resolved_rec = {"convId": cid, "resolvedName": g.get("name"), "type": 1}
        elif clean_t in bucket["friends"] and (exp_type == 0 or clean_t not in bucket["groups"]):
            f = bucket["friends"][clean_t]
            resolved_rec = {"convId": clean_t, "resolvedName": f.get("displayName") or f.get("name"), "type": 0}
        else:
            norm = _strip_accents_lower(clean_t)
            if norm in bucket["conv_name_map"]:
                cid = bucket["conv_name_map"][norm]
                is_grp = cid.startswith("g")
                rec = bucket["groups"].get(cid[1:]) if is_grp else bucket["friends"].get(cid)
                r_name = (rec.get("name") or rec.get("displayName")) if isinstance(rec, dict) else clean_t
                resolved_rec = {"convId": cid, "resolvedName": r_name, "type": 1 if is_grp else 0}
            else:
                for nm, cid in bucket["conv_name_map"].items():
                    if len(norm) >= 4 and (nm.startswith(norm) or norm in nm):
                        is_grp = cid.startswith("g")
                        rec = bucket["groups"].get(cid[1:]) if is_grp else bucket["friends"].get(cid)
                        r_name = (rec.get("name") or rec.get("displayName")) if isinstance(rec, dict) else clean_t
                        resolved_rec = {"convId": cid, "resolvedName": r_name, "type": 1 if is_grp else 0}
                        break

        if not resolved_rec:
            return {"convId": None, "resolvedName": None, "error": "NOT_FOUND"}

        cid = str(resolved_rec["convId"])
        r_type = int(resolved_rec["type"])
        if r_type == 1 and not cid.startswith("g"):
            cid = f"g{cid}"
            resolved_rec["convId"] = cid

        if exp_type is not None and r_type != exp_type:
            return {
                "convId": None,
                "resolvedName": resolved_rec.get("resolvedName"),
                "error": "RECIPIENT_LOCK_MISMATCH",
                "statusCode": 409,
                "message": f"Expected thread type {exp_type}, resolved {r_type} for {target!r}",
            }

        if exp_tid_num:
            resolved_num = cid[1:] if cid.startswith("g") else cid
            if resolved_num != exp_tid_num:
                return {
                    "convId": None,
                    "resolvedName": resolved_rec.get("resolvedName"),
                    "error": "RECIPIENT_LOCK_MISMATCH",
                    "statusCode": 409,
                    "message": f"Resolved targetId={resolved_num} mismatches expectedTargetId={exp_tid_num}",
                }

        return resolved_rec

    @classmethod
    def _send_via_cdp(
        cls,
        ws_url: str,
        target: str,
        message: str,
        files: list[str] | None,
        expected_candidates: list[str],
        nav_query: str,
        resolved_conv_id: str | None = None,
        account: str = "default",
        expected_thread_type: int | None = None,
        resolved_name: str = "",
        mentions: list[dict[str, Any]] | None = None,
    ) -> tuple[int, dict[str, Any]] | None:
        """
        100% Zero-DOM-Focus In-Memory JavaScript Service RPC over Headless Chromium CDP.
        Invokes Zalo's internal V8 `chatController.chatboxController._sendMessage` and
        `_uploadFileFromPaths` / CDP `DOM.setFileInputFiles` directly in background memory:
        - NEVER calls `convlistController.selectConversation()` or switches active pane!
        - NEVER calls `inp.focus()`, `sendBtn.click()`, or `Input.dispatchKeyEvent`!
        - Enforces GW-RECIPIENT-LOCK-01 in memory before dispatch.
        """
        _ = expected_candidates
        valid_files: list[str] = []
        file_payloads: list[dict[str, Any]] = []
        if files:
            max_upload_bytes = 25 * 1024 * 1024
            for raw_f in files:
                fpath = Path(raw_f)
                if not fpath.is_file():
                    continue
                resolved_f = fpath.resolve()
                fsize = resolved_f.stat().st_size
                if fsize > max_upload_bytes:
                    return 400, {
                        "success": False,
                        "account": account,
                        "error": "FILE_TOO_LARGE",
                        "message": f"File '{resolved_f.name}' ({fsize} bytes) exceeds 25 MB limit.",
                    }
                mime = mimetypes.guess_type(resolved_f.name)[0] or "application/octet-stream"
                file_payloads.append(
                    {
                        "name": resolved_f.name,
                        "mime": mime,
                        "size": fsize,
                        "b64": base64.b64encode(resolved_f.read_bytes()).decode("ascii"),
                    }
                )
                valid_files.append(str(resolved_f))
            if not valid_files:
                return 400, {
                    "success": False,
                    "account": account,
                    "error": "FILE_NOT_FOUND",
                    "message": f"No valid existing attachment files in {files!r}",
                }

        conv_id = str(resolved_conv_id or "").strip()
        if not conv_id and is_self_cloud_target(target):
            conv_id = DEFAULT_SELF_CLOUD_ID

        if not conv_id:
            return 404, {
                "success": False,
                "account": account,
                "error": "TARGET_NOT_FOUND",
                "message": f"[GW-RECIPIENT-LOCK-01] Could not resolve conversation ID in memory for target={target!r} on account={account!r}.",
            }

        if expected_thread_type == 1 and not conv_id.startswith("g"):
            return 409, {
                "success": False,
                "account": account,
                "error": "RECIPIENT_LOCK_MISMATCH",
                "message": f"[GW-RECIPIENT-LOCK-01] Group target {conv_id!r} missing mandatory 'g' prefix.",
            }

        try:
            sess = _WebCDPSession(ws_url, timeout=35.0 if valid_files else 8.0)
        except _RUNTIME_ERRORS:
            return None

        try:
            conv_json = json.dumps(conv_id)
            msg_json = json.dumps(message or "")
            files_json = json.dumps(file_payloads)
            mentions_list = list(mentions or [])
            mentions_json = json.dumps(mentions_list)
            nav_fallback_json = json.dumps(nav_query or target)
            is_group_expected_js = "true" if (expected_thread_type == 1 or conv_id.startswith("g")) else "false"
            is_self_cloud_js = (
                "true"
                if is_self_cloud_target(target) or conv_id.lower() in SELF_CLOUD_IDENTIFIERS
                else "false"
            )

            rpc_res = sess.eval_js(
                f"""(async () => {{
                    const rawConvId = {conv_json};
                    const textMsg = {msg_json};
                    const filePayloads = {files_json};
                    const mentionList = {mentions_json};
                    const _navFallback = {nav_fallback_json};
                    const isGroupExpected = {is_group_expected_js};
                    const isSelfCloud = {is_self_cloud_js};

                    if (isGroupExpected && !rawConvId.startsWith('g')) {{
                        return {{ ok: false, error: 'GROUP_PREFIX_REQUIRED' }};
                    }}

                    const getFiber = (el) => {{
                        if (!el) return null;
                        const k = Object.keys(el).find(x => x.startsWith('__reactFiber') || x.startsWith('__reactInternalInstance'));
                        return k ? el[k] : null;
                    }};

                    let chatbox = null;
                    let clc = null;
                    let store = null;
                    for (const el of document.querySelectorAll('*')) {{
                        let f = getFiber(el);
                        while (f && (!chatbox || !clc || !store)) {{
                            for (const obj of [f.memoizedProps, f.stateNode]) {{
                                if (!obj || typeof obj !== 'object') continue;
                                if (!chatbox && obj.chatController && obj.chatController.chatboxController) {{
                                    chatbox = obj.chatController.chatboxController;
                                }} else if (!chatbox && obj.chatController && typeof obj.chatController._sendMessage === 'function') {{
                                    chatbox = obj.chatController;
                                }}
                                if (!clc && (obj.convlistController || obj.convListController)) {{
                                    clc = obj.convlistController || obj.convListController;
                                }}
                                if (!store && obj.value && obj.value.store && typeof obj.value.store.getState === 'function') {{
                                    store = obj.value.store;
                                }}
                            }}
                            f = f.return;
                        }}
                        if (chatbox && clc && store) break;
                    }}

                    if (!chatbox || typeof chatbox._sendMessage !== 'function') {{
                        return {{ ok: false, error: 'CHATBOX_CONTROLLER_MISSING' }};
                    }}

                    const pm = clc && clc.previewManager;
                    const convKey = rawConvId;
                    let resolvedTitle = '';
                    let foundInMem = false;

                    if (clc && clc.convDataManager && typeof clc.convDataManager.getConvDataById === 'function') {{
                        try {{
                            const cd = clc.convDataManager.getConvDataById(convKey);
                            if (cd && typeof cd === 'object') {{
                                const nm = cd.name || cd.displayName || cd.zaloName || cd.dName || '';
                                if (nm) {{
                                    resolvedTitle = String(nm);
                                    foundInMem = true;
                                }}
                            }}
                        }} catch (_e) {{}}
                    }}

                    if (pm && typeof pm.getPreviewByIDSync === 'function') {{
                        const pHit = pm.getPreviewByIDSync(convKey);
                        if (pHit) {{
                            foundInMem = true;
                            if (!resolvedTitle) {{
                                resolvedTitle = String(pHit.name || pHit.title || pHit.displayName || (!pHit.isSelf ? pHit.dName : '') || '');
                            }}
                        }}
                    }}

                    if (isSelfCloud) {{
                        resolvedTitle = 'My Documents';
                        foundInMem = true;
                    }}

                    if (!foundInMem && !isSelfCloud) {{
                        return {{ ok: false, error: 'TARGET_NOT_IN_MEMORY', convKey }};
                    }}

                    if (!window.__omnichatFocusFirewallInstalled) {{
                        window.__omnichatFocusFirewallInstalled = true;
                        const origElemFocus = HTMLElement.prototype.focus;
                        if (typeof origElemFocus === 'function') {{
                            HTMLElement.prototype.focus = function() {{ return; }};
                        }}
                    }}

                    const patchFocusMethod = (holder, prop, blockedReturnVal) => {{
                        if (!holder || typeof holder[prop] !== 'function') return;
                        if (holder[prop].__omnichatWrapped) return;
                        const wrapped = function() {{ return blockedReturnVal; }};
                        wrapped.__omnichatWrapped = true;
                        try {{ holder[prop] = wrapped; }} catch (_e) {{}}
                    }};

                    const chatProto = Object.getPrototypeOf(chatbox);
                    for (const tgt of [chatbox, chatProto]) {{
                        patchFocusMethod(tgt, '_focus', undefined);
                        patchFocusMethod(tgt, '_shouldFocusAfterShowLocalMessage', false);
                        patchFocusMethod(tgt, '_shouldFocusUploadDragFile', false);
                    }}

                    const targetConvObj = {{ userId: convKey }};
                    const uploadedFiles = [];
                    if (Array.isArray(filePayloads) && filePayloads.length > 0) {{
                        if (typeof chatbox._uploadDragFile !== 'function') {{
                            return {{
                                ok: false,
                                error: 'FILE_UPLOAD_UNSUPPORTED',
                                detail: 'chatbox._uploadDragFile is not available on Zalo Web chatboxController.'
                            }};
                        }}
                        const convInfo = (
                            typeof chatbox._getConversationInfo === 'function'
                                ? chatbox._getConversationInfo(convKey)
                                : null
                        ) || {{ userId: convKey, isGroup: isGroupExpected }};
                        for (const fp of filePayloads) {{
                            try {{
                                const bin = atob(fp.b64);
                                const bytes = new Uint8Array(bin.length);
                                for (let idx = 0; idx < bin.length; idx++) {{
                                    bytes[idx] = bin.charCodeAt(idx);
                                }}
                                const fileObj = new File([bytes], fp.name, {{
                                    type: fp.mime || 'application/octet-stream',
                                    lastModified: Date.now()
                                }});
                                const uploadRes = await new Promise((resolve, reject) => {{
                                    const timer = setTimeout(() => {{
                                        reject(new Error('UPLOAD_TIMEOUT_25S'));
                                    }}, 25000);
                                    const p = chatbox._uploadDragFile(
                                        fileObj,
                                        {{
                                            isPasted: false,
                                            targetConv: convInfo,
                                            isUploaded: true,
                                            onSuccess: (res) => {{
                                                clearTimeout(timer);
                                                resolve(res || {{ ok: true }});
                                            }},
                                            onError: (err) => {{
                                                clearTimeout(timer);
                                                reject(new Error(typeof err === 'string' ? err : JSON.stringify(err || 'UPLOAD_ERROR')));
                                            }}
                                        }},
                                        convKey
                                    );
                                    if (p && typeof p.catch === 'function') {{
                                        p.catch((err) => {{
                                            clearTimeout(timer);
                                            reject(err);
                                        }});
                                    }}
                                }});
                                await new Promise((r) => setTimeout(r, 250));
                                uploadedFiles.push({{
                                    name: fp.name,
                                    size: fp.size,
                                    ok: true,
                                    msgId: String((uploadRes && (uploadRes.msgId || (uploadRes.response && uploadRes.response.msgId))) || '')
                                }});
                            }} catch (uploadErr) {{
                                return {{
                                    ok: false,
                                    error: 'FILE_UPLOAD_FAILED',
                                    detail: String(uploadErr && uploadErr.message ? uploadErr.message : uploadErr),
                                    uploadedFiles
                                }};
                            }}
                        }}
                    }}

                    let msgId = '';
                    let cliMsgId = '';
                    const sendStartMs = Date.now();
                    if (textMsg) {{
                        let msgType = 1;
                        if (typeof chatbox._splitMessages === 'function') {{
                            const probe = chatbox._splitMessages([], [{{ title: 'x' }}]);
                            const hit = Array.isArray(probe) ? probe.find(it => it && typeof it.msgType === 'number' && it.msgType > 0) : null;
                            if (hit) msgType = hit.msgType;
                        }}
                        const sendAck = await chatbox._sendMessage(
                            targetConvObj,
                            msgType,
                            textMsg,
                            false,
                            mentionList,
                            false,
                            false,
                            null,
                            false,
                            false,
                            false
                        );
                        const ackObj = (sendAck && sendAck.response) ? sendAck.response : (sendAck || {{}});
                        const cliObj = (sendAck && sendAck.clientMsgObject) ? sendAck.clientMsgObject : {{}};
                        msgId = String(ackObj.msgId || cliObj.msgId || '');
                        cliMsgId = String(cliObj.clientId || ackObj.cliMsgId || '');
                    }}

                    for (let poll = 0; poll < 8 && (!msgId || msgId.startsWith('zrpc_') || !cliMsgId); poll++) {{
                        if (poll > 0) {{
                            await new Promise(resolve => setTimeout(resolve, 150));
                        }}
                        if (pm && typeof pm.getPreviewByIDSync === 'function') {{
                            const latestP = pm.getPreviewByIDSync(convKey);
                            if (latestP) {{
                                const pMid = String(latestP.msgId || '');
                                const pCli = String(latestP.cliMsgId || '');
                                const pTs = Number(latestP.messageTime || 0);
                                if (pMid && !pMid.startsWith('zrpc_') && (pTs === 0 || pTs >= sendStartMs - 5000)) {{
                                    msgId = pMid;
                                }}
                                if (!cliMsgId && pCli) {{
                                    cliMsgId = pCli;
                                }}
                            }}
                        }}
                    }}

                    return {{
                        ok: true,
                        convKey,
                        resolvedTitle,
                        foundInMem,
                        msgId,
                        cliMsgId,
                        uploadedFiles,
                        filesSentCount: uploadedFiles.length
                    }};
                }})()"""
            )
            if isinstance(rpc_res, dict) and rpc_res.get("ok"):
                uploaded_list = rpc_res.get("uploadedFiles") if isinstance(rpc_res.get("uploadedFiles"), list) else []
                if valid_files and len(uploaded_list) != len(valid_files):
                    return 500, {
                        "success": False,
                        "account": account,
                        "engine": "zalo_web_sidecar",
                        "error": "FILE_UPLOAD_INCOMPLETE",
                        "message": f"Expected {len(valid_files)} uploaded file(s), got {len(uploaded_list)}.",
                        "uploadedFiles": uploaded_list,
                    }
                ack_msg_id = str(rpc_res.get("msgId") or "").strip()
                if message and (not ack_msg_id or ack_msg_id.startswith(("zrpc_", "zweb_"))):
                    return 502, {
                        "success": False,
                        "account": account,
                        "engine": "zalo_web_sidecar",
                        "error": "UNVERIFIED_SEND_ACK",
                        "convId": rpc_res.get("convKey"),
                        "resolvedTitle": rpc_res.get("resolvedTitle") or resolved_name,
                        "msgId": ack_msg_id,
                    }
                return 200, {
                    "success": True,
                    "account": account,
                    "engine": "zalo_web_sidecar",
                    "result": {
                        "convId": rpc_res.get("convKey"),
                        "resolvedTitle": rpc_res.get("resolvedTitle") or resolved_name,
                        "msgId": ack_msg_id,
                        "cliMsgId": rpc_res.get("cliMsgId") or "",
                        "mentionsCount": len(mentions_list),
                        "uploadedFiles": uploaded_list,
                        "filesSentCount": len(uploaded_list),
                    },
                }
            err_code = str((rpc_res or {}).get("error") or "CDP_SEND_FAILED")
            err_detail = str((rpc_res or {}).get("detail") or "")
            return 500, {"success": False, "account": account, "error": err_code, "detail": err_detail}
        finally:
            sess.close()

    @classmethod
    def send_via_web(cls, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Validates egress + recipient lock and dispatches message/files on the requested account."""
        raw_acct = str(payload.get("account") or payload.get("account_id") or "default")
        try:
            account = cls.get_registry().validate_account_id(raw_acct)
        except ValueError as exc:
            return 400, {"success": False, "error": "INVALID_ACCOUNT_ID", "message": str(exc)}

        target = str(payload.get("target") or "").strip()
        message = str(payload.get("message") or "")
        files = payload.get("files") if isinstance(payload.get("files"), list) else None
        is_test = bool(payload.get("isTest") or payload.get("is_test"))
        allow_localhost = bool(payload.get("allowLocalhost") or payload.get("allow_localhost"))
        authorized = bool(payload.get("authorized") or payload.get("authorizedEgress") or payload.get("authorized_egress"))

        ok, http_code, err_code, detail = validate_web_egress(
            target=target,
            message=message,
            is_test=is_test,
            allow_localhost=allow_localhost,
            authorized=authorized,
        )
        if not ok:
            return http_code, {"success": False, "account": account, "error": err_code, "message": detail}

        if files:
            valid_files = [str(Path(f).resolve()) for f in files if Path(f).is_file()]
            if not valid_files:
                return 400, {
                    "success": False,
                    "account": account,
                    "error": "FILE_NOT_FOUND",
                    "message": f"No valid existing attachment files in {files!r}",
                }

        auth = cls.detect_auth_state(account=account, auto_spawn=True)
        if not auth.get("authenticated"):
            return 401, {
                "success": False,
                "account": account,
                "error": "UNAUTHENTICATED",
                "message": f"Headless Browser Zalo account '{account}' requires 1-time QR login.",
                "status": auth,
            }

        ws_url = str((auth.get("cdp") or {}).get("workspaceWsUrl") or "")
        exp_type = cls._parse_thread_type_hint(
            payload.get("expectedThreadType") or payload.get("expected_thread_type") or payload.get("type")
        )
        resolved = cls.resolve_target_from_directory(
            target=target,
            account=account,
            ws_url=ws_url,
            expected_thread_type=exp_type,
            expected_target_id=payload.get("expectedTargetId") or payload.get("expected_target_id"),
        )
        if resolved.get("error") == "RECIPIENT_LOCK_MISMATCH":
            return int(resolved.get("statusCode") or 409), {
                "success": False,
                "account": account,
                "error": "RECIPIENT_LOCK_MISMATCH",
                "message": resolved.get("message") or f"[GW-RECIPIENT-LOCK-01] Target lock mismatch for '{target}'.",
            }
        conv_id = resolved.get("convId")
        if not conv_id:
            return 404, {
                "success": False,
                "account": account,
                "error": "TARGET_NOT_FOUND",
                "message": f"[GW-RECIPIENT-LOCK-01] Target '{target}' not found in account '{account}' directory.",
            }

        resolved_type = exp_type if exp_type is not None else resolved.get("type")
        if resolved_type == 1 and not str(conv_id).startswith("g"):
            return 409, {
                "success": False,
                "account": account,
                "error": "RECIPIENT_LOCK_MISMATCH",
                "message": f"[GW-RECIPIENT-LOCK-01] Group convId {conv_id!r} missing mandatory 'g' prefix.",
            }

        exp_dname = str(payload.get("expectedDisplayName") or payload.get("expected_display_name") or "")
        resolved_name = str(resolved.get("resolvedName") or "")
        if exp_dname and resolved_name and not verify_header_match([exp_dname], resolved_name):
            return 409, {
                "success": False,
                "account": account,
                "error": "RECIPIENT_LOCK_MISMATCH",
                "message": f"[GW-RECIPIENT-LOCK-01] Display name {resolved_name!r} mismatches expected {exp_dname!r}.",
            }

        candidates = [c for c in (target, exp_dname, resolved_name) if c]
        is_group = resolved_type == 1 or str(conv_id).startswith("g")
        bucket = cls._acct_bucket(account)
        dir_friends = list((bucket.get("friends") or {}).values())
        stakeholders_hint = payload.get("stakeholders") if isinstance(payload.get("stakeholders"), dict) else None
        allow_untagged_waiting = bool(
            payload.get("allowUntaggedWaiting") or payload.get("allow_untagged_waiting")
        )
        auto_tag_waiting = bool(
            payload.get("autoTagWaiting") or payload.get("auto_tag_waiting")
        )
        if is_group and message and not is_test and not allow_untagged_waiting:
            try:
                audit_waiting_mentions = None  # Optional external mention-audit hook

                wm_report = None if audit_waiting_mentions is None else audit_waiting_mentions(
                    message,
                    is_group=True,
                    known_members=stakeholders_hint,
                    directory_friends=dir_friends,
                )
                if wm_report is not None and not wm_report.is_clean:
                    if auto_tag_waiting:
                        message = wm_report.suggested_text
                    else:
                        return 400, {
                            "success": False,
                            "account": account,
                            "error": "WAITING_MENTION_REQUIRED",
                            "gate": "OMNI-GATE-MENTION-01",
                            "message": "; ".join(wm_report.violations),
                            "missing_mentions": wm_report.missing_mentions,
                            "suggested_text": wm_report.suggested_text,
                            "waiting_mentions_audit": wm_report.to_dict(),
                        }
            except _RUNTIME_ERRORS as _wm_exc:
                _ = _wm_exc

        mentions = _normalize_mentions(payload.get("mentions"), message, is_group=is_group)
        if is_group and message and "@" in message:
            try:
                build_zalo_mentions = None  # Optional external mention-builder hook

                auto_mentions = [] if build_zalo_mentions is None else _normalize_mentions(
                    build_zalo_mentions(
                        message,
                        is_group=True,
                        stakeholders=stakeholders_hint,
                        directory_friends=dir_friends,
                    ),
                    message,
                    is_group=True,
                )
                if auto_mentions:
                    existing_uids = {str(m.get("uid") or "") for m in mentions}
                    existing_spans = [(int(m.get("pos", 0)), int(m.get("pos", 0)) + int(m.get("len", 0))) for m in mentions]
                    for am in auto_mentions:
                        am_uid = str(am.get("uid") or "")
                        am_pos = int(am.get("pos", 0))
                        am_end = am_pos + int(am.get("len", 0))
                        if am_uid in existing_uids:
                            continue
                        if any(s <= am_pos < e or s < am_end <= e for s, e in existing_spans):
                            continue
                        mentions.append(am)
                        existing_uids.add(am_uid)
                        existing_spans.append((am_pos, am_end))
                    mentions.sort(key=lambda item: int(item.get("pos", 0)))
            except _RUNTIME_ERRORS as _bm_exc:
                _ = _bm_exc

        cdp_out = cls._send_via_cdp(
            ws_url=ws_url,
            target=target,
            message=message,
            files=files,
            expected_candidates=candidates,
            nav_query=exp_dname or target,
            resolved_conv_id=str(conv_id),
            account=account,
            expected_thread_type=resolved_type,
            resolved_name=resolved_name,
            mentions=mentions,
        )
        if cdp_out is None:
            return 502, {"success": False, "account": account, "error": "CDP_CONNECTION_FAILED"}
        return cdp_out

    @classmethod
    def _read_history_via_cdp(
        cls,
        ws_url: str,
        account: str = "default",
        is_multi: bool = False,
        thread_id: str = "all",
        count: int = 30,
        unread_only: bool = False,
        thread_type: int | None = None,
    ) -> list[dict[str, Any]] | None:
        """
        Zero-UI-touch decrypted history extraction from https://chat.zalo.me over CDP:
        - Multi-thread ('all'): reads `convlistController.previewManager.getAllPreviewsSync()`
          enriched with `unreadDataManager.getUnreadByConvIdSync()` and directory display names.
        - Single-thread: reads decrypted message history via Zalo Web's in-memory message loader
          (`getMessageForMarkUnreads`, zero tab switch, zero read-state mutation), with
          `previewManager.getPreviewByIDSync()` and active DOM React fiber fallbacks.
        """
        cls.refresh_directory_cache(account=account, ws_url=ws_url, force=False)
        bucket = cls._acct_bucket(account)
        own_id = str(bucket.get("own_id") or "")

        try:
            sess = _WebCDPSession(ws_url, timeout=10.0)
        except _RUNTIME_ERRORS:
            return None

        try:
            if is_multi:
                rows = sess.eval_js(
                    """(() => {
                        const fmtMsg = (raw, msgType, computed) => {
                            if (typeof raw === 'string') return raw;
                            if (raw && typeof raw === 'object') {
                                const title = typeof raw.title === 'string' ? raw.title.trim() : '';
                                const href = typeof raw.href === 'string' ? raw.href.trim() : '';
                                const desc = typeof raw.description === 'string' ? raw.description.trim() : '';
                                const action = typeof raw.action === 'string' ? raw.action.trim() : '';
                                if (action === 'recommened.calltime' || (title === 'sendBubbleMessage' && typeof raw.params === 'string')) {
                                    let dur = '';
                                    try {
                                        const pr = JSON.parse(raw.params || '{}');
                                        if (pr && pr.duration !== undefined) dur = ` (${pr.duration}s)`;
                                    } catch {}
                                    return `[${desc || 'Cuộc gọi'}${dur}]`;
                                }
                                if (title && href) return title.includes(href) ? title : (title + ' (' + href + ')');
                                if (title) return title;
                                if (href) return href;
                                if (desc) return desc;
                                if (msgType === 4) return '[Sticker]';
                                if (msgType === 2) return '[Photo]';
                                if (computed && typeof computed === 'string') return computed;
                                try { return JSON.stringify(raw).slice(0, 300); } catch { return ''; }
                            }
                            return typeof computed === 'string' ? computed : '';
                        };
                        const getFiber = (el) => {
                            if (!el) return null;
                            const k = Object.keys(el).find(x => x.startsWith('__reactFiber') || x.startsWith('__reactInternalInstance'));
                            return k ? el[k] : null;
                        };
                        let f = getFiber(document.querySelector('.msg-item, .conv-item') || document.querySelector('#richInput'));
                        let clc = null;
                        while (f) {
                            const p = f.memoizedProps || {};
                            if (p.convlistController || p.convListController) {
                                clc = p.convlistController || p.convListController;
                                break;
                            }
                            f = f.return;
                        }
                        const pm = clc ? clc.previewManager : null;
                        const um = clc ? clc.unreadDataManager : null;
                        if (pm && typeof pm.getAllPreviewsSync === 'function') {
                            const raw = pm.getAllPreviewsSync() || {};
                            const arr = Array.isArray(raw) ? raw : Object.values(raw);
                            return arr
                                .filter(it => it && it.convId && (it.message || it.computedMessage))
                                .sort((a, b) => Number(b.messageTime || 0) - Number(a.messageTime || 0))
                                .slice(0, 100)
                                .map(it => {
                                    const cid = String(it.convId || '');
                                    let unreadCount = 0;
                                    try {
                                        if (um && typeof um.getUnreadByConvIdSync === 'function') {
                                            const u = um.getUnreadByConvIdSync(cid);
                                            if (u && typeof u === 'object') {
                                                unreadCount = Number(u.smsUnreadCount || 0) + Number(u.strangerUnreadCount || 0);
                                            }
                                        }
                                    } catch {}
                                    return {
                                        convId: cid,
                                        msgId: String(it.msgId || ''),
                                        cliMsgId: String(it.cliMsgId || ''),
                                        dName: String(it.dName || ''),
                                        content: fmtMsg(it.message, it.msgType, it.computedMessage),
                                        timestamp: Number(it.messageTime || Date.now()),
                                        fromUid: String(it.fromUid || ''),
                                        toUid: String(it.toUid || ''),
                                        isGroup: Boolean(it.isGroup || cid.startsWith('g')),
                                        unreadCount
                                    };
                                });
                        }
                        return null;
                    })()"""
                )
                if isinstance(rows, list) and rows:
                    out_multi: list[dict[str, Any]] = []
                    for i, r in enumerate(rows):
                        if not isinstance(r, dict):
                            continue
                        cid = str(r.get("convId") or "")
                        is_grp = bool(r.get("isGroup") or cid.startswith("g"))
                        clean_id = cid.removeprefix("g")
                        dir_rec = (
                            bucket["groups"].get(clean_id)
                            if is_grp
                            else bucket["friends"].get(clean_id)
                        )
                        resolved_nm = (
                            str(dir_rec.get("name") or dir_rec.get("displayName") or "")
                            if isinstance(dir_rec, dict)
                            else ""
                        ) or str(r.get("dName") or cid)
                        from_uid = str(r.get("fromUid") or "")
                        is_self = from_uid in ("0", own_id) if own_id else (from_uid == "0")
                        mid = str(r.get("msgId") or r.get("cliMsgId") or f"zweb_conv_{i}")
                        out_multi.append(
                            {
                                "id": mid,
                                "msgId": mid,
                                "cliMsgId": str(r.get("cliMsgId") or ""),
                                "threadId": cid,
                                "target": resolved_nm,
                                "timestamp": int(r.get("timestamp") or int(time.time() * 1000)),
                                "isSelf": is_self,
                                "unreadCount": int(r.get("unreadCount") or 0),
                                "data": {
                                    "msgId": mid,
                                    "cliMsgId": str(r.get("cliMsgId") or ""),
                                    "content": str(r.get("content") or ""),
                                    "dName": str(r.get("dName") or resolved_nm),
                                    "fromUid": from_uid,
                                    "toUid": str(r.get("toUid") or cid),
                                    "isGroup": is_grp,
                                    "unreadCount": int(r.get("unreadCount") or 0),
                                },
                            }
                        )
                    if unread_only:
                        unread_items = [item for item in out_multi if int(item.get("unreadCount") or 0) > 0]
                        if unread_items:
                            return unread_items
                    return out_multi
                return []

            # Single-thread decrypted history extraction
            dir_res = cls.resolve_target_from_directory(
                target=thread_id,
                account=account,
                ws_url=ws_url,
                expected_thread_type=thread_type,
            )
            resolved_conv_id = str(dir_res.get("convId") or "") if not dir_res.get("error") else ""
            resolved_name = str(dir_res.get("resolvedName") or thread_id)
            clean_tid = str(thread_id or "").strip()
            if not resolved_conv_id and (
                clean_tid.isdigit() or (clean_tid.startswith("g") and clean_tid[1:].isdigit())
            ):
                resolved_conv_id = clean_tid
            if not resolved_conv_id:
                return []

            fetch_limit = max(1, min(200, int(count or 30)))
            cid_json = json.dumps(resolved_conv_id)
            name_json = json.dumps(resolved_name)
            own_json = json.dumps(own_id)
            is_grp_hint_js = "true" if (thread_type == 1 or resolved_conv_id.startswith("g")) else "false"

            rows = sess.eval_js(
                f"""(async () => {{
                    const targetConvId = {cid_json};
                    const targetName = {name_json};
                    const ownId = {own_json};
                    const fetchLimit = {fetch_limit};
                    const isGroupHint = {is_grp_hint_js};

                    const fmtMsg = (raw, msgType, computed) => {{
                        if (typeof raw === 'string') return raw;
                        if (raw && typeof raw === 'object') {{
                            const title = typeof raw.title === 'string' ? raw.title.trim() : '';
                            const href = typeof raw.href === 'string' ? raw.href.trim() : '';
                            const desc = typeof raw.description === 'string' ? raw.description.trim() : '';
                            const action = typeof raw.action === 'string' ? raw.action.trim() : '';
                            if (action === 'recommened.calltime' || (title === 'sendBubbleMessage' && typeof raw.params === 'string')) {{
                                let dur = '';
                                try {{
                                    const pr = JSON.parse(raw.params || '{{}}');
                                    if (pr && pr.duration !== undefined) dur = ` (${{pr.duration}}s)`;
                                }} catch {{}}
                                return `[${{desc || 'Cuộc gọi'}}${{dur}}]`;
                            }}
                            if (title && href) return title.includes(href) ? title : (title + ' (' + href + ')');
                            if (title) return title;
                            if (href) return href;
                            if (desc) return desc;
                            if (msgType === 4) return '[Sticker]';
                            if (msgType === 2) return '[Photo]';
                            if (computed && typeof computed === 'string') return computed;
                            try {{ return JSON.stringify(raw).slice(0, 300); }} catch {{ return ''; }}
                        }}
                        return typeof computed === 'string' ? computed : '';
                    }};

                    const out = [];
                    const seenIds = new Set();
                    const pushMsg = (m, fallbackId) => {{
                        if (!m || typeof m !== 'object') return;
                        const mid = String(m.msgId || m.cliMsgId || fallbackId);
                        if (seenIds.has(mid)) return;
                        seenIds.add(mid);
                        const fromUid = String(m.fromUid || '');
                        const isSelf = fromUid === '0' || (ownId && fromUid === ownId) || Boolean(m.isSelf);
                        const content = fmtMsg(
                            m.message !== undefined ? m.message : (m.content !== undefined ? m.content : m.msgText),
                            m.msgType,
                            m.computedMessage
                        );
                        out.push({{
                            id: mid,
                            msgId: String(m.msgId || ''),
                            cliMsgId: String(m.cliMsgId || ''),
                            timestamp: Number(m.sendDttm || m.serverTime || m.messageTime || m.timestamp || Date.now()),
                            isSelf,
                            fromUid,
                            toUid: String(m.toUid || targetConvId),
                            dName: String(m.dName || (isSelf ? 'Me' : targetName)),
                            msgType: m.msgType,
                            content
                        }});
                    }};

                    // 1. Primary: Zalo Web webpack message loader (decrypted in-memory + IndexedDB, zero UI touch)
                    try {{
                        if (!window.__omnichatMsgLoader && Array.isArray(window.webpackJsonp)) {{
                            let wpReq = null;
                            const sym = '__omni_hist_loader_' + Date.now();
                            window.webpackJsonp.push([[sym], {{ [sym]: function(_m, _e, r) {{ wpReq = r; }} }}, [[sym]]]);
                            if (wpReq && wpReq.c) {{
                                for (const mod of Object.values(wpReq.c)) {{
                                    const exp = mod && mod.exports;
                                    if (!exp || (typeof exp !== 'object' && typeof exp !== 'function')) continue;
                                    for (const cand of [exp, exp.default]) {{
                                        if (cand && typeof cand.getMessageForMarkUnreads === 'function') {{
                                            window.__omnichatMsgLoader = cand;
                                            break;
                                        }}
                                    }}
                                    if (window.__omnichatMsgLoader) break;
                                }}
                            }}
                        }}
                        const loader = window.__omnichatMsgLoader;
                        if (loader && typeof loader.getMessageForMarkUnreads === 'function') {{
                            let msgs = await loader.getMessageForMarkUnreads(targetConvId, () => true, undefined, fetchLimit);
                            if ((!Array.isArray(msgs) || msgs.length === 0) && isGroupHint && !targetConvId.startsWith('g')) {{
                                msgs = await loader.getMessageForMarkUnreads('g' + targetConvId, () => true, undefined, fetchLimit);
                            }}
                            if (Array.isArray(msgs)) {{
                                for (let i = 0; i < msgs.length; i++) {{
                                    pushMsg(msgs[i], 'zweb_msg_' + i);
                                }}
                            }}
                        }}
                    }} catch (_e) {{}}

                    // 2. Fallback 1: convlistController.previewManager
                    const getFiber = (el) => {{
                        if (!el) return null;
                        const k = Object.keys(el).find(x => x.startsWith('__reactFiber') || x.startsWith('__reactInternalInstance'));
                        return k ? el[k] : null;
                    }};
                    if (out.length === 0) {{
                        let clc = null;
                        let f = getFiber(document.querySelector('.msg-item, .conv-item') || document.querySelector('#richInput'));
                        while (f) {{
                            const p = f.memoizedProps || {{}};
                            if (p.convlistController || p.convListController) {{
                                clc = p.convlistController || p.convListController;
                                break;
                            }}
                            f = f.return;
                        }}
                        const pm = clc ? clc.previewManager : null;
                        if (pm && typeof pm.getPreviewByIDSync === 'function') {{
                            const prev = pm.getPreviewByIDSync(targetConvId) || pm.getPreviewByIDSync('g' + targetConvId);
                            if (prev && (prev.message || prev.computedMessage)) {{
                                pushMsg(prev, 'zweb_prev_0');
                            }}
                        }}
                    }}

                    // 3. Fallback 2: active DOM message fibers if target conversation is open
                    if (out.length === 0) {{
                        const activeHeaderEl = document.querySelector('.header-title, .chat-title, .title-text, .conv-title, [class*="chat-title"]');
                        const activeHeaderText = activeHeaderEl ? (activeHeaderEl.innerText || '').trim() : '';
                        const norm = (s) => (s || '').normalize('NFC').toLowerCase().replace(/đ/g, 'd').normalize('NFKD').replace(/[\\u0300-\\u036f]/g, '').replace(/\\s+/g, ' ').trim();
                        if (activeHeaderText && targetName && norm(activeHeaderText).includes(norm(targetName))) {{
                            const els = Array.from(document.querySelectorAll('.chat-message, [data-id*="MsgItem"], .card--text'))
                                .filter(el => el.offsetParent !== null);
                            for (let idx = 0; idx < els.length; idx++) {{
                                let mf = getFiber(els[idx]);
                                while (mf) {{
                                    const mp = mf.memoizedProps || {{}};
                                    if (mp.data && (mp.data.msgId || mp.data.cliMsgId)) {{
                                        pushMsg(mp.data, 'zweb_dom_' + idx);
                                        break;
                                    }}
                                    mf = mf.return;
                                }}
                            }}
                        }}
                    }}

                    out.sort((a, b) => Number(a.timestamp || 0) - Number(b.timestamp || 0));
                    return out;
                }})()"""
            )
            if isinstance(rows, list):
                now_ms = int(time.time() * 1000)
                return [
                    {
                        "id": str(r.get("id") or f"zweb_msg_{i}"),
                        "msgId": str(r.get("msgId") or r.get("id") or f"zweb_msg_{i}"),
                        "cliMsgId": str(r.get("cliMsgId") or ""),
                        "threadId": resolved_conv_id,
                        "target": resolved_name,
                        "timestamp": int(r.get("timestamp") or now_ms),
                        "isSelf": bool(r.get("isSelf")),
                        "data": {
                            "msgId": str(r.get("msgId") or r.get("id") or f"zweb_msg_{i}"),
                            "cliMsgId": str(r.get("cliMsgId") or ""),
                            "content": str(r.get("content") or ""),
                            "dName": str(r.get("dName") or ""),
                            "fromUid": str(r.get("fromUid") or ""),
                            "toUid": str(r.get("toUid") or resolved_conv_id),
                            "msgType": r.get("msgType"),
                        },
                    }
                    for i, r in enumerate(rows)
                    if isinstance(r, dict)
                ]
        except _RUNTIME_ERRORS:
            return None
        finally:
            sess.close()
        return None

    @classmethod
    def read_history(
        cls,
        thread_id: str = "all",
        count: int = 30,
        unread_only: bool = False,
        top_n: int = 5,
        target: str | None = None,
        account: str = "default",
        thread_type: int | None = None,
    ) -> dict[str, Any]:
        """Reads Zalo conversation history via headless Chromium CDP (zero Win32 touch)."""
        if target and (not thread_id or str(thread_id).strip().lower() in ("all", "*")):
            thread_id = target
        auth = cls.detect_auth_state(account=account, auto_spawn=False)
        if not auth.get("authenticated"):
            return {
                "success": False,
                "engine": "zalo_web_sidecar",
                "account": account,
                "threadId": thread_id,
                "loginState": auth.get("loginState"),
                "history": [],
            }

        is_multi = not thread_id or str(thread_id).strip().lower() in ("all", "*")
        ws_url = str(((auth.get("cdp") or {}) if isinstance(auth.get("cdp"), dict) else {}).get("workspaceWsUrl") or "")
        resolved_name = SELF_CLOUD_CANONICAL if is_self_cloud_target(thread_id) else thread_id
        history: list[dict[str, Any]] = []

        if ws_url:
            if not is_multi:
                dir_res = cls.resolve_target_from_directory(
                    target=thread_id,
                    account=account,
                    ws_url=ws_url,
                    expected_thread_type=thread_type,
                )
                if not dir_res.get("error") and dir_res.get("resolvedName"):
                    resolved_name = str(dir_res["resolvedName"])
            cdp_hist = cls._read_history_via_cdp(
                ws_url=ws_url,
                account=account,
                is_multi=is_multi,
                thread_id=thread_id,
                count=count,
                unread_only=unread_only,
                thread_type=thread_type,
            )
            if cdp_hist is not None:
                history = cdp_hist
        else:
            history = cls.poll_events(account=account, since_id=0, limit=max(1, int(count)))

        if is_multi and top_n > 0:
            history = history[: max(1, int(top_n))]
        else:
            history = history[-max(1, int(count)) :]

        ts_vals = [int(m.get("timestamp") or 0) for m in history if isinstance(m, dict) and int(m.get("timestamp") or 0) > 0]
        earliest_ts_iso = (
            datetime.fromtimestamp(min(ts_vals) / 1000.0, tz=timezone.utc).isoformat()
            if ts_vals else ""
        )
        is_group_thread = str(thread_id or "").strip().startswith("g") or thread_type == 1
        dm_cloud_backfill_supported = bool(is_group_thread or is_multi)
        history_truncated = (not is_multi) and (not is_group_thread)
        return {
            "success": True,
            "engine": "zalo_web_sidecar",
            "account": account,
            "threadId": thread_id,
            "resolvedName": resolved_name,
            "unreadOnly": unread_only,
            "earliest_available_ts": earliest_ts_iso,
            "dm_cloud_backfill_supported": dm_cloud_backfill_supported,
            "history_truncated": history_truncated,
            "truncation_reason": (
                "" if dm_cloud_backfill_supported
                else "Zalo Web 1-on-1 DM cloud backfill is unsupported by Zalo Web protocol (apiEnable is group-only); pre-session history requires Zalo Mobile or Zalo Desktop."
            ),
            "history": history,
        }


class ZaloWebRequestHandler(BaseHTTPRequestHandler):
    """HTTP REST handler for the Multi-Account Headless Chromium Zalo Sidecar (:52194)."""

    def log_message(self, format: str, *args: Any) -> None:
        _ = (format, args)

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        raw_acct = (qs.get("account") or qs.get("account_id") or ["default"])[0]
        try:
            account = ZaloWebController.get_registry().validate_account_id(raw_acct)
        except ValueError as exc:
            self._send_json(400, {"success": False, "error": "INVALID_ACCOUNT_ID", "message": str(exc)})
            return

        if parsed.path == "/health":
            st = ZaloWebController.detect_auth_state(account=account, auto_spawn=False)
            self._send_json(
                200,
                {
                    "status": "ok",
                    "engine": "zalo_web_sidecar",
                    "account": account,
                    "authenticated": bool(st.get("authenticated")),
                    "loginState": st.get("loginState"),
                },
            )
            return

        if parsed.path == "/status":
            st = ZaloWebController.detect_auth_state(account=account, auto_spawn=False)
            self._send_json(200, st)
            return

        if parsed.path == "/accounts":
            profiles = ZaloWebController.get_registry().list_profiles()
            enriched = []
            for p in profiles:
                aid = p["account_id"]
                st = ZaloWebController.detect_auth_state(account=aid, auto_spawn=False)
                enriched.append({**p, "authenticated": st.get("authenticated"), "loginState": st.get("loginState")})
            self._send_json(200, {"success": True, "engine": "zalo_web_sidecar", "accounts": enriched})
            return

        if parsed.path == "/qr":
            qr = ZaloWebController.export_bootstrap_qr(account=account)
            self._send_json(200, qr)
            return

        if parsed.path == "/friends":
            d = ZaloWebController.refresh_directory_cache(account=account)
            self._send_json(200, {"success": True, "account": account, "friends": d.get("friends", [])})
            return

        if parsed.path == "/groups":
            d = ZaloWebController.refresh_directory_cache(account=account)
            self._send_json(200, {"success": True, "account": account, "groups": d.get("groups", [])})
            return

        if parsed.path == "/group-info":
            group_id = (qs.get("groupId") or [""])[0].strip().removeprefix("g")
            ZaloWebController.refresh_directory_cache(account=account)
            bucket = ZaloWebController._acct_bucket(account)
            g = bucket["groups"].get(group_id) if group_id else None
            if isinstance(g, dict):
                cid = str(g.get("convId") or f"g{group_id}")
                if not cid.startswith("g"):
                    cid = f"g{cid}"
                self._send_json(
                    200,
                    {
                        "success": True,
                        "account": account,
                        "groupId": group_id,
                        "info": {
                            "id": group_id,
                            "convId": cid,
                            "name": str(g.get("name") or ""),
                            "type": 1,
                        },
                    },
                )
            else:
                self._send_json(200, {"success": False, "account": account, "groupId": group_id, "info": {}})
            return

        if parsed.path == "/events/poll":
            since_id = int((qs.get("sinceId") or ["0"])[0])
            limit = int((qs.get("limit") or ["100"])[0])
            evs = ZaloWebController.poll_events(account=account, since_id=since_id, limit=limit)
            self._send_json(200, {"success": True, "account": account, "events": evs})
            return

        if parsed.path == "/history":
            thread_id = (qs.get("threadId") or qs.get("target") or qs.get("convId") or ["all"])[0]
            count = int((qs.get("count") or qs.get("limit") or ["30"])[0])
            unread_only = (qs.get("unreadOnly") or ["false"])[0].lower() == "true"
            top_n = int((qs.get("topN") or ["5"])[0])
            raw_type = (qs.get("type") or [None])[0]
            thread_type = ZaloWebController._parse_thread_type_hint(raw_type)
            res = ZaloWebController.read_history(
                thread_id=thread_id,
                count=count,
                unread_only=unread_only,
                top_n=top_n,
                account=account,
                thread_type=thread_type,
            )
            self._send_json(200, res)
            return

        self._send_json(404, {"success": False, "error": "NOT_FOUND"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        body = self._read_json_body()

        if parsed.path == "/accounts":
            raw_acct = str(body.get("account") or body.get("account_id") or "")
            label = str(body.get("label") or "")
            try:
                prof = ZaloWebController.get_registry().resolve_profile(raw_acct, label=label)
                self._send_json(200, {"success": True, "profile": prof})
            except ValueError as exc:
                self._send_json(400, {"success": False, "error": "INVALID_ACCOUNT_ID", "message": str(exc)})
            return

        if parsed.path == "/login":
            raw_acct = str(body.get("account") or body.get("account_id") or "default")
            try:
                account = ZaloWebController.get_registry().validate_account_id(raw_acct)
            except ValueError as exc:
                self._send_json(400, {"success": False, "error": "INVALID_ACCOUNT_ID", "message": str(exc)})
                return
            st = ZaloWebController.detect_auth_state(account=account, auto_spawn=bool(body.get("interactive", False)))
            self._send_json(200, {"success": bool(st.get("authenticated")), **st})
            return

        if parsed.path == "/send":
            code, resp = ZaloWebController.send_via_web(body)
            self._send_json(code, resp)
            return

        if parsed.path == "/recall":
            self._send_json(
                501,
                {
                    "success": False,
                    "recalled": False,
                    "account": str(body.get("account") or "default"),
                    "threadId": body.get("threadId"),
                    "msgId": body.get("msgId"),
                    "error": "RECALL_NOT_IMPLEMENTED_ON_WEB_SIDECAR",
                    "message": "Zalo Web sidecar does not support deterministic recall; recall manually in Zalo or via Zalo Desktop sidecar.",
                },
            )
            return

        if parsed.path == "/shutdown":
            self._send_json(200, {"success": True, "status": "shutting_down"})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._send_json(404, {"success": False, "error": "NOT_FOUND"})


class _ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False


def create_server(host: str = HOST, port: int = PORT) -> ThreadingHTTPServer:
    return _ExclusiveThreadingHTTPServer((host, int(port)), ZaloWebRequestHandler)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="OmniCommunication Multi-Account Headless Browser Zalo Sidecar (:52194)")
    parser.add_argument("--account", default="default", help="Target Zalo account profile ID")
    parser.add_argument("--accounts", action="store_true", help="List all registered Zalo account profiles")
    parser.add_argument("--register", default="", help="Register/initialize a Zalo account profile ID")
    parser.add_argument("--label", default="", help="Optional human label when registering an account")
    parser.add_argument("--status", action="store_true", help="Check authentication status for --account")
    parser.add_argument("--qr", action="store_true", help="Export 1-time QR login PNG for --account")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    if args.register:
        prof = ZaloWebController.get_registry().resolve_profile(args.register, label=args.label)
        print(json.dumps({"success": True, "profile": prof}, ensure_ascii=False, indent=2))
        return 0
    if args.accounts:
        accts = ZaloWebController.get_registry().list_accounts()
        print(json.dumps({"success": True, "accounts": accts}, ensure_ascii=False, indent=2))
        return 0
    if args.status:
        st = ZaloWebController.detect_auth_state(account=args.account, auto_spawn=False)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    if args.qr:
        qr = ZaloWebController.export_bootstrap_qr(account=args.account)
        print(json.dumps(qr, ensure_ascii=False, indent=2))
        return 0 if qr.get("success") else 1

    srv = create_server(HOST, PORT)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
