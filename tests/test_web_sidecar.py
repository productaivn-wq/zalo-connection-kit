"""Tests for the Headless Web Chromium CDP sidecar (multi-account registry, safety gates, HTTP API)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from zalo_connect.sidecars.web_cdp import server as web_srv


def test_multi_account_profile_registry_isolation(tmp_path: Path) -> None:
    reg = web_srv.ZaloAccountProfileRegistry(profiles_root=tmp_path, base_cdp_port=53180)
    default_prof = reg.resolve_profile("default")
    work_prof = reg.resolve_profile("work", label="Work Account")
    ops_prof = reg.resolve_profile("ops-team", label="Ops Account")

    assert default_prof["cdp_port"] == 53180
    assert work_prof["cdp_port"] == 53181
    assert ops_prof["cdp_port"] == 53182
    assert default_prof["profile_dir"] != work_prof["profile_dir"]

    # Re-loading from persisted profiles_registry.json preserves slots & ports
    reg2 = web_srv.ZaloAccountProfileRegistry(profiles_root=tmp_path, base_cdp_port=53180)
    listed = {p["account_id"]: p for p in reg2.list_profiles()}
    assert listed["work"]["cdp_port"] == 53181
    assert listed["ops-team"]["label"] == "Ops Account"

    # Rejects path traversal / invalid account IDs
    for bad in ("../escape", "bad/slash", "bad\\slash", "", "   "):
        with pytest.raises(ValueError):
            reg.validate_account_id(bad)


def test_web_egress_and_header_verification() -> None:
    allowed, code, _, _ = web_srv.validate_web_egress("Cloud của tôi", "Test ping", is_test=True)
    assert allowed is True and code == 200

    allowed, code, err, _ = web_srv.validate_web_egress("Real Colleague", "Test ping", is_test=True)
    assert allowed is False and code == 403 and err == "GW-EGRESS-01_SANDBOX_VIOLATION"

    allowed, code, err, _ = web_srv.validate_web_egress("do_not_probe", "Hi", is_test=False)
    assert allowed is False and code == 403 and err == "GW-EGRESS-01_FORBIDDEN_TARGET"

    allowed, code, err, _ = web_srv.validate_web_egress(
        "Colleague", "Check http://localhost:3000/app", is_test=False
    )
    assert allowed is False and code == 403 and err == "GW-EGRESS-01_LOCALHOST_URL"

    assert web_srv.verify_header_match(["Cloud của tôi"], "Cloud cua toi\nLuu tru") is True
    assert web_srv.verify_header_match(["Nhóm Dự Án"], "Nhom Du An\n12 members") is True
    assert web_srv.verify_header_match(["Nhóm Dự Án"], "Completely Different Chat") is False


def test_web_sidecar_live_http_endpoints(tmp_path: Path) -> None:
    prev_registry = web_srv.ZaloWebController._REGISTRY
    web_srv.ZaloWebController.set_registry(
        web_srv.ZaloAccountProfileRegistry(profiles_root=tmp_path, base_cdp_port=54180)
    )
    srv = web_srv.create_server(host="127.0.0.1", port=0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        assert health["engine"] == "zalo_web_sidecar"

        # Register a new account via POST /accounts
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/accounts",
            data=json.dumps({"account": "qa_bot", "label": "QA Profile"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            created = json.loads(resp.read().decode("utf-8"))
        assert created["success"] is True
        assert created["profile"]["account_id"] == "qa_bot"

        # Verify POST /send enforces sandbox block (HTTP 403)
        bad_send = urllib.request.Request(
            f"http://127.0.0.1:{port}/send",
            data=json.dumps({"target": "Someone Else", "message": "test", "isTest": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_send, timeout=3)
        assert exc_info.value.code == 403
    finally:
        srv.shutdown()
        srv.server_close()
        web_srv.ZaloWebController._REGISTRY = prev_registry
