"""Which lots count is decided in one place: MaterialLot's QuerySet.

`MaterialLot.objects…our_stock(customer_id)` — our own stock, plus that customer's
free-issue lots for their job — and `.on_hand()` (accepted or in use; the
`MaterialLot.ON_HAND_STATUSES` constant where a status is checked on an instance). The
inventory hunt of 2026-12-08 found the customer-stock rule fixed in scheduling on 12/07
still missing in requirements and staging, because each path had its own copy.

This fails on a hand-written copy of either rule outside the models, so the next path
written gets the rule by calling it rather than by remembering it. Tests, migrations and
the seed / demo-data commands are exempt (as the plant-clock lint exempts them).
"""
import os
import re

from django.test import SimpleTestCase

OUR_STOCK = re.compile(r"(?<![_\w])owner__isnull\s*=\s*True|[\"']owner__isnull[\"']\s*:\s*True")
ON_HAND = re.compile(
    r"status__in\s*=\s*[\(\[]\s*['\"]ACCEPTED['\"]\s*,\s*['\"]IN_USE['\"]\s*,?\s*[\)\]]")


def _app_code():
    root = os.path.join(os.path.dirname(__file__), '..')
    for dirpath, _, files in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        parts = rel_dir.split(os.sep)
        if any(p in parts for p in ('tests', 'migrations', '__pycache__', 'models')) \
                or rel_dir.startswith(os.path.join('management', 'commands')):
            continue
        for fn in files:
            if fn.endswith('.py'):
                path = os.path.join(dirpath, fn)
                with open(path, encoding='utf-8') as fh:
                    yield os.path.relpath(path, root).replace(os.sep, '/'), fh.read()


class StockRuleLintTests(SimpleTestCase):
    def _hits(self, pattern):
        found = []
        for rel, text in _app_code():
            for m in pattern.finditer(text):
                n = text.count('\n', 0, m.start()) + 1
                found.append(f"{rel}:{n}: {text.splitlines()[n - 1].strip()}")
        return found

    def test_our_stock_is_read_through_the_model(self):
        found = self._hits(OUR_STOCK)
        self.assertFalse(found, (
            "Our-stock written by hand. Use MaterialLot.objects…our_stock(customer_id) "
            "(a lot reached through a link names its owner, e.g. material_lot__owner__isnull):\n  "
            + "\n  ".join(found)))

    def test_on_hand_is_read_through_the_model(self):
        found = self._hits(ON_HAND)
        self.assertFalse(found, (
            "On-hand statuses written by hand. Use MaterialLot.objects…on_hand(), or "
            "MaterialLot.ON_HAND_STATUSES:\n  " + "\n  ".join(found)))
