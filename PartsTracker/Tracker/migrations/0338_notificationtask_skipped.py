"""A SKIPPED status for a notification that wasn't sent, and settle the stuck ones.

SKIPPED: the task was due but not sent, because the deployment sends no email
(EMAIL_ENABLED off). Terminal; not a delivery, not rescheduled, not retried.

The stuck rows: a FIXED NotificationTask with no interval_weeks (the approval request,
decision and escalation emails) raised TypeError in mark_sent after its "send" and
before its save, so it stayed PENDING with a past next_send_at and beat repeated it
every 5 minutes (prod, 2026-12-07). With email off, that "send" went to the dummy
backend: nothing was delivered. So a stuck row is settled as SKIPPED, not SENT.
The 15-minute margin leaves a row queued just before the deploy to the new code. Every
such one-off also gets max_attempts=1, as its creators now set.
"""
from datetime import timedelta

from django.db import migrations, models
from django.utils import timezone


def settle_stuck_one_offs(apps, schema_editor):
    NotificationTask = apps.get_model("Tracker", "NotificationTask")
    # _base_manager: the plain manager. The tenant-scoped default sees no rows outside
    # a tenant context.
    one_offs = NotificationTask._base_manager.filter(
        interval_type="FIXED", interval_weeks__isnull=True,
    )
    cutoff = timezone.now() - timedelta(minutes=15)
    one_offs.filter(status="PENDING", next_send_at__lt=cutoff).update(status="SKIPPED")
    one_offs.filter(max_attempts__isnull=True).update(max_attempts=1)


class Migration(migrations.Migration):

    dependencies = [
        ("Tracker", "0337_companies_description_optional"),
    ]

    operations = [
        migrations.AlterField(
            model_name="notificationtask",
            name="status",
            field=models.CharField(
                choices=[
                    ("PENDING", "Pending"),
                    ("SENT", "Sent"),
                    ("FAILED", "Failed"),
                    ("CANCELLED", "Cancelled"),
                    ("SKIPPED", "Skipped"),
                ],
                default="PENDING",
                max_length=20,
            ),
        ),
        migrations.RunPython(settle_stuck_one_offs, migrations.RunPython.noop),
    ]
