"""Security hotfix 67b part A: no SSO sign-in by an unverified email; a link that sets a
password reaches only what the issuer's rights here cover; an account's identity and
global on/off aren't one tenant's to change; one sign-up path; one sign-in path."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, override_settings

from Tracker.models import TenantGroup, TenantMembership, UserRole
from Tracker.services.core.user import add_user_to_tenant_group
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


def _user(tenant, name, **extra):
    return get_user_model().objects.create_user(
        username=name, email=f"{name}@hf.test", password="Pass-1234-long", tenant=tenant, **extra)


# --- 1. SSO ---------------------------------------------------------------------------------

class SsoTests(TenantTestCase):

    def _login(self, email, *, existing=False):
        from allauth.socialaccount.models import SocialAccount, SocialLogin
        acct = SocialAccount(provider="microsoft", uid="oid-1", extra_data={"mail": email})
        sl = SocialLogin(user=get_user_model()(email=email), account=acct, email_addresses=[])
        req = RequestFactory().get("/accounts/microsoft/login/callback/")
        req.session = {}
        return sl, req

    def test_an_unverified_email_never_signs_in_as_an_existing_account(self):
        from allauth.socialaccount.models import SocialLogin
        from Tracker.adapters import TenantSocialAccountAdapter
        victim = _user(self.tenant_a, "ssovictim")
        sl, req = self._login(victim.email)
        with mock.patch.object(SocialLogin, "connect") as connect, self.assertRaises(PermissionDenied):
            TenantSocialAccountAdapter().pre_social_login(req, sl)
        self.assertFalse(connect.called)

    def test_a_new_sso_user_doesnt_join_a_tenant_by_domain(self):
        from Tracker.adapters import TenantSocialAccountAdapter
        self.tenant_a.allowed_domains = ["hf-corp.test"]
        self.tenant_a.save(update_fields=["allowed_domains"])
        sl, req = self._login("new@hf-corp.test")
        newcomer = get_user_model()(email="new@hf-corp.test")
        with override_settings(SAAS_MODE=False), self.assertRaises(PermissionDenied):
            TenantSocialAccountAdapter()._resolve_tenant_for_sso(req, newcomer, sl)


# --- 2. Links that set a password ------------------------------------------------------------

class LinkReachTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.admin = _user(self.tenant_a, "hfadmin")
        add_user_to_tenant_group(self.admin, "Tenant Admin", tenant=self.tenant_a)
        self.member = _user(self.tenant_a, "hfmember")

    def _refusal(self, target):
        from Tracker.services.core.sign_in import invitation_link_refusal, reset_link_refusal
        return (reset_link_refusal(target, issuer=self.admin, tenant=self.tenant_a),
                invitation_link_refusal(target, issuer=self.admin, tenant=self.tenant_a))

    def test_an_ordinary_member_can_be_reached(self):
        self.assertIsNone(self._refusal(self.member)[0])

    def test_a_platform_account_cant(self):
        staff = _user(self.tenant_a, "hfstaff", is_staff=True)
        self.assertIn("platform account", self._refusal(staff)[0])

    def test_the_home_organisation_sets_the_password(self):
        """User ruling 12/28: the home organisation's user managers reach their people
        (a role elsewhere doesn't change that); a guest homed elsewhere is theirs."""
        add_user_to_tenant_group(self.member, "Tenant Admin", tenant=self.tenant_b)
        self.assertIsNone(self._refusal(self.member)[0])
        guest = _user(self.tenant_b, "hfguest")
        TenantMembership.objects.update_or_create(
            user=guest, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.ACTIVE})
        reset, invite = self._refusal(guest)
        self.assertIn("home organisation", reset)
        self.assertIn("home organisation", invite)

    def test_a_suspended_member_cant(self):
        TenantMembership.objects.update_or_create(
            user=self.member, tenant=self.tenant_a,
            defaults={"status": TenantMembership.Status.SUSPENDED})
        self.assertIn("suspended", self._refusal(self.member)[0])

    def test_a_new_reset_link_kills_the_older(self):
        from Tracker.services.core.sign_in import reset_link
        from Tracker.models import PasswordResetLink
        with mock.patch("allauth.account.forms.default_token_generator.make_token",
                        side_effect=["tok-old-1", "tok-new-2"]):
            reset_link(self.member, issuer=self.admin)
            reset_link(self.member, issuer=self.admin)
        from django.utils import timezone
        live = [l for l in PasswordResetLink.objects.filter(user=self.member)
                if l.used_at is None and l.expires_at > timezone.now()]
        self.assertEqual(len(live), 1)


# --- 2 (sibling). Identity and global on/off ---------------------------------------------------

class UserEditTests(TenantTestCase):

    def test_another_members_email_and_is_active_arent_this_tenants(self):
        member = _user(self.tenant_a, "hfedit")
        editor = _user(self.tenant_a, "hfeditor")
        self.grant_tenant_permissions(editor, self.tenant_a, ["view_user", "change_user", "full_tenant_access"])
        self.authenticate_as(editor, self.tenant_a)
        r = self.client.patch(f"/api/User/{member.id}/", {"email": "taken@evil.test"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        # Read-only on every User serializer: ignored, never written.
        self.client.patch(f"/api/User/{member.id}/", {"is_active": False}, format="json")
        member.refresh_from_db()
        self.assertEqual((member.email, member.is_active), ("hfedit@hf.test", True))


# --- 3. Second person ---------------------------------------------------------------------------

class SecondPersonTests(TenantTestCase):

    def _verify(self, actor, cosigner):
        from Tracker.services.core.second_person import verify_second_person
        return verify_second_person(tenant=self.tenant_a, actor=actor, email=cosigner.email,
                                    password="Pass-1234-long", permission="view_parts",
                                    throttle_prefix="hf-test", code_prefix="hf")

    def test_suspended_refused_member_homed_elsewhere_accepted(self):
        actor = _user(self.tenant_a, "hfactor")
        gone = _user(self.tenant_a, "hfgone")
        self.grant_tenant_permissions(gone, self.tenant_a, ["view_parts"])
        TenantMembership.objects.update_or_create(
            user=gone, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.SUSPENDED})
        self.assertIsNone(self._verify(actor, gone)[0])
        visitor = _user(self.tenant_b, "hfvisitor")
        TenantMembership.objects.update_or_create(
            user=visitor, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.ACTIVE})
        self.grant_tenant_permissions(visitor, self.tenant_a, ["view_parts"])
        self.assertEqual(self._verify(actor, visitor)[0], visitor)

    def test_two_members_with_one_email_is_refused_not_guessed(self):
        actor = _user(self.tenant_a, "hfactor2")
        one = _user(self.tenant_a, "hftwin1")
        get_user_model().objects.create_user(username="hftwin2", email=one.email.upper(),  # username = email: twins differ by case
                                             password="Pass-1234-long", tenant=self.tenant_a)
        authorizer, error = self._verify(actor, one)
        self.assertIsNone(authorizer)
        self.assertIn("more than one person", error[0])


# --- 4. Bulk users sheet -------------------------------------------------------------------------

class ReconcileTests(TenantTestCase):

    def _row(self, acting, **row):
        from Tracker.services.core.user_reconcile import reconcile_user_row
        with tenant_context(self.tenant_a.id):
            return reconcile_user_row(row=row, tenant=self.tenant_a, acting_user=acting, invite=False)

    def test_inactive_suspends_the_membership_not_the_account(self):
        admin = _user(self.tenant_a, "hfrecadmin")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        member = _user(self.tenant_a, "hfrec")
        out = self._row(admin, email=member.email, status="Inactive")
        self.assertEqual(out["outcome"], "updated", out)
        member.refresh_from_db()
        self.assertTrue(member.is_active)
        self.assertEqual(TenantMembership.objects.get(user=member, tenant=self.tenant_a).status,
                         TenantMembership.Status.SUSPENDED)

    def test_groups_need_the_group_permission_and_tenant_admin_a_tenant_admin(self):
        inviter = _user(self.tenant_a, "hfinviter")
        self.grant_tenant_permissions(inviter, self.tenant_a, ["add_user"])
        out = self._row(inviter, email="new1@hf.test", group="Tenant Admin")
        self.assertEqual(out["outcome"], "error", out)
        grantor = _user(self.tenant_a, "hfgrantor")
        self.grant_tenant_permissions(grantor, self.tenant_a, ["add_user", "change_tenantgroup"])
        out = self._row(grantor, email="new2@hf.test", group="Tenant Admin")
        self.assertIn("hold all its permissions", out.get("error", ""), out)


# --- 5 / 6 / 7. Invitation, sign-up, sign-in ------------------------------------------------------

class AccountPathTests(TenantTestCase):

    def test_an_invitation_doesnt_re_enable_a_disabled_account(self):
        from Tracker.services.core.sign_in import create_invitation
        from Tracker.services.core.user import deactivate_user
        admin = _user(self.tenant_a, "hfinvadmin")
        user = get_user_model().objects.create(tenant=self.tenant_a, email="dis@hf.test",
                                               username="dis@hf.test")
        user.set_unusable_password()
        user.save()
        inv = create_invitation(user, invited_by=admin)
        deactivate_user(user)   # switched off while the invitation was out
        r = self.client.post("/api/UserInvitations/accept/",
                             {"token": inv.token, "password": "New-Pass-9876"}, format="json")
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertNotEqual(r.status_code, 200, r.content)

    def test_registration_is_closed(self):
        r = self.client.post("/auth/registration/", {"username": "x", "email": "x@evil.test",
                                                     "password1": "Zx9!long-pass", "password2": "Zx9!long-pass"},
                             format="json")
        self.assertEqual(r.status_code, 403, r.content)

    def test_allauth_password_pages_go_to_the_spa_and_sso_stays(self):
        self.assertEqual(self.client.get("/accounts/login/")["Location"], "/login")
        self.assertEqual(self.client.get("/accounts/password/reset/")["Location"], "/login")
        self.assertEqual(self.client.get("/accounts/microsoft/login/").status_code, 200)


# === Part B: token auth and the membership rule (user OK 2026-12-28) ===========================

from rest_framework.authtoken.models import Token  # noqa: E402


class TokenTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.multi = _user(self.tenant_a, "hfmulti")
        add_user_to_tenant_group(self.multi, "Tenant Admin", tenant=self.tenant_a)
        TenantMembership.objects.update_or_create(
            user=self.multi, tenant=self.tenant_b, defaults={"status": TenantMembership.Status.ACTIVE})
        self.grant_tenant_permissions(self.multi, self.tenant_b, ["view_parts"])
        self.token = Token.objects.create(user=self.multi)

    def _client(self, tenant):
        from rest_framework.test import APIClient
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}", HTTP_X_TENANT_ID=str(tenant.id))
        return c

    def test_a_token_is_judged_in_the_request_tenant(self):
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        from Tracker.authentication import TenantMembershipTokenAuthentication
        raw = APIRequestFactory().get("/api/Parts/", HTTP_AUTHORIZATION=f"Token {self.token.key}")
        raw.tenant = self.tenant_b
        user, _ = TenantMembershipTokenAuthentication().authenticate(Request(raw))
        self.assertEqual(user._current_tenant, self.tenant_b)
        self.assertTrue(user.has_tenant_perm("view_parts"))
        self.assertFalse(user.has_tenant_perm("change_tenantgroup"))   # Tenant Admin only in A

    def test_a_token_is_read_only(self):
        r = self._client(self.tenant_a).post("/api/PartTypes/", {"name": "Via token"}, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        self.assertIn("API tokens can only read", str(r.content))
        self.assertEqual(self._client(self.tenant_a).get("/api/PartTypes/").status_code, 200)

    def test_the_token_reads_that_post_are_exactly_these(self):
        """Adding a POST a token may make is a deliberate, reviewed change (67b B2)."""
        from django.urls import get_resolver
        found = set()

        def walk(patterns):
            for p in patterns:
                if hasattr(p, "url_patterns"):
                    walk(p.url_patterns)
                    continue
                cls = getattr(getattr(p, "callback", None), "cls", None)
                for action in getattr(cls, "token_read_actions", ()) or ():
                    found.add(f"{cls.__name__}.{action}")
        walk(get_resolver().url_patterns)
        self.assertEqual(found, {
            "EmbeddingViewSet.embed_query", "AISearchViewSet.vector_search",
            "AISearchViewSet.hybrid_search", "AISearchViewSet.get_context_window",
            "QueryViewSet.execute_read_only"})

    def test_the_token_user_is_who_history_names(self):
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory
        from Tracker.authentication import TenantMembershipTokenAuthentication
        from Tracker.services.core.request_user import _user, current_user
        reset = _user.set(None)
        try:
            raw = APIRequestFactory().get("/api/Parts/", HTTP_AUTHORIZATION=f"Token {self.token.key}")
            raw.tenant = self.tenant_a
            TenantMembershipTokenAuthentication().authenticate(Request(raw))
            self.assertEqual(current_user(), self.multi)
        finally:
            _user.reset(reset)


class MembershipRuleTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.member = _user(self.tenant_a, "hfrule")
        TenantMembership.objects.update_or_create(
            user=self.member, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.SUSPENDED})

    def test_dedicated_mode_refuses_a_removed_member(self):
        from Tracker.middleware import TenantMiddleware, TenantResolutionError
        req = RequestFactory().get("/api/Parts/")
        req.user = self.member
        with override_settings(DEDICATED_MODE=True, DEFAULT_TENANT_SLUG=self.tenant_a.slug), \
                self.assertRaises(TenantResolutionError):
            TenantMiddleware(lambda r: None)._resolve_tenant(req)

    def test_suspended_at_home_lands_where_still_active(self):
        from Tracker.middleware import TenantMiddleware
        TenantMembership.objects.update_or_create(
            user=self.member, tenant=self.tenant_b, defaults={"status": TenantMembership.Status.ACTIVE})
        self.assertEqual(TenantMiddleware(lambda r: None)._fallback_tenant(self.member), self.tenant_b)

    def test_the_permission_layer_reads_the_membership(self):
        from Tracker.permissions import TenantAccessPermission
        self.assertFalse(TenantAccessPermission()._user_can_access_tenant(self.member, self.tenant_a))
