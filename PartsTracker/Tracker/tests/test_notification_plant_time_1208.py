"""Notification send times are the plant's wall clock (user ruling 2026-12-08).

A FIXED NotificationTask's day_of_week/time were read as UTC: a "9:00 weekly" in a New
York plant went out at 4 am (winter) or 5 am (summer). They're the tenant's timezone
now, DST included; stored times are unchanged, only read in plant time. The CAPA
reminder's deadline, the due date's start, was made in the server zone (UTC): 19:00 the
evening before in New York. NotificationSchedule already resolved its timezone from the
tenant (`resolved_timezone`).
"""
from datetime import date, datetime, time, timezone as dt_tz
from unittest import mock

from django.contrib.auth import get_user_model

from Tracker.models import NotificationTask
from Tracker.tests.base import TenantTestCase

User = get_user_model()


def _at(moment):
    return mock.patch('django.utils.timezone.now', return_value=moment)


class WeeklySendIsPlantTimeTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.tenant_a.default_timezone = 'America/New_York'
        self.tenant_a.save(update_fields=['default_timezone'])
        self.recipient = User.objects.create_user(username='weekly-ny', email='w@ny.test',
                                                  password='x', tenant=self.tenant_a)

    def _monday_nine(self, last_sent_at=None):
        return NotificationTask.objects.create(
            tenant=self.tenant_a, notification_type='WEEKLY_REPORT', recipient=self.recipient,
            channel_type='EMAIL', interval_type='FIXED', day_of_week=0, time=time(9, 0),
            interval_weeks=1, status='PENDING', last_sent_at=last_sent_at,
            next_send_at=datetime(2026, 1, 1, tzinfo=dt_tz.utc))

    def test_winter(self):
        task = self._monday_nine()
        with _at(datetime(2026, 1, 5, 6, 0, tzinfo=dt_tz.utc)):   # Mon 01:00 EST
            self.assertEqual(task.calculate_next_send(), datetime(2026, 1, 5, 14, 0, tzinfo=dt_tz.utc))

    def test_summer(self):
        task = self._monday_nine()
        with _at(datetime(2026, 7, 6, 6, 0, tzinfo=dt_tz.utc)):   # Mon 02:00 EDT
            self.assertEqual(task.calculate_next_send(), datetime(2026, 7, 6, 13, 0, tzinfo=dt_tz.utc))

    def test_the_week_after_a_send_across_the_dst_change(self):
        # Sent Mon 2 Mar at 9:00 EST; clocks go forward Sun 8 Mar: next is 9:00 EDT.
        task = self._monday_nine(last_sent_at=datetime(2026, 3, 2, 14, 0, tzinfo=dt_tz.utc))
        self.assertEqual(task.calculate_next_send(), datetime(2026, 3, 9, 13, 0, tzinfo=dt_tz.utc))

    def test_monday_evening_waits_for_next_monday(self):
        # 22:00 Monday in New York is already Tuesday in UTC.
        task = self._monday_nine()
        with _at(datetime(2026, 1, 6, 3, 0, tzinfo=dt_tz.utc)):
            self.assertEqual(task.calculate_next_send(), datetime(2026, 1, 12, 14, 0, tzinfo=dt_tz.utc))


class CapaReminderDeadlineIsPlantTimeTests(TenantTestCase):
    def test_the_deadline_is_the_due_dates_start_in_the_plant(self):
        from Tracker.models import CAPA, CapaStatus
        from Tracker.tasks import check_capa_reminders
        self.tenant_a.default_timezone = 'America/New_York'
        self.tenant_a.save(update_fields=['default_timezone'])
        owner = User.objects.create_user(username='capa-ny', email='c@ny.test', password='x',
                                         tenant=self.tenant_a)
        capa = CAPA.objects.create(tenant=self.tenant_a, capa_type='CORRECTIVE',
                                   problem_statement='due soon', status=CapaStatus.OPEN,
                                   due_date=date(2026, 3, 20), assigned_to=owner)
        with _at(datetime(2026, 3, 15, 15, 0, tzinfo=dt_tz.utc)):
            check_capa_reminders()
        task = NotificationTask.objects.get(notification_type='CAPA_REMINDER',
                                            related_object_id=str(capa.id))
        # Midnight on 20 Mar in New York (EDT, UTC-4).
        self.assertEqual(task.deadline, datetime(2026, 3, 20, 4, 0, tzinfo=dt_tz.utc))
