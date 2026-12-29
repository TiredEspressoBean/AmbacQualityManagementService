"""
NotificationTask aggregate services.

Scheduling and post-send bookkeeping for NotificationTask, plus the
event-driven dispatcher (`notify`) that turns NotificationRule matches
into NotificationTask rows.

The interval-resolution helpers (`_get_current_interval`,
`_find_matching_tier`) stay on the model as private accessors because
they read only fields off `self` and have no callers outside this
module.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone as dt_timezone

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from Tracker.models import NotificationTask

logger = logging.getLogger(__name__)


def calculate_next_send(task: NotificationTask):
    """Return the next send datetime for this task.

    FIXED schedules land on the configured day_of_week/time, spaced by
    interval_weeks. DEADLINE_BASED schedules use the model's escalation
    tier lookup.

    Raises:
        ValueError: interval_type is neither FIXED nor DEADLINE_BASED.
    """
    base_time = task.last_sent_at or task.created_at

    if task.interval_type == 'FIXED':
        # FIXED with no interval is a one-off (the approval emails): no next send. It
        # raised TypeError after the send and before the save, so the task stayed
        # PENDING with a past next_send_at and beat resent it every 5 minutes (prod,
        # 2026-12-07). The caller marks it SENT on None.
        if task.last_sent_at and not task.interval_weeks:
            return None
        # The day and time are the plant's wall clock (user ruling 2026-12-08): a
        # "9:00 weekly" goes out at 9:00 in the tenant's timezone, DST included. Read as
        # UTC it went out at 4 or 5 am in New York.
        from Tracker.services.core.clock import plant_tz
        tz = plant_tz(task.tenant_id)
        if task.last_sent_at:
            next_date = task.last_sent_at.astimezone(tz).date() + timedelta(weeks=task.interval_weeks)
        else:
            now = timezone.now().astimezone(tz)
            days_ahead = (task.day_of_week - now.weekday()) % 7
            if days_ahead == 0 and now.time() > task.time:
                days_ahead = 7
            next_date = (now + timedelta(days=days_ahead)).date()

        # The offset of that date, not today's: a send across a DST change keeps 9:00.
        return datetime.combine(next_date, task.time, tzinfo=tz).astimezone(dt_timezone.utc)

    if task.interval_type == 'DEADLINE_BASED':
        interval_days = task._get_current_interval()
        nxt = base_time + timedelta(days=interval_days)
        # Not past the day the next tier starts, so every tier is heard: a CAPA first
        # reminded 34 days out next heard nothing until 6 days out — no weekly reminder.
        tier = task._find_matching_tier()
        if tier is not None and task.deadline is not None:
            # The boundary in plant days (as the tiers read them), at that day's plant
            # midnight: 24-hour steps on the UTC deadline landed at 23:00 the evening
            # before across a spring-forward, still in the old tier, and the last 28
            # days of a CAPA due four weeks after the change sent nothing.
            from Tracker.services.core.clock import plant_date, plant_midnight
            boundary = plant_midnight(
                plant_date(task.deadline, task.tenant_id) - timedelta(days=tier[0]), task.tenant_id)
            if base_time < boundary < nxt:
                nxt = boundary
        return nxt

    raise ValueError(f"Unknown interval_type: {task.interval_type}")


def should_send_notification(task: NotificationTask) -> bool:
    """True iff the task is PENDING and its next_send_at has elapsed."""
    if task.status != 'PENDING':
        return False
    if timezone.now() < task.next_send_at:
        return False
    return True


def mark_notification_sent(
    task: NotificationTask,
    success: bool = True,
    sent_at=None,
) -> NotificationTask:
    """Record a send attempt. On success, schedule the next send unless
    max_attempts is reached. On failure, transition to FAILED."""
    task.attempt_count += 1
    task.last_sent_at = sent_at or task.next_send_at

    if success:
        task.status = 'SENT'
        if task.max_attempts is None or task.attempt_count < task.max_attempts:
            next_send = calculate_next_send(task)
            # None: a one-off with nothing to repeat; it stays SENT.
            if next_send is not None:
                task.status = 'PENDING'
                task.next_send_at = next_send
    else:
        task.status = 'FAILED'

    task.save()
    return task


# =========================================================================
# NotificationTask creation helpers
# =========================================================================
# Tenant is auto-injected by SecureModel.save() from the ContextVar, so
# callers don't need to pass it explicitly — they just need to be running
# inside a tenant_context (request, TenantTestCase, or tenant_context()
# wrapper in a Celery task / management command).

def _enqueue_for_approval_request(
    *,
    notification_type: str,
    recipient,
    approval_request,
) -> NotificationTask:
    """Shared core for the three approval-flow notification helpers."""
    # tenant-safe: SecureManager auto-scopes via tenant_context ContextVar
    return NotificationTask.objects.create(
        notification_type=notification_type,
        recipient=recipient,
        channel_type='EMAIL',
        interval_type='FIXED',
        # Sent once: an approval email isn't a recurring report.
        max_attempts=1,
        related_content_type=ContentType.objects.get_for_model(approval_request.__class__),
        related_object_id=approval_request.id,
        next_send_at=timezone.now(),
    )


def enqueue_approval_notification(recipient, approval_request) -> NotificationTask:
    """Queue an APPROVAL_REQUEST email for a pending approver."""
    return _enqueue_for_approval_request(
        notification_type='APPROVAL_REQUEST',
        recipient=recipient,
        approval_request=approval_request,
    )


def enqueue_decision_notification(recipient, approval_request) -> NotificationTask:
    """Queue an APPROVAL_DECISION email for the requester."""
    return _enqueue_for_approval_request(
        notification_type='APPROVAL_DECISION',
        recipient=recipient,
        approval_request=approval_request,
    )


def enqueue_escalation_notification(recipient, approval_request) -> NotificationTask:
    """Queue an APPROVAL_ESCALATION email for the escalation target."""
    return _enqueue_for_approval_request(
        notification_type='APPROVAL_ESCALATION',
        recipient=recipient,
        approval_request=approval_request,
    )


# `enqueue_weekly_report` removed — replaced by personal NotificationSchedule
# rows created from /profile/notifications. See migration 0046_migrate_weekly_reports.

# =============================================================================
# Legacy event-driven dispatcher removed in Phase 3 slice 3.
#
# `notify()` and its NotificationRule-driven recipient resolver are gone.
# The replacement is `emit(event_code, tenant, payload)` from
# `Tracker.services.core.notifications`, which fans out via the rule-based
# Phase 3 dispatcher to `NotificationOutbox` rows.
#
# The `NotificationTask` aggregate helpers above (calculate_next_send,
# mark_notification_sent, enqueue_*) remain because the legacy approval
# and CAPA paths still create NotificationTask rows directly via tasks.py.
# Phase 5 migrates those paths to `emit()` and deletes the rest of this
# module.
# =============================================================================
