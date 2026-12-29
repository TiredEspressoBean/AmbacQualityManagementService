"""Displays round 2: the dock counts confirmed rejects of supply per delivery; the order
row and its work-order rows judge "built but not shipped" by what is still owed; ready
to ship is the shipping rule; a stop logged under two causes counts once everywhere;
a whole-lot request badges Pending; the defect trend compares equal whole-day halves;
defects are tallied by name and count; the operator day keeps the fall-back hour;
on-time delivery measures a repair unit against its order."""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.utils import timezone

from Tracker.models import (
    Companies, CustomerShipment, Material, MaterialLot, OrderLine, Orders, Parts, PartTypes,
    Processes, QualityErrorsList, QualityReportDefect, QualityReports, StepExecution, Steps,
    WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase, make_disposition


class DockRejectTests(TenantTestCase):

    def _lot(self, n, **kw):
        m = Material.objects.create(tenant=self.tenant_a, name=f"Seal {n}")
        return MaterialLot.objects.create(tenant=self.tenant_a, material=m, lot_number=n, quantity=Decimal(10),
                                          quantity_remaining=Decimal(10), unit_of_measure="EA",
                                          received_date=timezone.localdate(), **kw)

    def test_only_confirmed_rejects_of_supply_count_once_per_delivery(self):
        from Tracker.services.mes.dock_metrics import dock_metrics
        head = self._lot("D75", status="REJECTED")
        piece = self._lot("D75-1", status="REJECTED", parent_lot=head)
        grand = self._lot("D75-1-1", status="REJECTED", parent_lot=piece)
        for lot in (head, grand):   # two decisions in one delivery, two levels down
            make_disposition(tenant=self.tenant_a, material_lot=lot, disposition_type="RETURN_TO_SUPPLIER",
                             quantity=Decimal(1))
        asked = self._lot("D75b", status="QUARANTINE")
        make_disposition(tenant=self.tenant_a, material_lot=asked, disposition_type="SCRAP", decided=False,
                         quantity=Decimal(1))
        damaged = self._lot("D75c", status="SCRAPPED")
        make_disposition(tenant=self.tenant_a, material_lot=damaged, disposition_type="SCRAP",
                         supplier_caused=False, quantity=Decimal(1))
        self.assertEqual(dock_metrics(self.tenant_a)['lots_rejected'], 1)


class OrderOwedTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="CRI75b")
        self.ship = Steps.objects.create(tenant=self.tenant_a, name="Ship", part_type=self.pt,
                                         step_type="TERMINAL", is_terminal=True, terminal_status="SHIPPED")
        self.process = Processes.objects.create(tenant=self.tenant_a, name="B75b", part_type=self.pt)
        self.acme = Companies.objects.create(tenant=self.tenant_a, name="Lakes 75b")
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_orders', 'view_workorder', 'view_parts', 'view_customershipment', 'full_tenant_access'])

    def _order(self, qty, due_in):
        o = Orders.objects.create(tenant=self.tenant_a, name=f"O-{qty}-{due_in}", order_number=f"O-{qty}-{due_in}",
                                  company=self.acme)
        line = OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt,
                                        quantity=qty, due_date=timezone.localdate() + timedelta(days=due_in))
        # One extra unit to cover scrap (the yield gross-up): the order is owed `qty`.
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id=f"WO-{o.name}", quantity=qty + 1,
                                      target_good_quantity=qty,
                                      related_order=o, order_line=line, process=self.process,
                                      expected_completion=line.due_date)
        return o, wo

    def _unit(self, wo, n, status):
        return Parts.objects.create(tenant=self.tenant_a, ERP_id=f"{wo.ERP_id}-{n}", part_type=self.pt,
                                    work_order=wo, step=self.ship, part_status=status)

    def test_surplus_and_installed_units_dont_keep_a_met_order_late(self):
        from Tracker.services.mes.order_book import order_detail
        o, wo = self._order(1, -2)
        sh = CustomerShipment.objects.create(tenant=self.tenant_a, customer=self.acme, shipment_number="S75b",
                                             shipped_at=timezone.now())
        shipped = self._unit(wo, 1, "SHIPPED")
        Parts.objects.filter(pk=shipped.pk).update(customer_shipment=sh)
        self._unit(wo, 2, "COMPLETED")   # the yield gross-up: not owed
        detail = order_detail(o, self.user_a)
        self.assertEqual(detail.row.projection.state, "on_track")
        self.assertEqual(detail.work_orders[0].projection.state, "on_track")

    def test_owed_and_built_reads_late_on_the_row_and_its_work_order(self):
        from Tracker.services.mes.order_book import order_detail
        o, wo = self._order(1, -2)
        self._unit(wo, 1, "COMPLETED")
        self._unit(wo, 2, "COMPLETED")   # built, none shipped: one is owed
        detail = order_detail(o, self.user_a)
        self.assertEqual((detail.row.projection.state, detail.work_orders[0].projection.state), ("late", "late"))

    def test_a_held_unit_at_the_last_step_isnt_ready_to_ship(self):
        from Tracker.services.mes.order_book import order_detail
        o, wo = self._order(2, 5)
        self._unit(wo, 1, "QUARANTINED")
        self.assertEqual(order_detail(o, self.user_a).ready_to_ship, 0)

    def test_a_repair_unit_is_measured_against_its_order(self):
        from Tracker.services.mes.shipping import delivery_performance
        o = Orders.objects.create(tenant=self.tenant_a, name="O75r", company=self.acme)
        OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt, quantity=1,
                                 due_date=timezone.localdate() + timedelta(days=3))
        teardown = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-TD-75r", quantity=1,
                                            process=self.process)
        sh = CustomerShipment.objects.create(tenant=self.tenant_a, customer=self.acme, shipment_number="S75r",
                                             shipped_at=timezone.now())
        Parts.objects.create(tenant=self.tenant_a, ERP_id="C75r", part_type=self.pt, work_order=teardown,
                             order=o, part_status="SHIPPED", customer_shipment=sh)
        d = delivery_performance(self.tenant_a)
        self.assertEqual((d['deliveries'], d['on_time'], d['unmeasured']), (1, 1, 0))


class DowntimeCauseTests(TenantTestCase):

    def test_a_stop_logged_under_two_causes_counts_once(self):
        from Tracker.models import DowntimeEvent, Equipments
        from Tracker.services.mes.downtime import downtime_summary
        m = Equipments.objects.create(tenant=self.tenant_a, name="Lathe 75b")
        t0 = timezone.now() - timedelta(hours=5)
        DowntimeEvent.objects.create(tenant=self.tenant_a, equipment=m, category="UNPLANNED",
                                     start_time=t0, end_time=t0 + timedelta(hours=2), reported_by=self.user_a)
        DowntimeEvent.objects.create(tenant=self.tenant_a, equipment=m, category="MATERIAL",
                                     start_time=t0 + timedelta(hours=1), end_time=t0 + timedelta(hours=3),
                                     reported_by=self.user_b)
        s = downtime_summary(start=t0 - timedelta(hours=1), end=timezone.now())
        self.assertEqual((s.total_hours, s.total_events), (3.0, 1))
        self.assertEqual(sum(b.hours for b in s.by_category), s.total_hours)
        self.assertEqual([(b.key, b.events) for b in s.by_category], [("UNPLANNED", 1)])


class DefectTallyTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.pt = PartTypes.objects.create(tenant=t, name="Pt75b")
        self.step = Steps.objects.create(tenant=t, part_type=self.pt, name="Insp75b", step_type="TASK")
        self.wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-75d", workorder_status=WorkOrderStatus.IN_PROGRESS,
                                           quantity=1, process=Processes.objects.create(tenant=t, name="P75d",
                                                                                         part_type=self.pt))
        self.n = 0
        self.authenticate_as(self.user_a, self.tenant_a)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_qualityreports', 'view_qualityerrorslist', 'view_quarantinedisposition', 'full_tenant_access'])

    def _fail(self, *defects, created=None):
        self.n += 1
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id=f"P75d-{self.n}", part_type=self.pt,
                                    work_order=self.wo, step=self.step)
        r = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=self.step, status="FAIL")
        if created:
            QualityReports.objects.filter(pk=r.pk).update(created_at=created)
        for err, count in defects:
            QualityReportDefect.objects.create(report=r, error_type=err, count=count)
        return r

    def test_defects_are_tallied_by_name_and_count_including_retired_types(self):
        old = QualityErrorsList.objects.create(tenant=self.tenant_a, error_name="Scratch", error_example="x",
                                               archived=True)
        new = QualityErrorsList.objects.create(tenant=self.tenant_a, error_name="Scratch", error_example="x")
        self._fail((old, 5))
        self._fail((new, 1))
        pareto = self.client.get('/api/dashboard/defect-pareto/').data
        self.assertEqual(([(d['errorType'], d['count']) for d in pareto['data']], pareto['total']), ([("Scratch", 6)], 6))
        repeat = self.client.get('/api/dashboard/repeat-defects/', {'min_occurrences': 2}).data
        self.assertEqual([(d['error_type'], d['count']) for d in repeat['data']], [("Scratch", 6)])

    def test_a_steady_rate_reads_flat(self):
        err = QualityErrorsList.objects.create(tenant=self.tenant_a, error_name="Burr", error_example="x")
        now = timezone.now()
        for back in range(7):
            self._fail((err, 1), created=now - timedelta(days=back))
        summary = self.client.get('/api/dashboard/defect-trend/', {'days': 7}).data['summary']
        self.assertEqual((summary['trend_change'], summary['trend_direction']), (0, 'flat'))

    def test_a_whole_lot_request_badges_pending(self):
        lot = MaterialLot.objects.create(tenant=self.tenant_a, material=Material.objects.create(
            tenant=self.tenant_a, name="Seal 75d"), lot_number="L75d", quantity=Decimal(5),
            quantity_remaining=Decimal(5), status="QUARANTINE", received_date=timezone.localdate())
        make_disposition(tenant=self.tenant_a, material_lot=lot, disposition_type="SCRAP", decided=False)
        rows = self.client.get('/api/dashboard/open-dispositions/').data['data']
        self.assertEqual([r['disposition'] for r in rows], ["PENDING"])


class FallBackDayTests(TenantTestCase):

    def test_the_operator_day_keeps_the_fall_back_hour(self):
        from Tracker.services.mes.operator_day import my_day
        self.tenant_a.default_timezone = "America/New_York"
        self.tenant_a.save(update_fields=["default_timezone"])
        ny = ZoneInfo("America/New_York")
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Pt75f")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Lap75f", step_type="TASK")
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id="P75f", part_type=pt, step=step)
        late = datetime(2026, 11, 1, 23, 30, tzinfo=ny)   # the 25-hour day's last half hour
        StepExecution.objects.create(tenant=self.tenant_a, part=part, step=step, status="COMPLETED",
                                     completed_by=self.user_a, started_at=late - timedelta(hours=1), exited_at=late)
        with mock.patch("django.utils.timezone.now", return_value=late + timedelta(minutes=10)):
            self.assertEqual(my_day(self.tenant_a, self.user_a)['completed_today'], 1)
