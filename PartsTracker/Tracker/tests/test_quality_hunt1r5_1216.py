"""Quality hunt part 1, round 5 — 2026-12-16 (batch 43). Each test failed on the code
before its fix (the correction-path ones on batch 41's code, unpushed).
"""
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.utils import timezone

from Tracker.models import PartsStatus, QualityReports, QuarantineDisposition, StepExecution, WorkOrder
from Tracker.tests.base import make_disposition
from Tracker.tests.test_quality_hunt1r2_1210 import _AtAStep
from Tracker.tests.test_quality_hunt2r4_1215 import _Lots
from Tracker.tests.test_visit_cap import RepeatFailureReachesMrbTests


def _as_qa(user):
    return mock.patch.object(user, "has_tenant_perm", return_value=True)


# --- 1: a correction routes the part ---------------------------------------------------------

class CorrectionRoutesTests(RepeatFailureReachesMrbTests):

    def test_a_scrap_at_mrb_corrected_to_use_as_is_leaves_mrb(self):
        from Tracker.models import Parts
        from Tracker.services.qms.disposition import correct_decision, decide_disposition
        Parts.objects.filter(pk=self.part.pk).update(step=self.mrb, part_status=PartsStatus.QUARANTINED)
        self.part.refresh_from_db()
        escalation = make_disposition(tenant=self.tenant, part=self.part, step=self.mrb,
                                      escalated_from_step=self.inspect)
        decide_disposition(escalation, disposition_type="SCRAP", authorized_by=self.user)
        escalation.refresh_from_db()
        with _as_qa(self.user):
            correct_decision(escalation, disposition_type="USE_AS_IS", user=self.user,
                             reason="Engineering accepts it", customer_approval={"reference": "C-43"})
        self.part.refresh_from_db()
        self.assertNotEqual(self.part.step, self.mrb)


# --- 2, 3, 5, 6, 7, 10: on a held part --------------------------------------------------------

class CorrectionTests(_AtAStep):

    def _held(self, sn="P-43", before=""):
        from Tracker.models import Parts
        part = self._part(sn, PartsStatus.QUARANTINED)
        Parts.objects.filter(pk=part.pk).update(status_before_quarantine=before)
        part.refresh_from_db()
        return part

    def test_a_finished_units_mistaken_scrap_returns_it_to_stock_order_untouched(self):     # 2
        from Tracker.services.qms.disposition import correct_decision, decide_disposition
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status="COMPLETED")  # closed by finishing
        part = self._held(before=PartsStatus.IN_STOCK)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user_a)
        d.refresh_from_db()
        with _as_qa(self.user_a):
            correct_decision(d, disposition_type="USE_AS_IS", user=self.user_a,
                             reason="Wrong unit", customer_approval={"reference": "C-2"})
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.IN_STOCK)
        self.assertEqual(WorkOrder.objects.get(pk=self.wo.pk).workorder_status, "COMPLETED")

    def test_a_completed_escape_corrected_goes_back_to_completed(self):                    # 10
        from Tracker.services.qms.disposition import correct_decision, decide_disposition
        part = self._part("P-ESC", PartsStatus.COMPLETED)
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step, held=False)
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user_a)
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.SCRAPPED)
        d.refresh_from_db()
        with _as_qa(self.user_a):
            correct_decision(d, disposition_type="USE_AS_IS", user=self.user_a,
                             reason="Escape was cosmetic", customer_approval={"reference": "C-10"})
        part.refresh_from_db()
        self.assertEqual(part.part_status, PartsStatus.COMPLETED)
        self.assertFalse(StepExecution.objects.filter(part=part, exited_at__isnull=True).exists())

    def test_a_use_as_is_on_the_still_open_failing_visit_is_correctable(self):              # 3
        from Tracker.services.qms.disposition import correct_decision, decide_disposition
        part = self._held()
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                     visit_number=1, status="IN_PROGRESS", started_at=timezone.now())
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "C-3"})
        d.refresh_from_db()
        with _as_qa(self.user_a):
            correct_decision(d, disposition_type="REWORK", user=self.user_a, reason="Needs rework")
        d.refresh_from_db()
        self.assertEqual(d.disposition_type, "REWORK")

    def test_a_moot_disposition_isnt_reopened_by_plain_reopen(self):                       # 5
        from Tracker.services.qms.disposition import decide_disposition, reopen_disposition
        part = self._held()
        first = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        other = make_disposition(tenant=self.tenant_a, part=part, step=self.step, ncr=first.ncr)
        decide_disposition(first, disposition_type="SCRAP", authorized_by=self.user_a)
        other.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "correct that decision instead"):
            reopen_disposition(other, self.user_a, "Wanted it back")

    def test_decide_all_skips_what_an_earlier_scrap_closed_as_moot(self):                  # 6
        from Tracker.services.qms.ncr import decide_ncr
        part = self._held()
        first = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        other = make_disposition(tenant=self.tenant_a, part=part, step=self.step, ncr=first.ncr)
        decide_ncr(first.ncr, disposition_type="SCRAP", authorized_by=self.user_a)
        other.refresh_from_db()
        self.assertEqual((other.current_state, other.disposition_type, other.moot_under_id),
                         ("CLOSED", "", first.pk))

    def test_a_same_type_re_decide_of_a_carried_out_decision_is_refused(self):             # 7
        from Tracker.services.qms.disposition import decide_disposition
        part = self._held()
        d = make_disposition(tenant=self.tenant_a, part=part, step=self.step)
        decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "C-7"})
        d.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "carried out"):
            decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                               customer_approval={"reference": "OTHER"})
        d.refresh_from_db()
        self.assertEqual(d.customer_approval_reference, "C-7")


# --- 4: a correction to Scrap records the destruction ------------------------------------------

from Tracker.tests.test_core_release_scrap_1215 import _Fixture as _CoreFixture  # noqa: E402


class CorrectionToScrapDestructionTests(_CoreFixture):

    def test_a_correction_to_scrap_on_a_destroy_order_takes_the_destruction(self):
        from Tracker.models import Core, Orders, Parts
        from Tracker.services.qms.disposition import correct_decision, decide_disposition
        order = Orders.objects.create(tenant=self.tenant_a, name='Destroy', destroy_unreturned_units=True)
        core = self._core('CORE-D-43', 'EXCHANGE', step='Clean')
        Parts.objects.filter(pk=core.part_id).update(order=order, part_status=PartsStatus.QUARANTINED)
        core.part.refresh_from_db()
        d = make_disposition(tenant=self.tenant_a, part=core.part, step=core.part.step)
        decide_disposition(d, disposition_type="USE_AS_IS", authorized_by=self.user_a,
                           customer_approval={"reference": "C-4"})
        d.refresh_from_db()
        with _as_qa(self.user_a):
            correct_decision(d, disposition_type="SCRAP", user=self.user_a, reason="Beyond use",
                             destruction={"method": "CRUSHED", "on": timezone.localdate()})
        core.refresh_from_db()
        self.assertEqual((core.status, core.destruction_method), ("SCRAPPED", "CRUSHED"))


# --- 3 (lots): pre-decision draws ------------------------------------------------------------

class LotPreDecisionDrawTests(_Lots):

    def test_draws_before_the_decision_dont_block_its_correction(self):
        from Tracker.models import MaterialUsage, PartTypes, Parts
        from Tracker.services.qms.disposition import correct_decision
        from Tracker.services.qms.lot_reject import reject_remainder
        lot = self._lot("DR-43", status="ACCEPTED", qty="50")
        pt = PartTypes.objects.create(tenant=self.tenant, name="Pump")
        unit = Parts.objects.create(tenant=self.tenant, ERP_id="U-43", part_type=pt)
        MaterialUsage.objects.create(tenant=self.tenant, lot=lot, part=unit, qty_consumed=Decimal(5),
                                     consumed_by=self.user)
        type(lot).objects.filter(pk=lot.pk).update(quantity_remaining=Decimal(45))
        lot.refresh_from_db()
        lot, d = reject_remainder(lot, self.user, disposition_type="SCRAP", supplier_caused=True)
        d.refresh_from_db()
        correct_decision(d, disposition_type="RETURN_TO_SUPPLIER", user=self.user,
                         reason="Vendor will take it back")
        lot.refresh_from_db()
        self.assertEqual((lot.status, lot.quantity_remaining), ("REJECTED", Decimal(45)))


# --- 8: the gate groups untied reports by visit ----------------------------------------------

class GateUntiedReportsTests(_AtAStep):

    def test_a_reworked_units_passing_reinspection_isnt_a_failure(self):
        from Tracker.models import GateMetric
        from Tracker.services.qms.quality_gate import _compute_metric
        part = self._part("P-8", PartsStatus.IN_PROGRESS)
        earlier = timezone.now() - timedelta(hours=2)
        first = StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                             visit_number=1, status="COMPLETED", exited_at=earlier)
        StepExecution.objects.filter(pk=first.pk).update(entered_at=earlier - timedelta(hours=1))
        fail = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step, status="PENDING")
        QualityReports.objects.filter(pk=fail.pk).update(status="FAIL", created_at=earlier)  # tenant-safe: fixture
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=self.step,
                                     visit_number=2, status="IN_PROGRESS")
        ok = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step, status="PENDING")
        QualityReports.objects.filter(pk=ok.pk).update(status="PASS")  # tenant-safe: fixture
        rs = SimpleNamespace(step=self.step, gate_metric=GateMetric.CONSECUTIVE_FAILS,
                             gate_window="ALL", gate_window_n=None, gate_min_sample=None)
        self.assertEqual(_compute_metric(rs, work_order=self.wo, material_lot=None), 0)


# --- 9: a shipped assembly keeps its components -----------------------------------------------

class ShippedAssemblyTests(_AtAStep):

    def test_a_component_isnt_removed_from_a_shipped_unit(self):
        from django.core.exceptions import ValidationError
        from Tracker.models import Parts
        from Tracker.services.mes.assembly_usage import install_assembly_usage, remove_assembly_usage
        unit = self._part("U-9", PartsStatus.IN_PROGRESS)
        comp = self._part("C-9", PartsStatus.IN_STOCK)
        Parts.objects.filter(pk=comp.pk).update(step=None)
        comp.refresh_from_db()
        usage = install_assembly_usage(tenant=self.tenant_a, assembly=unit, component=comp, user=self.user_a)
        Parts.objects.filter(pk=unit.pk).update(part_status=PartsStatus.SHIPPED)
        usage.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, "raise an RMA"):
            remove_assembly_usage(usage, self.user_a, reason="Found cracked")


# --- 11: the gate's in-process hold is a named hold --------------------------------------------

class GateNamedHoldTests(_AtAStep):

    def test_a_passed_lot_mate_is_held_by_name_not_quarantined(self):
        from Tracker.models import GateAction, GateMetric, SamplingRuleSet
        from Tracker.services.qms.quality_gate import evaluate_step_gate
        rs = SamplingRuleSet.objects.create(
            tenant=self.tenant_a, part_type=self.pt, step=self.step, name="Gate 43", active=True,
            gate_metric=GateMetric.CONSECUTIVE_FAILS, gate_threshold=1,
            gate_actions=[GateAction.HOLD_LOT])
        bad = self._part("P-11F", PartsStatus.QUARANTINED)
        mate = self._part("P-11P", PartsStatus.READY_FOR_NEXT_STEP)
        report = QualityReports.objects.create(tenant=self.tenant_a, part=bad, step=self.step,
                                               status="PENDING", detected_by=self.user_a)
        QualityReports.objects.filter(pk=report.pk).update(status="FAIL")  # tenant-safe: fixture
        report.refresh_from_db()
        evaluate_step_gate(ruleset=rs, work_order=self.wo, trigger=report, triggering_part=bad,
                           user=self.user_a)
        mate.refresh_from_db()
        self.assertEqual(mate.part_status, PartsStatus.ON_HOLD)
