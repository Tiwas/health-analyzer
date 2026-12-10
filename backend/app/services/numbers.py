from __future__ import annotations

import math
from datetime import date
from typing import Any

BP_SYSTOLIC_MIN = 50.0
BP_SYSTOLIC_MAX = 300.0
BP_DIASTOLIC_MIN = 20.0
BP_DIASTOLIC_MAX = 200.0


def optional_float(val: Any) -> float | None:
    """Convert non-None values to float while preserving None as missing data."""
    return float(val) if val is not None else None


def parse_iso_date_prefix(raw: Any) -> str | None:
    """Parse and validate a YYYY-MM-DD prefix from an ISO date or timestamp string."""
    if not isinstance(raw, str) or len(raw) < 10:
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
    num = float(val)
    return num if math.isfinite(num) else None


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
