"""Part-status lists come from one table (Tracker/models/part_status_meaning.py).

Three bugs of one round were INSTALLED missing from a hand-kept list (ended, not holdable,
delivered — shop-floor round 3, 2026-12-15). This fails on a hand-written list of two or
more part statuses outside the table, so the next copy is caught when it is written, not
when the next status is added. A list that is genuinely one place's own question goes in
ALLOWED with why — or, better, a named derivation in the table.
"""
import re
from pathlib import Path

from django.test import SimpleTestCase

from Tracker.models import PartsStatus

ROOT = Path(__file__).resolve().parents[1]           # Tracker/
HOME = ROOT / "models" / "part_status_meaning.py"
SKIP_DIRS = {"tests", "migrations", "management", "__pycache__"}

CODES = {c for c, _ in PartsStatus.choices}
# `PartsStatus.X, PartsStatus.Y` (or the file's `S` alias), anywhere.
ENUM_PAIR = re.compile(r"\b(?:PartsStatus|S)\.([A-Z_]+)\s*,\s*(?:PartsStatus|S)\.([A-Z_]+)")
# A literal of string codes read against a part's status.
STRING_LIST = re.compile(
    r"part_status(?:__in\s*=\s*|\s+(?:not\s+)?in\s+)[\(\[\{]\s*((?:['\"][A-Z_]+['\"]\s*,?\s*)+)[\)\]\}]")

# (path relative to Tracker/, a fragment of the line) -> why it stays.
ALLOWED = {
    ("services/mes/part_status.py", "IMPORTABLE_STATUSES"):
        "the statuses an import may start a unit at — the import's own choice, not a meaning",
    ("services/qms/disposition.py", "ROUTABLE_STATUSES"):
        "a disposition routes a part still waiting on it (held, or not yet started) — its own rule",
    ("viewsets/mes_lite.py", "part_status__in=['PENDING', 'IN_PROGRESS', 'AWAITING_QA', 'REWORK_NEEDED'"):
        "a hand 'needs QA' filter — batch 39 D replaces it with qa_status.with_qa_passed",
}


def _offences():
    out = []
    for path in ROOT.rglob("*.py"):
        if path == HOME or SKIP_DIRS & set(path.relative_to(ROOT).parts):
            continue
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        for no, line in enumerate(text.splitlines(), 1):
            hits = [m for m in ENUM_PAIR.finditer(line) if {m.group(1), m.group(2)} <= CODES]
            for m in STRING_LIST.finditer(line):
                codes = set(re.findall(r"['\"]([A-Z_]+)['\"]", m.group(1)))
                if len(codes) >= 2 and codes <= CODES:
                    hits.append(m)
            if hits and not any(r == rel and frag in line for (r, frag) in ALLOWED):
                out.append(f"{rel}:{no}: {line.strip()}")
    return out


class PartStatusListLintTests(SimpleTestCase):

    def test_no_hand_written_part_status_lists(self):
        self.assertEqual(_offences(), [],
                         "read the table (Tracker/models/part_status_meaning.py), or add a "
                         "named derivation there; a true one-off goes in ALLOWED with why")

    def test_every_status_is_in_the_table(self):
        from Tracker.models.part_status_meaning import STATUS_PROPERTIES
        self.assertEqual(set(STATUS_PROPERTIES), CODES)

    def test_installed_is_ended_delivered_and_not_holdable(self):
        from Tracker.models import part_status_meaning as m
        self.assertIn("INSTALLED", m.ENDED)
        self.assertIn("INSTALLED", m.DELIVERED)
        self.assertIn("INSTALLED", m.NOT_HOLDABLE)
        self.assertIn("DISMANTLED", m.NOT_HOLDABLE)
