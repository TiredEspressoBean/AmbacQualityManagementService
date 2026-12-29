"""Batch 73 fix-up: a CAPA can't be created approved; a queued invitation sends from a
worker (no tenant context); reminders follow the live due date, read plant days and
hear every tier."""
from datetime import date, datetime, timedelta, timezone as dt_tz
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from Tracker.tests.base import TenantTestCase
from Tracker.utils.tenant_context import tenant_context


class CapaCreatedApprovedTests(TenantTestCase):

    def test_an_api_create_cant_set_approval(self):
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ["add_capa", "view_capa"])
        self.authenticate_as(self.user_a, self.tenant_a)
        r = self.client.post("/api/CAPAs/", {"capa_type": "CORRECTIVE", "severity": "MAJOR",
                                             "problem_statement": "x", "approval_status": "APPROVED"},
                             format="json")
        self.assertIn(r.status_code, (400, 403, 409), r.content)

    def test_any_create_starts_unapproved_and_asks(self):
        from Tracker.models import CAPA
        with tenant_context(self.tenant_a.id), \
                mock.patch("Tracker.services.qms.capa.auto_request_capa_approval") as ask:
            capa = CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MAJOR",
                                       problem_statement="x", approval_status="APPROVED")
        capa.refresh_from_db()
        self.assertEqual(capa.approval_status, "NOT_REQUIRED")
        self.assertEqual(ask.call_count, 1)


class InvitationFromAWorkerTests(TenantTestCase):

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_a_queued_invitation_sends_with_no_tenant_context(self):
        from django.core import mail
        from Tracker.models import UserInvitation
        from Tracker.tasks import send_invitation_email_task
        invitee = get_user_model().objects.create_user(username="w73@x.test", email="w73@x.test",
                                                       tenant=self.tenant_a)
        inv = UserInvitation.objects.create(user=invitee, invited_by=self.user_a, token="tokw73",
                                            expires_at=timezone.now() + timedelta(days=3))
        with tenant_context(None):              # as a Celery worker runs it
            result = send_invitation_email_task.run(inv.id)
        self.assertEqual(result["status"], "success", result)
        self.assertIn(self.tenant_a.name, mail.outbox[-1].subject)


class ReminderCadenceTests(TenantTestCase):

    def test_a_moved_due_date_moves_the_reminders_deadline(self):
        from Tracker.models import CAPA, NotificationTask
        from Tracker.tasks import check_capa_reminders
        owner = get_user_model().objects.create_user(username="o73@x.test", email="o73@x.test",
                                                     tenant=self.tenant_a)
        with tenant_context(self.tenant_a.id):
            capa = CAPA.objects.create(tenant=self.tenant_a, capa_type="CORRECTIVE", severity="MINOR",
                                       problem_statement="x", status="OPEN",
                                       due_date=date.today() + timedelta(days=20), assigned_to=owner)
        check_capa_reminders()
        with tenant_context(self.tenant_a.id):
            CAPA.objects.filter(pk=capa.pk).update(due_date=date.today() + timedelta(days=60))
        check_capa_reminders()
        task = NotificationTask.objects.get(notification_type="CAPA_REMINDER", related_object_id=str(capa.id))
        self.assertEqual(task.deadline.date(), date.today() + timedelta(days=60))

    def _task(self, deadline, sent):
        from Tracker.models import NotificationTask
        from Tracker.tasks import CAPA_REMINDER_TIERS
        return NotificationTask(tenant=self.tenant_a, recipient=self.user_a, notification_type="CAPA_REMINDER",
                                channel_type="EMAIL", interval_type="DEADLINE_BASED", deadline=deadline,
                                escalation_tiers=CAPA_REMINDER_TIERS, last_sent_at=sent,
                                next_send_at=sent, created_at=sent)

    def test_a_morning_send_reads_whole_plant_days(self):
        deadline = datetime(2026, 3, 20, 0, 0, tzinfo=dt_tz.utc)          # the due day's start (UTC plant)
        sent = datetime(2026, 3, 5, 8, 5, tzinfo=dt_tz.utc)               # 15 plant days out
        self.assertEqual(self._task(deadline, sent)._find_matching_tier(), [14, 7])

    def test_every_tier_is_heard(self):
        from Tracker.services.core.notification import calculate_next_send
        deadline = datetime(2026, 5, 1, 0, 0, tzinfo=dt_tz.utc)
        sent = deadline - timedelta(days=34)
        self.assertEqual(calculate_next_send(self._task(deadline, sent)), deadline - timedelta(days=28))
