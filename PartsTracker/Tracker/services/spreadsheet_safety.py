"""Writing database values into files someone will open in a spreadsheet.

A value that starts like a formula is run as one when the file is opened. Our exports
and import templates carry text anyone can type — a part note, a company name — so
without care, `=HYPERLINK("http://…","Open")` in a field becomes a live link, and worse
payloads have been used against spreadsheet users for years (CSV / formula injection).

Two formats, two rules:
- **xlsx** (openpyxl): only a leading `=` makes a formula, and openpyxl will store it as
  one. Forcing such cells to text is enough, and shows the value exactly as typed.
- **csv**: Excel evaluates a cell starting `=`, `+`, `-`, `@`, tab or carriage return.
  The standard guard is a leading apostrophe, which Excel reads as "this is text".
  A plain number (`-5`, `+3.2`) is left alone — it is a number, not a formula.
"""
from __future__ import annotations

import re
from uuid import UUID

_FORMULA_START = ('=', '+', '-', '@', '\t', '\r')
_PLAIN_NUMBER = re.compile(r'^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$')


def csv_safe(value):
    """`value` for a CSV cell, neutralised if it would start a formula."""
    if isinstance(value, str) and value.startswith(_FORMULA_START) \
            and not _PLAIN_NUMBER.match(value):
        return "'" + value
    return value


def csv_unguard(value):
    """csv_safe undone, for an import: the one leading apostrophe it adds — before text
    that would start a formula — comes off, so an exported file loads back unchanged
    (`'-40 SEAL` is `-40 SEAL`). Any other apostrophe is the user's and stays."""
    if isinstance(value, str) and value.startswith("'"):
        rest = value[1:]
        if rest.startswith(_FORMULA_START) and not _PLAIN_NUMBER.match(rest):
            return rest
    return value


def xlsx_bytes(df, sheet_name: str) -> bytes:
    """A pandas DataFrame as an .xlsx file, every data cell written by write_cell — the
    xlsx rule (text forced where it would start a formula), not csv_safe's apostrophe,
    which a spreadsheet shows literally in an xlsx."""
    import io
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name[:31]
    for c, name in enumerate(df.columns, start=1):
        write_cell(ws, 1, c, name)
    import pandas as pd
    for r, row in enumerate(df.itertuples(index=False), start=2):
        for c, value in enumerate(row, start=1):
            try:
                blank = pd.isna(value)
            except (TypeError, ValueError):
                blank = False
            write_cell(ws, r, c, None if blank is True else value)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def write_cell(ws, row: int, column: int, value):
    """`ws.cell(row, column, value)` that never turns DATA into a formula.

    Only for values that came from the database or a user. A cell the export builds as
    a formula on purpose (a lookup it computes) must be written with `ws.cell` directly.
    """
    if isinstance(value, UUID):
        value = str(value)  # openpyxl refuses a UUID outright
    cell = ws.cell(row=row, column=column, value=value)
    if isinstance(value, str) and value.startswith('='):
        cell.data_type = 's'
    return cell
