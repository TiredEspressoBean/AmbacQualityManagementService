"""What a disposition row is, is read in one place: ncr.disposition_reading.

The printed reports each re-derived it from the row's type — `disposition_type or None`,
"Undecided" when the type was blank — and never read what the services record: a row
closed moot under another decision, a whole-lot request nobody has confirmed, a declined
request, a rollback's settlement. A closed moot row printed "Awaiting decision" on the
NCR report and "Undecided · Closed" on the traveler (reports hunt r1 round 3).

This fails on a hand-written reading of a row's type in the report adapters, so the next
report written gets the reading by calling it — the way the plant-clock lint works.
"""
import os
import re

from django.test import SimpleTestCase

PATTERNS = (
    re.compile(r"disposition_type\s+or\s+None"),
    # "Undecided"-style: the type's label, else a word for a blank type.
    re.compile(r"if\s+[\w.]+\.disposition_type\s+else\s+['\"]"),
)


def _adapters():
    root = os.path.join(os.path.dirname(__file__), '..', 'reports', 'adapters')
    for fn in sorted(os.listdir(root)):
        if fn.endswith('.py'):
            path = os.path.join(root, fn)
            with open(path, encoding='utf-8') as fh:
                yield fn, fh.read()


class DispositionReadingLintTests(SimpleTestCase):

    def test_report_adapters_read_a_row_through_disposition_reading(self):
        found = []
        for fn, text in _adapters():
            for pattern in PATTERNS:
                for m in pattern.finditer(text):
                    n = text.count('\n', 0, m.start()) + 1
                    found.append(f"reports/adapters/{fn}:{n}: {text.splitlines()[n - 1].strip()}")
        self.assertFalse(found, (
            "A disposition row's state re-derived from its type. Use "
            "services.qms.ncr.disposition_reading(d) — its kind and label:\n  "
            + "\n  ".join(found)))
