"""Batch 58 — which rows count, read through the model (2026-12-17). Each rule below has
one home on its model's QuerySet; these fail on a hand-written copy outside it, so a
reader written later gets the rule by calling it. A real one-off goes in ALLOWED with why,
or carries the rule's `# <mark>-ok: why` on its line or the three above.

A read that reaches the row THROUGH A LINK can't call the QuerySet method; it must then
also filter that row's own archived (or voided) flag, as CLAUDE.md asks — checked here by
the link's prefix, so `step_execution__exited_at__isnull=True` needs
`step_execution__archived=False` beside it.

A. An open visit is StepExecution.objects.open() (not exited, not archived).
B. An open hold is WorkOrderHold.objects.open() (not cleared, not voided).
C. A live report is QualityReports.objects.live() (not superseded, not archived).
D. Current and live is `.active_current()`, not is_current_version=True + archived=False.
E. An open disposition is `.open()`; an undecided one `.undecided()` / `.decided()`.
F. An open work order is WorkOrder.objects.open(); an ended one `.ended()`.
"""
import re

from django.test import SimpleTestCase

from Tracker.tests import test_sibling_sweep_lints_1215 as _base
from Tracker.tests.test_sibling_sweep_lints_1215 import _in_comment, _line, _near, _report


def _files():
    """The sibling lints' app code, plus the Celery tasks (the hourly sweeps read holds
    and orders) and the other top-level modules that query."""
    return _base._files(_base.APP_DIRS + ("tasks.py", "signals_versioning.py", "filters.py"))


def _window(text, pos, before=3, after=3):
    lines = text.splitlines()
    no = _line(text, pos) - 1
    return "\n".join(lines[max(0, no - before):no + after + 1])


def _call(text, pos):
    """(start, text) of the argument list `pos` sits in: its `(` to the matching `)`."""
    depth, i = 0, pos
    while i > 0:
        i -= 1
        if text[i] in ")]}":
            depth += 1
        elif text[i] in "([{":
            if depth == 0:
                break
            depth -= 1
    start, depth, j = i, 0, i
    while j < len(text):
        if text[j] in "([{":
            depth += 1
        elif text[j] in ")]}":
            depth -= 1
            if depth == 0:
                break
        j += 1
    return start, text[start:j + 1]


def _hits(pattern, *, mark, link_flag, allowed, homes):
    """Matches of `pattern` (group 1 = the link prefix, '' when direct) that are neither
    a home, a marked one-off, an allowed fragment, nor a link read with its flag."""
    found = []
    for rel, text in _files():
        lines = text.splitlines()
        for m in pattern.finditer(text):
            if _in_comment(text, m.start()):
                continue
            line = lines[_line(text, m.start()) - 1]
            if any(r == rel and frag in line for (r, frag) in homes):
                continue
            if _near(text, m.start(), mark):
                continue
            if any(r == rel and frag in line for (r, frag) in allowed):
                continue
            prefix = m.group(1)
            if prefix and re.search(re.escape(prefix) + link_flag, _window(text, m.start())):
                continue
            found.append(f"{rel}:{_line(text, m.start())}: {line.strip()}")
    return found


# --- A ---------------------------------------------------------------------------------------

OPEN_VISIT = re.compile(r"(?<![\w])(\w*?)exited_at__isnull\s*=\s*True")
HOMES_A = {("models/mes_lite.py", "return self.filter(exited_at__isnull=True, archived=False)")}


class OpenVisitLintTests(SimpleTestCase):
    def test_open_visits_are_read_through_the_model(self):
        found = _hits(OPEN_VISIT, mark="open-visit-ok:", link_flag=r"archived\s*=\s*False",
                      allowed={}, homes=HOMES_A)
        self.assertFalse(found, _report(found, "An open visit written by hand — use "
                                               "StepExecution.objects.open() (through a link, "
                                               "filter the visit's archived too)"))


# --- B ---------------------------------------------------------------------------------------

OPEN_HOLD = re.compile(r"(?<![\w])(\w*?)cleared_at__isnull\s*=\s*True")
HOMES_B = {
    ("models/mes_lite.py", "return self.filter(cleared_at__isnull=True, is_voided=False)"),
    ("models/mes_lite.py", "condition=models.Q(cleared_at__isnull=True, is_voided=False)"),
}


class OpenHoldLintTests(SimpleTestCase):
    def test_open_holds_are_read_through_the_model(self):
        found = _hits(OPEN_HOLD, mark="open-hold-ok:", link_flag=r"is_voided\s*=\s*False",
                      allowed={}, homes=HOMES_B)
        self.assertFalse(found, _report(found, "An open hold written by hand — use "
                                               "WorkOrderHold.objects.open() (through a link, "
                                               "filter the hold's is_voided too)"))


# --- C ---------------------------------------------------------------------------------------

LIVE_REPORT = re.compile(r"(?<![\w])(\w*?)superseded_at__isnull\s*=\s*True")
HOMES_C = {
    ("models/qms.py", "return self.filter(archived=False, superseded_at__isnull=True)"),
    # The one-live-report-per-visit constraints: the same rule, as a DB condition.
    ("models/qms.py", "& models.Q(superseded_at__isnull=True) & models.Q(archived=False)"),
}


class LiveReportLintTests(SimpleTestCase):
    def test_live_reports_are_read_through_the_model(self):
        found = _hits(LIVE_REPORT, mark="live-report-ok:", link_flag=r"archived\s*=\s*False",
                      allowed={}, homes=HOMES_C)
        self.assertFalse(found, _report(found, "A live report written by hand — use "
                                               "QualityReports.objects.live() (through a link, "
                                               "filter the report's archived too)"))


# --- D ---------------------------------------------------------------------------------------

CURRENT = re.compile(r"(?<![\w])is_current_version\s*=\s*True")
DIRECT_LIVE = re.compile(r"(?<![\w])archived\s*=\s*False")
ALLOWED_D = {
    # (path, fragment of the line) -> why
    ("services/mes/steps.py", "Q(archived=False, is_current_version=True) | Q(pk__in=referenced)"):
        "current-and-live OR still referenced by the new step — a composite, not the rule alone",
}


class ActiveCurrentLintTests(SimpleTestCase):
    def test_current_and_live_is_active_current(self):
        found = []
        for rel, text in _files():
            if rel.startswith("models/"):
                continue   # model code sets is_current_version; the home is in models/core
            lines = text.splitlines()
            for m in CURRENT.finditer(text):
                if _in_comment(text, m.start()):
                    continue
                line = lines[_line(text, m.start()) - 1]
                start, call = _call(text, m.start())
                if not DIRECT_LIVE.search(call):
                    continue   # the same call only: `qs = live…; qs.filter(current)` is a fallback
                if re.search(r"\.(?:create|update|get_or_create|update_or_create)\s*$", text[:start]):
                    continue   # a write sets it; it doesn't read by it
                if any(r == rel and frag in line for (r, frag) in ALLOWED_D):
                    continue
                if _near(text, m.start(), "current-ok:"):
                    continue
                found.append(f"{rel}:{_line(text, m.start())}: {line.strip()}")
        self.assertFalse(found, _report(found, "is_current_version=True with archived=False by "
                                               "hand — use .active_current()"))


# --- E ---------------------------------------------------------------------------------------

OPEN_DISPOSITION = re.compile(
    r"current_state__in\s*=\s*[\(\[]\s*['\"](?:OPEN|IN_PROGRESS)['\"]\s*,\s*['\"](?:OPEN|IN_PROGRESS)['\"]"
    r"|\.exclude\(\s*current_state\s*=\s*['\"]CLOSED['\"]\s*\)"
    r"|~\s*Q\(\s*current_state\s*=\s*['\"]CLOSED['\"]\s*\)")
UNDECIDED = re.compile(r"(?<![\w.])disposition_type\s*=\s*['\"]['\"]"   # not `d.… = ''`, a write
                       r"|(?<![\w])disposition_type__isnull\s*=\s*True"
                       r"|(?<![\w])disposition_type__in\s*=\s*[\(\[]\s*(?:['\"]['\"]|None)")
ALLOWED_E = {
    ("services/qms/customer_return.py", "& (~Q(current_state='CLOSED') | Q(ncr_id=ncr_id))"):
        "returning_decision_q: open OR this NCR's own — a Q that composes, the home of that rule",
}


class DispositionLintTests(SimpleTestCase):
    def _found(self, pattern):
        found = []
        for rel, text in _files():
            if rel == "models/qms.py":
                continue   # the QuerySet homes
            lines = text.splitlines()
            for m in pattern.finditer(text):
                if _in_comment(text, m.start()):
                    continue
                line = lines[_line(text, m.start()) - 1]
                if any(r == rel and frag in line for (r, frag) in ALLOWED_E):
                    continue
                if _near(text, m.start(), "disposition-ok:"):
                    continue
                found.append(f"{rel}:{_line(text, m.start())}: {line.strip()}")
        return found

    def test_open_dispositions_are_read_through_the_model(self):
        found = self._found(OPEN_DISPOSITION)
        self.assertFalse(found, _report(found, "An open disposition written by hand — use "
                                               "QuarantineDisposition.objects.open()"))

    def test_undecided_dispositions_are_read_through_the_model(self):
        found = self._found(UNDECIDED)
        self.assertFalse(found, _report(found, "An undecided disposition written by hand — use "
                                               ".undecided() / .decided()"))


# --- F ---------------------------------------------------------------------------------------

ENDED_CODE = r"(?:['\"](?:COMPLETED|CANCELLED)['\"]|WorkOrderStatus\.(?:COMPLETED|CANCELLED))"
ENDED_PAIR = re.compile(
    r"(?<![\w])workorder_status__in\s*=\s*[\(\[]\s*" + ENDED_CODE + r"\s*,\s*" + ENDED_CODE
    + r"\s*,?\s*[\)\]]")


class WorkOrderOpenLintTests(SimpleTestCase):
    def test_open_and_ended_orders_are_read_through_the_model(self):
        found = []
        for rel, text in _files():
            if rel == "models/mes_lite.py":
                continue   # the QuerySet home
            for m in ENDED_PAIR.finditer(text):
                if _in_comment(text, m.start()) or _near(text, m.start(), "open-order-ok:"):
                    continue
                found.append(f"{rel}:{_line(text, m.start())}: "
                             f"{text.splitlines()[_line(text, m.start()) - 1].strip()}")
        self.assertFalse(found, _report(found, "Ended work-order statuses by hand — use "
                                               "WorkOrder.objects.open() / .ended()"))
