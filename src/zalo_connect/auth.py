"""
zalo_connect.auth — Session harvesting, atomic storage, liveness checks, and push-login helpers.

Manages the canonical Zalo Web 3-tuple `{cookie, imei, userAgent}` used by the `zca-js`
Node.js protocol sidecar and lightweight HTTP liveness probes.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_AUTH_IO_ERRORS = (OSError, ValueError, TypeError, RuntimeError, AttributeError, LookupError)


@dataclass
class ZaloSessionTuple:
    """Canonical 3-tuple session representation for Zalo Web protocol authentication."""

    cookie: str | list[dict[str, Any]]
    imei: str
    user_agent: str
    updated_at: int = field(default_factory=lambda: int(time.time() * 1000))
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cookie": self.cookie,
            "imei": self.imei,
            "userAgent": self.user_agent,
            "updatedAt": self.updated_at,
            "extra": self.extra,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ZaloSessionTuple:
        raw_cookie = data.get("cookie", "")
        if isinstance(raw_cookie, list):
            clean_cookies: list[Any] = []
            for c in raw_cookie:
                if isinstance(c, dict):
                    c_dict = dict(c)
                    exp = c_dict.get("expires")
                    # ToughCookie compatibility: normalize epoch seconds to milliseconds
                    if isinstance(exp, (int, float)) and exp > 0:
                        if exp < 1e11:
                            c_dict["expires"] = int(exp * 1000)
                    elif exp in (-1, None):
                        c_dict.pop("expires", None)
                    clean_cookies.append(c_dict)
                else:
                    clean_cookies.append(c)
            raw_cookie = clean_cookies

        return cls(
            cookie=raw_cookie,
            imei=str(data.get("imei", "")),
            user_agent=str(data.get("userAgent", data.get("user_agent", ""))),
            updated_at=int(data.get("updatedAt", data.get("updated_at", int(time.time() * 1000)))),
            extra=dict(data.get("extra", {})),
        )

    def is_valid(self) -> bool:
        """Checks whether the session tuple contains the mandatory `zpw_sek` auth cookie and IMEI."""
        if not self.imei or not self.cookie:
            return False
        if isinstance(self.cookie, str):
            return "zpw_sek" in self.cookie
        if isinstance(self.cookie, list):
            return any(c.get("name") == "zpw_sek" for c in self.cookie if isinstance(c, dict))
        if isinstance(self.cookie, dict):
            return "zpw_sek" in self.cookie
        return False

    def get_cookie_header(self) -> str:
        """Serializes stored cookies into a standard HTTP Cookie header string."""
        if isinstance(self.cookie, str):
            return self.cookie
        if isinstance(self.cookie, list):
            parts = [
                f"{c['name']}={c['value']}"
                for c in self.cookie
                if isinstance(c, dict) and "name" in c and "value" in c
            ]
            return "; ".join(parts)
        if isinstance(self.cookie, dict):
            return "; ".join(f"{k}={v}" for k, v in self.cookie.items())
        return ""


class ZaloSessionHarvester:
    """Handles atomic session storage (0o600), cookie harvesting, HTTP liveness checks, and push login."""

    SESSION_FILE_NAME = "session.json"

    def __init__(self, session_dir: Path | str) -> None:
        self.session_dir = Path(session_dir)
        self.session_path = self.session_dir / self.SESSION_FILE_NAME

    def load_session(self) -> ZaloSessionTuple | None:
        """Loads and validates a saved session tuple from disk."""
        if not self.session_path.is_file():
            return None
        try:
            with open(self.session_path, encoding="utf-8") as f:
                data = json.load(f)
            tup = ZaloSessionTuple.from_dict(data)
            return tup if tup.is_valid() else None
        except _AUTH_IO_ERRORS as exc:
            logger.warning("[zalo_auth] Failed to read session from %s: %s", self.session_path, exc)
            return None

    def save_session(self, session: ZaloSessionTuple) -> None:
        """Atomically persists a session tuple to disk with 0o600 permissions."""
        self.session_dir.mkdir(parents=True, exist_ok=True)
        temp_path = self.session_path.with_suffix(".tmp")
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(session.to_dict(), f, indent=2, ensure_ascii=False)
            if hasattr(os, "chmod"):
                try:
                    os.chmod(temp_path, 0o600)
                except OSError:
                    pass
            temp_path.replace(self.session_path)
            logger.info("[zalo_auth] Saved session tuple to %s", self.session_path)
        except _AUTH_IO_ERRORS as exc:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            logger.error("[zalo_auth] Could not persist session: %s", exc)

    def harvest_from_browser_context(self, context: Any, page: Any | None = None) -> ZaloSessionTuple | None:
        """Extracts `{cookie, imei, userAgent}` from an authenticated browser context."""
        try:
            cookies: list[dict[str, Any]] = []
            try:
                cookies = context.cookies(["https://chat.zalo.me", "https://zalo.me"])
            except _AUTH_IO_ERRORS as exc:
                logger.debug("[zalo_auth] Scoped cookie query failed: %s", exc)

            has_zpw_sek = any(c.get("name") == "zpw_sek" for c in cookies)
            if not has_zpw_sek:
                try:
                    cookies = context.cookies()
                    has_zpw_sek = any(c.get("name") == "zpw_sek" for c in cookies)
                except _AUTH_IO_ERRORS as exc:
                    logger.debug("[zalo_auth] Unscoped cookie query failed: %s", exc)

            if not has_zpw_sek:
                logger.debug("[zalo_auth] zpw_sek cookie not found in browser context.")
                return None

            imei = ""
            user_agent = ""
            if page is not None:
                try:
                    imei = page.evaluate(
                        "() => localStorage.getItem('z_uuid') || localStorage.getItem('sh_z_uuid') || ''"
                    )
                except _AUTH_IO_ERRORS as exc:
                    logger.debug("[zalo_auth] Could not read IMEI from localStorage: %s", exc)
                try:
                    user_agent = page.evaluate("() => navigator.userAgent")
                except _AUTH_IO_ERRORS as exc:
                    logger.debug("[zalo_auth] Could not read navigator.userAgent: %s", exc)

            if not user_agent:
                user_agent = (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                )

            clean_cookies = []
            for c in cookies:
                c_dict = dict(c)
                exp = c_dict.get("expires")
                if isinstance(exp, (int, float)) and exp > 0:
                    if exp < 1e11:
                        c_dict["expires"] = int(exp * 1000)
                elif exp in (-1, None):
                    c_dict.pop("expires", None)
                if isinstance(c_dict.get("domain"), str) and c_dict["domain"].startswith("."):
                    c_dict["domain"] = c_dict["domain"].lstrip(".")
                clean_cookies.append(c_dict)

            tup = ZaloSessionTuple(
                cookie=clean_cookies,
                imei=imei or "zalo-connect-harvested-device",
                user_agent=user_agent,
                updated_at=int(time.time() * 1000),
            )
            self.save_session(tup)
            return tup
        except _AUTH_IO_ERRORS as exc:
            logger.warning("[zalo_auth] Error harvesting session from browser context: %s", exc)
            return None

    def check_session_liveness(self, session: ZaloSessionTuple | None = None, timeout: int = 10) -> bool:
        """
        Lightweight zero-browser session liveness check.
        Sends an HTTP GET to https://chat.zalo.me/ with stored cookies and verifies
        no redirect to id.zalo.me occurs.
        """
        sess = session or self.load_session()
        if not sess or not sess.is_valid():
            return False

        cookie_header = sess.get_cookie_header()
        if not cookie_header or "zpw_sek" not in cookie_header:
            return False

        try:
            req = urllib.request.Request(
                "https://chat.zalo.me/",
                headers={
                    "User-Agent": sess.user_agent,
                    "Cookie": cookie_header,
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                return ("id.zalo.me" not in final_url) and (resp.status == 200)
        except _AUTH_IO_ERRORS as exc:
            logger.debug("[zalo_auth] Session liveness probe failed: %s", exc)
            return False
