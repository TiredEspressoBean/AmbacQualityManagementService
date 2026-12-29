"""Batch 73 — background jobs round 1: no re-embed loop; CAPA reminders carry their
tiers, follow the assignee and stop for deleted CAPAs; overdue task emails only for
open work; a failed send doesn't stop a sweep; deleted approvals don't expire again;
progress outside the transaction; the invitation names the organisation; raising a
CAPA's severity requests plan approval; a bad row doesn't stop a sweep."""
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, override_settings

from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class ReminderTierTests(SimpleTestCase):

    def test_the_cadence_by_days_to_due(self):
        from Tracker.tasks import capa_reminder_interval
        self.assertEqual([capa_reminder_interval(d) for d in (40, 20, 10, 0, -3)], [28, 7, 3, 1, 1])


class CapaReminderTests(TenantTestCase):

    def _capa(self, owner, due):
        from Tracker.models import CAPA
        return CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MINOR",
                                   problem_statement="due", status="OPEN", due_date=due, assigned_to=owner)

    def test_one_reminder_per_assignee_with_its_tiers_and_reassignment_moves_it(self):
        from Tracker.models import NotificationTask
        from Tracker.notifications.handlers import validate_capa_send
        from Tracker.tasks import CAPA_REMINDER_TIERS, check_capa_reminders
        a = get_user_model().objects.create_user(username="a73@x.test", email="a73@x.test", tenant=self.tenant_a)
        b = get_user_model().objects.create_user(username="b73@x.test", email="b73@x.test", tenant=self.tenant_a)
        with tenant_context(self.tenant_a.id):
            capa = self._capa(a, date.today() + timedelta(days=20))
        check_capa_reminders()
        check_capa_reminders()
        rows = NotificationTask.objects.filter(notification_type="CAPA_REMINDER", related_object_id=str(capa.id))
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().escalation_tiers, CAPA_REMINDER_TIERS)
        with tenant_context(self.tenant_a.id):
            capa.assigned_to = b
            capa.save()
            old = rows.get()
            self.assertFalse(validate_capa_send(old))
        check_capa_reminders()
        self.assertTrue(rows.filter(recipient=b, status="PENDING").exists())


class SweepSendTests(SimpleTestCase):

    @override_settings(EMAIL_ENABLED=True)
    def test_a_failed_send_is_logged_and_the_sweep_goes_on(self):
        from Tracker.tasks import _sweep_send
        user = SimpleNamespace(email="x@y.test")
        with mock.patch("django.core.mail.send_mail", side_effect=OSError("smtp down")), \
                mock.patch("Tracker.services.core.notifications.audience.working_members",
                           return_value=[user]):
            self.assertFalse(_sweep_send("s", "m", user, None))

    def test_a_bad_row_is_skipped(self):
        from Tracker.tasks import _row_safe
        self.assertFalse(_row_safe("sweep", 1, lambda: 1 / 0))
        self.assertTrue(_row_safe("sweep", 2, lambda: True))


class ProgressTests(SimpleTestCase):

    def test_progress_is_readable_while_the_backend_still_says_pending(self):
        from Tracker.services.core.task_progress import job_status, report_progress
        task = SimpleNamespace(request=SimpleNamespace(id="t73"), update_state=mock.Mock())
        report_progress(task, {"current": 3, "total": 10})
        state, progress = job_status("t73", SimpleNamespace(status="PENDING", info=None))
        self.assertEqual((state, progress), ("PROGRESS", {"current": 3, "total": 10}))


class EmbedLoopTests(TenantTestCase):

    @override_settings(AI_EMBED_ENABLED=True)
    def test_only_a_change_to_what_is_embedded_queues_an_embed(self):
        from Tracker.models import Documents
        with tenant_context(self.tenant_a.id), mock.patch.object(Documents, "embed_async") as embed, \
                self.captureOnCommitCallbacks(execute=True):
            doc = Documents.objects.create(tenant=self.tenant_a, file_name="WI-73.pdf", ai_readable=True)
        self.assertEqual(embed.call_count, 1)
        with tenant_context(self.tenant_a.id), mock.patch.object(Documents, "embed_async") as embed, \
                self.captureOnCommitCallbacks(execute=True):
            doc.ai_readable = True
            doc.save(update_fields=["ai_readable"])     # what the embed itself saved
            doc.file_name = "WI-73 renamed.pdf"
            doc.save()
        self.assertEqual(embed.call_count, 0)


class CapaSeverityTests(TenantTestCase):

    def test_raising_into_major_requests_plan_approval_and_approved_keeps_it(self):
        from Tracker.models import CAPA
        with tenant_context(self.tenant_a.id), \
                mock.patch("Tracker.services.qms.capa.auto_request_capa_approval") as ask:
            capa = CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MINOR",
                                       problem_statement="x", initiated_by=self.user_a)
            ask.assert_not_called()
            capa.severity = "MAJOR"
            capa.save()
            self.assertEqual(ask.call_count, 1)
            CAPA.objects.filter(pk=capa.pk).update(approval_required=True, approval_status="APPROVED")
            capa.refresh_from_db()
            capa.severity = "CRITICAL"
            capa.save()
            self.assertEqual(ask.call_count, 1)    # Major -> Critical keeps its approval


class InvitationNameTests(TenantTestCase):

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_the_invitation_names_the_organisation(self):
        from django.core import mail
        from django.utils import timezone
        from Tracker.models import UserInvitation
        from Tracker.tasks import send_invitation_email_task
        invitee = get_user_model().objects.create_user(username="i73@x.test", email="i73@x.test",
                                                       tenant=self.tenant_a)
        inv = UserInvitation.objects.create(user=invitee, invited_by=self.user_a, token="tok73",
                                            expires_at=timezone.now() + timedelta(days=3))
        send_invitation_email_task.run(inv.id)
        self.assertIn(self.tenant_a.name, mail.outbox[-1].subject)
        self.assertNotIn("AMBAC", mail.outbox[-1].subject + mail.outbox[-1].body)
