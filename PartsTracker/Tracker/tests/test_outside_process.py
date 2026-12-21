"""Outside-processing (subcontract) — Flow B.

Send parts out → receive back → return inspection (reusing the subject-agnostic
receiving runtime, subject = the shipment) → accept / reject. Also locks the
QualityReports at-most-one-subject constraint and the DWI osp_shipment promote branch.
"""
import datetime
from decimal import Decimal

from django.db import IntegrityError, transaction

from Tracker.tests.base import TenantTestCase
from Tracker.models import (
    Companies, PartTypes, Steps, Processes, ProcessStep, WorkOrder, WorkOrderStatus,
    Parts, PartsStatus, MeasurementDefinition, StepMeasurementRequirement,
    SamplingRuleSet, SamplingRule, QualityReports, StepExecution, OutsideProcessShipment,
    MaterialLot, Substep,
)
from Tracker.services.mes import outside_process as osp
from Tracker.services.qms.inline_capture import record_dwi_measurement


class _OSPFixtureMixin:
    """Part type with an outside-process step (heat treat), a default vendor, a
    characteristic + C=0 sampling ruleset, a work order, and parts sitting at the step."""

    def _build_fixtures(self, n_parts=3):
        self.supplier = Companies.objects.create(
            tenant=self.tenant_a, name="HeatTreat Co", description="")
        self.part_type = PartTypes.objects.create(tenant=self.tenant_a, name="Shaft")
        self.process = Processes.objects.create(
            tenant=self.tenant_a, name="P", part_type=self.part_type)
        self.osp_step = Steps.objects.create(
            tenant=self.tenant_a, part_type=self.part_type, name="Heat Treat",
            step_type="TASK", is_outside_process=True, outside_supplier=self.supplier)
        ProcessStep.objects.create(process=self.process, step=self.osp_step, order=1)
        # Somewhere for an accepted return to go.
        from Tracker.models import StepEdge
        self.next_step = Steps.objects.create(
            tenant=self.tenant_a, part_type=self.part_type, name="Grind", step_type="TASK")
        ProcessStep.objects.create(process=self.process, step=self.next_step, order=2)
        StepEdge.objects.create(process=self.process, from_step=self.osp_step,
                                to_step=self.next_step, edge_type="DEFAULT")
        self.char = MeasurementDefinition.objects.create(
            tenant=self.tenant_a, step=self.osp_step, label="Hardness OK", type="PASS_FAIL")
        StepMeasurementRequirement.objects.get_or_create(step=self.osp_step, measurement=self.char)
        self.ruleset = SamplingRuleSet.objects.create(
            tenant=self.tenant_a, part_type=self.part_type, step=self.osp_step, supplier=None,
            name="OSP C=0", active=True, aql=Decimal("1.0"),
            inspection_level="II", severity="NORMAL", strategy="C0")
        SamplingRule.objects.create(
            tenant=self.tenant_a, ruleset=self.ruleset, rule_type="C_ZERO", order=1)
        self.wo = WorkOrder.objects.create(
            tenant=self.tenant_a, ERP_id="WO-OSP-1",
            workorder_status=WorkOrderStatus.IN_PROGRESS, quantity=n_parts, process=self.process)
        self.parts = [
            Parts.objects.create(
                tenant=self.tenant_a, ERP_id=f"P-OSP-{i}", part_type=self.part_type,
                work_order=self.wo, step=self.osp_step, part_status=PartsStatus.IN_PROGRESS)
            for i in range(n_parts)
        ]


class OutsideProcessSendReceiveTests(_OSPFixtureMixin, TenantTestCase):
    def setUp(self):
        super().setUp()
        self._build_fixtures()

    def test_send_out_creates_shipment_and_moves_parts(self):
        shipment = osp.send_parts_out(
            step=self.osp_step, parts=self.parts, reference="PO-42", user=self.user_a)
        self.assertEqual(shipment.status, "SENT")
        self.assertEqual(shipment.supplier_id, self.supplier.id)   # defaulted from step
        self.assertEqual(shipment.quantity, len(self.parts))
        self.assertTrue(shipment.shipment_number.startswith("OSP-"))
        for p in self.parts:
            p.refresh_from_db()
            self.assertEqual(p.part_status, PartsStatus.AT_OUTSIDE_PROCESS)
        # Each part's execution is linked to the shipment.
        self.assertEqual(
            StepExecution.objects.filter(outside_process_shipment=shipment).count(),
            len(self.parts))

    def test_ready_to_ship_only_counts_in_progress(self):
        # Fixture puts 3 parts IN_PROGRESS at the OSP step → all ready to ship.
        # Flip statuses that must NOT count as ready:
        self.parts[0].part_status = PartsStatus.AWAITING_QA          # returned, awaiting return inspection
        self.parts[0].save(update_fields=["part_status"])
        self.parts[1].part_status = PartsStatus.READY_FOR_NEXT_STEP  # completed the OSP step
        self.parts[1].save(update_fields=["part_status"])
        groups = osp.build_ready_to_ship_groups()
        self.assertEqual(len(groups), 1)                              # one OSP step
        self.assertEqual(groups[0]["step_id"], str(self.osp_step.id))
        self.assertEqual(groups[0]["ready_count"], 1)                 # only the remaining IN_PROGRESS part

    def test_ready_to_ship_excludes_sent_parts(self):
        osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        # All 3 now AT_OUTSIDE_PROCESS → nothing ready to ship.
        self.assertEqual(osp.build_ready_to_ship_groups(), [])

    def test_send_out_rejects_non_osp_step(self):
        task = Steps.objects.create(
            tenant=self.tenant_a, part_type=self.part_type, name="Plain", step_type="TASK")
        with self.assertRaises(ValueError):
            osp.send_parts_out(step=task, parts=self.parts, user=self.user_a)

    def test_a_held_work_order_refuses_send_out(self):
        """Sending out starts the step: a held work order refuses it (user ruling
        2026-11-11)."""
        from Tracker.services.mes.gates import GateCode, StartRefused
        WorkOrder.objects.filter(pk=self.wo.pk).update(workorder_status=WorkOrderStatus.ON_HOLD)
        for p in self.parts:
            p.refresh_from_db()
        with self.assertRaises(StartRefused) as ctx:
            osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        self.assertIn(GateCode.WORK_ORDER_NOT_WORKABLE, [b.code for b in ctx.exception.blockers])
        self.assertFalse(OutsideProcessShipment.objects.exists())

    def test_a_quarantined_part_refuses_send_out(self):
        from Tracker.services.mes.gates import GateCode, StartRefused
        Parts.objects.filter(pk=self.parts[0].pk).update(part_status=PartsStatus.QUARANTINED)
        self.parts[0].refresh_from_db()
        with self.assertRaises(StartRefused) as ctx:
            osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        self.assertEqual([b.code for b in ctx.exception.blockers], [GateCode.PART_QUARANTINED])

    def test_send_out_requires_a_supplier(self):
        self.osp_step.outside_supplier = None
        self.osp_step.save(update_fields=["outside_supplier"])
        with self.assertRaises(ValueError):
            osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)

    def test_receive_back_opens_return_inspection(self):
        shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        report = osp.receive_parts_back(shipment, self.user_a)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "RETURNED")
        self.assertIsNotNone(shipment.returned_at)
        self.assertEqual(report.osp_shipment_id, shipment.id)
        self.assertEqual(report.step_id, self.osp_step.id)
        self.assertEqual(report.status, "PENDING")
        self.assertIsNotNone(report.sample_size)
        self.assertEqual(report.accept_number, 0)   # C=0
        for p in self.parts:
            p.refresh_from_db()
            self.assertEqual(p.part_status, PartsStatus.AWAITING_QA)

    def test_receive_back_twice_raises(self):
        shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        osp.receive_parts_back(shipment, self.user_a)
        with self.assertRaises(ValueError):
            osp.receive_parts_back(shipment, self.user_a)


class OutsideProcessInspectionTests(_OSPFixtureMixin, TenantTestCase):
    def setUp(self):
        super().setUp()
        self._build_fixtures(n_parts=3)
        self.inspection_substep = Substep.objects.create(
            tenant=self.tenant_a, step=self.osp_step, order=0,
            title="Verify hardness", is_inspection_point=True)
        self.shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        self.report = osp.receive_parts_back(self.shipment, self.user_a)
        # This suite is about what accepting does: the plan asks no sample, so accepting
        # isn't refused as unfinished (that rule — never PASS on an unfinished sample,
        # 2026-12-17 — is test_batch61_1221.OspReturnTests).
        from Tracker.models import QualityReports
        QualityReports.objects.filter(pk=self.report.pk).update(sample_size=0)
        self.report.refresh_from_db()

    def _return_execution(self):
        return osp._return_execution(self.shipment)

    def _inspect_return(self):
        """Complete the return inspection on the shipment's own execution, as the
        inspector does before accepting it."""
        from Tracker.services.dwi.operator_capture import submit_substep
        submit_substep(substep=self.inspection_substep, step_execution=self._return_execution(),
                       user=self.user_a, captures=[])

    def test_ensure_quality_report_converges_on_shipment_report(self):
        # Regression: the eager QR pre-bind (POST ensure_inspection_qr) 400'd for
        # OSP-shipment subjects — ensure_quality_report only handled part and
        # MaterialLot. It must return the shipment's existing return-inspection
        # report, not None (and not mint a duplicate).
        from Tracker.services.dwi.operator_capture import ensure_quality_report
        ex = self._return_execution()
        report = ensure_quality_report(self.inspection_substep, ex, self.user_a)
        self.assertIsNotNone(report)
        self.assertEqual(report.id, self.report.id)
        self.assertEqual(
            QualityReports.objects.filter(osp_shipment=self.shipment).count(), 1)

    def test_dwi_capture_promotes_to_shipment_report(self):
        # DWI capture on the shipment-subject execution appends to the osp report.
        ex = self._return_execution()
        self.assertIsNotNone(ex)
        record_dwi_measurement(
            step_execution=ex, substep=self.inspection_substep,
            measurement_definition=self.char, value_string="PASS",
            recorded_by=self.user_a, sample_number=1)
        self.report.refresh_from_db()
        # No new report was minted — the capture rode the existing shipment report.
        self.assertEqual(
            QualityReports.objects.filter(osp_shipment=self.shipment).count(), 1)
        self.assertTrue(self.report.measurements.filter(definition=self.char).exists())

    def test_accepting_a_return_leaves_a_held_part_held(self):
        """Ruling 2026-11-30: accepting the return doesn't clear a person's hold; that
        part waits at the step for Release, the rest move on."""
        from Tracker.services.mes.part_status import hold_parts
        held = self.parts[0]
        held.refresh_from_db()
        [r] = hold_parts(self.tenant_a.id, [held.id], reason="paperwork missing",
                         user=self.user_a)
        self.assertTrue(r.ok, r.error)
        self._inspect_return()
        osp.accept_return(self.report, self.user_a)
        held.refresh_from_db()
        self.assertEqual((held.step_id, held.part_status), (self.osp_step.id, PartsStatus.ON_HOLD))
        for p in self.parts[1:]:
            p.refresh_from_db()
            self.assertEqual(p.step_id, self.next_step.id)

    def test_accept_return_advances_parts(self):
        """Accepting moves the parts on. It used to mark them READY_FOR_NEXT_STEP and
        close their executions with no advance, stranding them at the OSP step."""
        from Tracker.models import StepExecution
        self._inspect_return()
        # No part held back at the step (a refusal is logged, so it would show here).
        with self.assertNoLogs("Tracker.services.mes.outside_process", "WARNING"):
            report = osp.accept_return(self.report, self.user_a)
        self.assertEqual(report.status, "PASS")
        for p in self.parts:
            p.refresh_from_db()
            self.assertEqual(p.step_id, self.next_step.id)
            self.assertNotEqual(p.part_status, PartsStatus.READY_FOR_NEXT_STEP)
            # The OSP visit is closed and the next one open.
            self.assertFalse(StepExecution.objects.filter(
                part=p, step=self.osp_step, exited_at__isnull=True).exists())
        # The batch inspection execution is closed.
        self.assertIsNone(self._return_execution())
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "CLOSED")

    def test_a_batch_step_stages_the_returned_parts_for_their_cohort(self):
        """READY_FOR_NEXT_STEP keeps its batch meaning: set by the engine while the
        rest of the lot is still out, not by the return."""
        Steps.objects.filter(pk=self.osp_step.pk).update(requires_batch_completion=True)
        straggler = Parts.objects.create(
            tenant=self.tenant_a, ERP_id="P-OSP-LATE", part_type=self.part_type,
            work_order=self.wo, step=self.osp_step, part_status=PartsStatus.IN_PROGRESS)
        self._inspect_return()
        osp.accept_return(self.report, self.user_a)
        for p in self.parts:
            p.refresh_from_db()
            self.assertEqual((p.step_id, p.part_status),
                             (self.osp_step.id, PartsStatus.READY_FOR_NEXT_STEP))
        straggler.refresh_from_db()
        self.assertEqual(straggler.step_id, self.osp_step.id)

    def test_accepting_an_uninspected_return_leaves_the_parts_workable(self):
        """The shipment's inspection is what stands in for each part's; without it the
        gate holds them — at work on the step, not stranded."""
        osp.accept_return(self.report, self.user_a)
        for p in self.parts:
            p.refresh_from_db()
            self.assertEqual((p.step_id, p.part_status), (self.osp_step.id, PartsStatus.IN_PROGRESS))

    def test_a_part_the_step_still_gates_is_left_workable_not_stranded(self):
        from Tracker.models import StepExecution
        from Tracker.services.mes.step_gates import set_gates_from_flags
        set_gates_from_flags(self.osp_step, requires_qa_signoff=True)
        self._inspect_return()
        osp.accept_return(self.report, self.user_a)
        for p in self.parts:
            p.refresh_from_db()
            self.assertEqual((p.step_id, p.part_status), (self.osp_step.id, PartsStatus.IN_PROGRESS))
            # Its visit is still open, so the step's own Complete step can finish it.
            self.assertTrue(StepExecution.objects.filter(
                part=p, step=self.osp_step, exited_at__isnull=True).exists())

    def test_reject_return_quarantines_parts(self):
        report = osp.reject_return(self.report, self.user_a)
        self.assertEqual(report.status, "FAIL")
        for p in self.parts:
            p.refresh_from_db()
            self.assertEqual(p.part_status, PartsStatus.QUARANTINED)

    def test_evaluate_all_pass_units_accepts(self):
        n = self.report.sample_size
        for i in range(n):
            self.report.measurements.create(
                tenant=self.tenant_a, definition=self.char,
                value_pass_fail="PASS", sample_number=i + 1)
        osp.evaluate_return_acceptance(self.report)
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, "PASS")

    def test_evaluate_defective_unit_rejects(self):
        # C=0 → a single defective unit rejects.
        self.report.measurements.create(
            tenant=self.tenant_a, definition=self.char,
            value_pass_fail="FAIL", sample_number=1)
        osp.evaluate_return_acceptance(self.report)
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, "FAIL")


class QualityReportSubjectConstraintTests(_OSPFixtureMixin, TenantTestCase):
    def setUp(self):
        super().setUp()
        self._build_fixtures(n_parts=1)

    def test_cannot_set_lot_and_osp_shipment(self):
        shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        lot = MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number="LOT-X", received_date=datetime.date(2026, 1, 1),
            received_by=self.user_a, quantity=Decimal("1"), quantity_remaining=Decimal("1"),
            unit_of_measure="EA", status="RECEIVED", material_type=self.part_type)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                QualityReports.objects.create(
                    tenant=self.tenant_a, step=self.osp_step,
                    material_lot=lot, osp_shipment=shipment, status="PENDING")


class SpecialProcessQualificationAtSendOutTests(_OSPFixtureMixin, TenantTestCase):
    """A step naming a special process can only send parts to a vendor qualified for
    it. Receiving holds a lot from an unqualified supplier after the fact; at send-out
    the parts haven't gone yet, so the send is refused."""

    def setUp(self):
        super().setUp()
        self._build_fixtures(n_parts=2)
        self.osp_step.outside_special_process = "Heat treat"
        self.osp_step.save(update_fields=["outside_special_process"])

    def _qualify(self, label="Heat treat", status="APPROVED", **extra):
        from Tracker.models import SupplierQualification
        return SupplierQualification.objects.create(
            tenant=self.tenant_a, supplier=self.supplier,
            scope_type=SupplierQualification.SCOPE_SPECIAL_PROCESS,
            scope_label=label, status=status, **extra)

    def _refused(self):
        with self.assertRaisesRegex(ValueError, "no active qualification for Heat treat"):
            osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        self.assertFalse(OutsideProcessShipment.objects.exists())

    def test_a_step_with_no_special_process_checks_nothing(self):
        self.osp_step.outside_special_process = ""
        self.osp_step.save(update_fields=["outside_special_process"])
        osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)

    def test_an_unqualified_vendor_is_refused(self):
        self._refused()

    def test_a_qualified_vendor_is_sent_the_parts(self):
        self._qualify(label="HEAT TREAT")  # matched case-insensitively
        shipment = osp.send_parts_out(step=self.osp_step, parts=self.parts, user=self.user_a)
        self.assertEqual(shipment.supplier, self.supplier)

    def test_a_qualification_for_another_process_does_not_count(self):
        self._qualify(label="Plating")
        self._refused()

    def test_an_expired_qualification_does_not_count(self):
        self._qualify(expiry_date=datetime.date.today() - datetime.timedelta(days=1))
        self._refused()

    def test_a_suspended_qualification_does_not_count(self):
        self._qualify(status="SUSPENDED")
        self._refused()
