"""Tenancy part 2 (67e): a demo reset touches only the demo — its audit entries, never
another tenant's — through one path, and makes no superuser; the audit trail follows
the record's tenant; links, task results, media and group grants follow the same rules
as the rest of user management."""
import io
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import CommandError
from django.test import RequestFactory

from Tracker.models import PartTypes, Tenant, TenantGroup, TenantMembership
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


class DemoPathTests(TenantTestCase):

    def test_a_demo_wipe_keeps_other_tenants_audit_entries(self):
        from auditlog.models import LogEntry
        from Tracker.management.commands.seed_demo import Command
        demo = Tenant.objects.create(name="Demo", slug="demo", is_demo=True)
        with tenant_context(demo.id):
            gone = PartTypes.objects.create(tenant=demo, name="Demo pump")
        with tenant_context(self.tenant_b.id):
            kept = PartTypes.objects.create(tenant=self.tenant_b, name="B pump")
        self.assertTrue(LogEntry.objects.filter(object_pk=str(kept.pk)).exists())
        with tenant_context(demo.id):
            Command(stdout=io.StringIO())._clear_tenant_data_inner(demo)
        self.assertTrue(LogEntry.objects.filter(object_pk=str(kept.pk)).exists())
        self.assertFalse(LogEntry.objects.filter(object_pk=str(gone.pk)).exists())

    def test_the_global_clear_refuses_a_database_with_other_organisations(self):
        from Tracker.management.commands.populate_test_data import Command
        with self.assertRaises(CommandError):
            Command(stdout=io.StringIO()).clear_data(own_slugs={"demo"})

    def test_the_platform_admin_needs_its_password_from_the_environment(self):
        from Tracker.management.platform_admin import ensure_platform_admin
        with mock.patch.dict("os.environ", {"PLATFORM_ADMIN_PASSWORD": "admin"}), \
                self.assertRaises(CommandError):
            ensure_platform_admin(io.StringIO())


class AuditTenantTests(TenantTestCase):

    def test_an_entry_belongs_to_the_records_tenant_not_the_actors_home(self):
        from auditlog.context import set_actor
        from auditlog.models import LogEntry
        from Tracker.services.core.audit_visibility import tenant_entries_q
        visitor = _user(self.tenant_b, "hfauditvisitor")   # homed in B, working in A
        with tenant_context(self.tenant_a.id), set_actor(visitor):
            part = PartTypes.objects.create(tenant=self.tenant_a, name="A pump")
        entry = LogEntry.objects.filter(object_pk=str(part.pk)).first()
        self.assertEqual(entry.additional_data["tenant_id"], str(self.tenant_a.id))
        self.assertTrue(LogEntry.objects.filter(tenant_entries_q(self.tenant_a), pk=entry.pk).exists())
        self.assertFalse(LogEntry.objects.filter(tenant_entries_q(self.tenant_b), pk=entry.pk).exists())

    def test_a_row_with_no_tenant_column_takes_its_parents(self):
        """A role in B granted while A's context is set belongs to B (its group), not A."""
        from auditlog.models import LogEntry
        from Tracker.models import UserRole
        member = _user(self.tenant_a, "hfrolestamp")
        group_b = TenantGroup.objects.create(tenant=self.tenant_b, name="B stamp 67e")
        with tenant_context(self.tenant_a.id):
            role = UserRole.objects.create(user=member, group=group_b)
        entry = LogEntry.objects.filter(object_pk=str(role.pk)).first()
        self.assertEqual(entry.additional_data["tenant_id"], str(self.tenant_b.id))

    def test_a_tenant_row_is_its_own_whatever_the_context(self):
        from auditlog.models import LogEntry
        with tenant_context(self.tenant_a.id):   # e.g. an anonymous signup's unchecked header
            new = Tenant.objects.create(name="Signup 67e", slug="signup-67e")
        entry = LogEntry.objects.filter(object_pk=str(new.pk), content_type__model="tenant").first()
        self.assertEqual(entry.additional_data["tenant_id"], str(new.id))

    def test_bulk_written_entries_are_stamped(self):
        from auditlog.models import LogEntry
        from django.contrib.contenttypes.models import ContentType
        from Tracker.services.core.audit_visibility import stamp_entries
        with tenant_context(self.tenant_b.id):
            part = PartTypes.objects.create(tenant=self.tenant_b, name="Bulk 67e")
        entry = LogEntry(content_type=ContentType.objects.get_for_model(PartTypes),
                         object_pk=str(part.pk), object_repr="x", action=LogEntry.Action.UPDATE)
        with tenant_context(self.tenant_a.id):
            stamp_entries([entry])
        self.assertEqual(entry.additional_data["tenant_id"], str(self.tenant_b.id))


class InvitationUrlTests(TenantTestCase):

    def test_the_link_shows_only_where_it_could_be_sent(self):
        from Tracker.serializers.core import UserInvitationSerializer
        from Tracker.services.core.sign_in import create_invitation
        admin = _user(self.tenant_a, "hfurladmin")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        guest = get_user_model().objects.create(tenant=self.tenant_b, email="gu67e@hf.test",
                                                username="gu67e@hf.test")
        TenantMembership.objects.update_or_create(
            user=guest, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.ACTIVE})
        home = get_user_model().objects.create(tenant=self.tenant_a, email="ho67e@hf.test",
                                               username="ho67e@hf.test")
        req = RequestFactory().get("/")
        req.user, req.tenant = admin, self.tenant_a
        admin._current_tenant = self.tenant_a
        ctx = {"request": req}
        self.assertIsNone(UserInvitationSerializer(
            create_invitation(guest, invited_by=admin), context=ctx).data["invitation_url"])
        self.assertIsNotNone(UserInvitationSerializer(
            create_invitation(home, invited_by=admin), context=ctx).data["invitation_url"])
        # A platform account's link, issued by a superuser, isn't the tenant admin's to take.
        staff = get_user_model().objects.create(tenant=self.tenant_a, email="st67e@hf.test",
                                                username="st67e@hf.test", is_staff=True)
        root = get_user_model().objects.create_superuser(username="root67e", email="r67e@hf.test",
                                                         password=PASSWORD)
        self.assertIsNone(UserInvitationSerializer(
            create_invitation(staff, invited_by=root), context=ctx).data["invitation_url"])


class TaskStatusTests(TenantTestCase):

    def test_only_the_starter_reads_a_task(self):
        from Tracker.services.core.task_owner import is_task_owner, record_task_owner
        record_task_owner("t-67e", tenant=self.tenant_a, user=self.user_a)
        self.assertTrue(is_task_owner("t-67e", tenant=self.tenant_a, user=self.user_a))
        self.assertFalse(is_task_owner("t-67e", tenant=self.tenant_b, user=self.user_a))
        self.assertFalse(is_task_owner("t-67e", tenant=self.tenant_a, user=self.user_b))
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["view_user", "add_user"])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.get("/api/User/bulk-reconcile-status/someone-elses/")
        self.assertEqual(r.status_code, 404, r.content)


class ScopeRootTests(TenantTestCase):

    def test_a_uuid_root_parses(self):
        from Tracker.viewsets.core import ScopeView
        with tenant_context(self.tenant_a.id):
            part = PartTypes.objects.create(tenant=self.tenant_a, name="Scope pump")
        model, pk = ScopeView()._parse_root(f"PartTypes:{part.pk}")
        self.assertEqual((model, pk), (PartTypes, part.pk))
        with self.assertRaises(ValueError):
            ScopeView()._parse_root("PartTypes:not-a-uuid")


class MediaTests(TenantTestCase):

    def test_a_suspended_member_keeps_no_files(self):
        from Tracker.models import Documents
        from Tracker.viewsets.core import _authorize_media_path
        member = _user(self.tenant_a, "hfmedia")
        self.grant_tenant_permissions(member, self.tenant_a, ["view_documents", "full_tenant_access"])
        with tenant_context(self.tenant_a.id):
            doc = Documents.objects.create(tenant=self.tenant_a, file_name="cert.pdf",
                                           classification="INTERNAL",
                                           file=SimpleUploadedFile("cert.pdf", b"%PDF-1.4 x"))
        req = RequestFactory().get("/")
        req.user = member
        self.assertTrue(_authorize_media_path(req, doc.file.name))
        TenantMembership.objects.filter(user=member, tenant=self.tenant_a).update(
            status=TenantMembership.Status.SUSPENDED)
        self.assertFalse(_authorize_media_path(req, doc.file.name))


class LogoTests(TenantTestCase):

    def test_an_svg_logo_is_refused(self):
        admin = _user(self.tenant_a, "hflogo")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        self.authenticate_as(admin, self.tenant_a)
        svg = SimpleUploadedFile("logo.svg", b"<svg onload='alert(1)'/>", content_type="image/svg+xml")
        r = self.client.post("/api/tenant/logo/", {"logo": svg}, format="multipart")
        self.assertEqual(r.status_code, 400, r.content)


class RosterAndManagerTests(TenantTestCase):

    def test_an_unchanged_group_cell_needs_no_group_rights(self):
        from Tracker.services.core.user_reconcile import reconcile_user_row
        manager = _user(self.tenant_a, "hfrostermgr")
        self.grant_tenant_permissions(manager, self.tenant_a, ["add_user", "change_user"])
        worker = _user(self.tenant_a, "hfrosterworker")
        crew = TenantGroup.objects.create(tenant=self.tenant_a, name="Crew 67e")
        add_user_to_tenant_group(worker, crew, tenant=self.tenant_a)
        with tenant_context(self.tenant_a.id):
            out = reconcile_user_row(row={"email": worker.email, "group": "Crew 67e"},
                                     tenant=self.tenant_a, acting_user=manager, invite=False)
        self.assertNotEqual(out["outcome"], "error", out)

    def test_a_switched_off_account_isnt_a_user_manager(self):
        from Tracker.services.core.tenant_membership import user_managers
        boss = _user(self.tenant_a, "hfoffboss")
        add_user_to_tenant_group(boss, "Tenant Admin", tenant=self.tenant_a)
        self.assertIn(boss.id, user_managers(self.tenant_a))
        get_user_model().objects.filter(pk=boss.pk).update(is_active=False)
        self.assertNotIn(boss.id, user_managers(self.tenant_a))


class OneAccountPerEmailTests(TenantTestCase):

    def test_creating_a_user_with_a_taken_email_is_refused(self):
        admin = _user(self.tenant_a, "hfemailadmin")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        elsewhere = _user(self.tenant_b, "hfemailtaken")
        self.authenticate_as(admin, self.tenant_a)
        for url in ("/api/User/", "/api/Customers/"):
            r = self.client.post(url, {"username": f"dup-{url[5:9]}", "email": elsewhere.email.upper()},
                                 format="json")
            self.assertEqual(r.status_code, 400, (url, r.content))
            self.assertIn("email", r.json())


class AuthUserTenantTests(TenantTestCase):

    def test_auth_user_reads_the_working_organisations_roles(self):
        visitor = _user(self.tenant_a, "hfauthvisitor")
        TenantMembership.objects.update_or_create(
            user=visitor, tenant=self.tenant_b, defaults={"status": TenantMembership.Status.ACTIVE})
        role_a = TenantGroup.objects.create(tenant=self.tenant_a, name="A role 67e")
        role_b = TenantGroup.objects.create(tenant=self.tenant_b, name="B role 67e")
        add_user_to_tenant_group(visitor, role_a, tenant=self.tenant_a)
        add_user_to_tenant_group(visitor, role_b, tenant=self.tenant_b)
        self.authenticate_as(visitor, self.tenant_b)
        r = self.client.get("/auth/user/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([g["name"] for g in r.json()["groups"]], ["B role 67e"])


class UserDeleteTests(TenantTestCase):

    def test_deleting_a_customer_suspends_never_deletes(self):
        admin = _user(self.tenant_a, "hfdeladmin")
        add_user_to_tenant_group(admin, "Tenant Admin", tenant=self.tenant_a)
        guest = _user(self.tenant_b, "hfdelguest")
        TenantMembership.objects.update_or_create(
            user=guest, tenant=self.tenant_a, defaults={"status": TenantMembership.Status.ACTIVE})
        self.authenticate_as(admin, self.tenant_a)
        r = self.client.delete(f"/api/Customers/{guest.id}/")
        self.assertIn(r.status_code, (200, 204), r.content)
        self.assertTrue(get_user_model().objects.filter(pk=guest.pk).exists())
        self.assertEqual(TenantMembership.objects.get(user=guest, tenant=self.tenant_a).status,
                         TenantMembership.Status.SUSPENDED)
        self.assertEqual(TenantMembership.objects.get(user=guest, tenant=self.tenant_b).status,
                         TenantMembership.Status.ACTIVE)

    def test_every_writable_user_viewset_suspends_on_delete(self):
        from PartsTrackerApp.urls import router
        from Tracker.viewsets.core import SuspendOnDestroyMixin
        User = get_user_model()
        wrong = []
        for prefix, viewset, _ in router.registry:
            qs = getattr(viewset, "queryset", None)
            if qs is None or qs.model is not User or not hasattr(viewset, "destroy"):
                continue
            if viewset.perform_destroy is not SuspendOnDestroyMixin.perform_destroy:
                wrong.append(prefix)
        self.assertFalse(wrong, f"DELETE hard-deletes the account on: {wrong}")


class IssuerAtUseTests(TenantTestCase):
    """A link works only while its issuer still manages users there: switched on, an
    ACTIVE member, holding add_user — a removed admin keeps their roles."""

    def setUp(self):
        super().setUp()
        self.bob = _user(self.tenant_a, "hfbob")
        add_user_to_tenant_group(self.bob, "Tenant Admin", tenant=self.tenant_a)
        self.member = _user(self.tenant_a, "hfbobtarget")

    def _link(self):
        from Tracker.services.core.sign_in import reset_link
        with mock.patch("allauth.account.forms.default_token_generator.make_token",
                        return_value="tok-67e-bob"):
            reset_link(self.member, issuer=self.bob)

    def test_a_removed_issuers_link_stops_working(self):
        from Tracker.services.core.sign_in import ISSUER_GONE, reset_refusal
        self._link()
        self.assertIsNone(reset_refusal("tok-67e-bob"))
        TenantMembership.objects.filter(user=self.bob, tenant=self.tenant_a).update(
            status=TenantMembership.Status.SUSPENDED)
        self.assertEqual(reset_refusal("tok-67e-bob"), ISSUER_GONE)

    def test_a_switched_off_issuers_link_stops_working(self):
        from Tracker.services.core.sign_in import ISSUER_GONE, reset_refusal
        self._link()
        get_user_model().objects.filter(pk=self.bob.pk).update(is_active=False)
        self.assertEqual(reset_refusal("tok-67e-bob"), ISSUER_GONE)

    def test_an_invitation_from_a_removed_issuer_isnt_accepted(self):
        from Tracker.services.core.sign_in import create_invitation
        invitee = get_user_model().objects.create(tenant=self.tenant_a, email="bi67e@hf.test",
                                                  username="bi67e@hf.test")
        inv = create_invitation(invitee, invited_by=self.bob)
        TenantMembership.objects.filter(user=self.bob, tenant=self.tenant_a).update(
            status=TenantMembership.Status.SUSPENDED)
        r = self.client.post("/api/UserInvitations/accept/",
                             {"token": inv.token, "password": "New-Pass-9876"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)


class GroupGrantTests(TenantTestCase):

    def test_every_permission_changing_path_reads_the_grant_rule(self):
        import inspect
        from Tracker.viewsets.tenant import TenantGroupViewSet
        for name in ("permissions", "from_preset", "clone"):
            self.assertIn("permission_grant_refusal",
                          inspect.getsource(getattr(TenantGroupViewSet, name)), name)
        self.assertIn("lockout_refusal", inspect.getsource(TenantGroupViewSet.permissions))

    def setUp(self):
        super().setUp()
        self.clerk = _user(self.tenant_a, "hfgroupclerk")
        self.grant_tenant_permissions(self.clerk, self.tenant_a,
                                      ["view_tenantgroup", "change_tenantgroup", "add_tenantgroup"])
        self.authenticate_as(self.clerk, self.tenant_a)
        self.group = TenantGroup.objects.create(tenant=self.tenant_a, name="Clerks 67e")

    def test_only_permissions_you_hold_are_granted(self):
        r = self.client.post(f"/api/TenantGroups/{self.group.id}/permissions/",
                             {"permissions": ["add_user"]}, format="json")
        self.assertEqual(r.status_code, 403, r.content)
        r = self.client.post(f"/api/TenantGroups/{self.group.id}/permissions/",
                             {"permissions": ["view_tenantgroup"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_a_taken_name_is_a_400(self):
        r = self.client.post("/api/TenantGroups/", {"name": "clerks 67E"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_the_platform_preset_isnt_a_tenant_preset(self):
        r = self.client.post("/api/TenantGroups/from-preset/", {"preset": "system_admin"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_the_last_user_managers_permissions_stay(self):
        from Tracker.models import UserRole
        from Tracker.services.core.tenant_membership import LOCKOUT
        boss = _user(self.tenant_a, "hfgroupboss")
        add_user_to_tenant_group(boss, "Tenant Admin", tenant=self.tenant_a)
        admin_group = TenantGroup.objects.get(tenant=self.tenant_a, name="Tenant Admin")
        UserRole.objects.filter(group__tenant=self.tenant_a).exclude(user=boss).filter(
            group__permissions__codename__in=["add_user", "change_tenantgroup"]).delete()
        self.authenticate_as(boss, self.tenant_a)
        r = self.client.delete(f"/api/TenantGroups/{admin_group.id}/permissions/",
                               {"permissions": ["add_user"]}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn(LOCKOUT, r.content.decode())
