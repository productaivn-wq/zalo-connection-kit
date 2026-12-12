"""Standalone exceptions for zalo-connection-kit."""

from __future__ import annotations


class ZaloConnectionError(Exception):
    """Base exception for Zalo connection management errors."""


class SidecarUnavailableError(ZaloConnectionError, ConnectionError):
    """Raised when a local Zalo sidecar daemon cannot be reached or started."""


class AuthRequiredError(ZaloConnectionError):
    """Raised when the active Zalo engine requires QR scan or session login."""


class EgressGateViolationError(ZaloConnectionError):
    """Raised when an outbound send violates sandbox, blocklist, or localhost URL rules."""


class TargetNotFoundError(ZaloConnectionError):
    """Raised when a target conversation cannot be resolved or fails recipient-lock verification."""
