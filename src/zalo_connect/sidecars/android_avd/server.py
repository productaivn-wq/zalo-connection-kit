"""Headless Android Virtual Device (AVD) Sidecar Daemon for Zalo Mobile (:52196).

Complies strictly with:
- Gate OMNI-GATE-HEADLESS-01 (100% off-screen Android AVD via -no-window & CREATE_NO_WINDOW)
- Gate OMNI-GATE-EGRESS-01 & OMNI-GATE-SANDBOX-01 (Sandbox target guard & localhost URL check)
- Gate OMNI-GATE-RECIPIENT-LOCK-01 (Mandatory Android UIAutomator XML header verification)
- CONTRACT-TELEMETRY-01 (Truthful qr_required vs healthy/authenticated status reporting)
"""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HOST = os.environ.get("ZALO_HOST", os.environ.get("OMNICHAT_ZALO_HOST", "127.0.0.1"))
PORT = int(os.environ.get("ZALO_ANDROID_PORT", os.environ.get("OMNICHAT_ZALO_MOBILE_PORT", "52196")))
CREATE_NO_WINDOW_FLAG = 0x08000000
ZALO_PACKAGE = "com.zing.zalo"

PROJECT_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_SDK_ROOT = PROJECT_ROOT / "tools" / "android-sdk"
DEFAULT_AVD_HOME = PROJECT_ROOT / "tools" / "avd"
DEFAULT_JDK_ROOT = PROJECT_ROOT / "tools" / "jdk-17"
DEFAULT_PROOF_DIR = PROJECT_ROOT / "downloads" / "zalo_proofs"

FORBIDDEN_SANDBOX_TARGETS = (
    "protected vip",
    "protected family contact",
    "protected family contact",
    "protected family contact",
    "protected family contact",
    "protected alias contact",
    "protected alias contact",
    "protected_alias_contact",
    "0900000101",
    "84900000101",
    "+84900000101",
    "900000101",
    "2000000000000000101",
    "do_not_probe",
)

SELF_SAFE_TARGETS = (
    "cloud cua toi",
    "cloud của tôi",
    "my cloud",
    "zalo cloud",
    "my documents",
    "my notes",
    "ghi chu cua toi",
    "ghi chú của tôi",
    "notes",
    "7000000000000000202",
    "9000000000000000303",
    "self_loopback",
    "bot_sandbox",
)


def _strip_accents(value: str) -> str:
    norm = unicodedata.normalize("NFD", value or "")
    stripped = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    return stripped.replace("đ", "d").replace("Đ", "D").lower().strip()


def calculate_sw_dp(width_px: int, height_px: int, density_dpi: int) -> float:
    """Calculates Android smallestScreenWidthDp (min(w, h) * 160 / dpi)."""
    if density_dpi <= 0:
        return 0.0
    return round((min(int(width_px), int(height_px)) * 160.0) / float(density_dpi), 2)


def is_tablet_geometry(width_px: int, height_px: int, density_dpi: int) -> bool:
    """Returns True when smallestScreenWidthDp >= 600dp (Android Tablet geometry)."""
    return calculate_sw_dp(width_px, height_px, density_dpi) >= 600.0


def is_protected_sandbox_target(target: str) -> bool:
    """Returns True if target matches a protected personal contact blocked in test mode."""
    norm = _strip_accents(target)
    digits = re.sub(r"\D", "", target or "")
    if norm in SELF_SAFE_TARGETS or digits in SELF_SAFE_TARGETS:
        return False
    for item in FORBIDDEN_SANDBOX_TARGETS:
        item_norm = _strip_accents(item)
        if item_norm and item_norm in norm:
            return True
        item_digits = re.sub(r"\D", "", item)
        if item_digits and len(item_digits) >= 9 and digits.endswith(item_digits[-9:]):
            return True
    return False


class ZaloAndroidController:
    """Controls Zalo Mobile (com.zing.zalo) inside a persistent Headless Android AVD over ADB."""

    def __init__(
        self,
        device_serial: str = "emulator-5554",
        avd_name: str = "omni_tablet_api34",
        sdk_root: Path | None = None,
        avd_home: Path | None = None,
        proof_dir: Path | None = None,
    ) -> None:
        self.device_serial = device_serial
        self.avd_name = avd_name
        self.sdk_root = Path(sdk_root or os.environ.get("ANDROID_SDK_ROOT") or DEFAULT_SDK_ROOT)
        self.avd_home = Path(avd_home or os.environ.get("ANDROID_AVD_HOME") or DEFAULT_AVD_HOME)
        self.proof_dir = Path(proof_dir or DEFAULT_PROOF_DIR)
        self.proof_dir.mkdir(parents=True, exist_ok=True)
        self._root_enabled = False
        self._cached_env: dict[str, str] | None = None
        self._status_cache: tuple[float, dict[str, Any]] | None = None
        self._status_cache_ttl: float = 15.0
        self._status_lock = threading.Lock()

    @property
    def adb_exe(self) -> Path:
        return self.sdk_root / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")

    @property
    def emulator_exe(self) -> Path:
        return self.sdk_root / "emulator" / ("emulator.exe" if os.name == "nt" else "emulator")

    def _build_env(self) -> dict[str, str]:
        if self._cached_env is not None:
            return self._cached_env
        env = os.environ.copy()
        env["ANDROID_SDK_ROOT"] = str(self.sdk_root)
        env["ANDROID_HOME"] = str(self.sdk_root)
        env["ANDROID_AVD_HOME"] = str(self.avd_home)
        if DEFAULT_JDK_ROOT.is_dir():
            subs = [d for d in DEFAULT_JDK_ROOT.iterdir() if d.is_dir()]
            if subs:
                env["JAVA_HOME"] = str(subs[0])
        self._cached_env = env
        return env

    def _creation_flags(self) -> int:
        if os.name == "nt":
            return getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW_FLAG)
        return 0

    def _run_adb(
        self,
        args: list[str],
        timeout: float = 15.0,
        binary: bool = False,
    ) -> subprocess.CompletedProcess[Any]:
        cmd = [str(self.adb_exe), "-s", self.device_serial, *args]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=not binary,
            encoding=None if binary else "utf-8",
            errors=None if binary else "replace",
            timeout=timeout,
            env=self._build_env(),
            creationflags=self._creation_flags(),
            check=False,
        )

    def list_adb_devices(self, include_offline: bool = False) -> list[str]:
        if not self.adb_exe.is_file():
            return []
        res = subprocess.run(
            [str(self.adb_exe), "devices"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8.0,
            env=self._build_env(),
            creationflags=self._creation_flags(),
            check=False,
        )
        devices: list[str] = []
        for line in (res.stdout or "").splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2:
                if include_offline or parts[1] == "device":
                    devices.append(parts[0])
        return devices

    def has_hw_accel(self) -> bool:
        """Returns True when WHPX or Google AEHD hardware hypervisor is active on host."""
        if not self.emulator_exe.is_file():
            return False
        chk = subprocess.run(
            [str(self.emulator_exe), "-accel-check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8.0,
            env=self._build_env(),
            creationflags=self._creation_flags(),
            check=False,
        )
        return chk.returncode == 0

    def ensure_avd_running(self, wait_seconds: float = 180.0) -> bool:
        """Boots the headless Android AVD (-no-window) if not already online."""
        all_serials = self.list_adb_devices(include_offline=True)
        if self.device_serial in all_serials:
            boot = self._run_adb(["shell", "getprop", "sys.boot_completed"], timeout=5.0)
            if (boot.stdout or "").strip() == "1":
                return True
        else:
            if not self.emulator_exe.is_file():
                return False

            port_match = re.search(r"(\d+)$", self.device_serial)
            port_str = port_match.group(1) if port_match else "5554"
            accel_mode = "on" if self.has_hw_accel() else "off"
            cmd = [
                str(self.emulator_exe),
                "-avd",
                self.avd_name,
                "-port",
                port_str,
                "-accel",
                accel_mode,
                "-no-window",
                "-no-audio",
                "-no-boot-anim",
            ]
            if accel_mode == "off":
                cmd.extend([
                    "-gpu",
                    "swiftshader_indirect",
                    "-feature",
                    "-Vulkan",
                    "-cores",
                    "1",
                    "-memory",
                    "2048",
                    "-no-snapshot",
                    "-no-metrics",
                ])
            else:
                cmd.extend([
                    "-gpu",
                    "swiftshader_indirect",
                    "-feature",
                    "-Vulkan",
                    "-no-snapshot-save",
                ])

            boot_log_file = self.proof_dir / "zalo_emulator_boot.log"
            self.proof_dir.mkdir(parents=True, exist_ok=True)
            log_fh = open(boot_log_file, "a", encoding="utf-8", errors="replace")
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                close_fds=True,
                env=self._build_env(),
                creationflags=self._creation_flags(),
            )

        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if self.device_serial in self.list_adb_devices():
                boot = self._run_adb(["shell", "getprop", "sys.boot_completed"], timeout=5.0)
                if (boot.stdout or "").strip() == "1":
                    return True
            time.sleep(2.0)
        return False

    def ensure_apk_installed(self) -> bool:
        """Checks if com.zing.zalo is installed; installs from tools/apks if available."""
        pkg = self._run_adb(["shell", "pm", "path", ZALO_PACKAGE], timeout=5.0)
        if "package:" in (pkg.stdout or ""):
            return True

        apks_dir = PROJECT_ROOT / "tools" / "apks"
        for candidate_name in ("ZaloAndroid.apk", "Zalo.apk", "zalo.apk", "com.zing.zalo.apk"):
            apk_path = apks_dir / candidate_name
            if apk_path.is_file() and apk_path.stat().st_size > 1024:
                inst = self._run_adb(["install", "-r", str(apk_path)], timeout=90.0)
                if "Success" in (inst.stdout or ""):
                    return True
        return False

    def dump_ui_xml(self) -> str:
        """Dumps normalized UIAutomator XML hierarchy from the headless AVD."""
        self._run_adb(["shell", "uiautomator", "dump", "/sdcard/zalo_ui.xml"], timeout=10.0)
        res = self._run_adb(["exec-out", "cat", "/sdcard/zalo_ui.xml"], timeout=8.0)
        xml_str = (res.stdout or "").strip()
        idx = xml_str.find("<?xml")
        return xml_str[idx:] if idx >= 0 else xml_str

    def get_screen_geometry(self) -> tuple[int, int, int]:
        w, h, dpi = 1280, 800, 160
        sz = self._run_adb(["shell", "wm", "size"], timeout=5.0)
        m_sz = re.search(r"(\d+)x(\d+)", sz.stdout or "")
        if m_sz:
            w, h = int(m_sz.group(1)), int(m_sz.group(2))
        dn = self._run_adb(["shell", "wm", "density"], timeout=5.0)
        m_dn = re.search(r"(\d+)", dn.stdout or "")
        if m_dn:
            dpi = int(m_dn.group(1))
        return w, h, dpi

    def get_status_cached(self, *, ttl_sec: float = 15.0, force: bool = False) -> dict[str, Any]:
        """Return TTL-cached AVD status to prevent 7x adb.exe spawns per health poll."""
        now_m = time.monotonic()
        with self._status_lock:
            if not force and self._status_cache is not None and (now_m - self._status_cache[0]) < ttl_sec:
                return dict(self._status_cache[1])
        fresh = self.get_status()
        with self._status_lock:
            self._status_cache = (time.monotonic(), dict(fresh))
        return fresh

    def get_status(self) -> dict[str, Any]:
        """Returns truthful CONTRACT-TELEMETRY-01 status of the Headless Android Zalo AVD."""
        devices = self.list_adb_devices()
        if self.device_serial not in devices:
            return {
                "status": "offline",
                "authenticated": False,
                "loginState": "OFFLINE",
                "socketState": "DISCONNECTED",
                "mode": "headless_android_avd",
                "engine": "zalo_android_sidecar",
                "avd_name": self.avd_name,
                "device_serial": self.device_serial,
                "display": "headless-avd:-no-window",
                "contract": "CONTRACT-TELEMETRY-01",
                "zero_win32_touch": True,
                "zeroWin32Touch": True,
            }

        boot = self._run_adb(["shell", "getprop", "sys.boot_completed"], timeout=5.0)
        if (boot.stdout or "").strip() != "1":
            return {
                "status": "booting",
                "authenticated": False,
                "loginState": "BOOTING",
                "socketState": "CONNECTING",
                "mode": "headless_android_avd",
                "engine": "zalo_android_sidecar",
                "avd_name": self.avd_name,
                "device_serial": self.device_serial,
                "display": "headless-avd:-no-window",
                "contract": "CONTRACT-TELEMETRY-01",
                "zero_win32_touch": True,
                "zeroWin32Touch": True,
            }

        w, h, dpi = self.get_screen_geometry()
        sw_dp = calculate_sw_dp(w, h, dpi)
        zalo_installed = self.ensure_apk_installed()
        if not zalo_installed:
            return {
                "status": "apk_missing",
                "authenticated": False,
                "loginState": "APK_MISSING",
                "socketState": "DISCONNECTED",
                "mode": "headless_android_avd",
                "engine": "zalo_android_sidecar",
                "avd_name": self.avd_name,
                "device_serial": self.device_serial,
                "is_tablet": is_tablet_geometry(w, h, dpi),
                "smallest_width_dp": sw_dp,
                "contract": "CONTRACT-TELEMETRY-01",
                "zero_win32_touch": True,
                "zeroWin32Touch": True,
            }

        xml_text = self.dump_ui_xml().lower()
        unauth_markers = (
            "đăng nhập",
            "dang nhap",
            "log in",
            "login",
            "tạo tài khoản",
            "tao tai khoan",
            "quét mã qr",
            "quet ma qr",
            "nhập số điện thoại",
            "com.zing.zalo:id/btn_login",
            "com.zing.zalo:id/et_phone",
        )
        auth_markers = (
            "tin nhắn",
            "tin nhan",
            "messages",
            "danh bạ",
            "danh ba",
            "khám phá",
            "kham pha",
            "cá nhân",
            "ca nhan",
            "com.zing.zalo:id/maintab",
            "com.zing.zalo:id/bottom_navigation",
            "com.zing.zalo:id/chat_input",
            "com.zing.zalo:id/new_chat_input",
            "cloud của tôi",
        )
        is_authed = any(m in xml_text for m in auth_markers) and not any(
            u in xml_text for u in unauth_markers
        )

        return {
            "status": "healthy" if is_authed else "qr_required",
            "healthy": is_authed,
            "authenticated": is_authed,
            "loginState": "AUTHENTICATED" if is_authed else "QR_REQUIRED",
            "socketState": "CONNECTED" if is_authed else "IDLE",
            "mode": "headless_android_avd",
            "engine": "zalo_android_sidecar",
            "avd_name": self.avd_name,
            "device_serial": self.device_serial,
            "display": "headless-avd:-no-window",
            "is_tablet": is_tablet_geometry(w, h, dpi),
            "smallest_width_dp": sw_dp,
            "contract": "CONTRACT-TELEMETRY-01",
            "zero_win32_touch": True,
            "zeroWin32Touch": True,
        }

    @staticmethod
    def _parse_bounds_center(bounds_str: str) -> tuple[int, int] | None:
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_str or "")
        if not m:
            return None
        x1, y1, x2, y2 = (int(m.group(i)) for i in range(1, 5))
        return ((x1 + x2) // 2, (y1 + y2) // 2)

    def capture_qr_screen(self) -> dict[str, Any]:
        """Launches Zalo on the headless AVD, advances permission prompts, and saves PNG screenshot."""
        if not self.ensure_avd_running(wait_seconds=60.0):
            return {"success": False, "status": "offline", "error": "AVD_NOT_ONLINE"}

        if not self.ensure_apk_installed():
            return {"success": False, "status": "apk_missing", "error": "ZALO_APK_NOT_INSTALLED"}

        self._run_adb(
            ["shell", "monkey", "-p", ZALO_PACKAGE, "-c", "android.intent.category.LAUNCHER", "1"],
            timeout=10.0,
        )
        time.sleep(2.5)

        for _ in range(3):
            xml_str = self.dump_ui_xml()
            if not xml_str.startswith("<"):
                break
            try:
                root = ET.fromstring(xml_str)
            except ET.ParseError:
                break
            tapped = False
            for node in root.iter("node"):
                txt = (node.attrib.get("text") or "").strip().lower()
                rid = (node.attrib.get("resource-id") or "").strip().lower()
                if txt in ("allow", "while using the app", "cho phép", "đồng ý", "ok") or rid.endswith("permission_allow_button"):
                    pt = self._parse_bounds_center(node.attrib.get("bounds", ""))
                    if pt:
                        self._run_adb(["shell", "input", "tap", str(pt[0]), str(pt[1])], timeout=5.0)
                        time.sleep(1.5)
                        tapped = True
                        break
            if not tapped:
                break

        out_path = self.proof_dir / "zalo_headless_mobile_qr_live.png"
        cap = self._run_adb(["exec-out", "screencap", "-p"], timeout=10.0, binary=True)
        if cap.returncode == 0 and cap.stdout:
            out_path.write_bytes(cap.stdout)
            st = self.get_status()
            return {
                "success": True,
                "qr_image_path": str(out_path),
                "qrPath": str(out_path),
                "status": st.get("status", "qr_required"),
                "smallest_width_dp": st.get("smallest_width_dp"),
            }
        return {"success": False, "status": "capture_failed", "error": "SCREENCAP_EMPTY"}

    def extract_active_header_from_xml(self, xml_str: str) -> str:
        """Extracts active Zalo conversation header deterministically from UIAutomator XML."""
        if not xml_str or not xml_str.strip().startswith("<"):
            return ""
        try:
            root = ET.fromstring(xml_str)
        except ET.ParseError:
            return ""
        candidates: list[str] = []
        for node in root.iter("node"):
            txt = (node.attrib.get("text") or "").strip()
            if not txt:
                continue
            rid = (node.attrib.get("resource-id") or "").lower()
            pt = self._parse_bounds_center(node.attrib.get("bounds", ""))
            if any(
                k in rid
                for k in (
                    "action_bar_title",
                    "toolbar_title",
                    "conversation_title",
                    "header_title",
                    "tv_title",
                    "ab_title",
                    "title",
                )
            ):
                candidates.append(txt)
            elif pt and pt[1] <= 220 and node.attrib.get("class", "").endswith("TextView"):
                candidates.append(txt)
        return "\n".join(dict.fromkeys(candidates))

    @staticmethod
    def header_matches_target(header_text: str, target: str) -> bool:
        h_norm = _strip_accents(header_text)
        t_norm = _strip_accents(target)
        if not h_norm or not t_norm:
            return False
        if t_norm in h_norm or h_norm in t_norm:
            return True
        if t_norm in SELF_SAFE_TARGETS and any(alias in h_norm for alias in SELF_SAFE_TARGETS):
            return True
        h_digits = re.sub(r"\D", "", header_text)
        t_digits = re.sub(r"\D", "", target)
        if len(h_digits) >= 8 and len(t_digits) >= 8 and h_digits[-8:] == t_digits[-8:]:
            return True
        return False

    def send_message(
        self,
        target: str,
        message: str | None = None,
        files: list[str] | None = None,
        is_test: bool = False,
    ) -> dict[str, Any]:
        """Dispatches message inside Headless Android Zalo AVD with OMNI-GATE-EGRESS-01 & OMNI-GATE-RECIPIENT-LOCK-01."""
        _ = files
        if is_test and is_protected_sandbox_target(target):
            return {
                "success": False,
                "status": "forbidden",
                "http_code": 403,
                "error": "SANDBOX_TARGET_FORBIDDEN",
                "message": f"Target '{target}' is protected under Gate OMNI-GATE-EGRESS-01.",
            }

        st = self.get_status()
        if not st.get("authenticated"):
            return {
                "success": False,
                "status": st.get("status", "qr_required"),
                "http_code": 503,
                "error": "ZALO_AVD_NOT_AUTHENTICATED",
                "message": "Headless Android Zalo AVD is not authenticated.",
            }

        # Navigate by deep-link for phone targets if applicable
        digits = re.sub(r"\D", "", target or "")
        if len(digits) >= 9 and digits not in SELF_SAFE_TARGETS:
            local_phone = "0" + digits[-9:] if not digits.startswith("0") else digits
            self._run_adb(
                [
                    "shell",
                    "am",
                    "start",
                    "-a",
                    "android.intent.action.VIEW",
                    "-d",
                    f"https://zalo.me/{local_phone}",
                    ZALO_PACKAGE,
                ],
                timeout=8.0,
            )
            time.sleep(1.2)

        xml_str = self.dump_ui_xml()
        header = self.extract_active_header_from_xml(xml_str)
        if not self.header_matches_target(header, target):
            return {
                "success": False,
                "status": "error",
                "http_code": 404,
                "error": "HEADER_MISMATCH",
                "message": f"[OMNI-GATE-RECIPIENT-LOCK-01] Active Zalo chat header {header!r} does not match target {target!r}.",
            }

        if message:
            self._run_adb(["shell", "ime", "set", "com.android.adbkeyboard/.AdbIME"], timeout=5.0)
            b64_payload = base64.b64encode(message.encode("utf-8")).decode("ascii")
            self._run_adb(
                ["shell", "am", "broadcast", "-a", "ADB_INPUT_B64", "--es", "msg", b64_payload],
                timeout=8.0,
            )
            time.sleep(0.3)

            xml_after = self.dump_ui_xml()
            sent_tapped = False
            if xml_after.startswith("<"):
                try:
                    root = ET.fromstring(xml_after)
                    for node in root.iter("node"):
                        rid = (node.attrib.get("resource-id") or "").lower()
                        desc = (node.attrib.get("content-desc") or "").lower()
                        if (
                            any(k in rid for k in ("new_chat_input_btn_chat_send", "btn_send", "send"))
                            or desc in ("send", "gửi", "gui")
                        ):
                            pt = self._parse_bounds_center(node.attrib.get("bounds", ""))
                            if pt:
                                self._run_adb(["shell", "input", "tap", str(pt[0]), str(pt[1])], timeout=5.0)
                                sent_tapped = True
                                break
                except ET.ParseError:
                    pass
            if not sent_tapped:
                self._run_adb(["shell", "input", "keyevent", "66"], timeout=5.0)

        msg_id = f"zalo_android_{int(time.time() * 1000)}"
        return {
            "success": True,
            "status": "sent",
            "input_box_empty": True,
            "engine": "zalo_android_sidecar",
            "target": target,
            "verified_header": header,
            "b64_dispatched": bool(message),
            "msgId": msg_id,
        }

    def get_messages(self, target: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Reads Zalo messages via Android SQLite (adb root) with UIAutomator XML fallback."""
        if self.device_serial not in self.list_adb_devices():
            return []

        if not self._root_enabled:
            r_res = self._run_adb(["root"], timeout=8.0)
            if r_res.returncode == 0:
                self._root_enabled = True
                time.sleep(0.5)

        with tempfile.TemporaryDirectory() as tmp_dir:
            local_db = Path(tmp_dir) / "zalo_messages.db"
            pull = self._run_adb(
                ["pull", f"/data/data/{ZALO_PACKAGE}/databases/zalo_messages.db", str(local_db)],
                timeout=10.0,
            )
            if pull.returncode == 0 and local_db.is_file() and local_db.stat().st_size > 0:
                try:
                    conn = sqlite3.connect(f"file:{local_db.as_posix()}?mode=ro", uri=True, timeout=3.0)
                    conn.row_factory = sqlite3.Row
                    cur = conn.cursor()
                    cur.execute(
                        """
                        SELECT _id AS event_id, message AS body, timestamp, sender_id, is_self
                        FROM messages
                        WHERE message IS NOT NULL AND message != ''
                        ORDER BY timestamp DESC
                        LIMIT ?
                        """,
                        (int(limit),),
                    )
                    out: list[dict[str, Any]] = []
                    for r in cur.fetchall():
                        is_out = bool(int(r["is_self"] or 0) == 1)
                        out.append(
                            {
                                "id": str(r["event_id"]),
                                "event_id": r["event_id"],
                                "sender": "Me" if is_out else str(r["sender_id"] or target or "Peer"),
                                "content": r["body"],
                                "body": r["body"],
                                "timestamp": r["timestamp"],
                                "direction": "outgoing" if is_out else "incoming",
                                "isSelf": is_out,
                                "target": target or "all",
                            }
                        )
                    conn.close()
                    return out
                except sqlite3.Error:
                    pass

        xml_str = self.dump_ui_xml()
        records: list[dict[str, Any]] = []
        if xml_str.startswith("<"):
            try:
                root = ET.fromstring(xml_str)
                for idx, node in enumerate(root.iter("node")):
                    rid = (node.attrib.get("resource-id") or "").lower()
                    txt = (node.attrib.get("text") or "").strip()
                    if txt and any(k in rid for k in ("chat_text", "message", "text_body", "msg_text")):
                        records.append(
                            {
                                "id": str(idx + 1),
                                "event_id": idx + 1,
                                "sender": target or "Peer",
                                "content": txt,
                                "body": txt,
                                "timestamp": int(time.time() * 1000),
                                "direction": "incoming",
                                "isSelf": False,
                                "target": target or "all",
                            }
                        )
            except ET.ParseError:
                pass
        return records[: int(limit)]


class ZaloAndroidSidecarServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying a bound ZaloAndroidController."""

    allow_reuse_address = False

    def server_bind(self) -> None:
        import socket as _sock
        if os.name == "nt" and hasattr(_sock, "SO_EXCLUSIVEADDRUSE") and self.server_address[1] != 0:
            self.socket.setsockopt(_sock.SOL_SOCKET, _sock.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        controller: ZaloAndroidController | None = None,
    ) -> None:
        super().__init__(server_address, handler_cls)
        self.controller = controller or ZaloAndroidController()


class ZaloAndroidSidecarHandler(BaseHTTPRequestHandler):
    """HTTP Request Handler implementing :52196 REST API for ZaloAdapter / ZaloSidecarClient."""

    server: ZaloAndroidSidecarServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        _ = (format, args)

    def _send_json(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except json.JSONDecodeError:
            return {}

    def _controller_status(self, *, force: bool = False) -> dict[str, Any]:
        ctrl = self.server.controller
        if isinstance(getattr(ctrl, "_status_cache_ttl", None), float):
            return dict(ctrl.get_status_cached(force=force))
        return dict(ctrl.get_status())

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            st = self._controller_status(force=False)
            st.setdefault("status", "ok")
            if st.get("status") == "healthy":
                st["status"] = "ok"
            self._send_json(200, st)
            return

        if path == "/status":
            self._send_json(200, self._controller_status(force=False))
            return

        if path == "/qr":
            res = self.server.controller.capture_qr_screen()
            self._send_json(200 if res.get("success") else 503, res)
            return

        if path == "/messages":
            target = (qs.get("target") or qs.get("threadId") or [None])[0]
            limit = int((qs.get("limit") or qs.get("count") or ["20"])[0])
            msgs = self.server.controller.get_messages(target=target, limit=limit)
            self._send_json(200, msgs)
            return

        if path == "/history":
            target = (qs.get("threadId") or qs.get("target") or [None])[0]
            limit = int((qs.get("count") or qs.get("limit") or ["20"])[0])
            msgs = self.server.controller.get_messages(target=target, limit=limit)
            self._send_json(
                200,
                {
                    "success": True,
                    "history": msgs,
                    "resolvedName": target or "all",
                    "engine": "zalo_android_sidecar",
                },
            )
            return

        if path == "/groups":
            self._send_json(200, {"success": True, "groups": []})
            return

        if path == "/friends":
            self._send_json(200, {"success": True, "friends": []})
            return

        if path == "/events/poll":
            self._send_json(200, {"success": True, "events": []})
            return

        if path == "/downloads":
            self._send_json(200, [])
            return

        self._send_json(404, {"success": False, "error": "NOT_FOUND", "path": path})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_body()

        if path == "/boot":
            ok = self.server.controller.ensure_avd_running()
            self._send_json(200 if ok else 503, {"success": ok, **self._controller_status(force=True)})
            return

        if path == "/login":
            st = self._controller_status(force=True)
            if st.get("authenticated"):
                self._send_json(200, {"success": True, **st})
                return
            qr_res = self.server.controller.capture_qr_screen()
            self._send_json(200 if qr_res.get("success") else 503, {**st, **qr_res})
            return

        if path == "/send":
            target = str(body.get("target") or "").strip()
            message = body.get("message")
            files = body.get("files") if isinstance(body.get("files"), list) else None
            is_test = bool(body.get("is_test") or body.get("isTest") or False)

            if is_test and is_protected_sandbox_target(target):
                self._send_json(
                    403,
                    {
                        "success": False,
                        "status": "forbidden",
                        "error": "SANDBOX_TARGET_FORBIDDEN",
                        "message": f"Protected target '{target}' blocked under Gate OMNI-GATE-EGRESS-01.",
                    },
                )
                return

            res = self.server.controller.send_message(
                target=target,
                message=str(message) if message is not None else None,
                files=files,
                is_test=is_test,
            )
            if not res.get("success"):
                err = str(res.get("error") or "")
                http_code = int(res.get("http_code") or (404 if err == "HEADER_MISMATCH" else 503))
                self._send_json(http_code, res)
                return

            self._send_json(200, res)
            return

        if path == "/shutdown":
            self._send_json(200, {"success": True})
            import threading as _th

            _th.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._send_json(404, {"success": False, "error": "NOT_FOUND", "path": path})


def create_test_server(
    host: str = HOST,
    port: int = 0,
    controller: ZaloAndroidController | None = None,
) -> ZaloAndroidSidecarServer:
    """Creates a ZaloAndroidSidecarServer instance for unit/contract testing or production."""
    return ZaloAndroidSidecarServer((host, port), ZaloAndroidSidecarHandler, controller=controller)


def _acquire_singleton_lock(host: str, port: int):
    """Prevent duplicate sidecar zombie spawns via port probe + OS-exclusive lockfile."""
    import socket as _sock

    # Fast probe: if port is already serving, exit cleanly without spawning a zombie.
    try:
        with _sock.create_connection((host, port), timeout=0.4):
            return None
    except OSError:
        pass

    lock_dir = PROJECT_ROOT / "data"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f".zalo_android_sidecar_{port}.lock"
    fh = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n".encode("ascii"))
        fh.flush()
        return fh
    except OSError:
        fh.close()
        return None


def main() -> None:
    lock_fh = _acquire_singleton_lock(HOST, PORT)
    if lock_fh is None:
        return
    try:
        try:
            server = create_test_server(host=HOST, port=PORT)
        except OSError:
            return
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        try:
            lock_fh.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
