"""Security hotfix 57b — 2026-12-17. Each test failed on the code before its change
(batch 57's, 586b5c87): cross-tenant reads and writes of invitations, invitation links
for another tenant's account, another company's orders on a personal schedule, and the
home tenant used where the request tenant is meant."""
from datetime import timedelta
from types import SimpleNamespace

from django.utils import timezone
from rest_framework import status

from Tracker.tests.base import TenantTestCase


class _Invites(TenantTestCase):

    def _invitation(self, user):
        import secrets
        from Tracker.models import UserInvitation
        return UserInvitation.objects.create(user=user, token=secrets.token_urlsafe(32),
                                             invited_by=user, expires_at=timezone.now() + timedelta(days=7))

    def _pending_user(self, tenant, name):
        from django.contrib.auth import get_user_model
        u = get_user_model().objects.create_user(username=name, email=f"{name}@x.test",
                                                 tenant=tenant, is_active=True)
        u.set_unusable_password()
        u.save(update_fields=["password"])
        return u


# --- 1: invitations stay in their tenant ------------------------------------------------------

class InvitationScopeTests(_Invites):

    def test_another_tenants_invitation_isnt_listed_edited_or_deleted(self):
        theirs = self._invitation(self._pending_user(self.tenant_a, "pending_a"))
        # Every invitation permission in their own tenant: only the tenant scope keeps
        # tenant A's invitation out.
        self.grant_tenant_permissions(self.user_b, self.tenant_b, [
            "view_userinvitation", "change_userinvitation", "delete_userinvitation"])
        self.authenticate_as(self.user_b, self.tenant_b)
        response = self.client.get("/api/UserInvitations/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        listed = response.json()
        rows = listed.get("results", []) if isinstance(listed, dict) else listed
        self.assertNotIn(theirs.id, [r["id"] for r in rows])
        self.assertIn(self.client.patch(f"/api/UserInvitations/{theirs.id}/",
                                         {"expires_at": "2099-01-01T00:00:00Z"}, format="json").status_code,
                      (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND))
        self.assertIn(self.client.delete(f"/api/UserInvitations/{theirs.id}/").status_code,
                      (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND))
        from Tracker.models import UserInvitation
        self.assertTrue(UserInvitation.objects.filter(pk=theirs.pk).exists())

    def test_deleting_an_invitation_needs_the_permission(self):
        from django.contrib.auth import get_user_model
        mine = self._invitation(self._pending_user(self.tenant_b, "pending_b"))
        # A fresh member with no invitation permissions (user_b's permission cache can
        # outlive another test's grant).
        member = get_user_model().objects.create_user(
            username="member_b", email="member_b@x.test", password="x", tenant=self.tenant_b)
        self.authenticate_as(member, self.tenant_b)   # no delete_userinvitation
        self.assertEqual(self.client.delete(f"/api/UserInvitations/{mine.id}/").status_code,
                         status.HTTP_403_FORBIDDEN)


# --- 2: no invitation link for another tenant's account --------------------------------------

class CrossTenantLinkTests(_Invites):

    def test_send_invitation_refuses_another_tenants_user(self):
        victim = self._pending_user(self.tenant_a, "victim_a")
        self.grant_tenant_permissions(self.user_b, self.tenant_b, ["add_user", "view_user", "change_user"])
        self.authenticate_as(self.user_b, self.tenant_b)
        r = self.client.post("/api/User/send-invitation/", {"user_id": victim.id}, format="json")
        self.assertIn(r.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND))
        self.assertNotIn("invitation_url", r.json())

    def test_resend_refuses_another_tenants_invitation(self):
        victim = self._pending_user(self.tenant_a, "victim_a2")
        self._invitation(victim)
        self.grant_tenant_permissions(self.user_b, self.tenant_b, ["add_user", "view_userinvitation"])
        self.authenticate_as(self.user_b, self.tenant_b)
        r = self.client.post("/api/UserInvitations/resend/", {"user_id": victim.id}, format="json")
        self.assertIn(r.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND))
        self.assertNotIn("invitation_url", r.json())


# --- 3: a personal schedule reports on its owner's own company only ---------------------------

class PersonalScheduleCustomerTests(TenantTestCase):

    def test_another_companys_id_is_refused_and_never_fired(self):
        from Tracker.models import Companies
        from Tracker.serializers.notification_schedule import PersonalScheduleSerializer
        mine = Companies.objects.create(tenant=self.tenant_a, name="Mine Co")
        theirs = Companies.objects.create(tenant=self.tenant_a, name="Their Co")
        self.user_a.parent_company = mine
        self.user_a.save(update_fields=["parent_company"])
        request = SimpleNamespace(user=self.user_a, tenant=self.tenant_a)
        ser = PersonalScheduleSerializer(data={
            "name": "Peek", "provider_kind": "customer_active_orders",
            "provider_params": {"customer_id": str(theirs.pk)}, "cadence": "weekly",
            "day_of_week": 1, "time_of_day": "09:00", "timezone": "UTC", "channels": ["email"],
        }, context={"request": request})
        self.assertFalse(ser.is_valid(), "another company's id was accepted")

    def test_the_fire_reads_the_owners_company_whatever_is_stored(self):
        from Tracker.services.core.notifications.schedule import forced_customer_id
        owner = SimpleNamespace(parent_company_id="mine")
        self.assertEqual(forced_customer_id(customer_scoped=False, scope_customer_id=None,
                                            personal=True, owner=owner), "mine")


# --- 4: the request tenant, not the home one --------------------------------------------------

class HomeTenantTests(TenantTestCase):

    def test_the_workbook_task_judges_in_the_tenant_it_runs_for(self):
        from unittest import mock
        from Tracker.tasks import run_master_workbook_task
        seen = {}

        def fake_run(rows, request, **kw):
            seen["tenant"] = getattr(request.user, "_current_tenant", None)
            return {}

        with mock.patch("Tracker.services.core.master_workbook.run_workbook", side_effect=fake_run):
            run_master_workbook_task.run({}, [], str(self.tenant_b.id), self.user_a.id, True)
        self.assertEqual(seen["tenant"], self.tenant_b)
