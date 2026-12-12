"""Tests for the zalo-connect CLI commands."""

from __future__ import annotations

import json

import pytest

from zalo_connect.cli import main


def test_cli_engines_output(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["engines"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    names = {e["name"] for e in payload["engines"]}
    assert names == {"web", "desktop", "android", "zca"}


def test_cli_doctor_output(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["doctor"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert "prerequisites" in payload
    assert set(payload["engines"].keys()) == {"web", "desktop", "android", "zca"}


def test_cli_status_all_output(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["--engine", "all", "status"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload["engines"].keys()) == {"web", "desktop", "android", "zca"}
