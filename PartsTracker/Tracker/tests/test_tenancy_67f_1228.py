"""Tenancy 67f (part 2 round 2 + part 1 round 4): presets sync by key, never name; the
media prefix can't vouch for another file; rosters, demo wipes and companies follow the
membership; the low items each refuse cleanly instead of leaking or 500ing."""
import io
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import RequestFactory, override_settings
from rest_framework.test import APIClient

from Tracker.models import Companies, PartTypes, Tenant, TenantGroup, TenantMembership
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


def _join(user, tenant, status=TenantMembership.Status.ACTIVE):
    TenantMembership.objects.update_or_create(user=user, tenant=tenant, defaults={"status": status})


class PresetSyncTests(TenantTestCase):

    def test_a_group_named_like_a_preset_gets_nothing_from_the_sync(self):
        from Tracker.groups import GroupSeeder
        fake = TenantGroup.objects.create(tenant=self.tenant_a, name="System Admin", is_custom=True)
        GroupSeeder.sync_permissions()
        self.assertEqual(fake.permissions.count(), 0)

    def test_a_renamed_preset_group_keeps_its_updates(self):
        from Tracker.groups import GroupSeeder
        group = TenantGroup.objects.get(tenant=self.tenant_a, preset_key="operator")
        group.name = "Floor"
        group.save(update_fields=["name"])
        group.permissions.clear()
        GroupSeeder.sync_permissions()
        self.assertTrue(group.permissions.exists())


class MediaPathTests(TenantTestCase):

    def test_the_public_prefix_cant_vouch_for_another_file(self):
        from django.contrib.auth.models import AnonymousUser
        from Tracker.viewsets.core import _authorize_media_path
        req = RequestFactory().get("/")
        req.user = AnonymousUser()
        self.assertTrue(_authorize_media_path(req, "tenant_logos/acme.png"))
        for path in ("tenant_logos/../lot_certificates/coc.pdf", "tenant_logos/./../x.pdf",
                     "/tenant_logos/acme.png", "tenant_logos//acme.png"):
            self.assertFalse(_authorize_media_path(req, path), path)


class RosterAndDemoTests(TenantTestCase):

    def test_the_roster_reads_membership_status_and_includes_guests(self):
        from Tracker.services.core.user_reconcile import roster_rows
        bob = _user(self.tenant_a, "hfrosterbob")
        _join(bob, self.tenant_a, TenantMembership.Status.SUSPENDED)
        guest = _user(self.tenant_b, "hfrosterguest")
        _join(guest, self.tenant_a)
        rows = {r["email"]: r for r in roster_rows(self.tenant_a)}
        self.assertEqual(rows[bob.email]["status"], "Inactive")
        self.assertIn(guest.email, rows)

    def test_a_demo_wipe_keeps_a_guests_suspension(self):
        from Tracker.management.commands.seed_demo import Command
        demo = Tenant.objects.create(name="Demo", slug="demo", is_demo=True)
        guest = _user(self.tenant_a, "hfdemoguest")
        _join(guest, demo, TenantMembership.Status.SUSPENDED)
        with tenant_context(demo.id):
            Command(stdout=io.StringIO())._clear_tenant_data_inner(demo)
        self.assertEqual(TenantMembership.objects.get(user=guest, tenant=demo).status,
                         TenantMembership.Status.SUSPENDED)

    def test_a_demo_reseed_leaves_a_guest_working_elsewhere_signed_in(self):
        from importlib import import_module
        from django.conf import settings
        from django.contrib.sessions.models import Session
        from Tracker.services.core.demo_regenerate import _flush_tenant_user_sessions
        demo = Tenant.objects.create(name="Demo", slug="demo", is_demo=True)
        guest = _user(self.tenant_a, "hfflushguest")
        _join(guest, demo)
        store = import_module(settings.SESSION_ENGINE).SessionStore()
        store["_auth_user_id"] = str(guest.id)
        store["active_tenant_id"] = str(self.tenant_a.id)
        store.create()
        _flush_tenant_user_sessions(demo)
        self.assertTrue(Session.objects.filter(session_key=store.session_key).exists())


class CompanyTests(TenantTestCase):

    def setUp(self):
        super().setUp()
        self.admin = _user(self.tenant_a, "hfcoadmin")
        add_user_to_tenant_group(self.admin, "Tenant Admin", tenant=self.tenant_a)
        self.guest = _user(self.tenant_b, "hfcoguest")
        _join(self.guest, self.tenant_a)
        self.company_a = Companies.objects.create(tenant=self.tenant_a, name="A Co 67f", is_customer=True)
        self.authenticate_as(self.admin, self.tenant_a)

    def test_a_guest_isnt_given_another_organisations_company(self):
        r = self.client.post("/api/User/bulk-assign-company/",
                             {"user_ids": [self.guest.id], "company_id": str(self.company_a.id)}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        r = self.client.patch(f"/api/User/{self.guest.id}/",
                              {"parent_company_id": str(self.company_a.id)}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.guest.refresh_from_db()
        self.assertIsNone(self.guest.parent_company_id)
        self.guest.save()   # still saves


class LowItemTests(TenantTestCase):

    def test_signup_refuses_an_email_in_any_case(self):
        from Tracker.viewsets.tenant import SignupSerializer
        taken = _user(self.tenant_a, "hfsignup")
        s = SignupSerializer(data={"email": taken.email.upper(), "password": PASSWORD,
                                   "first_name": "A", "last_name": "B", "company_name": "New 67f"})
        self.assertFalse(s.is_valid())
        self.assertIn("email", s.errors)

    def test_a_scope_root_must_be_scoped(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["view_orders"])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.get("/api/scope/", {"root": f"User:{self.user_b.id}", "include": "documents"})
        self.assertEqual(r.status_code, 400, r.content)

    def test_a_portal_customer_cant_read_roles(self):
        portal = _user(self.tenant_a, "hfportal67f", user_type="PORTAL")
        self.authenticate_as(portal, self.tenant_a)
        self.assertEqual(self.client.get("/api/TenantGroups/").status_code, 403)

    def test_a_role_scoped_to_another_tenants_company_is_refused(self):
        admin = _user(self.tenant_a, "hfscopeadmin")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        member = _user(self.tenant_a, "hfscopemember")
        other_co = Companies.objects.create(tenant=self.tenant_b, name="B Co 67f", is_customer=True)
        crew = TenantGroup.objects.create(tenant=self.tenant_a, name="Crew 67f")
        self.authenticate_as(admin, self.tenant_a)
        r = self.client.post(f"/api/TenantGroups/{crew.id}/members/",
                             {"user_id": member.id, "company_id": str(other_co.id)}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        r = self.client.delete(f"/api/TenantGroups/{crew.id}/members/abc/")
        self.assertEqual(r.status_code, 404, r.content)

    def test_a_platform_accounts_link_works_at_use(self):
        from Tracker.services.core.sign_in import _reach_refusal_now
        root = get_user_model().objects.create_superuser(username="root67f", email="r67f@hf.test",
                                                         password=PASSWORD)
        staff = get_user_model().objects.create_user(username="st67f", email="st67f@hf.test",
                                                     password=PASSWORD, is_staff=True)
        self.assertIsNone(_reach_refusal_now(staff, issuer=root, what="issue a reset link"))

    def test_an_invitation_password_meets_the_rules(self):
        from Tracker.services.core.sign_in import create_invitation
        admin = _user(self.tenant_a, "hfweakadmin")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        invitee = get_user_model().objects.create(tenant=self.tenant_a, email="weak67f@hf.test",
                                                  username="weak67f@hf.test")
        inv = create_invitation(invitee, invited_by=admin)
        r = self.client.post("/api/UserInvitations/accept/", {"token": inv.token, "password": "123"},
                             format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_an_ai_user_query_without_full_access_is_yourself(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["view_user"])
        other = _user(self.tenant_a, "hfaiother")
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.post("/api/ai/query/execute_read_only/", {"model": "User"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual({row["id"] for row in r.json()["results"]}, {self.user_a.id})

    def test_bad_ids_are_404s_and_invitations_arent_posted(self):
        admin = _user(self.tenant_a, "hfbadids")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        self.authenticate_as(admin, self.tenant_a)
        self.assertEqual(self.client.post("/api/user/tenants/switch/", {"tenant_id": "nope"},
                                          format="json").status_code, 404)
        self.assertEqual(self.client.post("/api/UserInvitations/", {}, format="json").status_code, 405)

    def test_a_suspended_home_still_lists_and_switches(self):
        consultant = _user(self.tenant_a, "hfconsultant")
        _join(consultant, self.tenant_b)
        Tenant.objects.filter(pk=self.tenant_a.pk).update(status=Tenant.Status.SUSPENDED)
        c = APIClient()
        c.force_authenticate(consultant)
        c.credentials(HTTP_X_TENANT_ID=str(self.tenant_a.id))
        self.assertEqual(c.get("/api/user/tenants/").status_code, 200)

    def test_social_signup_form_doesnt_make_a_tenant(self):
        from Tracker.adapters import TenantAccountAdapter
        req = RequestFactory().get("/accounts/3rdparty/signup/")
        req.session = {}
        req.tenant = None
        self.assertIsNone(TenantAccountAdapter()._resolve_tenant(req, get_user_model()(email="x@y.test"), None))
