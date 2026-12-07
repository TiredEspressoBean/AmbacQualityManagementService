"""purge_system_audit_entries: removes only the Celery/notification machinery's audit
entries, and leaves the audit table's immutability trigger enabled (2026-12-07)."""
from io import StringIO

from auditlog.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.test import TestCase

from Tracker.models import Companies


class PurgeSystemAuditEntriesTests(TestCase):

    def setUp(self):
        call_command("setup_audit_triggers", stdout=StringIO())
        self.system_cts = [
            ContentType.objects.get(app_label="django_celery_results", model="taskresult"),
            ContentType.objects.get(app_label="django_celery_beat", model="periodictask"),
            ContentType.objects.get(app_label="Tracker", model="notificationoutbox"),
        ]
        for i, ct in enumerate(self.system_cts):
            LogEntry.objects.create(content_type=ct, object_pk=str(i), object_repr="system",
                                    action=LogEntry.Action.UPDATE)
        # A real record's entry, which must survive.
        self.kept = LogEntry.objects.create(
            content_type=ContentType.objects.get_for_model(Companies), object_pk="1",
            object_repr="Acme", action=LogEntry.Action.CREATE)

    def _trigger_state(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tgenabled FROM pg_trigger WHERE tgname = 'audit_log_immutable' "
                "AND tgrelid = 'auditlog_logentry'::regclass")
            state = cursor.fetchone()[0]
        return state.decode() if isinstance(state, bytes) else state

    def test_a_dry_run_deletes_nothing(self):
        before = LogEntry.objects.count()
        out = StringIO()
        call_command("purge_system_audit_entries", stdout=out)
        self.assertEqual(LogEntry.objects.count(), before)
        self.assertIn("Dry run", out.getvalue())

    def test_execute_removes_only_system_entries_and_leaves_the_trigger_on(self):
        call_command("purge_system_audit_entries", "--execute", stdout=StringIO())

        self.assertFalse(LogEntry.objects.filter(content_type__in=self.system_cts).exists())
        self.assertTrue(LogEntry.objects.filter(pk=self.kept.pk).exists())
        self.assertEqual(self._trigger_state(), "O")
        # And it still refuses a delete.
        with self.assertRaisesMessage(DatabaseError, "COMPLIANCE VIOLATION"):
            with transaction.atomic():
                LogEntry.objects.filter(pk=self.kept.pk).delete()
