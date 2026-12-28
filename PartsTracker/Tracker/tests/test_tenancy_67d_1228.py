"""Tenancy round 2 remainder (67d): connecting Microsoft from a signed-in session works;
a link is judged again when used and never switches an account on; the user list reads
the request tenant and its members; one tenant-creation path with valid slugs; the users
sheet finds members homed elsewhere and never makes a second account; only a Tenant Admin
changes a Tenant Admin."""
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, override_settings

from Tracker.models import TenantGroup, TenantMembership
from Tracker.services.core.user import add_user_to_tenant_group
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context

PASSWORD = "Pass-1234-long"


def _user(tenant, name, **extra):
    """A user homed in `tenant` with an active membership there."""
    user = get_user_model().objects.create_user(
        username=name, email=f"{name}@hf.test", password=PASSWORD, tenant=tenant, **extra)
    TenantMembership.objects.update_or_create(
        user=user, tenant=tenant, defaults={"status": TenantMembership.Status.ACTIVE})
    return user


def _join(user, tenant):
    TenantMembership.objects.update_or_create(
        user=user, tenant=tenant, defaults={"status": TenantMembership.Status.ACTIVE})


class ConnectFlowTests(TenantTestCase):

    def _sociallogin(self, email, process):
        from allauth.socialaccount.models import SocialAccount, SocialLogin
        acct = SocialAccount(provider="microsoft", uid="oid-67d", extra_data={"mail": email})
        sl = SocialLogin(user=get_user_model()(email=email), account=acct, email_addresses=[])
        sl.state = {"process": process}
        return sl

    def test_a_signed_in_user_connects_microsoft(self):
        from Tracker.adapters import TenantSocialAccountAdapter
        me = _user(self.tenant_a, "hfconnect")
        req = RequestFactory().get("/accounts/microsoft/login/callback/")
        req.user = me
        TenantSocialAccountAdapter().pre_social_login(req, self._sociallogin(me.email, "connect"))

    def test_an_anonymous_login_by_email_is_still_refused(self):
        from django.contrib.auth.models import AnonymousUser
        from Tracker.adapters import TenantSocialAccountAdapter
        victim = _user(self.tenant_a, "hfvictim67d")
        req = RequestFactory().get("/accounts/microsoft/login/callback/")
        req.user = AnonymousUser()
        for process in ("login", "connect"):
            with self.assertRaises(PermissionDenied):
                TenantSocialAccountAdapter().pre_social_login(req, self._sociallogin(victim.email, process))


class LinkTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.admin = _user(self.tenant_a, "hflinkadmin")
        add_user_to_tenant_group(self.admin, "Tenant Admin", tenant=self.tenant_a)
        self.invitee = get_user_model().objects.create(
            tenant=self.tenant_a, email="inv67d@hf.test", username="inv67d@hf.test")
        self.invitee.set_unusable_password()
        self.invitee.save()
        _join(self.invitee, self.tenant_a)

    def test_no_invitation_for_a_switched_off_account(self):
        from Tracker.services.core.sign_in import SWITCHED_OFF, invitation_link_refusal
        self.invitee.is_active = False
        self.invitee.save(update_fields=["is_active"])
        self.assertEqual(invitation_link_refusal(self.invitee, issuer=self.admin, tenant=self.tenant_a),
                         SWITCHED_OFF)

    def test_an_invitation_is_judged_again_when_accepted(self):
        from Tracker.services.core.sign_in import create_invitation
        inv = create_invitation(self.invitee, invited_by=self.admin)
        TenantMembership.objects.filter(user=self.invitee, tenant=self.tenant_a).update(
            status=TenantMembership.Status.SUSPENDED)   # suspended at home since
        r = self.client.post("/api/UserInvitations/accept/",
                             {"token": inv.token, "password": "New-Pass-9876"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.invitee.refresh_from_db()
        self.assertFalse(self.invitee.has_usable_password())

    def test_accepting_sets_the_password_and_nothing_else(self):
        from Tracker.services.core.sign_in import create_invitation
        inv = create_invitation(self.invitee, invited_by=self.admin)
        r = self.client.post("/api/UserInvitations/accept/",
                             {"token": inv.token, "password": "New-Pass-9876"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.invitee.refresh_from_db()
        self.assertTrue(self.invitee.has_usable_password())
        self.assertTrue(self.invitee.is_active)

    def test_an_issued_reset_link_is_judged_again_when_used(self):
        from unittest import mock
        from Tracker.services.core.sign_in import reset_link, reset_refusal
        member = _user(self.tenant_a, "hfreset67d")
        with mock.patch("allauth.account.forms.default_token_generator.make_token",
                        return_value="tok-67d-1"):
            reset_link(member, issuer=self.admin)
        self.assertIsNone(reset_refusal("tok-67d-1"))
        member.tenant = self.tenant_b   # re-homed since: the link is no longer A's to give
        member.save(update_fields=["tenant"])
        self.assertIsNotNone(reset_refusal("tok-67d-1"))

    def test_a_guest_homed_elsewhere_is_their_own_organisations(self):
        from Tracker.services.core.sign_in import HOME_ELSEWHERE, invitation_link_refusal
        guest = get_user_model().objects.create(tenant=self.tenant_b, email="g67d@hf.test",
                                                username="g67d@hf.test")
        _join(guest, self.tenant_a)
        self.assertEqual(invitation_link_refusal(guest, issuer=self.admin, tenant=self.tenant_a),
                         HOME_ELSEWHERE)

    def test_a_link_needs_the_user_management_permission(self):
        from Tracker.services.core.sign_in import invitation_link_refusal
        clerk = _user(self.tenant_a, "hfclerk67d")
        self.assertIn("manages users",
                      invitation_link_refusal(self.invitee, issuer=clerk, tenant=self.tenant_a))


class UserListTests(TenantTestCase):

    def test_the_list_shows_this_tenants_members_and_roles(self):
        admin_b = _user(self.tenant_b, "hfadminb")
        self.grant_tenant_permissions(admin_b, self.tenant_b, ["view_user", "full_tenant_access"])
        visitor = _user(self.tenant_a, "hfvisitor67d")   # homed in A, works in B
        _join(visitor, self.tenant_b)
        role_b = TenantGroup.objects.create(tenant=self.tenant_b, name="B Inspectors")
        add_user_to_tenant_group(visitor, role_b, tenant=self.tenant_b)
        self.authenticate_as(admin_b, self.tenant_b)
        r = self.client.get("/api/User/?limit=200")
        self.assertEqual(r.status_code, 200, r.content)
        rows = {row["id"]: row for row in r.json()["results"]}
        self.assertIn(visitor.id, rows)
        self.assertEqual([g["name"] for g in rows[visitor.id]["groups"]], ["B Inspectors"])


class TenantCreationTests(TenantTestCase):

    def test_a_made_slug_is_valid_free_and_unreserved(self):
        from Tracker.services.core.tenant_slug import unique_tenant_slug, validate_tenant_slug
        for name in ("WWW", "acme_corp", "", "a" * 120, "株式会社", self.tenant_a.slug):
            slug = unique_tenant_slug(name)
            self.assertEqual(validate_tenant_slug(slug), slug, name)
            self.assertNotEqual(slug, self.tenant_a.slug)

    def test_sso_self_service_goes_through_it(self):
        from allauth.socialaccount.models import SocialAccount, SocialLogin
        from Tracker.adapters import TenantSocialAccountAdapter
        acct = SocialAccount(provider="microsoft", uid="oid-new", extra_data={"companyName": "WWW"})
        sl = SocialLogin(user=get_user_model()(email="founder@newco.test"), account=acct, email_addresses=[])
        req = RequestFactory().get("/accounts/microsoft/login/callback/")
        req.session = {}
        with override_settings(SAAS_MODE=True):
            tenant = TenantSocialAccountAdapter()._resolve_tenant_for_sso(
                req, get_user_model()(email="founder@newco.test"), sl)
        self.assertNotEqual(tenant.slug, "www")


class AiReadOnlyGuardTests(TenantTestCase):

    def test_a_write_inside_the_guard_fails_and_writing_resumes_after(self):
        from django.db import DatabaseError
        from Tracker.ai_viewsets import read_only_transaction
        from Tracker.models import Tenant
        with self.assertRaises(DatabaseError):
            with read_only_transaction():
                Tenant.objects.create(name="Never", slug="never-67d")
        self.assertFalse(Tenant.objects.filter(slug="never-67d").exists())
        Tenant.objects.create(name="After", slug="after-67d")   # read-write again

    def test_the_query_still_answers(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["view_user"])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.post("/api/ai/query/execute_read_only/", {"model": "User"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.client.post("/api/ai/query/execute_read_only/",
                             {"model": "User", "aggregate": "count"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)


class ReconcileTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.admin = _user(self.tenant_a, "hfrec67dadmin")
        add_user_to_tenant_group(self.admin, "Tenant Admin", tenant=self.tenant_a)

    def _row(self, acting, **row):
        from Tracker.services.core.user_reconcile import reconcile_user_row
        with tenant_context(self.tenant_a.id):
            return reconcile_user_row(row=row, tenant=self.tenant_a, acting_user=acting, invite=False)

    def test_a_member_homed_elsewhere_is_updated_not_duplicated(self):
        visitor = _user(self.tenant_b, "hfrecvisitor")
        _join(visitor, self.tenant_a)
        out = self._row(self.admin, email=visitor.email, first_name="Vee")
        self.assertEqual(out["outcome"], "updated", out)
        self.assertEqual(get_user_model().objects.filter(email__iexact=visitor.email).count(), 1)

    def test_an_email_with_an_account_elsewhere_is_refused_cleanly(self):
        outsider = _user(self.tenant_b, "hfrecoutsider")
        out = self._row(self.admin, email=outsider.email)
        self.assertEqual(out["outcome"], "error", out)
        self.assertIn("already has an account", out["error"])


class PermissionGateTests(TenantTestCase):
    """User ruling 12/28: soft, permission-based gates — change someone only if you hold
    their permissions, grant a role only if you hold its permissions — never a group's
    name; and the one protective rule, never leaving no one able to manage users."""

    def setUp(self):
        super().setUp()
        self.boss = _user(self.tenant_a, "hfboss")
        add_user_to_tenant_group(self.boss, "Tenant Admin", tenant=self.tenant_a)
        self.manager = _user(self.tenant_a, "hfmanager")
        self.grant_tenant_permissions(self.manager, self.tenant_a,
                                      ["view_user", "change_user", "delete_user", "change_tenantgroup",
                                       "view_tenantgroup", "full_tenant_access"])
        self.authenticate_as(self.manager, self.tenant_a)

    def _suspended(self):
        return TenantMembership.objects.get(user=self.boss, tenant=self.tenant_a).status \
            == TenantMembership.Status.SUSPENDED

    def test_a_non_admin_cant_suspend_a_tenant_admin(self):
        r = self.client.post("/api/User/bulk-activate/", {"user_ids": [self.boss.id], "is_active": False},
                             format="json")
        self.assertEqual(r.status_code, 403, r.content)
        r = self.client.delete(f"/api/User/{self.boss.id}/")
        self.assertEqual(r.status_code, 403, r.content)
        self.assertFalse(self._suspended())

    def test_a_non_admin_cant_take_the_role_away(self):
        group = TenantGroup.objects.get(tenant=self.tenant_a, name="Tenant Admin")
        r = self.client.delete(f"/api/TenantGroups/{group.id}/members/{self.boss.id}/")
        self.assertEqual(r.status_code, 403, r.content)
        from Tracker.services.core.user_reconcile import reconcile_user_row
        with tenant_context(self.tenant_a.id):
            out = reconcile_user_row(row={"email": self.boss.email, "status": "Inactive"},
                                     tenant=self.tenant_a, acting_user=self.manager, invite=False)
        self.assertEqual(out["outcome"], "error", out)
        self.assertFalse(self._suspended())

    def test_the_gate_is_the_permissions_not_the_name(self):
        group = TenantGroup.objects.get(tenant=self.tenant_a, name="Tenant Admin")
        group.name = "Owners"
        group.save(update_fields=["name"])
        r = self.client.delete(f"/api/User/{self.boss.id}/")
        self.assertEqual(r.status_code, 403, r.content)

    def test_an_equal_may_suspend(self):
        peer = _user(self.tenant_a, "hfpeer")
        add_user_to_tenant_group(peer, "Tenant Admin", tenant=self.tenant_a)
        self.authenticate_as(peer, self.tenant_a)
        r = self.client.delete(f"/api/User/{self.boss.id}/")
        self.assertIn(r.status_code, (200, 204), r.content)
        self.assertTrue(self._suspended())

    def test_the_last_user_manager_isnt_removed(self):
        from Tracker.models import UserRole
        from Tracker.services.core.tenant_membership import LOCKOUT, user_managers
        group = TenantGroup.objects.get(tenant=self.tenant_a, name="Tenant Admin")
        UserRole.objects.filter(group__tenant=self.tenant_a).exclude(user=self.boss).filter(
            group__permissions__codename__in=["add_user", "change_tenantgroup"]).delete()
        self.assertEqual(user_managers(self.tenant_a), {self.boss.id})
        self.authenticate_as(self.boss, self.tenant_a)
        r = self.client.delete(f"/api/TenantGroups/{group.id}/members/{self.boss.id}/")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn(LOCKOUT, str(r.content.decode()))
