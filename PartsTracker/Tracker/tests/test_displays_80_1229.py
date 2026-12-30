"""Displays round 4: an order owes back only the units that will ship to its customer
(scrapped, dismantled and rebuilt-to-stock units aren't owed; installed and core-banked
units count as gone); a lineless order owes its work orders' good units; a decided
disposition assigned to you reads "Carry out"; a late lot names the held orders waiting
on it; the dashboard's undecided dispositions open a list of them; a stop's cause is its
first report even before the window; opening balances are out of dock rejects; a split
keeps its order line and due date."""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from Tracker.models import (
    BOM, BOMLine, Companies, Material, MaterialLot, OrderLine, Orders, Parts, PartTypes, Processes,
    Steps, WorkOrder,
)
from Tracker.tests.base import TenantTestCase, make_disposition


class _Orders(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="CRI80")
        self.step = Steps.objects.create(tenant=self.tenant_a, name="Lap80", part_type=self.pt)
        self.process = Processes.objects.create(tenant=self.tenant_a, name="B80", part_type=self.pt)
        self.acme = Companies.objects.create(tenant=self.tenant_a, name="Lakes 80")
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_orders', 'view_workorder', 'view_parts', 'view_customershipment', 'full_tenant_access'])
        self.past = timezone.localdate() - timedelta(days=2)


class OwedBackTests(_Orders):

    def test_a_scrapped_customer_unit_isnt_owed_so_its_row_isnt_late_forever(self):
        from Tracker.services.mes.order_book import order_detail
        o = Orders.objects.create(tenant=self.tenant_a, name="O80a", order_number="O80a", company=self.acme,
                                  estimated_completion=self.past)
        teardown = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="TD-80a", quantity=1, process=self.process)
        Parts.objects.create(tenant=self.tenant_a, ERP_id="C80a", part_type=self.pt, order=o, work_order=teardown,
                             step=self.step, part_status="SCRAPPED")
        row = next(w for w in order_detail(o, self.user_a).work_orders if w.erp_id == "TD-80a")
        self.assertNotEqual(row.projection.state, "late")

    def test_the_owed_back_rule_keeps_units_without_a_core(self):
        keep = Parts.objects.create(tenant=self.tenant_a, ERP_id="K80", part_type=self.pt)
        Parts.objects.create(tenant=self.tenant_a, ERP_id="D80", part_type=self.pt, part_status="DISMANTLED")
        kept = set(Parts.objects.filter(part_type=self.pt).exclude(Parts.wont_ship_back_q())
                   .values_list("ERP_id", flat=True))
        self.assertEqual(kept, {keep.ERP_id})
        self.assertTrue(keep.ships_back)

    def test_an_installed_unit_on_its_own_work_order_isnt_owed_as_a_shipment(self):
        from Tracker.services.mes.order_book import order_detail
        o = Orders.objects.create(tenant=self.tenant_a, name="O80b", order_number="O80b", company=self.acme)
        line = OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt,
                                        quantity=1, due_date=self.past)
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-80b", quantity=1, related_order=o,
                                      order_line=line, process=self.process, expected_completion=self.past)
        Parts.objects.create(tenant=self.tenant_a, ERP_id="U80b", part_type=self.pt, work_order=wo,
                             step=self.step, part_status="INSTALLED")
        self.assertNotEqual(order_detail(o, self.user_a).work_orders[0].projection.state, "late")

    def test_a_lineless_order_owes_its_work_orders_good_units_not_the_gross_up(self):
        from Tracker.services.mes.order_book import order_detail
        o = Orders.objects.create(tenant=self.tenant_a, name="O80c", order_number="O80c", company=self.acme)
        WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-80c", quantity=5, target_good_quantity=4,
                                 related_order=o, process=self.process)
        self.assertEqual(order_detail(o, self.user_a).row.progress.ordered, 4)


class CarryOutTests(TenantTestCase):

    def test_a_decided_disposition_assigned_to_you_reads_carry_out(self):
        from Tracker.services.core.attention import _disposition_rows
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['view_quarantinedisposition', 'full_tenant_access'])
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pt80d")
        p1 = Parts.objects.create(tenant=self.tenant_a, ERP_id="P80d", part_type=pt)
        p2 = Parts.objects.create(tenant=self.tenant_a, ERP_id="P80e", part_type=pt)
        decided = make_disposition(tenant=self.tenant_a, part=p1, disposition_type="REWORK", assigned_to=self.user_a)
        waiting = make_disposition(tenant=self.tenant_a, part=p2, assigned_to=self.user_a)
        titles = {i.object_id: i.title for i in _disposition_rows(self.tenant_a, self.user_a, assigned_to=self.user_a)}
        self.assertTrue(titles[str(decided.id)].startswith("Carry out "))
        self.assertTrue(titles[str(waiting.id)].startswith("Decide "))


class LateLotHoldsUpHeldWorkTests(TenantTestCase):

    def test_a_held_order_waiting_on_a_late_lot_is_listed_held_with_why(self):
        from Tracker.models import WorkOrderHold
        from Tracker.services.mes.late_deliveries import late_deliveries
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Asm80")
        process = Processes.objects.create(tenant=self.tenant_a, name="A80", part_type=pt)
        kit = Material.objects.create(tenant=self.tenant_a, name="Kit 80")
        bom = BOM.objects.create(tenant=self.tenant_a, part_type=pt, bom_type='ASSEMBLY', status='RELEASED', version=1)
        BOMLine.objects.create(tenant=self.tenant_a, bom=bom, material=kit, quantity=1, source='BUY')
        MaterialLot.objects.create(tenant=self.tenant_a, material=kit, lot_number="L80", quantity=Decimal(5),
                                   quantity_remaining=Decimal(5), status="ON_ORDER",
                                   promised_date=timezone.localdate() - timedelta(days=3))
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-80h", quantity=1, process=process,
                                      workorder_status="ON_HOLD")
        WorkOrderHold.objects.create(tenant=self.tenant_a, work_order=wo, reason="QUALITY", notes="first article")
        row = next(r for r in late_deliveries(self.tenant_a) if r["lot_number"] == "L80")
        self.assertEqual([(w["erp_id"], w["held"], w["held_reason"]) for w in row["holding_up"]],
                         [("WO-80h", True, "Quality: first article")])


class AwaitingDecisionListTests(TenantTestCase):

    def test_the_ncr_list_filters_to_undecided_dispositions(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['view_ncr', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pt80n")
        waiting = make_disposition(tenant=self.tenant_a,
                                   part=Parts.objects.create(tenant=self.tenant_a, ERP_id="P80n", part_type=pt))
        make_disposition(tenant=self.tenant_a, disposition_type="REWORK",
                         part=Parts.objects.create(tenant=self.tenant_a, ERP_id="P80o", part_type=pt))
        r = self.client.get("/api/NCRs/?awaiting_decision=true")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([n["id"] for n in r.json()["results"]], [str(waiting.ncr_id)])


class DowntimeRound4Tests(TenantTestCase):

    def test_a_stops_cause_is_its_first_report_even_one_ended_before_the_window(self):
        from Tracker.models import DowntimeEvent, Equipments
        from Tracker.services.mes.downtime import downtime_summary
        m = Equipments.objects.create(tenant=self.tenant_a, name="Press 80")
        now = timezone.now()
        DowntimeEvent.objects.create(tenant=self.tenant_a, reported_by=self.user_a, equipment=m, category="UNPLANNED",
                                     start_time=now - timedelta(days=3), end_time=now - timedelta(days=1, hours=1))
        DowntimeEvent.objects.create(tenant=self.tenant_a, reported_by=self.user_a, equipment=m, category="MATERIAL",
                                     start_time=now - timedelta(days=2), end_time=now - timedelta(hours=2))
        s = downtime_summary(start=now - timedelta(days=1), end=now)   # the first report ended before it
        self.assertEqual([b.key for b in s.by_category], ["UNPLANNED"])
        self.assertEqual((s.total_events, s.total_hours), (1, 22.0))


class OpeningBalanceRejectTests(TenantTestCase):

    def test_an_opening_balance_reject_isnt_a_dock_reject(self):
        from Tracker.services.mes.dock_metrics import dock_metrics
        m = Material.objects.create(tenant=self.tenant_a, name="Seal 80")
        lot = MaterialLot.objects.create(tenant=self.tenant_a, material=m, lot_number="OB80", quantity=Decimal(5),
                                         quantity_remaining=Decimal(5), status="REJECTED", unit_of_measure="EA",
                                         received_date=timezone.localdate(), import_signature="sheet")
        make_disposition(tenant=self.tenant_a, material_lot=lot, disposition_type="SCRAP", quantity=Decimal(5))
        self.assertEqual(dock_metrics(self.tenant_a)["lots_rejected"], 0)

    def test_a_deleted_lots_inspection_isnt_a_dock_decision(self):
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import StepExecution
        from Tracker.services.mes.dock_metrics import dock_metrics
        m = Material.objects.create(tenant=self.tenant_a, name="Seal 80b")
        lot = MaterialLot.objects.create(tenant=self.tenant_a, material=m, lot_number="L80b", quantity=Decimal(5),
                                         quantity_remaining=Decimal(5), status="ACCEPTED", unit_of_measure="EA",
                                         received_date=timezone.localdate(), archived=True)
        step = Steps.objects.create(tenant=self.tenant_a, name="Inspect 80b",
                                    part_type=PartTypes.objects.create(tenant=self.tenant_a, name="Pt80b"))
        StepExecution.objects.create(tenant=self.tenant_a, step=step, subject_content_type=ContentType.objects.get_for_model(lot),
                                     subject_id=lot.id, status="COMPLETED", exited_at=timezone.now())
        self.assertEqual(dock_metrics(self.tenant_a)["decided"], 0)


class SplitKeepsTheLineTests(_Orders):

    def test_a_split_keeps_its_order_line_and_due_date(self):
        from Tracker.services.mes.work_order import split_work_order
        o = Orders.objects.create(tenant=self.tenant_a, name="O80s", order_number="O80s", company=self.acme)
        line = OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt,
                                        quantity=2, due_date=self.past)
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-80s", quantity=2, related_order=o,
                                      order_line=line, process=self.process, expected_completion=self.past)
        parts = [Parts.objects.create(tenant=self.tenant_a, ERP_id=f"S80-{i}", part_type=self.pt, work_order=wo,
                                      step=self.step) for i in range(2)]
        child = split_work_order(wo, reason="OPERATION", actor=self.user_a, new_erp_id="WO-80s-1",
                                 part_ids=[parts[0].id])
        child.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual((child.order_line_id, child.expected_completion), (line.id, self.past))
        self.assertEqual(line.remaining_quantity, 0)
