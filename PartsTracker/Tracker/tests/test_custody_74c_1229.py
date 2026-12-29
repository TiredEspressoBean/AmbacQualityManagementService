"""Custody round 3: a new lot is held to the location rule; a lot edit's move follows the
move rule; part history leaves out the work order a unit closed; a rollback's ended visit
expires its pending override; a stock-sheet re-upload's move is recorded by id."""
from decimal import Decimal
from unittest import mock

from django.utils import timezone

from Tracker.models import (
    Material, MaterialLot, Parts, PartTypes, Processes, ProcessStep, RecordEdit, StepEdge,
    StepExecution, Steps, StorageLocation, WorkOrder,
)
from Tracker.models.mes_lite import EdgeType
from Tracker.tests.base import TenantTestCase


class LotLocationRuleTests(TenantTestCase):

    def _ctx(self):
        return {"request": mock.Mock(user=self.user_a, tenant=self.tenant_a)}

    def test_a_new_lot_cant_go_to_an_inactive_location_or_a_held_only_cage(self):
        from Tracker.serializers.mes_standard import MaterialLotSerializer
        m = Material.objects.create(tenant=self.tenant_a, name="Seal 74c")
        gone = StorageLocation.objects.create(tenant=self.tenant_a, name="Old 74c", is_active=False)
        cage = StorageLocation.objects.create(tenant=self.tenant_a, name="Cage 74c", held_only=True)
        for loc, said in ((gone, "Old 74c is no longer in use."), (cage, "Cage 74c is for held stock only")):
            s = MaterialLotSerializer(data={"material": str(m.pk), "quantity": "5", "location": str(loc.pk),
                                            "lot_number": f"N-{loc.name}", "unit_of_measure": "EA"},
                                      context=self._ctx())
            self.assertFalse(s.is_valid())
            self.assertIn("location", s.errors, s.errors)
            self.assertIn(said, str(s.errors["location"]))

    def test_a_used_up_lot_cant_be_moved_by_an_edit(self):
        from Tracker.serializers.mes_standard import MaterialLotSerializer
        m = Material.objects.create(tenant=self.tenant_a, name="Seal 74d")
        a = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack 74c")
        b = StorageLocation.objects.create(tenant=self.tenant_a, name="Rack 74d")
        lot = MaterialLot.objects.create(tenant=self.tenant_a, material=m, lot_number="L74c", quantity=Decimal(5),
                                         quantity_remaining=Decimal(0), status="CONSUMED", location=a,
                                         received_date=timezone.localdate())
        s = MaterialLotSerializer(lot, data={"location": str(b.pk)}, partial=True, context=self._ctx())
        self.assertFalse(s.is_valid())
        self.assertIn("isn't on the shelf", str(s.errors["location"]))

    def test_a_sheet_moving_an_untouched_lot_records_the_move(self):
        from Tracker.services.mes.stock_import import import_stock_rows
        from Tracker.utils.tenant_context import tenant_context
        a = StorageLocation.objects.create(tenant=self.tenant_a, name="Shelf A74")
        b = StorageLocation.objects.create(tenant=self.tenant_a, name="Shelf B74")
        PartTypes.objects.create(tenant=self.tenant_a, name="Gasket 74", ERP_id="G74", can_buy=True)
        row = {"lot_number": "OB-74", "item": "G74", "quantity": "10", "location": "Shelf A74"}
        with tenant_context(self.tenant_a.id):
            first = import_stock_rows(tenant=self.tenant_a, rows=[row], user=self.user_a)
            self.assertEqual(first["created"], 1, first)
            again = import_stock_rows(tenant=self.tenant_a, rows=[{**row, "location": "Shelf B74"}],
                                      user=self.user_a)
        self.assertEqual(again["updated"], 1, again)
        lot = MaterialLot.objects.get(lot_number="OB-74")
        edit = RecordEdit.objects.get(object_id=lot.id, field_name="storage_location")
        self.assertEqual((edit.old_ref, edit.new_ref), (str(a.pk), str(b.pk)))


class HistoryAndRollbackTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        pt = PartTypes.objects.create(tenant=t, name="Pt74c")
        process = Processes.objects.create(tenant=t, name="P74c", part_type=pt)
        self.first = Steps.objects.create(tenant=t, name="Lap 74c", part_type=pt, rollback_requires_approval=False)
        second = Steps.objects.create(tenant=t, name="Pack 74c", part_type=pt, rollback_requires_approval=False)
        ProcessStep.objects.create(process=process, step=self.first, order=1)
        ProcessStep.objects.create(process=process, step=second, order=2)
        StepEdge.objects.create(process=process, from_step=self.first, to_step=second, edge_type=EdgeType.DEFAULT)
        self.wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-74c", quantity=1, workorder_status="IN_PROGRESS",
                                           process=process)
        self.part = Parts.objects.create(tenant=t, ERP_id="P-74c", part_type=pt, work_order=self.wo,
                                         step=self.first, part_status="IN_PROGRESS")

    def test_part_history_leaves_out_the_work_order_it_closed(self):
        from Tracker.services.mes.part_history import _related_objects
        WorkOrder.objects.filter(pk=self.wo.pk).update(auto_closed_by=self.part)
        self.assertNotIn("WorkOrder", {m.__name__ for m, _ in _related_objects(self.part)})

    def test_a_rollback_expires_the_pending_override_on_the_visit_it_ends(self):
        from Tracker.models.qms import StepOverride
        from Tracker.services.mes.parts import advance_part_step, rollback_part_step
        StepExecution.objects.create(tenant=self.tenant_a, part=self.part, step=self.first, visit_number=1,
                                     status="IN_PROGRESS", assigned_to=self.user_a, started_at=timezone.now())
        advance_part_step(self.part, operator=self.user_a, skip_gate_check=True)
        self.part.refresh_from_db()
        current = StepExecution.objects.open().get(part=self.part)
        o = StepOverride.objects.create(tenant=self.tenant_a, step_execution=current, block_type="QA_SIGNOFF",
                                        reason="x", requested_by=self.user_a, status="PENDING")
        rollback_part_step(self.part, self.user_a, reason="Advanced it by mistake")
        o.refresh_from_db()
        current.refresh_from_db()
        self.assertEqual((current.status, o.status), ("ROLLED_BACK", "EXPIRED"))
