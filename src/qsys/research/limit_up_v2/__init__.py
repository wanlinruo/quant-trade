"""Limit-up v2 research engine: dual-pool microstructure features and multi-head experts.

This package is strictly isolated from the frozen Issue #210/#212 production
shadow pipeline and never writes to live/paper state or ``strategies/``.
"""

from __future__ import annotations

SCHEMA_VERSION = 2

__all__ = ["SCHEMA_VERSION"]
