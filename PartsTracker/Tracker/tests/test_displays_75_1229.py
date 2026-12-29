"""Displays round 1: the defect Pareto counts live reports and every defect in its
total; drill-downs match the name clicked; one plant-day window for "last N days";
FPY is null with no data; PENDING inspections are out of the rates; a customer return's
receipt FAIL is out of every step view and labelled in the defect records; Needs you,
My tasks and ?overdue drop cancelled CAPA work; held pieces follow the real rule; the
order page ships linked units; the order book's OTD is the viewer's; downtime merges
overlapping reports of one stop."""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.utils import timezone

from Tracker.models import (
    CAPA, CapaTasks, Companies, CustomerShipment, MaterialLot, OrderLine, Orders, Parts,
    PartTypes, Processes, QualityErrorsList, QualityReportDefect, QualityReports, Steps,
    WorkOrder, WorkOrderStatus,
)
from Tracker.tests.base import TenantTestCase


class _Dash(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.pt = PartTypes.objects.create(tenant=t, name="Injector75")
        proc = Processes.objects.create(tenant=t, name="P75", part_type=self.pt)
        self.inspect = Steps.objects.create(tenant=t, part_type=self.pt, name="Inspection", step_type="TASK")
        self.final = Steps.objects.create(tenant=t, part_type=self.pt, name="Final Inspection", step_type="TASK")
        self.wo = WorkOrder.objects.create(tenant=t, ERP_id="WO-75", workorder_status=WorkOrderStatus.IN_PROGRESS,
                                           quantity=1, process=proc)
        self.leak = QualityErrorsList.objects.create(tenant=t, error_name="Leak", error_example="x")
        self.seal = QualityErrorsList.objects.create(tenant=t, error_name="Seal leak", error_example="x")
        self.n = 0
        self.authenticate_as(self.user_a, self.tenant_a)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_qualityreports', 'view_qualityerrorslist', 'view_capa', 'view_ncr', 'view_parts',
            'view_quarantinedisposition', 'view_capatasks', 'full_tenant_access'])

    def _report(self, status="FAIL", step=None, errors=(), **kw):
        self.n += 1
        part = Parts.objects.create(tenant=self.tenant_a, ERP_id=f"P75-{self.n}", part_type=self.pt,
                                    work_order=self.wo, step=step or self.inspect)
        r = QualityReports.objects.create(tenant=self.tenant_a, part=part, step=step or self.inspect,
                                          status=status, **kw)
        for e in errors:
            QualityReportDefect.objects.create(report=r, error_type=e)
        return r

    def _get(self, path, **params):
        res = self.client.get(f'/api/dashboard/{path}/', params)
        self.assertEqual(res.status_code, 200, getattr(res, 'data', res))
        return res.data


class DefectPanelTests(_Dash):

    def test_the_pareto_counts_live_reports_and_every_defect_in_its_total(self):
        self._report(errors=[self.leak])
        self._report(errors=[self.leak])
        self._report(errors=[self.seal])
        QualityReports.objects.filter(pk=self._report(errors=[self.seal]).pk).update(
            superseded_at=timezone.now())   # voided and re-captured
        data = self._get('defect-pareto', days=30, limit=1)
        self.assertEqual([(d['errorType'], d['count']) for d in data['data']], [("Leak", 2)])
        self.assertEqual(data['total'], 3)

    def test_a_drill_down_matches_the_name_clicked(self):
        self._report(errors=[self.leak])
        self._report(errors=[self.seal], step=self.final)
        self.assertEqual(self._get('defect-records', defect_type="Leak")['total'], 1)
        self.assertEqual(self._get('defect-records', process="Inspection")['total'], 1)
        self.assertEqual(self._get('defect-trend', process="Inspection")['summary']['total'], 1)
        pareto = self._get('defect-pareto', process="Inspection")['data']
        self.assertEqual([d['errorType'] for d in pareto], ["Leak"])

    def test_the_records_total_counts_a_report_once(self):
        r = self._report(errors=[self.leak])
        QualityReportDefect.objects.create(report=r, error_type=self.leak)   # two rows of one type
        data = self._get('defect-records', defect_type="Leak")
        self.assertEqual((data['total'], len(data['data'])), (1, 1))

    def test_a_customer_return_is_kept_in_records_and_out_of_step_views(self):
        from Tracker.models import NCR, CustomerReturn
        self._report(errors=[self.leak])
        ret = self._report(errors=[self.leak])
        # The return's receipt FAIL, linked as receive_return links it (the rule reads
        # only the link).
        CustomerReturn.objects.create(
            tenant=self.tenant_a, customer=Companies.objects.create(tenant=self.tenant_a, name="Cust75"),
            complaint="Leaks", original_part=ret.part, returned_part=ret.part, work_order=self.wo,
            ncr=NCR.objects.create(tenant=self.tenant_a, step=self.inspect), receipt_report=ret)
        rows = self._get('defect-records')['data']
        self.assertEqual(sorted(r['step'] for r in rows), ["Customer return", "Inspection"])
        self.assertEqual(self._get('defects-by-process')['total'], 1)
        self.assertEqual(self._get('defect-records', process="Inspection")['total'], 1)


class YieldAndRateTests(_Dash):

    def test_fpy_is_null_with_no_decided_inspection(self):
        self._report(status="PENDING")
        self.assertIsNone(self._get('kpis')['current_fpy'])
        self.assertIsNone(self._get('fpy-trend', days=7)['average'])

    def test_pending_inspections_are_out_of_the_rates(self):
        self._report(status="PASS")
        self._report(status="PENDING")
        self.assertEqual(self._get('quality-rates')['total_inspected'], 1)

    def test_last_7_days_is_seven_plant_days_in_a_new_york_evening(self):
        self.tenant_a.default_timezone = "America/New_York"
        self.tenant_a.save(update_fields=["default_timezone"])
        ny = ZoneInfo("America/New_York")
        now = datetime(2026, 12, 29, 20, 30, tzinfo=ny)    # 01:30 UTC on the 30th
        inside = self._report(status="PASS")
        outside = self._report(status="FAIL")
        QualityReports.objects.filter(pk=inside.pk).update(created_at=datetime(2026, 12, 23, 0, 5, tzinfo=ny))
        QualityReports.objects.filter(pk=outside.pk).update(created_at=datetime(2026, 12, 22, 23, 55, tzinfo=ny))
        with mock.patch("django.utils.timezone.now", return_value=now.astimezone(ZoneInfo("UTC"))):
            self.assertEqual(self._get('kpis')['current_fpy'], 100.0)
            trend = self._get('fpy-trend', days=7)
            self.assertEqual((trend['total_inspections'], trend['data'][0]['date']), (1, "2026-12-23"))
            self.assertEqual(self._get('defect-records', days=7)['total'], 0)


class CapaWorkTests(_Dash):

    def _capa(self, **kw):
        return CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MINOR",
                                   problem_statement="Bores", initiated_by=self.user_a, **kw)

    def test_cancelled_tasks_and_tasks_of_a_cancelled_capa_leave_every_list(self):
        from Tracker.services.core.attention import needs_you
        live = self._capa()
        dead = self._capa()
        due = timezone.localdate() - timedelta(days=2)
        keep = CapaTasks.objects.create(tenant=self.tenant_a, capa=live, task_type="CORRECTIVE",
                                        description="Deburr", assigned_to=self.user_a, due_date=due)
        CapaTasks.objects.create(tenant=self.tenant_a, capa=live, task_type="CORRECTIVE", description="Old",
                                 assigned_to=self.user_a, due_date=due, status="CANCELLED")
        CapaTasks.objects.create(tenant=self.tenant_a, capa=dead, task_type="CORRECTIVE", description="Gone",
                                 assigned_to=self.user_a, due_date=due)
        CAPA.objects.filter(pk=dead.pk).update(status="CANCELLED")
        items = [i.object_id for b in needs_you(self.tenant_a, self.user_a)['buckets'].values()
                 for i in b if i.kind == 'capa_task']
        self.assertEqual(items, [str(keep.id)])
        mine = self.client.get('/api/CapaTasks/my-tasks/').data
        mine = mine.get('results', mine) if isinstance(mine, dict) else mine
        self.assertEqual([t['id'] for t in mine], [str(keep.id)])
        overdue = self.client.get('/api/CapaTasks/', {'overdue': 'true'}).data
        overdue = overdue.get('results', overdue) if isinstance(overdue, dict) else overdue
        self.assertEqual([t['id'] for t in overdue], [str(keep.id)])


class HeldPieceTests(TenantTestCase):

    def _lot(self, n, **kw):
        from Tracker.models import Material
        m = Material.objects.create(tenant=self.tenant_a, name=f"Seal {n}")
        return MaterialLot.objects.create(tenant=self.tenant_a, material=m, lot_number=n, quantity=Decimal(10),
                                          quantity_remaining=Decimal(10), unit_of_measure="EA",
                                          received_date=timezone.localdate(), **kw)

    def test_a_following_piece_is_its_parents_hold_and_an_own_hold_is_its_own(self):
        from Tracker.services.core.attention import _held_lots
        from Tracker.services.mes.dock_metrics import dock_metrics
        held = dict(status="QUARANTINE", hold_reason="COC_MISSING", hold_reasons=["COC_MISSING"])
        head = self._lot("H75", **held)
        self._lot("H75-1", parent_lot=head, follows_parent=True, **held)
        self._lot("H75-2", parent_lot=head, follows_parent=True, **held)
        own = self._lot("H75-3", parent_lot=head, follows_parent=False, **held)
        names = {i.title for i in _held_lots(self.tenant_a, self.user_a)}
        self.assertEqual(names, {f"Lot {head.lot_number} is on hold", f"Lot {own.lot_number} is on hold"})
        self.assertEqual(dock_metrics(self.tenant_a)['held_now'], [{"reason": "COC_MISSING", "lots": 2}])


class OrderPageTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.pt = PartTypes.objects.create(tenant=self.tenant_a, name="CRI75")
        self.ship = Steps.objects.create(tenant=self.tenant_a, name="Ship", part_type=self.pt,
                                         step_type="TERMINAL", is_terminal=True, terminal_status="SHIPPED")
        self.process = Processes.objects.create(tenant=self.tenant_a, name="Build75", part_type=self.pt)
        self.acme = Companies.objects.create(tenant=self.tenant_a, name="Lakes 75")
        self.grant_tenant_permissions(self.user_a, self.tenant_a, [
            'view_orders', 'view_workorder', 'view_parts', 'view_customershipment', 'full_tenant_access'])

    def test_a_linked_unit_ships_and_is_ready_on_the_order_page(self):
        from Tracker.services.mes.order_book import order_detail
        o = Orders.objects.create(tenant=self.tenant_a, name="O75", order_number="O75", company=self.acme)
        OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt, quantity=2,
                                 due_date=timezone.localdate() + timedelta(days=5))
        teardown = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-TD-75", quantity=2,
                                            process=self.process)
        shipped, ready = (Parts.objects.create(tenant=self.tenant_a, ERP_id=f"C75-{i}", part_type=self.pt,
                                               work_order=teardown, order=o, step=self.ship)
                          for i in range(2))
        sh = CustomerShipment.objects.create(tenant=self.tenant_a, customer=self.acme,
                                             shipment_number="SHP-75", shipped_at=timezone.now())
        Parts.objects.filter(pk=shipped.pk).update(part_status="SHIPPED", customer_shipment=sh)
        detail = order_detail(o, self.user_a)
        s, = detail.shipments
        self.assertEqual((s.shipment_number, s.quantity, s.line_number, s.on_time), ("SHP-75", 1, 1, True))
        self.assertEqual(detail.ready_to_ship, 1)
        line, = detail.lines
        self.assertEqual(line.progress.shipped, 1)

    def test_on_time_delivery_is_over_the_units_given(self):
        from Tracker.services.mes.shipping import delivery_performance
        o = Orders.objects.create(tenant=self.tenant_a, name="O75b", company=self.acme)
        line = OrderLine.objects.create(tenant=self.tenant_a, order=o, line_number=1, part_type=self.pt,
                                        quantity=1, due_date=timezone.localdate() - timedelta(days=3))
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-75b", quantity=1, related_order=o,
                                      order_line=line, process=self.process)
        sh = CustomerShipment.objects.create(tenant=self.tenant_a, customer=self.acme,
                                             shipment_number="SHP-75b", shipped_at=timezone.now())
        p = Parts.objects.create(tenant=self.tenant_a, ERP_id="U75b", part_type=self.pt, work_order=wo,
                                 part_status="SHIPPED", customer_shipment=sh)
        self.assertEqual(delivery_performance(self.tenant_a)['deliveries'], 1)
        self.assertEqual(delivery_performance(self.tenant_a, units=Parts.objects.exclude(pk=p.pk))['deliveries'], 0)


class DowntimeMergeTests(TenantTestCase):

    def test_two_reports_of_one_stop_count_once(self):
        from Tracker.models import DowntimeEvent, Equipments
        from Tracker.services.mes.downtime import downtime_summary
        m = Equipments.objects.create(tenant=self.tenant_a, name="Lathe 75")
        t0 = timezone.now() - timedelta(hours=5)
        DowntimeEvent.objects.create(tenant=self.tenant_a, equipment=m, category="UNPLANNED",
                                     start_time=t0, end_time=t0 + timedelta(hours=2), reported_by=self.user_a)
        DowntimeEvent.objects.create(tenant=self.tenant_a, equipment=m, category="UNPLANNED",
                                     start_time=t0 + timedelta(hours=1), end_time=t0 + timedelta(hours=3),
                                     reported_by=self.user_b)   # a second person logs the same stop
        s = downtime_summary(start=t0 - timedelta(hours=1), end=timezone.now())
        self.assertEqual((s.total_hours, s.total_events), (3.0, 1))   # one stop, counted once
        self.assertEqual(s.by_equipment[0].hours, 3.0)
