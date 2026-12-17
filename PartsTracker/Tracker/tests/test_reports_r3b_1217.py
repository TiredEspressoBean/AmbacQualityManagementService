"""Reports hunt r1 round 3 follow-up — 2026-12-17. Failed on batch 53's code (0a2d8e0a):
the NCR template required the new reading keys on every decision row, so a row without
them (sample data, a preview) failed to compile; and closed_without_decision dropped the
case its comment names (an NCR closed with a row still undecided) — that case is pinned by
test_reports_r1r2_1210.NcrPrintTests.test_r9_closed_with_nothing_decided_says_so."""
from django.test import SimpleTestCase

from Tracker.tests.test_reports_hunt_1209 import FIXTURES, _render


class NcrTemplateToleranceTests(SimpleTestCase):

    def test_decision_rows_without_a_reading_still_render(self):
        import json
        data = json.loads((FIXTURES / "ncr_report_sample.json").read_text(encoding="utf-8"))
        bare = [{k: v for k, v in row.items() if k not in ("reading", "reading_kind")}
                for row in data["decisions"]]
        self.assertTrue(_render("ncr_report.typ", "ncr_report_sample", decisions=bare,
                                state="CLOSED").startswith(b"%PDF"))
