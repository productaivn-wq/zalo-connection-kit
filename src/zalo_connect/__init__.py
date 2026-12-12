"""Zalo Connection Kit — Multi-engine Zalo connection setup and management SDK."""

from zalo_connect.auth import ZaloSessionHarvester, ZaloSessionTuple
from zalo_connect.client import DEFAULT_PORTS, ZaloConnectionClient, normalize_engine, resolve_engine_port
from zalo_connect.exceptions import (
    AuthRequiredError,
    EgressGateViolationError,
    SidecarUnavailableError,
    TargetNotFoundError,
    ZaloConnectionError,
)
from zalo_connect.manager import EngineHealthReport, ZaloConnectionManager

__all__ = [
    "DEFAULT_PORTS",
    "AuthRequiredError",
    "EgressGateViolationError",
    "EngineHealthReport",
    "SidecarUnavailableError",
    "TargetNotFoundError",
    "ZaloConnectionClient",
    "ZaloConnectionError",
    "ZaloConnectionManager",
    "ZaloSessionHarvester",
    "ZaloSessionTuple",
    "normalize_engine",
    "resolve_engine_port",
]

__version__ = "1.0.0"
