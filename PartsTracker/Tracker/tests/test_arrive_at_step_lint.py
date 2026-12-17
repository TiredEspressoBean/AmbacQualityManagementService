"""A part arrives at a step one way: services.mes.parts.arrive_at_step.

Paths that put a part at a step each set it their own way — a split's placing, a
rollback, a rework routing, MRB, a correction — and some kept the sampling judged at the
step before (shop floor round 4, 6). This fails on a step written by hand in the services,
so the next path written calls the one function, the way the plant-clock lint works.

A write that isn't an arrival (clearing the step: `= None`), or that must split the two
halves (a lot moved as a cohort, then judged), says so with `arrive-ok:` on the line or
the two above it.
"""
import os
import re

from django.test import SimpleTestCase

PATTERN = re.compile(r"\b(?!self\b)\w+\.step\s*=(?!=)(?!\s*None\b)")


def _services():
    root = os.path.join(os.path.dirname(__file__), '..', 'services')
    for dirpath, _, files in os.walk(root):
        for fn in sorted(files):
            if fn.endswith('.py'):
                path = os.path.join(dirpath, fn)
                with open(path, encoding='utf-8') as fh:
                    yield os.path.relpath(path, root), fh.read().splitlines()


class ArriveAtStepLintTests(SimpleTestCase):

    def test_parts_arrive_at_a_step_through_arrive_at_step(self):
        found = []
        for rel, lines in _services():
            for i, line in enumerate(lines):
                code = line.split('#', 1)[0]
                if not PATTERN.search(code):
                    continue
                window = lines[max(0, i - 2):i + 1]
                if any('arrive-ok' in w for w in window):
                    continue
                found.append(f"services/{rel}:{i + 1}: {line.strip()}")
        self.assertFalse(found, (
            "A part's step written by hand. Put the part at the step with "
            "services.mes.parts.arrive_at_step (it judges sampling there too), or mark a "
            "write that isn't an arrival with `arrive-ok: <why>`:\n  " + "\n  ".join(found)))
