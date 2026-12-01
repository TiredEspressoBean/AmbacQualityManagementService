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


class ReviewFixTests(_Fixture):
    """Walk + review of 83458f50 (2026-12-01)."""

    def test_unassigned_dispositions_are_for_qa_and_leads_until_taken(self):
        from Tracker.models import NCR
        qa = self._user("qa_u", ["change_ncr", "view_quarantinedisposition"])
        op = self._user("op_u", ["view_quarantinedisposition", "change_quarantinedisposition"])
        ncr = NCR.objects.create(tenant=self.tenant_a, description="Burr on bore")
        d = QuarantineDisposition.objects.create(tenant=self.tenant_a, ncr=ncr, due_date=self.today)
        key = ("disposition", f"Decide {d.disposition_number}")
        self.assertIn(key, self._kinds(qa))
        self.assertNotIn(key, self._kinds(op))
        d.assigned_to = op
        d.save(update_fields=["assigned_to"])
        self.assertNotIn(key, self._kinds(qa))

    def test_perms_are_checked_in_the_tenant_asked_about_with_no_request(self):
        # A user of two tenants, change_ncr in A only: unassigned dispositions show in A,
        # not in B — needs_you called directly, as a task would.
        from Tracker.models import NCR
        from Tracker.utils.tenant_context import tenant_context
        u = self._user("two_t", ["change_ncr", "view_quarantinedisposition"])
        self.grant_tenant_permissions(u, self.tenant_b, ["view_quarantinedisposition", "full_tenant_access"])
        da = QuarantineDisposition.objects.create(
            tenant=self.tenant_a, ncr=NCR.objects.create(tenant=self.tenant_a, description="A"))
        with tenant_context(self.tenant_b.id):
            db = QuarantineDisposition.objects.create(
                tenant=self.tenant_b, ncr=NCR.objects.create(tenant=self.tenant_b, description="B"))
        u = User.objects.get(pk=u.pk)  # no request, no _current_tenant
        self.assertIn(("disposition", f"Decide {da.disposition_number}"), self._kinds(u))
        r = needs_you(self.tenant_b, u)
        self.assertNotIn(f"Decide {db.disposition_number}",
                         [i.title for items in r['buckets'].values() for i in items])

    def test_held_lot_reasons_read_as_labels(self):
        qa = self._user("qa_l", ["approve_disposition"])
        lot = self._lot("RCV-LBL", "RECEIVED", received_date=self.today)
        lot_holds.hold(lot, "SUPPLIER_UNQUALIFIED")
        lot_holds.add_hold(lot, "AWAITING_HEAT_NUMBER")
        item = next(i for items in needs_you(self.tenant_a, qa)['buckets'].values() for i in items
                    if i.kind == "held_lot")
        self.assertIn("Unqualified supplier, Awaiting heat number", item.detail)

    def test_a_split_piece_keeps_the_hold_date_and_follows_its_lot(self):
        from Tracker.services.mes.material_lot import split_material_lot
        qa = self._user("qa_s", ["approve_disposition"])
        lot = self._lot("RCV-SPL", "RECEIVED", received_date=self.today)
        lot_holds.hold(lot, "SUPPLIER_UNQUALIFIED")
        lot.refresh_from_db()
        split_material_lot(lot, Decimal(4))
        piece = MaterialLot.objects.get(parent_lot=lot)
        self.assertEqual(piece.held_at, lot.held_at)
        titles = [i.title for items in needs_you(self.tenant_a, qa)['buckets'].values() for i in items]
        self.assertNotIn(f"Lot {piece.lot_number} is on hold", titles)
        self.assertIn("Lot RCV-SPL is on hold", titles)

    def test_bulk_core_lots_arent_offered_for_inspection(self):
        insp = self._user("insp_c", ["inspect_materiallot"])
        self._lot("CORES-1", "RECEIVED", received_date=self.today, holds_cores=True)
        self.assertNotIn(("awaiting_inspection", "Inspect lot CORES-1"), self._kinds(insp))

    def test_a_group_approval_claimed_by_someone_else_isnt_offered(self):
        from Tracker.models import ApprovalRequest, GroupApproverAssignment, TenantGroup, UserRole
        from Tracker.services.core.approval import claim_approval, pending_approvals_for
        ann = User.objects.create_user(username="ann", email="ann@ny.test", password="x", tenant=self.tenant_a)
        bob = User.objects.create_user(username="bob2", email="bob2@ny.test", password="x", tenant=self.tenant_a)
        group = TenantGroup.objects.create(tenant=self.tenant_a, name="QA approvers", is_custom=True)
        UserRole.objects.create(user=ann, group=group)
        UserRole.objects.create(user=bob, group=group)
        req = ApprovalRequest.objects.create(
            tenant=self.tenant_a, approval_type='CAPA_APPROVAL', requested_by=self.user_a,
            approval_number=ApprovalRequest.generate_approval_number(tenant=self.tenant_a))
        GroupApproverAssignment.objects.create(approval_request=req, group=group)
        qs = ApprovalRequest.objects.filter(tenant=self.tenant_a)
        self.assertIn(req, pending_approvals_for(qs, bob, self.tenant_a))
        claim_approval(req, ann)
        self.assertIn(req, pending_approvals_for(qs, ann, self.tenant_a))
        self.assertNotIn(req, pending_approvals_for(qs, bob, self.tenant_a))

    def test_missing_training_with_no_window_turns_overdue(self):
        from Tracker.models import TrainingType
        from Tracker.services.training import create_training_requirement
        tt = TrainingType.objects.create(tenant=self.tenant_a, name="Forklift")
        req = create_training_requirement(tenant=self.tenant_a, training_type=tt, all_staff=True)
        type(req).objects.filter(pk=req.pk).update(created_at=timezone.now() - timedelta(days=3))
        u = self._user("newbie", [])
        u.date_joined = timezone.now() - timedelta(days=100)
        u.save(update_fields=["date_joined"])
        self.assertEqual(self._kinds(u)[("training_due", "Forklift: missing")], "overdue")

    def test_grace_is_bounded(self):
        self.authenticate_as(self.superuser, self.tenant_a)
        self.assertEqual(self.client.patch("/api/tenant/settings/", {"receiving_grace_days": 366},
                                           format="json").status_code, 400)


class TrainingDueFireTenantTests(_Fixture):

    def test_everyones_list_checks_the_recipients_perm_in_the_firing_tenant(self):
        # Home tenant A records training; the schedule fires in B with no request: the
        # perm is read in B, so they get their own list there (none), not everyone's.
        from Tracker.models import TrainingType
        from Tracker.services.core.notifications.scheduled_content import get_provider
        from Tracker.services.training import create_training_requirement
        from Tracker.utils.tenant_context import tenant_context
        rec = self._user("rec_two", ["change_trainingrecord"])
        with tenant_context(self.tenant_b.id):
            tt = TrainingType.objects.create(tenant=self.tenant_b, name="B training")
            create_training_requirement(tenant=self.tenant_b, training_type=tt, all_staff=True)
            User.objects.create_user(username="b_staff", email="b@ny.test", password="x",
                                     tenant=self.tenant_b, first_name="Bea")
            provider = get_provider("training_due")
            params = provider.validate_params({"audience": "everyone"}, tenant=self.tenant_b)
            rec = User.objects.get(pk=rec.pk)
            self.assertIsNone(provider.build_content(validated_params=params, tenant=self.tenant_b,
                                                     recipient=rec))
            self.grant_tenant_permissions(rec, self.tenant_b, ["change_trainingrecord"])
            rec = User.objects.get(pk=rec.pk)
            content = provider.build_content(validated_params=params, tenant=self.tenant_b,
                                             recipient=rec)
            self.assertIn("Bea", content.text)
