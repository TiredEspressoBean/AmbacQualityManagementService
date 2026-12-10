"""How a quantity reads to a person — the one formatter, for documents and the plan rows
services build for them (reports/adapters/base re-exports it)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation


def quantity_text(value) -> str:
    """A quantity as a person writes it: 40, 2.5 — never "40.0000" (a Decimal's stored
    places), "4E+1" (normalize()), or "0.30000000000000004" (a float sum). Empty for
    None. Floats go through their shortest repr, so float noise from a sum is shown as
    the number it stands for only when it is exactly representable; callers that add
    quantities do it in Decimal (reports hunt 2b, B1/B6/B7)."""
    if value is None:
        return ""
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    text = f"{d:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text
