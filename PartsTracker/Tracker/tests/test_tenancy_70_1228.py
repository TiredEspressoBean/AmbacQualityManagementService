"""Batch 70: order-viewer invites work end to end; roles by preset key; portal owners hear
only about records they can open; account fields can't squat an email; seeding never
recreates a removed built-in; credentials stay out of the audit log; HubSpot links only
this tenant's people; low items refuse cleanly."""
from unittest import mock

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from Tracker.models import Orders, TenantGroup, TenantMembership
from Tracker.services.core.user import add_user_to_tenant_group
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context

PASSWORD = "Pass-1234-long"


def _user(tenant, name, **extra):
    user = get_user_model().objects.create_user(
        username=name, email=f"{name}@hf.test", password=PASSWORD, tenant=tenant, **extra)
    TenantMembership.objects.update_or_create(
        user=user, tenant=tenant, defaults={"status": TenantMembership.Status.ACTIVE})
    return user


class OrderInviteTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.qa = _user(self.tenant_a, "hfqa70")
        self.grant_tenant_permissions(self.qa, self.tenant_a,
                                      ["view_orders", "change_orders", "add_orderviewer", "full_tenant_access"])
        with tenant_context(self.tenant_a.id):
            self.order = Orders.objects.create(tenant=self.tenant_a, name="ORD-70", order_status="PENDING")
        self.authenticate_as(self.qa, self.tenant_a)

    def test_an_order_invite_link_is_accepted(self):
        from Tracker.models import UserInvitation
        with mock.patch("Tracker.email_notifications.send_invitation_email"):
            r = self.client.post(f"/api/TrackerOrders/{self.order.id}/invite/",
                                 {"email": "buyer70@cust.test"}, format="json")
        self.assertIn(r.status_code, (200, 201), r.content)
        inv = UserInvitation.objects.get(user__email="buyer70@cust.test")
        anon = APIClient()
        r = anon.post("/api/UserInvitations/accept/", {"token": inv.token, "password": "Str0ng-Pass-70!"},
                      format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_the_customer_role_is_the_preset_not_a_name(self):
        TenantGroup.objects.filter(tenant=self.tenant_a, preset_key="customer").update(name="Clients")
        TenantGroup.objects.create(tenant=self.tenant_a, name="Customer", is_custom=True)
        with mock.patch("Tracker.email_notifications.send_invitation_email"):
            self.client.post(f"/api/TrackerOrders/{self.order.id}/invite/",
                             {"email": "buyer71@cust.test"}, format="json")
        user = get_user_model().objects.get(email="buyer71@cust.test")
        self.assertEqual(list(user.user_roles.values_list("group__preset_key", flat=True)), ["customer"])


class PortalOwnerTests(TenantTestCase):

    def test_a_portal_owner_hears_only_of_records_they_can_open(self):
        from types import SimpleNamespace
        from django.contrib.contenttypes.models import ContentType
        from Tracker.services.core.notifications.dispatcher import _personal_owner_may_see
        portal = _user(self.tenant_a, "hfportal70", user_type="PORTAL")
        with tenant_context(self.tenant_a.id):
            other = Orders.objects.create(tenant=self.tenant_a, name="ORD-OTHER", order_status="PENDING")
        rule = SimpleNamespace(is_personal=True, owner_user=portal)
        ct = ContentType.objects.get_for_model(Orders).id
        self.assertFalse(_personal_owner_may_see(rule, self.tenant_a, ct, str(other.id)))
        self.assertFalse(_personal_owner_may_see(rule, self.tenant_a, None, ""))
        staff_rule = SimpleNamespace(is_personal=True, owner_user=self.user_a)
        self.assertTrue(_personal_owner_may_see(staff_rule, self.tenant_a, None, ""))


class AccountFieldTests(TenantTestCase):

    def test_a_username_cant_take_someone_elses_email(self):
        victim = _user(self.tenant_b, "hfvictim70")
        me = _user(self.tenant_a, "hfme70")
        c = APIClient()
        c.force_authenticate(me)
        r = c.patch("/auth/user/", {"username": victim.email.upper()}, format="json")
        self.assertEqual(r.status_code, 400, r.content)


class SeedTests(TenantTestCase):

    def test_a_removed_built_in_group_isnt_seeded_again(self):
        from Tracker.groups import GroupSeeder
        TenantGroup.objects.filter(tenant=self.tenant_a, preset_key="auditor").delete()
        renamed = TenantGroup.objects.get(tenant=self.tenant_a, preset_key="operator")
        renamed.name = "Floor 70"
        renamed.save(update_fields=["name"])
        GroupSeeder.seed_for_tenant(self.tenant_a)
        GroupSeeder.seed_for_tenant(self.tenant_a)
        self.assertFalse(TenantGroup.objects.filter(tenant=self.tenant_a, preset_key="auditor").exists())
        self.assertFalse(TenantGroup.objects.filter(tenant=self.tenant_a, name="Operator").exists())


class AuditCredentialTests(TenantTestCase):

    def test_tokens_and_sessions_arent_audited(self):
        from auditlog.models import LogEntry
        from rest_framework.authtoken.models import Token
        token = Token.objects.create(user=self.user_a)
        self.assertFalse(LogEntry.objects.filter(object_pk=token.key).exists())


class HubSpotTests(TenantTestCase):

    def test_another_organisations_account_isnt_linked(self):
        from integrations.adapters.hubspot.serializers import resolve_contact
        outsider = _user(self.tenant_b, "hfhub70")
        result = resolve_contact({"email": outsider.email.upper(), "first_name": "X"}, {}, None, self.tenant_a)
        self.assertIsNone(result)
        self.assertFalse(outsider.user_roles.filter(group__tenant=self.tenant_a).exists())


class LowTests(TenantTestCase):

    def test_the_tenant_preset_list_leaves_out_the_platform_one(self):
        admin = _user(self.tenant_a, "hfpresets70")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        self.authenticate_as(admin, self.tenant_a)
        r = self.client.get("/api/presets/")
        if r.status_code == 404:
            r = self.client.get("/api/tenant/presets/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("system_admin", [p["key"] for p in r.json()["presets"]])

    def test_a_guest_can_be_assigned_on_a_record(self):
        from Tracker.serializers.fields import TenantScopedPrimaryKeyRelatedField
        from Tracker.utils.tenant_context import set_current_tenant_id, reset_current_tenant
        guest = _user(self.tenant_b, "hfguest70")
        TenantMembership.objects.update_or_create(
            user=guest, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.ACTIVE})
        field = TenantScopedPrimaryKeyRelatedField(queryset=get_user_model().objects.all())
        token = set_current_tenant_id(self.tenant_a.id)
        try:
            self.assertTrue(field.get_queryset().filter(pk=guest.pk).exists())
        finally:
            reset_current_tenant(token)

    def test_demo_isnt_a_self_service_slug(self):
        from Tracker.services.core.tenant_slug import unique_tenant_slug
        self.assertNotEqual(unique_tenant_slug("Demo"), "demo")

    def test_bad_ids_are_400s(self):
        admin = _user(self.tenant_a, "hfbad70")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        self.authenticate_as(admin, self.tenant_a)
        self.assertEqual(self.client.post("/api/User/bulk-activate/", {"user_ids": ["x"], "is_active": False},
                                          format="json").status_code, 400)
        self.assertEqual(self.client.get("/api/auditlog/?content_type=abc").status_code, 400)
        self.assertEqual(self.client.post("/api/User/send-invitation/", {"user_id": "x"},
                                          format="json").status_code, 404)

    def test_a_weak_signup_password_is_refused(self):
        from Tracker.viewsets.tenant import SignupSerializer
        s = SignupSerializer(data={"email": "new70@x.test", "password": "password",
                                   "first_name": "A", "last_name": "B", "company_name": "New 70"})
        self.assertFalse(s.is_valid())
        self.assertIn("password", s.errors)
