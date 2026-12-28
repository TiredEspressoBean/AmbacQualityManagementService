"""Batch 70 fix-up: the settings PATCH writes only the keys an admin may edit, each in the
shape its reader needs; group seeding survives a bad marker and one bad tenant."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.utils import timezone

from Tracker.models import Tenant, TenantGroup, UserInvitation
from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class RoundFourTests(TenantTestCase):

    def test_a_dead_pending_invitation_isnt_handed_back(self):
        from Tracker.services.core.sign_in import live_pending_invitation
        invitee = get_user_model().objects.create_user(
            username="dead70b@hf.test", email="dead70b@hf.test", tenant=self.tenant_a, is_active=False)
        invitee.set_unusable_password()
        invitee.save()
        UserInvitation.objects.create(user=invitee, invited_by=None, token="t70b-dead",
                                      expires_at=timezone.now() + timedelta(days=3))
        self.assertIsNone(live_pending_invitation(invitee))   # switched off: the link can't work

    def test_approval_stages_refuse_ids_that_arent_ids(self):
        from rest_framework import serializers as drf
        from Tracker.serializers.core import ApprovalTemplateSerializer
        ser = ApprovalTemplateSerializer(context={"request": mock.Mock(tenant=self.tenant_a, user=self.user_a)})
        for stage in ({"users": ["abc"]}, {"groups": ["not-a-uuid"]}, "x"):
            with self.assertRaises(drf.ValidationError):
                ser.validate_approval_stages([stage])

    def test_a_number_written_in_other_digits_isnt_an_id(self):
        from Tracker.utils.ids import whole_number
        self.assertEqual((whole_number("12"), whole_number("²"), whole_number("1a"), whole_number(None)),
                         (12, None, None, None))

    def test_the_username_is_always_the_email(self):
        user = get_user_model().objects.create_user(username="squat", email="own70b@hf.test", tenant=self.tenant_a)
        self.assertEqual(user.username, "own70b@hf.test")
        user.email = "moved70b@hf.test"
        user.save(update_fields=["email"])
        user.refresh_from_db()
        self.assertEqual(user.username, "moved70b@hf.test")
        self.authenticate_as(user, self.tenant_a)
        self.client.patch("/auth/user/", {"username": "someone@else.test"}, format="json")
        user.refresh_from_db()
        self.assertEqual(user.username, "moved70b@hf.test")

    def test_the_demo_restore_brings_back_a_deleted_built_in(self):
        from Tracker.groups import GroupSeeder
        with tenant_context(self.tenant_a.id):
            GroupSeeder.seed_for_tenant(self.tenant_a)
            TenantGroup.objects.filter(tenant=self.tenant_a, preset_key="tenant_admin").delete()
            GroupSeeder.seed_for_tenant(self.tenant_a)
            self.assertFalse(TenantGroup.objects.filter(tenant=self.tenant_a, preset_key="tenant_admin").exists())
            GroupSeeder.seed_for_tenant(self.tenant_a, restore=True)
            self.assertTrue(TenantGroup.objects.filter(tenant=self.tenant_a, preset_key="tenant_admin").exists())

    def test_old_audit_entries_lose_their_credential_fields(self):
        import importlib
        from auditlog.models import LogEntry
        from django.contrib.contenttypes.models import ContentType
        from django.db import connection
        entry = LogEntry.objects.create(
            content_type=ContentType.objects.get_for_model(get_user_model()), object_pk="1",
            object_repr="u", action=1, changes={"password": ["old-hash", "new-hash"], "first_name": ["a", "b"]})
        migration = importlib.import_module("Tracker.migrations.0392_strip_credential_fields_from_audit")
        migration.strip(None, mock.Mock(connection=connection))
        entry.refresh_from_db()
        changes = entry.changes if isinstance(entry.changes, dict) else __import__("json").loads(entry.changes)
        self.assertEqual(changes, {"first_name": ["a", "b"]})


class TenantSettingsKeysTests(TenantTestCase):

    def test_system_keys_arent_written_and_bad_shapes_are_refused(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["change_tenantgroup"])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.patch("/api/tenant/settings/", {"settings": {
            "seeded_presets": 5, "limits": {"max_users": 9999}, "sign_in_notice": "Hello"}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.tenant_a.refresh_from_db()
        self.assertNotEqual(self.tenant_a.settings.get("seeded_presets"), 5)
        self.assertNotIn("limits", self.tenant_a.settings)
        self.assertEqual(self.tenant_a.settings["sign_in_notice"], "Hello")
        for bad in ({"sign_in_notice": 5}, {"over_receipt_tolerance_pct": "nan"},
                    {"cycle_count": "x"}, {"branding": [1]}):
            r = self.client.patch("/api/tenant/settings/", {"settings": bad}, format="json")
            self.assertEqual(r.status_code, 400, (bad, r.content))

    def test_a_bad_marker_never_stops_group_seeding(self):
        from Tracker.groups import GroupSeeder
        Tenant.objects.filter(pk=self.tenant_a.pk).update(settings={"seeded_presets": [[1]]})
        with mock.patch.object(GroupSeeder, "seed_for_tenant", wraps=GroupSeeder.seed_for_tenant):
            result = GroupSeeder.backfill_all_tenants()
        self.assertEqual(result["failed"], 0)
        self.tenant_a.refresh_from_db()
        self.assertTrue(all(isinstance(k, str) for k in self.tenant_a.settings["seeded_presets"]))

    def test_one_tenants_failure_doesnt_stop_the_rest(self):
        from Tracker.groups import GroupSeeder
        real = GroupSeeder.seed_for_tenant.__func__

        def flaky(cls, tenant):
            if tenant.pk == self.tenant_a.pk:
                raise RuntimeError("bad row")
            return real(cls, tenant)
        with mock.patch.object(GroupSeeder, "seed_for_tenant", classmethod(flaky)):
            result = GroupSeeder.backfill_all_tenants()
        self.assertEqual(result["failed"], 1)
        self.assertGreaterEqual(result["tenants"], 1)
