"""Displays round 3: past due with anything undelivered reads Late (units waiting at Ship,
unscheduled work); a stop's cause doesn't change with the window, work-centre events
stand alone and touching events are two stops; "Dispositions to take" offers only what
waits on a decision; receiving inspections of purchased lots are out of FPY; opening
balances are out of the dock's receipts; a cleared time standard plans nothing; cores
are dealt across lines."""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from Tracker.models import (
    Companies, Material, MaterialLot, OrderLine, Orders, Parts, PartTypes, Processes, QualityReports,
    Steps, WorkOrder,
)
from Tracker.tests.base import TenantTestCase, make_disposition


class PastDueTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="CRI75c")
        self.ship = Steps.objects.create(tenant=self.tenant_a, name="Ship", part_type=self.pt,
                                         step_type="TERMINAL", is_terminal=True, terminal_status="SHIPPED")
        self.step = Steps.objects.create(tenant=self.tenant_a, name="Lap75c", part_type=self.pt)
        self.process = Processes.objects.create(tenant=self.tenant_a, name="B75c", part_type=self.pt)
        self.acme = Companies.objects.create(tenant=self.tenant_a, name="Lakes 75c")
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_orders', 'view_workorder', 'view_parts', 'view_customershipment', 'full_tenant_access'])

    def _order(self, name, due_in=-2):
        o = Orders.objects.create(tenant=self.tenant_a, name=name, order_number=name, company=self.acme)
        line = OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt,
                                        quantity=1, due_date=timezone.localdate() + timedelta(days=due_in))
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id=f"WO-{name}", quantity=1, related_order=o,
                                      order_line=line, process=self.process, expected_completion=line.due_date)
        return o, wo

    def test_units_waiting_at_ship_past_due_read_late(self):
        from Tracker.services.mes.order_book import order_detail
        o, wo = self._order("O75c")
        Parts.objects.create(tenant=self.tenant_a, ERP_id="U75c", part_type=self.pt, work_order=wo,
                             step=self.ship, part_status="IN_PROGRESS")
        detail = order_detail(o, self.user_a)
        self.assertEqual((detail.row.projection.state, detail.work_orders[0].projection.state), ("late", "late"))
        self.assertTrue(detail.row.at_risk)

    def test_unscheduled_work_past_due_reads_late(self):
        from Tracker.services.mes.order_book import order_detail
        o, wo = self._order("O75d")
        Parts.objects.create(tenant=self.tenant_a, ERP_id="U75d", part_type=self.pt, work_order=wo,
                             step=self.step, part_status="PENDING")   # no schedule task
        self.assertEqual(order_detail(o, self.user_a).row.projection.state, "late")

    def test_a_new_build_line_isnt_short_of_cores(self):
        from Tracker.services.mes.order_book import order_book
        from Tracker.services.reman.core_part import create_core
        o = Orders.objects.create(tenant=self.tenant_a, name="O75e", order_number="O75e", company=self.acme)
        OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt, quantity=3,
                                 due_date=timezone.localdate() + timedelta(days=9))
        OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=2, part_type=self.pt, quantity=1,
                                 due_date=timezone.localdate() + timedelta(days=9), fulfilment='REPAIR_RETURN')
        create_core(tenant=self.tenant_a, core_type=self.pt, customer=self.acme, fulfilment_mode='REPAIR_RETURN',
                    order=o, received_by=self.user_a, received_date=timezone.localdate())
        row = next(r for r in order_book(self.user_a, self.tenant_a).rows if r.order_number == "O75e")
        self.assertNotIn("cores_missing", [b.kind for b in row.blockers])


class DowntimeRound3Tests(TenantTestCase):

    def _ev(self, **kw):
        from Tracker.models import DowntimeEvent
        return DowntimeEvent.objects.create(tenant=self.tenant_a, reported_by=self.user_a, **kw)

    def test_the_cause_is_the_first_reported_whatever_the_window(self):
        from Tracker.models import Equipments
        from Tracker.services.mes.downtime import downtime_summary
        m = Equipments.objects.create(tenant=self.tenant_a, name="Press 75c")
        now = timezone.now()
        self._ev(equipment=m, category="UNPLANNED", start_time=now - timedelta(days=3), end_time=now - timedelta(hours=1))
        self._ev(equipment=m, category="MATERIAL", start_time=now - timedelta(days=2), end_time=now - timedelta(hours=2))
        s = downtime_summary(start=now - timedelta(days=1), end=now)   # both began before the window
        self.assertEqual([b.key for b in s.by_category], ["UNPLANNED"])

    def test_work_centre_events_stand_alone_and_touching_events_are_two_stops(self):
        from Tracker.models import Equipments, WorkCenter
        from Tracker.services.mes.downtime import downtime_summary
        wc = WorkCenter.objects.create(tenant=self.tenant_a, name="Cell 75c")
        m = Equipments.objects.create(tenant=self.tenant_a, name="Mill 75c")
        t0 = timezone.now() - timedelta(hours=6)
        self._ev(work_center=wc, category="NO_OPERATOR", start_time=t0, end_time=t0 + timedelta(hours=2))
        self._ev(work_center=wc, category="NO_WORK", start_time=t0 + timedelta(hours=1), end_time=t0 + timedelta(hours=3))
        self._ev(equipment=m, category="UNPLANNED", start_time=t0, end_time=t0 + timedelta(hours=1))
        self._ev(equipment=m, category="CHANGEOVER", start_time=t0 + timedelta(hours=1), end_time=t0 + timedelta(hours=2))
        s = downtime_summary(start=t0 - timedelta(hours=1), end=timezone.now())
        self.assertEqual(s.total_events, 4)
        self.assertEqual(s.total_hours, 6.0)


class DispositionsToTakeTests(TenantTestCase):

    def test_a_decided_disposition_being_carried_out_isnt_offered(self):
        from Tracker.services.core.attention import needs_you
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_quarantinedisposition', 'change_ncr', 'full_tenant_access'])
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pt75g")
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id="P75g", part_type=pt)
        part2 = Parts.objects.create(tenant=self.tenant_a, ERP_id="P75h", part_type=pt)
        waiting = make_disposition(tenant=self.tenant_a, part=part)
        make_disposition(tenant=self.tenant_a, part=part2, disposition_type="REWORK")
        ids = [i.object_id for b in needs_you(self.tenant_a, self.user_a)['buckets'].values()
               for i in b if i.kind == 'disposition']
        self.assertEqual(ids, [str(waiting.id)])


class IncomingIsntProductionFpyTests(TenantTestCase):

    def test_a_lots_receiving_inspection_is_out_of_fpy(self):
        m = Material.objects.create(tenant=self.tenant_a, name="Seal 75i")
        lot = MaterialLot.objects.create(tenant=self.tenant_a, material=m, lot_number="L75i", quantity=Decimal(5),
                                         quantity_remaining=Decimal(5), status="REJECTED",
                                         received_date=timezone.localdate())
        QualityReports.objects.create(tenant=self.tenant_a, material_lot=lot, status="FAIL")
        self.assertFalse(QualityReports.objects.all().of_process().filter(material_lot=lot).exists())


class OpeningBalanceTests(TenantTestCase):

    def test_an_opening_balance_isnt_a_receipt(self):
        from Tracker.services.mes.dock_metrics import dock_metrics
        m = Material.objects.create(tenant=self.tenant_a, name="Seal 75j")
        MaterialLot.objects.create(tenant=self.tenant_a, material=m, lot_number="OB75j", quantity=Decimal(5),
                                   quantity_remaining=Decimal(5), status="ACCEPTED", unit_of_measure="EA",
                                   received_date=timezone.localdate(), import_signature="sheet")
        self.assertEqual(dock_metrics(self.tenant_a)['lots_received'], 0)


class ClearedStandardTests(TenantTestCase):

    def test_a_cleared_time_standard_plans_nothing(self):
        from Tracker.models import ProcessStep, StepTiming
        from Tracker.services.mes.labor_report import planned_operator_hours
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pt75k")
        proc = Processes.objects.create(tenant=self.tenant_a, name="P75k", part_type=pt)
        step = Steps.objects.create(tenant=self.tenant_a, name="Lap75k", part_type=pt)
        ProcessStep.objects.create(process=proc, step=step, order=1)
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-75k", quantity=2, process=proc)
        t = StepTiming.objects.create(tenant=self.tenant_a, step=step, cycle_time_minutes=30, setup_minutes=10)
        self.assertIsNotNone(planned_operator_hours(wo))
        StepTiming.objects.filter(pk=t.pk).update(archived=True)
        self.assertIsNone(planned_operator_hours(wo))
