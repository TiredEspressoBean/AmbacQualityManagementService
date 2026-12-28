"""Batch 11 (2026-12-08): the inventory round-2 re-hunt and the plant's clock as the
current timezone. Each test failed on the code before its fix.

Inventory: picks netted per owner (1), a find said one way whichever list it came from
(2), a find refused at the scan by the move's own check (3).
Plant time: the request's zone (4), background work's (5), report building (6), what
relied on the server's zone (8). The printed-instant lint (7) is in test_plant_clock_lint.
"""
from datetime import date, datetime, time, timedelta, timezone as dt_tz
from decimal import Decimal
from io import BytesIO
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import RequestFactory, TestCase
from django.utils import timezone

from Tracker.tests.base import TenantTestCase
from Tracker.tests.test_inventory_hunt_1208 import _CountFixture, _StagingFixture
from Tracker.utils.tenant_context import reset_current_tenant, set_current_tenant_id

NY = ZoneInfo("America/New_York")


# --- 1: picks netted from the pool they came out of ---------------------------------------

class PicksNettedPerOwnerTests(_StagingFixture):
    """A pick from a customer's lot came off OUR stock and was still counted in theirs."""

    def setUp(self):
        super().setUp()
        from Tracker.models import Companies
        self.acme = Companies.objects.create(tenant=self.tenant, name="Acme", description="")

    def _acme_job(self, erp, units):
        from Tracker.models import Orders
        wo = self._job(erp, units=units)
        wo.related_order = Orders.objects.create(tenant=self.tenant, name=f"ORD-{erp}",
                                                 order_status="PENDING", company=self.acme)
        wo.save(update_fields=["related_order"])
        return wo

    def _lot(self, number, qty, owner=None):
        from Tracker.models import MaterialLot
        return MaterialLot.objects.create(
            tenant=self.tenant, material=self.seal, lot_number=number, quantity=Decimal(qty),
            quantity_remaining=Decimal(qty), unit_of_measure="EA", owner=owner,
            received_date=timezone.localdate(), received_by=self.user, status='ACCEPTED')

    def _pick(self, wo, lot, qty):
        from Tracker.services.mes.staging import record_pick
        record_pick(self.tenant, wo.id, self.step.id, self.seal.id, qty,
                    [{'lot_id': str(lot.id), 'lot_number': lot.lot_number, 'qty': qty}],
                    self.user, qty_required=qty)

    def _material(self, erp):
        from Tracker.services.mes.staging import staging_list
        job = next(j for st in staging_list(self.tenant)['stations'] for j in st['jobs']
                   if j['erp_id'] == erp)
        return job['materials'][0]

    def test_the_customers_job_isnt_covered_twice_by_its_own_pick(self):
        wo = self._acme_job("WO-ACME", units=4)   # needs 8
        free = self._lot("FREE", 4, owner=self.acme)
        self._pick(wo, free, 4)
        m = self._material("WO-ACME")
        self.assertEqual((m['on_hand'], m['short']), (4.0, 4.0))

    def test_another_job_isnt_short_for_a_pick_from_a_customers_lot(self):
        wo = self._acme_job("WO-ACME2", units=2)   # 4
        self._job("WO-OURS", units=3)               # 6
        free = self._lot("FREE2", 4, owner=self.acme)
        self._lot("OURS", 6)
        self._pick(wo, free, 4)
        m = self._material("WO-OURS")
        self.assertEqual((m['on_hand'], m['short']), (6.0, 0.0))


# --- 2: a find is said one way, listed or not --------------------------------------------

class ListedFindIsMovedTests(_CountFixture):
    """A LISTED lot the system had elsewhere when counted was a find, but only a found
    line's `found_at` was read: never moved, and the sheet printed no location and the
    snapshot's 'had it at'."""

    def _count_moved_away(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import move_lot, seed_location
        lot = self._lot("LF-1", qty="10", where="Rack P")
        seed_location(self.tenant, "Rack Q")
        c = cc.start_count(self.tenant, self.user, location="Rack P")
        move_lot(lot, to="Rack Q", user=self.user, reason="put away wrong")   # the record says Q
        cc.record_count(c, [{"kind": "LOT", "id": str(lot.id), "counted": 10}])
        cc.submit_count(c, self.user)
        return lot, c

    def test_it_is_moved_to_where_it_was_counted(self):
        from Tracker.services.mes import cycle_count as cc
        lot, c = self._count_moved_away()
        cc.apply_count(c, self.user, note="real", reasons={f"LOT:{lot.id}": "MISPLACED"})
        lot.refresh_from_db()
        self.assertEqual(lot.location.name, "Rack P")

    def test_the_key_sheet_says_where_and_where_it_was_had(self):
        from openpyxl import load_workbook
        from Tracker.services.mes import cycle_count as cc
        lot, c = self._count_moved_away()
        cc.apply_count(c, self.user, note="real", reasons={f"LOT:{lot.id}": "MISPLACED"})
        c.refresh_from_db()
        ws = load_workbook(BytesIO(cc.discrepancy_workbook(c))).active
        row = [cell.value for cell in ws[2]]
        self.assertEqual((row[1], row[8], row[10]), ("Rack P", "Found", "Rack Q"))


# --- 3: a find is taken only if apply could move it ----------------------------------------

class FindRefusedByTheMoveCheckTests(_CountFixture):

    def test_a_good_lot_found_in_a_held_only_cage(self):
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import seed_location
        seed_location(self.tenant, "MRB cage", held_only=True)
        self._lot("HELD", qty="5", status="QUARANTINE", where="MRB cage")
        good = self._lot("GOOD", qty="5", where="Rack 1")
        c = cc.start_count(self.tenant, self.user, location="MRB cage")
        with self.assertRaisesMessage(ValueError, "is for held stock only"):
            cc.record_count(c, [{"kind": "LOT", "id": str(good.id), "counted": 5}])

    def test_a_unit_at_a_vendor(self):
        from Tracker.models import Parts, PartTypes
        from Tracker.services.mes import cycle_count as cc
        from Tracker.services.mes.locations import seed_location
        pt = PartTypes.objects.create(tenant=self.tenant, name="Nozzle")
        away = Parts.objects.create(tenant=self.tenant, ERP_id="NZ-OSP", part_type=pt,
                                    location=seed_location(self.tenant, "Rack 2"),
                                    part_status="AT_OUTSIDE_PROCESS")
        self._lot("V-HOME", qty="5", where="Rack V")
        c = cc.start_count(self.tenant, self.user, location="Rack V")
        with self.assertRaisesMessage(ValueError, "isn't here to move"):
            cc.record_count(c, [{"kind": "PART", "id": str(away.id), "counted": 1}])


# --- 4, 6, 8: the plant's clock as the current zone -------------------------------------

class _NewYork(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.tenant_a.default_timezone = 'America/New_York'
        self.tenant_a.save(update_fields=['default_timezone'])


class RequestRunsOnThePlantClockTests(_NewYork):

    def test_an_api_datetime_carries_the_plant_offset(self):
        from Tracker.models import CAPA, CapaStatus
        capa = CAPA.objects.create(tenant=self.tenant_a, capa_type='CORRECTIVE',
                                   problem_statement='p', status=CapaStatus.OPEN)
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['full_tenant_access', 'view_capa'])
        self.authenticate_as(self.user_a, self.tenant_a)
        res = self.client.get(f'/api/CAPAs/{capa.id}/')
        self.assertEqual(res.status_code, 200, getattr(res, 'data', res))
        self.assertRegex(res.data['created_at'], r'-0[45]:00$')

    def test_a_template_date_is_the_plant_date(self):
        from django.template import Context, Template
        from Tracker.plant_time import PlantTimeMiddleware
        evening = datetime(2026, 3, 11, 1, 30, tzinfo=dt_tz.utc)   # 21:30 on 10 Mar in NY
        request = RequestFactory().get('/')
        request.tenant = self.tenant_a
        out = PlantTimeMiddleware(
            lambda r: Template("{{ d|date:'Y-m-d H:i' }}").render(Context({'d': evening})))(request)
        self.assertEqual(out, "2026-03-10 21:30")
        self.assertEqual(timezone.get_current_timezone_name(), "UTC", "the zone leaked out")


class BackgroundWorkRunsOnThePlantClockTests(_NewYork):
    """Item 5: tenant_context() activates the tenant's zone (user-approved 2026-12-08)."""

    def setUp(self):
        super().setUp()
        self._outer = set_current_tenant_id(None)   # as a worker starts: no tenant yet

    def tearDown(self):
        reset_current_tenant(self._outer)
        super().tearDown()

    def test_a_celery_beat_task_runs_each_tenant_in_its_zone(self):
        from Tracker.models import CAPA
        from Tracker.tasks import check_capa_reminders
        zones = []

        def capture(*args, **kwargs):
            zones.append(timezone.get_current_timezone_name())
            return CAPA.unscoped.none()

        # The reminder reads open CAPAs through CapaQuerySet.open().
        with mock.patch.object(CAPA.objects, 'open', side_effect=capture):
            check_capa_reminders()
        self.assertIn("America/New_York", zones)
        self.assertEqual(timezone.get_current_timezone_name(), "UTC")

    def test_nested_contexts_restore_each_zone(self):
        from Tracker.utils.tenant_context import tenant_context
        seen = []
        with tenant_context(self.tenant_a.id):
            seen.append(timezone.get_current_timezone_name())
            with tenant_context(self.tenant_b.id):
                seen.append(timezone.get_current_timezone_name())
                with tenant_context(self.tenant_a.id):
                    seen.append(timezone.get_current_timezone_name())
                seen.append(timezone.get_current_timezone_name())
            seen.append(timezone.get_current_timezone_name())
        seen.append(timezone.get_current_timezone_name())
        self.assertEqual(seen, ["America/New_York", "UTC", "America/New_York", "UTC",
                                "America/New_York", "UTC"])

    def test_an_exception_inside_restores_the_zone(self):
        from Tracker.utils.tenant_context import tenant_context
        with self.assertRaises(ZeroDivisionError):
            with tenant_context(self.tenant_a.id):
                1 / 0
        self.assertEqual(timezone.get_current_timezone_name(), "UTC")

    def test_no_tenant_leaves_the_zone_alone(self):
        from Tracker.utils.tenant_context import tenant_context
        with timezone.override("Asia/Tokyo"):
            with tenant_context(None):
                self.assertEqual(timezone.get_current_timezone_name(), "Asia/Tokyo")


class ReportBuildsOnThePlantClockTests(_NewYork):

    def test_build_context_runs_in_the_plant_zone(self):
        from Tracker.reports.adapters.calibration_due import CalibrationDueAdapter
        from Tracker.reports.services.pdf_generator import PdfGenerator
        seen = {}

        def capture(self_, params, user, tenant):
            seen['zone'] = timezone.get_current_timezone_name()
            raise RuntimeError("captured")

        with mock.patch.object(CalibrationDueAdapter, 'build_context', capture):
            with self.assertRaisesMessage(RuntimeError, "captured"):
                PdfGenerator().generate("calibration_due", {}, user=self.user_a, tenant=self.tenant_a)
        self.assertEqual(seen['zone'], "America/New_York")


class ServerZoneSiblingsTests(_NewYork):

    def test_manual_move_start_of_day_is_the_plants_midnight(self):
        from Tracker.plant_time import plant_time
        from Tracker.services.scheduling.manual_move import _aware_start_of_day
        with plant_time(self.tenant_a):
            got = _aware_start_of_day(date(2026, 3, 10))
        self.assertEqual(got, datetime(2026, 3, 10, tzinfo=NY))

    def test_a_dashboard_point_is_stamped_at_the_plants_midnight(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a,
                                      ['full_tenant_access', 'view_qualityreports'])
        self.authenticate_as(self.user_a, self.tenant_a)
        evening = datetime(2026, 3, 11, 1, 30, tzinfo=dt_tz.utc)
        with mock.patch('django.utils.timezone.now', return_value=evening):
            res = self.client.get('/api/dashboard/fpy-trend/', {'days': 2})
        self.assertEqual(res.status_code, 200, getattr(res, 'data', res))
        last = res.data['data'][-1]
        self.assertEqual(last['date'], '2026-03-10')
        self.assertEqual(last['ts'], int(datetime(2026, 3, 10, tzinfo=NY).timestamp() * 1000))
