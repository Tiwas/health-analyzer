from __future__ import annotations

import math
import re
from datetime import date
from typing import Any

BP_SYSTOLIC_MIN = 50.0
BP_SYSTOLIC_MAX = 300.0
BP_DIASTOLIC_MIN = 20.0
BP_DIASTOLIC_MAX = 200.0

# SQLite stores integers as signed 64-bit values; binding a larger Python int raises OverflowError.
SQLITE_INT_MIN = -(2**63)
SQLITE_INT_MAX = 2**63 - 1

_ISO_DATE_PREFIX = re.compile(r"\d{4}-\d{2}-\d{2}")


def optional_float(val: Any) -> float | None:
    """Convert non-None values to float while preserving None as missing data."""
    return float(val) if val is not None else None


def parse_iso_date_prefix(raw: Any) -> str | None:
    """Parse and validate a YYYY-MM-DD prefix from an ISO date or timestamp string.

    The prefix must be in extended YYYY-MM-DD form: date.fromisoformat alone also accepts compact
    (20261210) and ISO week (2026-W50-1) dates, which would create malformed date keys.
    """
    if not isinstance(raw, str) or not _ISO_DATE_PREFIX.match(raw):
        return None
    prefix = raw[:10]
    try:
        date.fromisoformat(prefix)
    except ValueError:
        return None
    return prefix


def strict_finite_number(val: Any) -> float | None:
    """Return a finite float only for actual int/float values (rejecting bools, strings, NaN, inf)."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        num = float(val)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def sqlite_safe_number(val: Any) -> int | float | None:
    """Return an int or float that SQLite can store, or None for bools, non-numbers, non-finite or out-of-range values."""
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if SQLITE_INT_MIN <= val <= SQLITE_INT_MAX else None
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    return None


def sqlite_safe_int(val: Any) -> int | None:
    """Return val truncated to an int (like int()) that SQLite can store, or None when it is not a usable number."""
    num = sqlite_safe_number(val)
    if num is None:
        return None
    truncated = int(num)
    return truncated if SQLITE_INT_MIN <= truncated <= SQLITE_INT_MAX else None


def validate_blood_pressure(systolic: Any, diastolic: Any) -> tuple[float, float] | None:
    """Validate a blood pressure pair (mmHg): finite numbers, 50-300 sys, 20-200 dia, dia < sys."""
    sys_num = strict_finite_number(systolic)
    dia_num = strict_finite_number(diastolic)
    if sys_num is None or dia_num is None:
        return None
    if not (BP_SYSTOLIC_MIN <= sys_num <= BP_SYSTOLIC_MAX):
        return None
    if not (BP_DIASTOLIC_MIN <= dia_num <= BP_DIASTOLIC_MAX):
        return None
    if dia_num >= sys_num:
        return None
    return sys_num, dia_num
