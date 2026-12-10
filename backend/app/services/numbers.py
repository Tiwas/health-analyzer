from __future__ import annotations

from typing import Any


def optional_float(val: Any) -> float | None:
    """Convert non-None values to float while preserving None as missing data."""
    return float(val) if val is not None else None
