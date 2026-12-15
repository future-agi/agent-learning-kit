"""Shared exception types for the ``fi.alk.bench`` package."""

from __future__ import annotations


class BenchError(ValueError):
    """Raised for malformed bench suites or invalid harness arguments."""
