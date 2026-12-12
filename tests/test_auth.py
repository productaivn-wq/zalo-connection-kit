"""Tests for zalo_connect.auth (ZaloSessionTuple and ZaloSessionHarvester)."""

from __future__ import annotations

from pathlib import Path

from zalo_connect.auth import ZaloSessionHarvester, ZaloSessionTuple


def test_session_tuple_toughcookie_expiry_normalization() -> None:
    tup = ZaloSessionTuple.from_dict(
        {
            "cookie": [
                {"name": "zpw_sek", "value": "tok123", "expires": 1800000000},
                {"name": "session_only", "value": "abc", "expires": -1},
                {"name": "already_ms", "value": "xyz", "expires": 1800000000000},
            ],
            "imei": "device-imei-001",
            "userAgent": "Mozilla/5.0 Test",
        }
    )
    assert tup.is_valid() is True
    assert isinstance(tup.cookie, list)
    assert tup.cookie[0]["expires"] == 1800000000 * 1000
    assert "expires" not in tup.cookie[1]
    assert tup.cookie[2]["expires"] == 1800000000000
    assert "zpw_sek=tok123" in tup.get_cookie_header()


def test_session_tuple_validation_rejects_missing_secrets() -> None:
    assert ZaloSessionTuple(cookie="", imei="abc", user_agent="ua").is_valid() is False
    assert ZaloSessionTuple(cookie="foo=bar", imei="abc", user_agent="ua").is_valid() is False
    assert ZaloSessionTuple(cookie="zpw_sek=ok", imei="", user_agent="ua").is_valid() is False
    assert ZaloSessionTuple(cookie="zpw_sek=ok", imei="imei1", user_agent="ua").is_valid() is True
    assert ZaloSessionTuple(cookie={"zpw_sek": "ok"}, imei="imei1", user_agent="ua").is_valid() is True


def test_harvester_atomic_save_and_reload(tmp_path: Path) -> None:
    harvester = ZaloSessionHarvester(tmp_path / "session_store")
    assert harvester.load_session() is None

    original = ZaloSessionTuple(
        cookie=[{"name": "zpw_sek", "value": "secret_val", "domain": "chat.zalo.me"}],
        imei="imei-xyz-99",
        user_agent="Mozilla/5.0 UnitTest",
    )
    harvester.save_session(original)
    assert harvester.session_path.is_file()

    reloaded = harvester.load_session()
    assert reloaded is not None
    assert reloaded.imei == "imei-xyz-99"
    assert reloaded.user_agent == "Mozilla/5.0 UnitTest"
    assert reloaded.is_valid() is True
    assert reloaded.get_cookie_header() == "zpw_sek=secret_val"
