"""Tests for Desktop Win32 and Android AVD sidecar pure logic and safety gates."""

from __future__ import annotations

from zalo_connect.sidecars.android_avd import server as and_srv
from zalo_connect.sidecars.desktop_win32 import server as desk_srv


def test_desktop_egress_and_header_guards() -> None:
    ok, code, _, _ = desk_srv.validate_desktop_egress("Cloud của tôi", "Safe test", is_test=True)
    assert ok is True and code == 200

    ok, code, err, _ = desk_srv.validate_desktop_egress("*", "Broadcast", is_test=False)
    assert ok is False and code == 404 and err == "TARGET_NOT_FOUND"

    ok, code, err, _ = desk_srv.validate_desktop_egress("External Contact", "Test", is_test=True)
    assert ok is False and code == 403 and err == "EGRESS_GATE_VIOLATION"

    ok, code, err, _ = desk_srv.validate_desktop_egress("Team Group", "Open http://127.0.0.1:8000")
    assert ok is False and code == 403 and err == "EGRESS_GATE_VIOLATION"

    assert desk_srv.verify_header_match(["Đội Kỹ Thuật"], "Doi Ky Thuat") is True
    assert desk_srv.verify_header_match(["Đội Kỹ Thuật"], "Marketing") is False


def test_android_tablet_geometry_and_sandbox_guards() -> None:
    # 1200x1920 @ 240dpi => sw = 1200 * 160 / 240 = 800dp (tablet)
    assert and_srv.calculate_sw_dp(1200, 1920, 240) == 800.0
    assert and_srv.is_tablet_geometry(1200, 1920, 240) is True

    # 1080x2400 @ 420dpi => sw = 411.43dp (phone, not tablet)
    assert and_srv.is_tablet_geometry(1080, 2400, 420) is False

    assert and_srv.is_protected_sandbox_target("Cloud của tôi") is False
    assert and_srv.is_protected_sandbox_target("do_not_probe") is True
