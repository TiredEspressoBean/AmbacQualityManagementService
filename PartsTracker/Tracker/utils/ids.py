"""Reading a whole-number id from text (a query parameter, a stored list)."""
from __future__ import annotations

import re

_WHOLE = re.compile(r"[0-9]+")


def whole_number(value) -> int | None:
    """`value` as a non-negative int when it is written in ASCII digits, else None.
    str.isdigit() also accepts digits int() refuses ('²'), which reached the query and
    500ed; this is the one test the id parsers use."""
    text = str(value).strip() if value is not None else ""
    return int(text) if _WHOLE.fullmatch(text) else None
