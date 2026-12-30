"""Shop-floor round 3 — 2026-12-15 (batch 37). Each test failed on the code before its
fix. Item 1 (one table of what each part status means) is proved by
test_part_status_lint, with INSTALLED's hold refusal here; the AssemblyUsage lint is
test_assembly_usage_lint."""
from Tracker.models import (
    EdgeType, Parts, PartsStatus, QualityReports, StepExecution, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_shop_floor_round2_1208 import AUTH, _Shop


class _R3(_Shop):
    slug = "sf37"

    def _done_visit(self, part, step, next_step):
        from django.utils import timezone
        StepExecution.objects.filter(part=part, step=step).update(
            status="COMPLETED", next_step=next_step, exited_at=timezone.now())


# --- 1: INSTALLED isn't holdable (the table's NOT_HOLDABLE) ---------------------------------

class InstalledIsNotHoldableTests(_R3):

    def test_a_fitted_part_isnt_put_on_hold(self):
        from Tracker.services.mes.part_status import hold_parts
        a = self._step("A", 1)
        wo = self._wo()
        p = self._part(wo, "W-1", step=a, status=PartsStatus.INSTALLED, visit=False)
        [r] = hold_parts(self.tenant.id, [p.pk], reason="Check it", user=self.user)
        self.assertFalse(r.ok)


# --- 2: a staged lot is moved by its own engine ---------------------------------------------

class StagedLotMovesByItsEngineTests(_R3):

    def test_a_lot_left_all_ready_moves_on(self):
        from Tracker.services.mes.advancement import try_advance_lot
        a = self._step("A", 1, requires_batch_completion=True)
        b = self._step("B", 2)
        self._edge(a, b)
        wo = self._wo()
        p1 = self._part(wo, "W-1", step=a, status=PartsStatus.READY_FOR_NEXT_STEP)
        p2 = self._part(wo, "W-2", step=a)
        self._done_visit(p1, a, b)
        # The lot-mate it waited for leaves another way (no "last one to finish").
        Parts.objects.filter(pk=p2.pk).update(part_status=PartsStatus.SCRAPPED)
        try_advance_lot(work_order_id=str(wo.id), step_id=str(a.id),
                        tenant_id=str(self.tenant.id), operator=self.user)
        p1.refresh_from_db()
        self.assertEqual(p1.step_id, b.id)


# --- 3, 4, 6: splits and their undo ---------------------------------------------------------

class SplitsTests(_R3):

    def _two(self):
        a = self._step("A", 1)
        wo = self._wo()
        done = self._part(wo, "W-1", step=a, status=PartsStatus.COMPLETED, visit=False)
        live = self._part(wo, "W-2", step=a)
        return wo, done, live

    def test_a_split_leaving_only_ended_units_completes_the_parent(self):              # 3
        from Tracker.models import WorkOrderSplitReason
        from Tracker.services.mes.work_order import split_work_order
        wo, done, live = self._two()
        split_work_order(wo, WorkOrderSplitReason.OPERATION, self.user, "WO-1-S",
                         part_ids=[live.pk])
        wo.refresh_from_db()
        self.assertEqual(wo.workorder_status, WorkOrderStatus.COMPLETED)

    def test_no_undo_onto_an_ended_parent(self):                                       # 4
        from Tracker.models import WorkOrderSplitReason
        from Tracker.services.mes.work_order import split_work_order, undo_split
        wo, done, live = self._two()
        child = split_work_order(wo, WorkOrderSplitReason.OPERATION, self.user, "WO-1-S",
                                 part_ids=[live.pk])
        type(wo).objects.filter(pk=wo.pk).update(workorder_status=WorkOrderStatus.CANCELLED)
        with self.assertRaisesMessage(ValueError, "Reopen"):
            undo_split(child, self.user)

    def test_an_operation_split_refuses_a_shipped_unit(self):                          # 6
        from Tracker.models import WorkOrderSplitReason
        from Tracker.services.mes.work_order import split_work_order
        wo, done, live = self._two()
        Parts.objects.filter(pk=live.pk).update(part_status=PartsStatus.SHIPPED)
        with self.assertRaises(ValueError):
            split_work_order(wo, WorkOrderSplitReason.OPERATION, self.user, "WO-1-S",
                             part_ids=[live.pk])


# --- 5: a short-closed order is reopened for a unit put back to work -------------------------
# Superseded by the 12/16 ruling (B: whoever closed it); it used to stay closed.

class ShortClosedOrderTests(_R3):

    def test_reopening_a_core_finds_its_short_closed_order(self):
        from datetime import date
        from Tracker.models import WorkOrder
        from Tracker.services.reman.core import order_its_ending_closed
        from Tracker.services.reman.core_part import create_core
        a = self._step("A", 1)
        wo = self._wo()
        core = create_core(tenant=self.tenant, core_number="CORE-37", core_type=self.pt,
                           fulfilment_mode="EXCHANGE", status="SCRAPPED", work_order=wo, step=a,
                           received_date=date(2026, 12, 1), received_by=self.user)
        # A core scrapped in the short-close's loop let the cascade stamp it the closer.
        WorkOrder.objects.filter(pk=wo.pk).update(
            workorder_status=WorkOrderStatus.COMPLETED, short_closed=True, auto_closed_by=core.part)
        core.part.refresh_from_db()
        self.assertEqual(order_its_ending_closed(core).pk, wo.pk)


# --- 7: the sampling gate waits for a decided report ----------------------------------------

class SamplingGateWaitsForAVerdictTests(_R3):

    def test_a_pending_report_doesnt_release_the_unit(self):
        a = self._step("A", 1, sampling_required=True)
        wo = self._wo()
        p = self._part(wo, "W-1", step=a)
        Parts.objects.filter(pk=p.pk).update(requires_sampling=True)
        p.refresh_from_db()
        se = StepExecution.objects.get(part=p, step=a)
        QualityReports.objects.create(tenant=self.tenant, part=p, step=a, step_execution=se,
                                      status="PENDING")
        ok, blockers = a.can_advance_from_step(se, wo)
        self.assertFalse(ok)
        self.assertTrue(any("Sampling inspection required" in str(b) for b in blockers), blockers)


# --- 8: a rollback approval applies only while its visit is open ----------------------------

class RollbackApprovalAfterMovingOnTests(_R3):

    def test_approving_after_the_part_moved_on_is_refused(self):
        from Tracker.models import BlockType, OverrideStatus, StepOverride
        from django.contrib.auth import get_user_model
        from Tracker.services.mes.step_override import approve_step_override
        a, b = self._step("A", 1), self._step("B", 2)
        wo = self._wo()
        p = self._part(wo, "W-1", step=a)
        ex = StepExecution.objects.get(part=p, step=a)
        override = StepOverride.objects.create(
            tenant=self.tenant, step_execution=ex, block_type=BlockType.ROLLBACK,
            requested_by=self.user, reason="Wrong unit started here", status=OverrideStatus.PENDING)
        # The part moves on before the approval.
        ex.status, ex.next_step = "COMPLETED", b
        from django.utils import timezone
        ex.exited_at = timezone.now()
        ex.save()
        Parts.objects.filter(pk=p.pk).update(step=b)
        StepExecution.objects.create(tenant=self.tenant, part=p, step=b, visit_number=1,
                                     status="IN_PROGRESS", training_authorization=AUTH)
        approver = get_user_model().objects.create_user(
            username="sf37-qa", email="sf37qa@x.test", password="x", tenant=self.tenant)
        with self.assertRaisesMessage(ValueError, "moved on"):
            approve_step_override(override, approver)
        override.refresh_from_db()
        self.assertEqual(override.status, OverrideStatus.PENDING)


# --- 9: no correction back to work on an ended order -----------------------------------------

class NoCorrectionToPendingOnAnEndedOrderTests(_R3):

    def test_back_to_pending_on_a_completed_order_is_refused(self):
        from Tracker.services.mes.part_status import correct_status
        a = self._step("A", 1)
        wo = self._wo(status=WorkOrderStatus.COMPLETED)
        p = self._part(wo, "W-1", step=a, status=PartsStatus.IN_STOCK, visit=False)
        [r] = correct_status(self.tenant.id, [p.pk], PartsStatus.PENDING,
                             reason="Entered as stock by mistake", user=self.user)
        self.assertFalse(r.ok)


# --- 10: rework done at the Fail edge's own step, whatever its type ---------------------------

class ReworkAtAnOrdinaryStepTests(_R3):

    def test_finishing_the_fail_edges_step_ends_the_rework(self):
        from Tracker.services.mes.parts import advance_part_step
        from Tracker.tests.base import make_disposition
        check = self._step("Check", 1)
        fix = self._step("Fix", 2)            # an ordinary TASK step, not REWORK
        done = self._step("Done", 3, is_terminal=True)
        self._edge(check, done)
        self._edge(check, fix, EdgeType.ALTERNATE)
        self._edge(fix, done)
        wo = self._wo()
        p = self._part(wo, "W-1", step=fix, status=PartsStatus.REWORK_NEEDED)
        make_disposition(tenant=self.tenant, part=p, step=check, disposition_type="REWORK",
                         current_state="IN_PROGRESS")
        advance_part_step(p, operator=self.user, skip_gate_check=True)
        p.refresh_from_db()
        self.assertNotIn(p.part_status, (PartsStatus.REWORK_NEEDED, PartsStatus.REWORK_IN_PROGRESS))


# --- b: a disposition on a fitted part takes it out first -------------------------------------

class DispositionOnAFittedPartTests(_R3):

    def test_scrapping_a_fitted_part_removes_it_from_its_unit(self):
        from Tracker.models import AssemblyUsage
        from Tracker.services.mes.assembly_usage import install_assembly_usage
        from Tracker.services.qms.disposition import decide_disposition
        from Tracker.tests.base import make_disposition
        a = self._step("A", 1)
        wo = self._wo()
        unit = self._part(wo, "W-1", step=a)
        comp = self._part(wo, "W-2", step=None, status=PartsStatus.IN_STOCK, visit=False)
        usage = install_assembly_usage(tenant=self.tenant, assembly=unit, component=comp, user=self.user)
        comp.refresh_from_db()
        self.assertEqual(comp.part_status, PartsStatus.INSTALLED)
        d = make_disposition(tenant=self.tenant, part=comp, description="Cracked")
        decide_disposition(d, disposition_type="SCRAP", authorized_by=self.user)
        usage.refresh_from_db()
        comp.refresh_from_db()
        self.assertIsNotNone(usage.removed_at)
        self.assertEqual(comp.part_status, PartsStatus.SCRAPPED)
        self.assertFalse(AssemblyUsage.objects.installed().filter(component=comp).exists())


# --- 11, c: through the API ------------------------------------------------------------------

class ApiTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        from Tracker.models import PartTypes, Processes, ProcessStep, Steps, WorkOrder
        self.pt = PartTypes.objects.create(name="Gear", ID_prefix="G")
        proc = Processes.objects.create(name="Gear build", part_type=self.pt, status="APPROVED")
        self.step = Steps.objects.create(name="Cut", part_type=self.pt)
        ProcessStep.objects.create(process=proc, step=self.step, order=1, is_entry_point=True)
        self.wo = WorkOrder.objects.create(ERP_id="WO-G", quantity=2, process=proc,
                                           workorder_status=WorkOrderStatus.IN_PROGRESS)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'add_workorder', 'change_workorder', 'view_workorder', 'add_assemblyusage', 'view_assemblyusage',
            'change_assemblyusage', 'delete_assemblyusage', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)

    def test_raising_the_quantity_after_a_scrap_makes_the_units(self):                 # 11
        from Tracker.services.mes.work_order import create_parts_batch
        create_parts_batch(self.wo, self.pt, self.step, quantity=2)
        first = Parts.objects.filter(work_order=self.wo).order_by("ERP_id").first()
        Parts.objects.filter(pk=first.pk).update(part_status=PartsStatus.SCRAPPED)
        resp = self.client.post(f"/api/WorkOrders/{self.wo.id}/set_quantity/", {"quantity": 3},   # parts started counts the scrapped one (10/29): 2 -> 3 makes one
                                format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        live = Parts.objects.filter(work_order=self.wo).exclude(part_status=PartsStatus.SCRAPPED)
        self.assertEqual(live.count(), 2)

    def test_the_generic_endpoint_refuses_a_scrapped_component(self):                  # c
        unit = Parts.objects.create(ERP_id="G-1", part_type=self.pt, work_order=self.wo, step=self.step)
        comp = Parts.objects.create(ERP_id="G-2", part_type=self.pt, part_status=PartsStatus.SCRAPPED)
        resp = self.client.post("/api/AssemblyUsages/", {"assembly": str(unit.pk),
                                "component": str(comp.pk), "quantity": 1}, format="json")
        self.assertEqual(resp.status_code, 400, resp.content)
