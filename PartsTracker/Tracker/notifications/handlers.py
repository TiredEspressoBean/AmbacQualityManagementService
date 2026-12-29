"""
Notification handlers using composition pattern.

Each notification type has:
1. Context builder - builds fresh data from related objects
2. Send validator - checks if notification should send
3. Senders - dict of channel_type -> send function
"""

import logging
from typing import Dict, Any, Optional, Callable
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils import timezone
from django.conf import settings
from django.db.models import Avg

from Tracker.services.core.clock import plant_tz, tenant_today

logger = logging.getLogger(__name__)

# A sender's "not attempted" result: the channel is off for this deployment (email with
# EMAIL_ENABLED off). Not True: a send to the dummy backend reported success, so a
# notification that went nowhere was recorded as delivered (2026-12-07).
SKIPPED = "SKIPPED"


def get_frontend_url() -> str:
    """Get the frontend URL for links in notifications."""
    return getattr(settings, 'FRONTEND_URL', 'http://localhost:5173')


# ============================================================================
# CONTEXT BUILDERS - Build fresh context from related objects
# ============================================================================

# Removed: `build_weekly_report_context`.
# Replaced by CustomerActiveOrdersProvider in
# Tracker/services/core/notifications/scheduled_content/customer_active_orders.py.


def build_capa_context(task) -> Optional[Dict[str, Any]]:
    """Build context for CAPA reminder notifications."""
    capa = task.related_object
    if not capa:
        return None

    # Handle None due_date
    if not capa.due_date:
        days_until = 0
        is_overdue = False
    else:
        # Handle both date and datetime
        due = capa.due_date
        if hasattr(due, 'date'):
            due = timezone.localtime(due, plant_tz(capa.tenant)).date() if timezone.is_aware(due) else due.date()
        days_until = (due - tenant_today(capa.tenant)).days
        is_overdue = days_until < 0

    # Get CAPA number - could be capa_number or disposition_number depending on model
    capa_number = getattr(capa, 'capa_number', None) or getattr(capa, 'disposition_number', str(capa))

    # Get status - CAPA uses status field
    status = getattr(capa, 'status', None) or getattr(capa, 'current_state', 'Unknown')
    # Convert to display name if it's a choice field
    if hasattr(capa, 'get_status_display'):
        status = capa.get_status_display()

    return {
        'recipient': task.recipient,
        'disposition_number': capa_number,  # Template uses this name
        'due_date': capa.due_date,
        'days_until_due': days_until,
        'is_overdue': is_overdue,
        'current_state': status,
        'attempt_count': task.attempt_count,
        'capa_id': capa.id,
        'frontend_url': get_frontend_url(),
    }


def _requester_name(approval_request) -> str:
    """Render an ApprovalRequest's requester, tolerating no requester.

    `ApprovalRequest.requested_by` is nullable and legitimately NULL when a
    system process opened the request — `auto_request_capa_approval` passes
    `capa.initiated_by`, which is NULL for a quality-gate-raised CAPA — or
    when the requesting account was deleted. These context builders run at
    *send* time, so an unguarded dereference here didn't fail the request
    creation; it killed the notification, and the approvers silently never
    heard about work waiting on them.

    Matches the 'System' fallback already used by the reminder task and the
    null-requester guard in `services.core.approval`.
    """
    requester = approval_request.requested_by
    if requester is None:
        return 'System'
    return requester.get_full_name() or requester.username


def build_approval_request_context(task) -> Optional[Dict[str, Any]]:
    """Build context for approval request notifications."""
    approval_request = task.related_object
    if not approval_request:
        return None

    content_type = approval_request.content_type.model if approval_request.content_type else 'Item'
    content_obj = approval_request.content_object
    content_title = str(content_obj) if content_obj else f"#{approval_request.object_id}"

    return {
        'recipient': task.recipient,
        'content_type': content_type.title(),
        'content_title': content_title,
        'requested_by': _requester_name(approval_request),
        'due_date': approval_request.due_date,
        'approval_id': approval_request.id,
        'frontend_url': get_frontend_url(),
    }


def build_approval_decision_context(task) -> Optional[Dict[str, Any]]:
    """Build context for approval decision notifications."""
    approval_request = task.related_object
    if not approval_request:
        return None

    content_type = approval_request.content_type.model if approval_request.content_type else 'Item'
    content_obj = approval_request.content_object
    content_title = str(content_obj) if content_obj else f"#{approval_request.object_id}"

    return {
        'recipient': task.recipient,
        'content_type': content_type.title(),
        'content_title': content_title,
        'status': approval_request.status,
        'completed_at': approval_request.completed_at,
        'comments': getattr(approval_request, 'comments', None),
        'approval_id': approval_request.id,
        'frontend_url': get_frontend_url(),
    }


def build_approval_escalation_context(task) -> Optional[Dict[str, Any]]:
    """Build context for approval escalation notifications."""
    approval_request = task.related_object
    if not approval_request:
        return None

    content_type = approval_request.content_type.model if approval_request.content_type else 'Item'
    content_obj = approval_request.content_object
    content_title = str(content_obj) if content_obj else f"#{approval_request.object_id}"

    days_overdue = 0
    if approval_request.due_date:
        # due_date is a DateTimeField: compare plant days, not a date to a datetime
        # (which raised TypeError).
        tz = plant_tz(approval_request.tenant)
        due_day = timezone.localtime(approval_request.due_date, tz).date()
        delta = tenant_today(approval_request.tenant) - due_day
        days_overdue = max(0, delta.days)

    return {
        'recipient': task.recipient,
        'content_type': content_type.title(),
        'content_title': content_title,
        'requested_by': _requester_name(approval_request),
        'due_date': approval_request.due_date,
        'days_overdue': days_overdue,
        'approval_id': approval_request.id,
        'frontend_url': get_frontend_url(),
    }


# ============================================================================
# SEND VALIDATORS - Check if notification should send
# ============================================================================

# Removed: `validate_weekly_report_send` (no longer referenced).


def validate_capa_send(task) -> bool:
    """Check if CAPA notification should send."""
    capa = task.related_object

    if not capa:
        task.status = 'CANCELLED'
        task.save()
        return False

    # Check status field (CAPA model uses 'status', others might use 'current_state')
    status = getattr(capa, 'status', None) or getattr(capa, 'current_state', None)
    # Closed, cancelled or deleted — or reassigned: the reminder is its assignee's, and
    # the new assignee gets their own (check_capa_reminders).
    reminder = task.notification_type == 'CAPA_REMINDER'
    reassigned = reminder and getattr(capa, 'assigned_to_id', None) != task.recipient_id
    # No due date, no reminder: a cleared due date kept the old deadline's "overdue".
    undated = reminder and getattr(capa, 'due_date', None) is None
    if status in ('CLOSED', 'CANCELLED') or getattr(capa, 'archived', False) or reassigned or undated:
        task.status = 'CANCELLED'
        task.save()
        return False

    return True


def validate_approval_request_send(task) -> bool:
    """Check if approval request notification should send."""
    if not task.related_object:
        task.status = 'CANCELLED'
        task.save()
        return False

    approval_request = task.related_object
    # Don't send if already decided
    if hasattr(approval_request, 'status') and approval_request.status != 'PENDING':
        task.status = 'CANCELLED'
        task.save()
        return False

    return True


def validate_approval_decision_send(task) -> bool:
    """Check if approval decision notification should send."""
    if not task.related_object:
        task.status = 'CANCELLED'
        task.save()
        return False
    return True


def validate_approval_escalation_send(task) -> bool:
    """Check if approval escalation notification should send."""
    if not task.related_object:
        task.status = 'CANCELLED'
        task.save()
        return False

    approval_request = task.related_object
    # Don't escalate if already decided
    if hasattr(approval_request, 'status') and approval_request.status != 'PENDING':
        task.status = 'CANCELLED'
        task.save()
        return False

    return True


# ============================================================================
# CHANNEL SENDERS - Send via different channels
# ============================================================================

def send_via_email(task, context: Dict[str, Any], template_base: str) -> bool:
    """
    Send notification via email.

    Args:
        task: NotificationTask instance
        context: Template context dict
        template_base: Base template path (e.g., 'emails/weekly_customer_update')

    Returns:
        True if sent, False if the send failed (a misconfigured server: logged once,
        the task ends FAILED), SKIPPED if this deployment sends no email.
    """
    if not getattr(settings, 'EMAIL_ENABLED', False):
        logger.info(f"Email is off: {task.notification_type} to {task.recipient.email} not sent")
        return SKIPPED
    try:
        # Render email templates
        from Tracker.services.core.notifications.render import render_text_template
        subject = render_text_template(f'{template_base}_subject.txt', context).strip()
        html_content = render_to_string(f'{template_base}.html', context)
        text_content = render_text_template(f'{template_base}.txt', context)

        # Send email
        send_mail(
            subject=subject,
            message=text_content,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[task.recipient.email],
            html_message=html_content,
            fail_silently=False,
        )

        logger.info(f"Sent {task.notification_type} email to {task.recipient.email}")
        return True

    except Exception as e:
        logger.error(f"Error sending {task.notification_type} email to {task.recipient.email}: {e}")
        return False


# No in-app sender here: these tasks are email only. In-app delivery is the rules and
# outbox system's InAppChannel (services/core/notifications/channels/in_app.py).


# ============================================================================
# NOTIFICATION HANDLERS - Compose context + validation + sending
# ============================================================================

class NotificationHandler:
    """
    Handler for a specific notification type.
    Composes context builder, validator, and senders.
    """

    def __init__(
        self,
        context_builder: Callable,
        send_validator: Callable,
        senders: Dict[str, Callable]
    ):
        self.context_builder = context_builder
        self.send_validator = send_validator
        self.senders = senders

    def should_send(self, task) -> bool:
        """Check if notification should send."""
        return self.send_validator(task)

    def send(self, task) -> bool | str:
        """Send notification via appropriate channel: True, False, or SKIPPED."""
        # Build fresh context
        context = self.context_builder(task)
        if not context:
            logger.info(f"No context for {task.notification_type}, skipping")
            return False

        # Get sender for this channel
        sender = self.senders.get(task.channel_type)
        if not sender:
            logger.error(f"No sender configured for channel: {task.channel_type}")
            return False

        # Send it
        return sender(task, context)


# ============================================================================
# NOTIFICATION REGISTRY - Map notification types to handlers
# ============================================================================

NOTIFICATION_HANDLERS = {
    # WEEKLY_REPORT removed — replaced by personal NotificationSchedule
    # rows fired via `Tracker.tasks.fire_one_schedule`.

    'CAPA_REMINDER': NotificationHandler(
        context_builder=build_capa_context,
        send_validator=validate_capa_send,
        senders={
            'EMAIL': lambda task, ctx: send_via_email(task, ctx, 'emails/capa_reminder'),
        }
    ),

    'APPROVAL_REQUEST': NotificationHandler(
        context_builder=build_approval_request_context,
        send_validator=validate_approval_request_send,
        senders={
            'EMAIL': lambda task, ctx: send_via_email(task, ctx, 'emails/approval_request'),
        }
    ),

    'APPROVAL_DECISION': NotificationHandler(
        context_builder=build_approval_decision_context,
        send_validator=validate_approval_decision_send,
        senders={
            'EMAIL': lambda task, ctx: send_via_email(task, ctx, 'emails/approval_decision'),
        }
    ),

    'APPROVAL_ESCALATION': NotificationHandler(
        context_builder=build_approval_escalation_context,
        send_validator=validate_approval_escalation_send,
        senders={
            'EMAIL': lambda task, ctx: send_via_email(task, ctx, 'emails/approval_escalation'),
        }
    ),
}


def get_notification_handler(notification_type: str) -> NotificationHandler:
    """Get handler for a notification type."""
    handler = NOTIFICATION_HANDLERS.get(notification_type)
    if not handler:
        raise ValueError(f"Unknown notification type: {notification_type}")
    return handler
