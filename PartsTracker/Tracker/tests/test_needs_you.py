""""Needs you" (stories 1–2, built 2026-12-01): one list of what's waiting on a person —
the home card and the Inbox read it. Sources are filtered by the permission their area
acts with; assigned work is the assignee's alone."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import Companies, MaterialLot, QuarantineDisposition
from Tracker.services.core.attention import needs_you
from Tracker.services.core.clock import tenant_today
from Tracker.services.qms import lot_holds
from Tracker.tests.base import TenantTestCase

User = get_user_model()


class _Fixture(TenantTestCase):

    def setUp(self):
        super().setUp()
        t = self.tenant_a
        self.today = tenant_today(t)
        self.supplier = Companies.objects.create(tenant=t, name="Acme Steel", is_supplier=True)

    def _user(self, name, perms):
        u = User.objects.create_user(username=name, email=f"{name}@ny.test", password="x",
                                     tenant=self.tenant_a)
        self.grant_tenant_permissions(u, self.tenant_a, list(perms) + ["full_tenant_access"])
        return u

    def _lot(self, number, status, **kw):
        return MaterialLot.objects.create(
            tenant=self.tenant_a, lot_number=number, material_description="Bar stock",
            quantity=Decimal(10), quantity_remaining=Decimal(10), unit_of_measure="EA",
            status=status, supplier=self.supplier, **kw)

    def _kinds(self, user, **kw):
        r = needs_you(self.tenant_a, user, **kw)
        return {(i.kind, i.title): b for b, items in r['buckets'].items() for i in items}


class SourceTests(_Fixture):

    def test_a_held_lot_is_for_whoever_releases_holds_and_dated_from_the_hold(self):
        qa = self._user("qa", ["approve_disposition"])
        clerk = self._user("clerk", ["view_materiallot"])
        lot = self._lot("RCV-H1", "RECEIVED", received_date=self.today - timedelta(days=10))
        lot_holds.hold(lot, "SUPPLIER_UNQUALIFIED")
        lot.refresh_from_db()
        self.assertIsNotNone(lot.held_at)
        # Held just now, one day's grace: due tomorrow — not overdue though it arrived long ago.
        self.assertEqual(self._kinds(qa)[("held_lot", "Lot RCV-H1 is on hold")], "this_week")
        self.assertNotIn(("held_lot", "Lot RCV-H1 is on hold"), self._kinds(clerk))
        MaterialLot.objects.filter(pk=lot.pk).update(held_at=timezone.now() - timedelta(days=3))
        self.assertEqual(self._kinds(qa)[("held_lot", "Lot RCV-H1 is on hold")], "overdue")
        lot_holds.clear_holds(lot)
        lot.refresh_from_db()
        self.assertIsNone(lot.held_at)

    def test_the_shops_grace_sets_when_a_waiting_lot_is_overdue(self):
        inspector = self._user("insp", ["inspect_materiallot"])
        self._lot("RCV-I1", "AWAITING_INSPECTION", received_date=self.today - timedelta(days=2))
        self.assertEqual(self._kinds(inspector)[("awaiting_inspection", "Inspect lot RCV-I1")], "overdue")
        self.tenant_a.receiving_grace_days = 5
        self.tenant_a.save(update_fields=["receiving_grace_days"])
        self.assertEqual(self._kinds(inspector)[("awaiting_inspection", "Inspect lot RCV-I1")], "this_week")

    def test_a_late_delivery_is_for_whoever_chases(self):
        buyer = self._user("buyer", ["chase_materiallot"])
        planner = self._user("planner", ["view_materiallot"])
        self._lot("PO-1", "ON_ORDER", promised_date=self.today - timedelta(days=3))
        self._lot("PO-2", "ON_ORDER", promised_date=self.today + timedelta(days=3))  # not late yet
        kinds = self._kinds(buyer)
        self.assertEqual(kinds[("late_delivery", "Acme Steel: 3 days late")], "overdue")
        self.assertEqual(len([k for k in kinds if k[0] == "late_delivery"]), 1)
        self.assertEqual(self._kinds(planner), {})

    def test_assigned_work_is_the_assignees_alone(self):
        from Tracker.models import NCR
        qa1 = self._user("qa1", ["approve_disposition", "view_quarantinedisposition", "change_quarantinedisposition"])
        qa2 = self._user("qa2", ["approve_disposition", "view_quarantinedisposition", "change_quarantinedisposition"])
        ncr = NCR.objects.create(tenant=self.tenant_a, description="Bore oversize")
        d = QuarantineDisposition.objects.create(tenant=self.tenant_a, ncr=ncr, assigned_to=qa1,
                                                 due_date=self.today)
        self.assertEqual(self._kinds(qa1)[("disposition", f"Decide {d.disposition_number}")], "due_today")
        self.assertNotIn(("disposition", f"Decide {d.disposition_number}"), self._kinds(qa2))

    def test_limit_keeps_overdue_first(self):
        inspector = self._user("insp2", ["inspect_materiallot"])
        for i in range(5):
            self._lot(f"RCV-L{i}", "RECEIVED", received_date=self.today - timedelta(days=i))
        r = needs_you(self.tenant_a, inspector, limit=2)
        self.assertEqual(r['total'], 5)
        self.assertEqual([len(r['buckets'][b]) for b in ('overdue', 'due_today', 'this_week', 'upcoming')],
                         [2, 0, 0, 0])


class EndpointAndPermsTests(_Fixture):

    def test_the_endpoint_groups_and_limits(self):
        insp = self._user("insp3", ["inspect_materiallot"])
        self._lot("RCV-E1", "RECEIVED", received_date=self.today - timedelta(days=4))
        self.authenticate_as(insp, self.tenant_a)
        r = self.client.get("/api/NeedsYou/", {"limit": 8})
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["overdue"][0]["link"], f"/production/receiving-inspection/{MaterialLot.objects.get(lot_number='RCV-E1').id}")
        self.assertEqual(self.client.get("/api/NeedsYou/", {"limit": "x"}).status_code, 400)

    def test_chasing_and_inspecting_have_their_own_perms(self):
        # change_materiallot is every staff role's; these two decisions aren't (ruling
        # 2026-12-01).
        lot = self._lot("PO-P", "ON_ORDER", promised_date=self.today - timedelta(days=1))
        other = self._user("other", ["view_materiallot", "change_materiallot", "add_materiallot"])
        self.authenticate_as(other, self.tenant_a)
        self.assertEqual(self.client.post(f"/api/MaterialLots/{lot.id}/chase/", {"note": "rang them"},
                                          format="json").status_code, 403)
        self.assertEqual(self.client.post(f"/api/MaterialLots/{lot.id}/accept/", {},
                                          format="json").status_code, 403)
        buyer = self._user("buyer2", ["view_materiallot", "chase_materiallot"])
        self.authenticate_as(buyer, self.tenant_a)
        r = self.client.post(f"/api/MaterialLots/{lot.id}/chase/", {"note": "rang them"}, format="json")
        self.assertNotEqual(r.status_code, 403, r.content)

    def test_the_grace_is_a_shop_setting(self):
        from Tracker.models import Tenant
        self.tenant_a.refresh_from_db()
        self.assertEqual(self.tenant_a.receiving_grace_days, 1)
        self.authenticate_as(self.superuser, self.tenant_a)
        r = self.client.patch("/api/tenant/settings/", {"receiving_grace_days": 3}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Tenant.objects.get(pk=self.tenant_a.pk).receiving_grace_days, 3)
        self.assertEqual(self.client.patch("/api/tenant/settings/", {"receiving_grace_days": -1},
                                           format="json").status_code, 400)
