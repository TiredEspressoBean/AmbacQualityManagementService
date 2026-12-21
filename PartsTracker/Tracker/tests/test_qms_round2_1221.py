"""A delivery is its whole split tree; a lot at the dock has no outcome yet; a SCAR asked
for on a whole-lot request waits for the confirmation; one standing notice per spell;
the inbox's parts are needing_qa's; the hub dates OSP rows on the plant's day; bad
numbers in a query are a 400."""
import datetime as dt
from datetime import date
from decimal import Decimal
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import (
    Companies, MaterialLot, Parts, PartsStatus, PartTypes, QualityReports, StepExecution, Steps,
)
from Tracker.tests.base import TenantTestCase

NY = ZoneInfo("America/New_York")


def _lot(tenant, n, *, supplier=None, status="ACCEPTED", **extra):
    return MaterialLot.objects.create(
        tenant=tenant, lot_number=n, quantity=Decimal(10), quantity_remaining=Decimal(10),
        unit_of_measure="EA", status=status, received_date=date.today(), supplier=supplier, **extra)


def _user(tenant, name):
    return get_user_model().objects.create_user(
        username=name, email=f"{name}@r2.test", password="x", tenant=tenant)


# --- A delivery is its whole split tree ----------------------------------------------------

class DeliveryTreeTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.vendor = Companies.objects.create(tenant=self.tenant_a, name="Tree Co")
        self.root = _lot(self.tenant_a, "T-1", supplier=self.vendor)
        self.child = _lot(self.tenant_a, "T-1-01", supplier=self.vendor, parent_lot=self.root)
        self.grand = _lot(self.tenant_a, "T-1-01-01", supplier=self.vendor, parent_lot=self.child)

    def test_a_grandchilds_supplier_caused_reject_counts(self):
        from Tracker.services.qms.lot_reject import reject_remainder
        from Tracker.services.qms.supplier_scorecard import compute_supplier_scorecard
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["reject_whole_lot"])
        reject_remainder(self.grand, self.user_a, disposition_type="SCRAP", description="Cracked",
                         supplier_caused=True)
        card = compute_supplier_scorecard(self.vendor)
        self.assertEqual((card.lots_rejected, card.lots_accepted), (1, 0))

    def test_a_grandchild_finds_the_roots_scar(self):
        from Tracker.services.qms.scar import open_scar_for_lot, open_scar_on_lot
        QualityReports.objects.create(tenant=self.tenant_a, material_lot=self.root, status="FAIL")
        scar = open_scar_for_lot(self.root)
        self.assertEqual(open_scar_on_lot(self.grand), scar)
        self.assertEqual(open_scar_for_lot(self.grand), scar)

    def test_roots_and_family(self):
        from Tracker.services.mes.inventory import delivery_family_ids, delivery_roots
        self.assertEqual(delivery_roots([self.grand.pk, self.root.pk]),
                         {self.grand.pk: self.root.pk, self.root.pk: self.root.pk})
        self.assertEqual(delivery_family_ids({self.root.pk}),
                         {self.root.pk, self.child.pk, self.grand.pk})


# --- A lot still at the dock has no receiving outcome ---------------------------------------

class AtDockOutcomeTests(TenantTestCase):

    def test_a_passing_report_isnt_an_acceptance_yet(self):
        from Tracker.services.qms.supplier_scorecard import compute_supplier_scorecard
        vendor = Companies.objects.create(tenant=self.tenant_a, name="Dock Co")
        waiting = _lot(self.tenant_a, "D-1", supplier=vendor, status="AWAITING_INSPECTION")
        QualityReports.objects.create(tenant=self.tenant_a, material_lot=waiting, status="PASS")
        held = _lot(self.tenant_a, "D-2", supplier=vendor, status="QUARANTINE",
                    hold_reason="SUPPLIER_UNQUALIFIED", held_from="AWAITING_INSPECTION")
        QualityReports.objects.create(tenant=self.tenant_a, material_lot=held, status="PASS")
        scrapped = _lot(self.tenant_a, "D-3", supplier=vendor, status="SCRAPPED")
        QualityReports.objects.create(tenant=self.tenant_a, material_lot=scrapped, status="PASS")
        card = compute_supplier_scorecard(vendor)
        self.assertEqual((card.lots_accepted, card.lots_rejected), (1, 0))   # the scrapped one


# --- A SCAR asked for on a whole-lot request waits for the confirmation --------------------

class RequestScarTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.vendor = Companies.objects.create(tenant=self.tenant_a, name="Plating Co")
        self.lot = _lot(self.tenant_a, "R-1", supplier=self.vendor, status="AWAITING_INSPECTION")
        self.report = QualityReports.objects.create(tenant=self.tenant_a, material_lot=self.lot,
                                                    status="PENDING")
        self.inspector = _user(self.tenant_a, "insp_r2")
        self.qa = _user(self.tenant_a, "qa_r2")
        self.grant_tenant_permissions(self.qa, self.tenant_a, ["reject_whole_lot"])

    def _request(self):
        from Tracker.services.qms.lot_reject import reject_lot
        _, d, outcome = reject_lot(self.report, self.inspector, whole_lot=True,
                                   description="Wrong plating", raise_scar=True)
        self.assertEqual(outcome, "WHOLE_LOT_REQUESTED")
        return d

    def test_declined_raises_none(self):
        from Tracker.services.qms.lot_reject import decline_whole_lot_request
        from Tracker.services.qms.scar import open_scar_on_lot
        d = self._request()
        self.assertIsNone(open_scar_on_lot(self.lot))
        decline_whole_lot_request(self.lot, self.qa, "Plating is in spec")
        d.refresh_from_db()
        self.assertFalse(d.scar_on_confirm)
        self.assertIsNone(open_scar_on_lot(self.lot))

    def test_confirmed_raises_it(self):
        from Tracker.services.qms.lot_reject import confirm_whole_lot_reject
        from Tracker.services.qms.scar import open_scar_on_lot
        self._request()
        confirm_whole_lot_reject(self.lot, self.qa)
        self.assertIsNotNone(open_scar_on_lot(self.lot))

    def test_the_reject_api_needs_the_capa_permission_to_ask(self):
        self.grant_tenant_permissions(self.inspector, self.tenant_a, [
            "view_materiallot", "add_materiallot", "change_materiallot", "inspect_materiallot",
            "full_tenant_access"])
        self.authenticate_as(self.inspector, self.tenant_a)
        r = self.client.post(f"/api/MaterialLots/{self.lot.id}/reject/",
                             {"whole_lot": True, "raise_scar": True, "description": "x"}, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.status, "AWAITING_INSPECTION")   # nothing rejected


# --- One standing notice per spell --------------------------------------------------------

class StandingSpellTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.vendor = Companies.objects.create(tenant=self.tenant_a, name="Spell Co")

    def _review(self, action, statuses=("APPROVED",)):
        from Tracker.services.qms import supplier_standing as svc
        rec = svc.StandingRecommendation(
            supplier_id=str(self.vendor.id), rating="C", rating_reason="x",
            current_statuses=tuple(statuses), recommended_action=action, reason="x")
        with mock.patch.object(svc, "evaluate_supplier_standing", return_value=rec), \
                mock.patch("Tracker.services.core.notifications.emit") as emit:
            svc.review_and_notify(self.vendor)
        return [c.kwargs["idempotency_key"] for c in emit.call_args_list]

    def test_a_spell_notifies_once_and_a_new_spell_again(self):
        from Tracker.services.qms.supplier_standing import ACTION_NONE, ACTION_REVIEW_SUSPEND
        first = self._review(ACTION_REVIEW_SUSPEND)
        self.assertEqual(self._review(ACTION_REVIEW_SUSPEND), first)        # same key: no re-send
        self.assertEqual(self._review(ACTION_NONE), [])                     # recovered
        again = self._review(ACTION_REVIEW_SUSPEND)
        self.assertNotEqual(again, first)                                   # a new spell notifies
        restored = self._review(ACTION_REVIEW_SUSPEND, statuses=("APPROVED", "CONDITIONAL"))
        self.assertNotEqual(restored, again)                                # standing changed

    def test_a_deleted_supplier_isnt_reviewed(self):
        from Tracker.tasks import review_supplier_standings
        _lot(self.tenant_a, "S-1", supplier=self.vendor, status="CONSUMED")
        Companies.objects.filter(pk=self.vendor.pk).update(archived=True)
        with mock.patch("Tracker.services.qms.supplier_standing.review_and_notify") as review:
            review_supplier_standings()
        self.assertNotIn(self.vendor.pk, [c.args[0].pk for c in review.call_args_list])


# --- The inspector's in-process rows are needing_qa's parts --------------------------------

class InboxNeedingQaTests(TenantTestCase):

    def test_a_quarantined_part_isnt_an_inspection_waiting(self):
        from Tracker.models import WorkOrder
        from Tracker.services.qms.inspection_inbox import _in_process_rows
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Cap")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Gauge")
        wo = WorkOrder.objects.create(tenant=self.tenant_a, ERP_id="WO-IN", quantity=2,
                                      workorder_status="IN_PROGRESS")
        for i, status in enumerate((PartsStatus.IN_PROGRESS, PartsStatus.QUARANTINED)):
            Parts.objects.create(tenant=self.tenant_a, ERP_id=f"IN-{i}", part_type=pt, step=step,
                                 work_order=wo, part_status=status)
        # Parts.save() recomputes requires_sampling from the rules: state the fact directly.
        Parts.objects.filter(work_order=wo).update(requires_sampling=True)
        from Tracker.utils.tenant_context import tenant_context
        with tenant_context(self.tenant_a.id):
            rows = list(_in_process_rows())
        self.assertEqual([r["quantity"] for r in rows], [1])


# --- The incoming hub dates an OSP row on the plant's day ----------------------------------

class IncomingHubDateTests(TenantTestCase):

    def test_an_evening_return_in_new_york_is_that_day(self):
        from Tracker.models import OutsideProcessShipment
        from Tracker.services.qms.incoming_inspection import _shipment_rows
        from Tracker.utils.tenant_context import tenant_context
        self.tenant_a.default_timezone = "America/New_York"
        self.tenant_a.save(update_fields=["default_timezone"])
        vendor = Companies.objects.create(tenant=self.tenant_a, name="Heat Co")
        pt = PartTypes.objects.create(tenant=self.tenant_a, name="Shaft")
        step = Steps.objects.create(tenant=self.tenant_a, part_type=pt, name="Heat treat",
                                    is_outside_process=True, outside_supplier=vendor)
        evening = dt.datetime(2026, 12, 20, 21, 30, tzinfo=NY)     # 02:30 UTC on the 21st
        s = OutsideProcessShipment.objects.create(tenant=self.tenant_a, supplier=vendor, step=step,
                                                  status="RETURNED", shipped_at=evening,
                                                  returned_at=evening)
        with tenant_context(self.tenant_a.id):
            row = next(r for r in _shipment_rows() if r["id"] == str(s.id))
        self.assertEqual(row["received_at"], "2026-12-20")


# --- A bad number in a query is a 400 -------------------------------------------------------

class QueryIntTests(TenantTestCase):

    def test_calibration_and_dashboard_refuse_a_non_number(self):
        self.authenticate_superuser(tenant=self.tenant_a)
        for url in ("/api/CalibrationRecords/my-gauge-nag/?used_within=abc",
                    "/api/CalibrationRecords/due-soon/?days=abc",
                    "/api/dashboard/fpy-trend/?days=abc"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 400, (url, r.content))
