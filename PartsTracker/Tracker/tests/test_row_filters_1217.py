"""Batch 58 — which rows count, in one home per model (2026-12-17). Each test failed on
the code before its change (hotfix 57b's, f2866d59): a deleted row — a visit, a report,
a disposition — read as if it were live, by a reader that wrote the rule by hand and left
`archived` out. API destroy archives; it doesn't exit a visit.
"""
from Tracker.models import PartsStatus, QualityReports, StepExecution
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep


class DeletedRowsTests(_AtAStep):

    def test_a_deleted_visit_isnt_the_parts_current_one(self):
        part = self._part("P-58-1", PartsStatus.IN_PROGRESS)
        visit = StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                             visit_number=1, status="PENDING")
        visit.delete()   # soft: archived, never exited
        self.assertIsNone(StepExecution.get_current_execution(part))

    def test_a_deleted_fail_report_isnt_a_quality_error(self):
        part = self._part("P-58-2", PartsStatus.IN_PROGRESS)
        report = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                               status="FAIL", detected_by=self.user_a)
        report.delete()
        self.assertFalse(part.has_quality_errors())
