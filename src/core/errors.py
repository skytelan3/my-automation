"""Shared base exception types for my-automation core infrastructure."""

from __future__ import annotations


class ChannelError(RuntimeError):
    """Base error raised when an interaction channel adapter fails."""
