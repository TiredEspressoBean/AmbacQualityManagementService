"""Fire one notification schedule NOW, whatever its cadence — for walks and support.

The beat fires a schedule when its time comes; checking what one delivers otherwise means
waiting for Monday 8 AM. This renders and writes its rows for a fresh window and delivers
them inline (no Celery worker needed): in-app rows show in the recipients' notifications,
email goes out if this deployment sends email (else it's marked suppressed).

It doesn't move the schedule's own clock (`last_fired_at`), so its next real fire is
unchanged. Each run is its own window, so running it twice delivers twice.

Usage:
    python manage.py fire_schedule <schedule-id>
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone


class Command(BaseCommand):
    help = "Fire a notification schedule now and deliver inline (no worker)."

    def add_arguments(self, parser):
        parser.add_argument('schedule_id')

    def handle(self, *args, schedule_id, **options):
        from Tracker.models import NotificationOutbox, NotificationSchedule
        from Tracker.services.core.notifications.schedule import _render_and_deliver
        from Tracker.services.core.notifications.tasks import dispatch_outbox_row
        from Tracker.utils.tenant_context import tenant_context

        # Cross-tenant read: a command has no request tenant; the schedule names its own.
        sched = NotificationSchedule.all_tenants.filter(pk=schedule_id, archived=False).first()
        if sched is None:
            raise CommandError(f"No live schedule {schedule_id}.")

        with tenant_context(sched.tenant_id):
            with transaction.atomic():
                ids = _render_and_deliver(
                    sched, fire_window_start=timezone.now(),
                    dispatch=lambda oid: dispatch_outbox_row.apply(args=[oid]))
            if not ids:
                self.stdout.write("Nothing to send: no recipient had anything due.")
                return
            for row in NotificationOutbox.objects.filter(id__in=ids).select_related('user'):
                who = row.user.username if row.user_id else row.external_contact_id
                self.stdout.write(f"{row.channel:7} {row.status:10} {who}: {row.rendered_subject}")
