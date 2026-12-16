"""Quality hunt part 1, round 3 — 2026-12-15 (batch 38). Each test failed on the code
before its fix.

1: re-deciding a scrap brings back the order its ending closed. 2: a whole-lot reject
request isn't closed from the disposition form. 3: "not a nonconformance" reads the
report that stands, down the whole replacement chain. 4: a combined NCR keeps a severity
a person set. 5: a reopen note is dated on the plant's day. 6: a quality gate counts unit
visits, not reports. 7: a first piece doesn't wait on units that can't become pieces.
8: a part at MRB waits there for every decision on it.
"""
from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import (
    PartsStatus, QualityReports, QuarantineDisposition, StepExecution, Steps, WorkOrder,
)
from Tracker.tests.base import TenantTestCase, make_disposition
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep
from Tracker.tests.test_visit_cap import RepeatFailureReachesMrbTests


def _report(tenant, part, step, status, **kw):
    """A report at `status` without the FAIL signals (auto disposition / NCR) firing."""
    r = QualityReports.objects.create(tenant=tenant, part=part, step=step, status='PENDING', **kw)
    QualityReports.objects.filter(pk=r.pk).update(status=status)  # tenant-safe: fixture
    r.refresh_from_db()
    return r


# --- 1 and 8: through the real MRB routing ---------------------------------------------------

class MrbAndRedecideTests(RepeatFailureReachesMrbTests):

    def test_redeciding_a_scrap_reopens_the_order_its_ending_closed(self):
        # Corrected, since batch 41 (a carried-out scrap is final; a QA manager corrects it).
        from unittest.mock import patch
        from Tracker.services.mes.part_status import ended_order_refusal
        from Tracker.services.qms.disposition import correct_decision, decide_disposition
        self.part.part_status = PartsStatus.QUARANTINED
        self.part.save(update_fields=["part_status"])
        d = make_disposition(tenant=self.tenant, part=self.part, step=self.part.step)
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user)
        wo = WorkOrder.objects.get(pk=self.part.work_order_id)
        self.assertIn(wo.workorder_status, ("CANCELLED", "COMPLETED"))
        self.assertEqual(wo.auto_closed_by_id, self.part.pk)
        d.refresh_from_db()
        with patch.object(self.user, "has_tenant_perm", return_value=True):
            correct_decision(d, disposition_type="REWORK", user=self.user,
                             reason="scrapped the wrong unit")
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, "IN_PROGRESS")
        self.assertIsNone(ended_order_refusal(wo))   # the revived unit can start

    def test_a_part_at_mrb_waits_for_every_decision_on_it(self):
        from django.utils import timezone as tz
        from Tracker.services.qms.disposition import decide_disposition, route_after_decision
        Steps.objects.filter(pk=self.rework.pk).update(max_visits=1)
        StepExecution.objects.create(tenant=self.tenant, part=self.part, step=self.rework,
                                     visit_number=1, status="COMPLETED", exited_at=tz.now())
        self._fail_and_rework()
        self.assertEqual(self.part.step, self.mrb)
        escalation = QuarantineDisposition.objects.get(part=self.part, current_state="OPEN",
                                                       escalated_from_step__isnull=False)
        twin = make_disposition(tenant=self.tenant, part=self.part, step=self.part.step,
                                ncr=escalation.ncr)
        decide_disposition(escalation, disposition_type="USE_AS_IS", authorized_by=self.user,
                           customer_approval={"reference": "CONC-8"})
        route_after_decision(escalation, self.user)
        self.part.refresh_from_db()
        self.assertEqual((self.part.step, self.part.part_status),
                         (self.mrb, PartsStatus.QUARANTINED))
        # The last decision in carries the MRB decision out.
        twin.refresh_from_db()
        decide_disposition(twin, disposition_type="USE_AS_IS", authorized_by=self.user,
                           customer_approval={"reference": "CONC-8b"})
        route_after_decision(twin, self.user)
        self.part.refresh_from_db()
        self.assertNotEqual(self.part.step, self.mrb)


# --- 2: a reject request is decided on the lot ------------------------------------------------

class RejectRequestBlockerTests(TenantTestCase):

    def test_an_undecided_reject_request_cant_be_completed(self):
        from Tracker.tests.test_receiving_inspection import _ReceivingFixtureMixin

        class _F(_ReceivingFixtureMixin):
            pass
        f = _F()
        f.tenant_a, f.user_a = self.tenant_a, self.user_a
        f._build_fixtures()
        lot = f._make_lot(status="AWAITING_INSPECTION")
        d = make_disposition(tenant=self.tenant_a, material_lot=lot,
                             disposition_type="RETURN_TO_SUPPLIER", decided=False)
        d.refresh_from_db()
        self.assertFalse(d.can_be_completed())
        self.assertTrue(any("decide it from the lot" in b for b in d.get_completion_blockers()),
                        d.get_completion_blockers())


# --- 3: the report that stands --------------------------------------------------------------

class NotANonconformanceChainTests(_AtAStep):

    def test_a_replacement_voided_in_turn_by_a_fail_refuses(self):
        from Tracker.services.qms.disposition import decide_disposition
        part = self._part("P-3", PartsStatus.QUARANTINED)
        now = timezone.now()
        failed = _report(self.tenant_a, part, self.step, 'FAIL', detected_by=self.user_a)
        recapture = _report(self.tenant_a, part, self.step, 'PASS', detected_by=self.user_a)
        again = _report(self.tenant_a, part, self.step, 'FAIL', detected_by=self.user_a)
        QualityReports.objects.filter(pk=failed.pk).update(  # tenant-safe: fixture
            superseded_at=now, superseded_reason="wrong gauge", replaced_by=recapture)
        QualityReports.objects.filter(pk=recapture.pk).update(  # tenant-safe: fixture
            superseded_at=now, superseded_reason="typo", replaced_by=again)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        d.quality_reports.add(failed)
        qa = get_user_model().objects.create_user(username="qa-3", email="qa3@x.test",
                                                  password="x", tenant=self.tenant_a)
        with self.assertRaisesRegex(ValueError, "Re-inspect first"):
            decide_disposition(d, disposition_type="NOT_NONCONFORMANCE", authorized_by=qa)


# --- 4: a combined NCR keeps a hand-set severity ---------------------------------------------

class CombineKeepsHandSeverityTests(_AtAStep):

    def test_a_refresh_after_combining_doesnt_lower_a_hand_set_severity(self):
        from Tracker.services.qms.ncr import combine_ncrs, follow_severity, raise_ncr
        part = self._part("P-4", PartsStatus.QUARANTINED)
        r = _report(self.tenant_a, part, self.step, 'FAIL')
        target = raise_ncr(tenant=self.tenant_a, severity='MINOR', step=self.step, reports=[r])
        other = raise_ncr(tenant=self.tenant_a, description="Cracked housing",
                          severity='CRITICAL', step=self.step, by_hand=True)
        combine_ncrs(target, [other], user=self.user_a)
        target.refresh_from_db()
        self.assertEqual(target.severity, 'CRITICAL')
        follow_severity(target)
        target.refresh_from_db()
        self.assertEqual(target.severity, 'CRITICAL')


# --- 5: the reopen note is on the plant's day -------------------------------------------------

class ReopenNotePlantDateTests(TenantTestCase):

    def test_an_evening_reopen_in_new_york_is_dated_today(self):
        from Tracker.models import Tenant
        from Tracker.services.qms.disposition import reopen_disposition
        Tenant.objects.filter(pk=self.tenant_a.pk).update(default_timezone="America/New_York")
        d = make_disposition(tenant=self.tenant_a)
        QuarantineDisposition.objects.filter(pk=d.pk).update(current_state='CLOSED')  # tenant-safe: fixture
        d.refresh_from_db()
        # 20:00 on 12/15 in New York is already 12/16 in UTC.
        evening = datetime(2026, 12, 16, 1, 0, tzinfo=dt_timezone.utc)
        with mock.patch('django.utils.timezone.now', return_value=evening):
            reopen_disposition(d, self.user_a, "closed by mistake")
        d.refresh_from_db()
        self.assertIn("2026-12-15", d.resolution_notes)
        self.assertNotIn("2026-12-16", d.resolution_notes)


# --- 6: a gate counts unit visits -------------------------------------------------------------

class GateCountsVisitsTests(_AtAStep):

    def _ruleset(self, metric):
        return SimpleNamespace(step=self.step, gate_metric=metric, gate_window="ALL",
                               gate_window_n=None, gate_min_sample=None)

    def test_two_failed_reports_on_one_visit_are_one_unit(self):
        from Tracker.models import GateMetric
        from Tracker.services.qms.quality_gate import _compute_metric
        part = self._part("P-6", PartsStatus.QUARANTINED)
        visit = StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                             visit_number=1, status="IN_PROGRESS")
        _report(self.tenant_a, part, self.step, 'FAIL', step_execution=visit)   # visual
        _report(self.tenant_a, part, self.step, 'FAIL', step_execution=visit)   # measured
        for metric in (GateMetric.CONSECUTIVE_FAILS, GateMetric.DEFECTIVE_COUNT):
            self.assertEqual(_compute_metric(self._ruleset(metric), work_order=self.wo,
                                             material_lot=None), 1, metric)

    def test_a_visit_still_pending_isnt_a_pass(self):
        from Tracker.models import GateMetric
        from Tracker.services.qms.quality_gate import _compute_metric
        bad, waiting = self._part("P-6F", PartsStatus.QUARANTINED), self._part("P-6P", PartsStatus.IN_PROGRESS)
        for p in (bad, waiting):
            StepExecution.objects.create(tenant=self.tenant_a, part=p, step=self.step,
                                         visit_number=1, status="IN_PROGRESS")
        _report(self.tenant_a, bad, self.step, 'FAIL',
                step_execution=StepExecution.objects.get(part=bad))
        visit = StepExecution.objects.get(part=waiting)
        _report(self.tenant_a, waiting, self.step, 'PASS', step_execution=visit)
        _report(self.tenant_a, waiting, self.step, 'PENDING', step_execution=visit)
        self.assertEqual(_compute_metric(self._ruleset(GateMetric.FAIL_RATE_PCT),
                                         work_order=self.wo, material_lot=None), 100)


# --- 7: a first piece waits only on units that can become pieces ------------------------------

class FirstPieceMissingTests(_AtAStep):

    def test_scrapped_and_already_started_units_arent_awaited(self):
        from Tracker.models import FPIRecord, FPIStatus, ProcessStep
        from Tracker.services.qms import first_piece
        later = Steps.objects.create(tenant=self.tenant_a, part_type=self.pt, name="Pack")
        ProcessStep.objects.create(process=self.wo.process, step=later, order=2)
        member = self._part("P-7M", PartsStatus.IN_PROGRESS)
        self._part("P-7S", PartsStatus.SCRAPPED)
        started = self._part("P-7R", PartsStatus.IN_PROGRESS)
        StepExecution.objects.create(tenant=self.tenant_a, part=started, step=self.step,
                                     visit_number=1, status="IN_PROGRESS", started_at=timezone.now())
        past = self._part("P-7P", PartsStatus.PENDING)
        type(past).objects.filter(pk=past.pk).update(step=later)
        fpi = FPIRecord.objects.create(tenant=self.tenant_a, work_order=self.wo, step=self.step,
                                       part_type=self.pt, designated_part=member,
                                       status=FPIStatus.PENDING)
        fpi.first_piece_parts.add(member)
        with mock.patch.object(first_piece, 'quantity', return_value=2):
            self.assertEqual(first_piece.pieces_missing(fpi), 0)
