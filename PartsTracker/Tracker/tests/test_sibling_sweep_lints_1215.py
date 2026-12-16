"""Lints from the 12/15 sibling sweeps (batch 39). Each rule has one home; these fail on a
hand-written copy outside it, so a sibling written later is caught when it's written.
A real one-off goes in its ALLOWED with why.

A. QualityReports filtered by status read live reports (QualityReportsQuerySet.live).
C. A visit's verdict comes from visit_verdict, not `.status` off visit_reports().first().
D. "Needs QA" is qa_status.needing_qa / with_qa_passed, not an exclude on any PASS ever.
E. Routine readings in reports, viewsets and SPC end in `.counting()`.
F. "At the dock" is MaterialLot.AT_DOCK, not a status tuple with QUARANTINE in it.
G. "Goes back to its customer" is Core.returns_to_customer, not a REPAIR_RETURN test.
H. A core's gone stages are core.GONE_STAGES, not a hand tuple.
"""
import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[1]           # Tracker/
SKIP_DIRS = {"tests", "migrations", "management", "__pycache__"}
APP_DIRS = ("services", "reports", "viewsets", "models", "serializers", "signals.py", "filters.py")


def _files(dirs=APP_DIRS):
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT)
        if SKIP_DIRS & set(rel.parts) or rel.parts[0] not in dirs:
            continue
        yield rel.as_posix(), path.read_text(encoding="utf-8")


def _statement(text, start, limit=900):
    """The expression starting at `start`: through its balanced brackets, then on while
    the next line continues the chain (a leading `.`)."""
    depth, i, n = 0, start, min(len(text), start + limit)
    while i < n:
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                break
        elif ch == "\n" and depth == 0:
            rest = text[i + 1:i + 200].lstrip()
            if not rest.startswith("."):
                break
        i += 1
    return text[start:i]


def _line(text, pos):
    return text.count("\n", 0, pos) + 1


def _in_comment(text, pos):
    """The match sits after a `#` on its line (a comment naming the thing it isn't)."""
    return "#" in text[text.rfind("\n", 0, pos) + 1:pos]


def _near(text, pos, marker):
    """`marker` (e.g. '# live-ok:') on the match's line or the three lines above it."""
    lines = text.splitlines()
    no = _line(text, pos)
    return any(marker in lines[k] for k in range(max(0, no - 4), min(len(lines), no + 1)))


def _report(found, rule):
    return f"{rule}:\n  " + "\n  ".join(found)


# --- A ---------------------------------------------------------------------------------------

REPORT_ROOT = re.compile(r"QualityReports\.(?:objects|unscoped|all_tenants)\b"
                         r"|qs_for_user\(QualityReports\)|\berror_reports\.")
STATUS_FILTER = re.compile(r"\bstatus(?:__in)?\s*=")
ALLOWED_A = {
    # (path, fragment of the statement) -> why
    ("services/qms/quality_report.py", "pk=report.pk, resolved_at__isnull=True"):
        "claims one report's first resolution by id — not a count",
}


class LiveReportsLintTests(SimpleTestCase):
    def test_status_filters_read_live_reports(self):
        found = []
        for rel, text in _files():
            for m in REPORT_ROOT.finditer(text):
                if _in_comment(text, m.start()):
                    continue
                stmt = _statement(text, m.start())
                if not STATUS_FILTER.search(stmt) or re.match(r"[\w.()]*?\.(?:get_or_)?create\(", stmt):
                    continue   # a create sets a status; it doesn't filter on one
                if ".live()" in stmt or "superseded_at" in stmt or _near(text, m.start(), "reports-ok:"):
                    continue
                if any(r == rel and frag in stmt for (r, frag) in ALLOWED_A):
                    continue
                found.append(f"{rel}:{_line(text, m.start())}: {stmt.splitlines()[0].strip()}")
        self.assertFalse(found, _report(found, "A QualityReports status filter without .live() "
                                               "(or a '# reports-ok: why')"))


# --- C ---------------------------------------------------------------------------------------

FIRST_STATUS = re.compile(r"visit_reports\([^)]*\)[^\n]*?\.first\(\)\s*\.status\b"
                          r"|visit_reports\([^)]*\)[^\n]*?\.first\(\)")


class VisitVerdictLintTests(SimpleTestCase):
    def test_no_status_off_the_latest_visit_report(self):
        found = []
        for rel, text in _files():
            for m in FIRST_STATUS.finditer(text):
                found.append(f"{rel}:{_line(text, m.start())}: {m.group(0).strip()}")
        self.assertFalse(found, _report(found, "A visit's latest report read as its verdict — "
                                               "use quality_report.visit_verdict (worst wins)"))


# --- D ---------------------------------------------------------------------------------------

HAND_NEEDS_QA = re.compile(r"\.exclude\(\s*error_reports__status(?:__in)?\s*=")


class NeedsQaLintTests(SimpleTestCase):
    def test_no_hand_written_needs_qa(self):
        found = [f"{rel}:{_line(text, m.start())}" for rel, text in _files()
                 for m in HAND_NEEDS_QA.finditer(text) if rel != "services/qms/qa_status.py"]
        self.assertFalse(found, _report(found, "A hand 'needs QA' (any PASS, ever) — use "
                                               "qa_status.needing_qa"))


# --- E ---------------------------------------------------------------------------------------

READING_ROOT = re.compile(r"StepExecutionMeasurement\.(?:objects|current|unscoped|all_tenants)\b")
ALLOWED_E = {
    ("viewsets/qms.py", ".objects.none()"): "an empty queryset, nothing read",
}


class CountingReadingsLintTests(SimpleTestCase):
    def test_readings_in_reports_viewsets_and_spc_count(self):
        found = []
        for rel, text in _files(("reports", "viewsets", "services")):
            if rel.startswith("services/") and "spc" not in rel:
                continue
            for m in READING_ROOT.finditer(text):
                if _in_comment(text, m.start()):
                    continue
                stmt = _statement(text, m.start())
                if ".counting()" in stmt or _near(text, m.start(), "counting-ok:"):
                    continue
                if any(r == rel and frag in stmt for (r, frag) in ALLOWED_E):
                    continue
                found.append(f"{rel}:{_line(text, m.start())}: {stmt.splitlines()[0].strip()}")
        self.assertFalse(found, _report(found, "Readings without .counting() — a voided "
                                               "capture's reading stays counted"))


# --- F ---------------------------------------------------------------------------------------

TUPLE = re.compile(r"[\(\[\{]\s*((?:['\"][A-Z_]+['\"]\s*,\s*)+['\"][A-Z_]+['\"]\s*,?)\s*[\)\]\}]")
DOCK = {"RECEIVED", "AWAITING_INSPECTION"}
ALLOWED_F = {
    # (path, fragment of the line) -> why
    ("services/mes/inventory.py", "FOLLOW_FROM"):
        "statuses a split-off piece follows its parent from — a transition rule",
    ("services/mes/locations.py", "MOVABLE_LOT_STATUSES"):
        "where a lot may be moved — physical, not a receiving decision",
    ("services/mes/material_lot.py", "locked.status not in"):
        "statuses a lot may be split in — a transition rule",
    ("services/qms/receiving_inspection.py", "_MANUAL_HOLD_FROM"):
        "statuses a person may hold a lot from — a transition rule",
    ("services/mes/inventory.py", 'allowed_from=("AWAITING_INSPECTION", "QUARANTINE")'):
        "statuses a lot may be rejected from — a transition rule",
    ("services/qms/lot_reject.py", 'if lot.status not in ("AWAITING_INSPECTION", "QUARANTINE")'):
        "statuses a receiving reject may be recorded in — a transition rule",
}


class AtDockLintTests(SimpleTestCase):
    def test_at_dock_is_the_lot_rule(self):
        found = []
        for rel, text in _files():
            if rel == "models/mes_standard.py":
                continue
            lines = text.splitlines()
            for m in TUPLE.finditer(text):
                codes = set(re.findall(r"['\"]([A-Z_]+)['\"]", m.group(1)))
                if "QUARANTINE" not in codes or not codes & DOCK:
                    continue
                line = lines[_line(text, m.start()) - 1]
                if any(r == rel and frag in line for (r, frag) in ALLOWED_F):
                    continue
                found.append(f"{rel}:{_line(text, m.start())}: {line.strip()}")
        self.assertFalse(found, _report(found, "A hand 'at the dock' lot tuple — use "
                                               "MaterialLot.AT_DOCK / is_at_dock"))


# --- G ---------------------------------------------------------------------------------------

REPAIR_RETURN_TEST = re.compile(r"fulfilment_mode\s*(?:==|!=)\s*['\"]REPAIR_RETURN['\"]"
                                r"|fulfilment_mode\s*=\s*['\"]REPAIR_RETURN['\"]\s*[,)]")
ALLOWED_G = {
    ("services/reman/core.py", "if fulfilment_mode == 'REPAIR_RETURN':"):
        "creating a core: the mode it's being created with, before there is a Core",
}


class ReturnsToCustomerLintTests(SimpleTestCase):
    def test_goes_back_is_the_core_rule(self):
        found = []
        for rel, text in _files():
            if rel == "models/reman.py":
                continue
            lines = text.splitlines()
            for m in REPAIR_RETURN_TEST.finditer(text):
                line = lines[_line(text, m.start()) - 1]
                if any(r == rel and frag in line for (r, frag) in ALLOWED_G):
                    continue
                found.append(f"{rel}:{_line(text, m.start())}: {line.strip()}")
        self.assertFalse(found, _report(found, "A hand REPAIR_RETURN test — use "
                                               "Core.returns_to_customer"))


# --- H ---------------------------------------------------------------------------------------

GONE = {"RETURNED", "SHIPPED", "RETURNED_UNREPAIRED", "HARVESTED", "SCRAPPED"}
CORE_ONLY = {"RETURNED", "RETURNED_UNREPAIRED", "HARVESTED"}


class GoneStagesLintTests(SimpleTestCase):
    def test_gone_stages_are_the_core_rule(self):
        found = []
        for rel, text in _files():
            if rel == "services/reman/core.py":
                continue
            lines = text.splitlines()
            for m in TUPLE.finditer(text):
                codes = set(re.findall(r"['\"]([A-Z_]+)['\"]", m.group(1)))
                if len(codes & GONE) >= 2 and codes & CORE_ONLY and codes <= GONE | {"DECLINED"}:
                    found.append(f"{rel}:{_line(text, m.start())}: "
                                 f"{lines[_line(text, m.start()) - 1].strip()}")
        self.assertFalse(found, _report(found, "A hand core gone-stage tuple — use "
                                               "reman.core.GONE_STAGES / is_on_site"))
