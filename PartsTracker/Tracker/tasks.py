from celery import shared_task, Task
from smtplib import SMTPException
import time
import logging
from typing import List, Dict, Any

from Tracker.services.core.clock import plant_datetime, plant_midnight, plant_tz, tenant_today
from Tracker.services.core.task_progress import report_progress
from Tracker.utils.tenant_context import (
    tenant_context,
    get_tenant_for_object,
    with_tenant_from_model,
)

logger = logging.getLogger(__name__)


def _plant_today_by_tenant():
    """A `tenant_id -> today on that plant's clock` lookup, memoised for one task run.

    For beat tasks that iterate `.all_tenants`: each row is judged on ITS plant's day,
    resolved once per tenant rather than once per row. The ContextVar is never
    consulted -- the tenant id is always passed."""
    cache = {}

    def today_for(tenant_id):
        if tenant_id not in cache:
            cache[tenant_id] = tenant_today(tenant_id)
        return cache[tenant_id]
    return today_for


def _plant_day_bounds():
    """(earliest, latest) day any plant on Earth can be on right now.

    Civil zones run UTC-12 .. UTC+14. A cross-tenant query prefiltered to this span
    can't miss a row; each row is then checked exactly against its own plant's day
    (`_plant_today_by_tenant`)."""
    from datetime import timedelta
    from django.utils import timezone
    now = timezone.now()
    return (now - timedelta(hours=12)).date(), (now + timedelta(hours=14)).date()


# ============================================================================
# RETRYABLE TASK BASE CLASSES
# ============================================================================

class RetryableEmailTask(Task):
    """Base task for email operations with automatic retry on transient failures."""
    autoretry_for = (SMTPException, ConnectionError, TimeoutError, OSError)
    retry_backoff = True
    retry_backoff_max = 600  # Max 10 minutes between retries
    retry_jitter = True
    max_retries = 3
    soft_time_limit = 120  # 2 minutes soft limit
    time_limit = 180  # 3 minutes hard limit


class RetryableEmbeddingTask(Task):
    """Base task for AI embedding operations with automatic retry."""
    autoretry_for = (ConnectionError, TimeoutError, OSError)
    retry_backoff = True
    retry_backoff_max = 300  # Max 5 minutes between retries
    retry_jitter = True
    max_retries = 5
    soft_time_limit = 300  # 5 minutes soft limit (embeddings can be slow)
    time_limit = 600  # 10 minutes hard limit



class RetryableFileTask(Task):
    """Base task for file conversion operations with automatic retry."""
    autoretry_for = (TimeoutError, MemoryError, OSError)
    retry_backoff = True
    retry_backoff_max = 120  # Max 2 minutes between retries
    retry_jitter = True
    max_retries = 2
    soft_time_limit = 300  # 5 minutes soft limit (file conversion can be slow)
    time_limit = 600  # 10 minutes hard limit


@shared_task
def test_celery_task(message="Hello from Celery!", delay=2):
    """
    A simple test task to verify Celery is working.
    Returns a message after a short delay.
    """
    time.sleep(delay)  # Simulate some work
    result = f"Task completed: {message}"
    return result


@shared_task
def add_numbers(x, y):
    """
    A simple addition task for testing.
    """
    result = x + y
    print(f"Adding {x} + {y} = {result}")
    return result


# --- Scheduling (CP-SAT) --------------------------------------------------
# Solve and dispatch run in the background so they can take the minutes a large,
# well-batched schedule needs to converge — the synchronous endpoints capped them
# at 30s. Tasks take the tenant id (a primitive) and re-fetch, per the async
# convention. The result backend (django-db) makes the task state pollable.
#
# How long a run takes is the planner's choice (Scheduling settings → Solve time
# limit; user decision 2026-10-27), so Celery's own limits are set per call from it
# (`queue_solve`) — a fixed ten-minute cap on the task killed any longer run, an
# overnight one included. The margin covers loading the shop and writing back.
_TASK_MARGIN_SECONDS = 600


def _planner_time_limit(tenant_id) -> int:
    from Tracker.models.scheduling import OptimizationConfig
    cfg = OptimizationConfig.all_tenants.filter(tenant_id=tenant_id).first()  # tenant-safe: explicit tenant_id
    return int(getattr(cfg, 'solver_time_limit_seconds', None) or 180)


def solve_task_options(tenant_id, *, draft: bool = False) -> dict:
    """`apply_async` options for a solve at the planner's time limit, Celery's limits
    to match. Separate from `queue_solve` so tests can check them without patching
    the task object (which corrupts eager-result state for the rest of the run)."""
    limit = _planner_time_limit(tenant_id)
    return {'args': [str(tenant_id)],
            'kwargs': {'time_limit_seconds': limit, 'draft': draft},
            'soft_time_limit': limit + _TASK_MARGIN_SECONDS,
            'time_limit': limit + _TASK_MARGIN_SECONDS + 60}


def queue_solve(tenant_id, *, draft: bool = False):
    """Queue a solve at the planner's time limit, with Celery's limits to match."""
    return run_solve_task.apply_async(**solve_task_options(tenant_id, draft=draft))


def queue_dispatch(tenant_id):
    """Queue an operator dispatch at the planner's time limit, Celery's limits to match."""
    opts = solve_task_options(tenant_id)
    opts['kwargs'] = {'time_limit_seconds': opts['kwargs']['time_limit_seconds']}
    return run_dispatch_task.apply_async(**opts)


@shared_task(bind=True)
def run_solve_task(self, tenant_id: str, time_limit_seconds: int | None = None,
                   draft: bool = False):
    """Run the Layer-1 machine solve for a tenant; returns the new ScheduleResult id.
    `draft=True` produces a reviewable what-if that leaves the live schedule untouched.
    Queue it with `queue_solve`, which sets Celery's limits from the planner's."""
    from Tracker.models.core import Tenant
    from Tracker.services.scheduling.solver import solve_schedule
    tenant = Tenant.objects.get(id=tenant_id)
    result = solve_schedule(tenant, time_limit_seconds=time_limit_seconds, draft=draft)
    return {'schedule_id': str(result.id), 'solver_status': result.solver_status,
            'is_draft': result.is_draft}


# ignore_result on the routine beat tasks (this, the ticks, the notification dispatch
# and sends): nothing reads their results, and each run wrote a TaskResult row, one a
# minute for tick_escalations alone (2026-12-07).
@shared_task(ignore_result=True)
def tick_auto_resolve():
    """Periodic: queue a live re-solve for each tenant whose live schedule has
    drifted stale and who opted into automatic rescheduling
    (`OptimizationConfig.auto_resolve = LIVE`). This is the half that acts on the
    staleness flag the signals set — without it, `is_stale` only ever lights up a
    UI badge. Runs every 15 min (CELERY_BEAT_SCHEDULE in settings.py)."""
    from Tracker.services.scheduling.auto_resolve import run_due_auto_resolves
    ids = run_due_auto_resolves()
    return {'queued': len(ids)}


@shared_task(bind=True)
def run_dispatch_task(self, tenant_id: str, time_limit_seconds: int = 180):
    """Run the Layer-2 operator dispatch for a tenant; returns the coverage summary.
    Queue it with `queue_dispatch`, which sets Celery's limits from the planner's."""
    from Tracker.models.core import Tenant
    from Tracker.services.scheduling.dispatch import dispatch_operators
    tenant = Tenant.objects.get(id=tenant_id)
    summary = dispatch_operators(tenant, time_limit_seconds=time_limit_seconds)
    if summary is None:
        return {'detail': 'No active schedule to dispatch.'}
    return {'schedule': str(summary.schedule_id), 'attended': summary.attended,
            'covered': summary.covered, 'uncovered': summary.uncovered}


@shared_task(bind=True, base=RetryableEmbeddingTask)
def embed_document_async(self, document_id):
    """
    Asynchronously embed a document using AI/Ollama.

    Thin Celery wrapper: fetches the document outside tenant scope,
    then delegates the actual extraction + chunking + embedding to
    `services.core.documents.embed_document_inline` under a
    `tenant_context` for RLS enforcement.
    """
    from Tracker.models import Documents
    from Tracker.services.core.documents import embed_document_inline

    # Unscoped lookup so we can find the doc without an active tenant
    # context; the subsequent block sets one.
    try:
        doc = Documents.unscoped.get(id=document_id)
    except Documents.DoesNotExist:
        logger.error(f"Document {document_id} not found")
        return {'status': 'error', 'message': 'Document not found'}

    tenant_id = get_tenant_for_object(doc)
    with tenant_context(tenant_id):
        try:
            embedded = embed_document_inline(doc)
        except RetryableEmbeddingTask.autoretry_for:
            # Transient (the embedder unreachable, a timeout): raised so the task's
            # autoretry runs — a document re-embeds only when its file changes, so a
            # failure swallowed here was never retried.
            raise
        except Exception as e:  # noqa: BLE001 — surface in task result
            logger.exception(f"Failed to embed document {document_id}")
            return {'status': 'error', 'message': str(e)}

    return {
        'status': 'success' if embedded else 'skipped',
        'document_id': document_id,
    }


# ============================================================================
# 3D MODEL PROCESSING
# ============================================================================

@shared_task(bind=True, base=RetryableFileTask)
def process_3d_model(self, model_id: str):
    """
    Process uploaded 3D model asynchronously.

    Converts CAD formats (STEP) and mesh formats (STL, OBJ, PLY) to optimized GLB.
    Applies mesh decimation to keep face count under target threshold.

    Uses RetryableFileTask for automatic retry on transient failures.

    Args:
        model_id: UUID of the ThreeDModel instance to process.

    Returns:
        dict with status and processing metrics.
    """
    from pathlib import Path
    from django.core.files.base import ContentFile
    from django.utils import timezone
    from Tracker.models import ThreeDModel, ModelProcessingStatus
    from Tracker.services.model_processor import ModelProcessor, ProcessingConfig

    # Unscoped lookup — tenant context is set on the next line.
    try:
        model = ThreeDModel.unscoped.get(id=model_id)
    except ThreeDModel.DoesNotExist:
        logger.error(f"ThreeDModel {model_id} not found")
        return {'status': 'error', 'message': 'Model not found'}

    # Get tenant context for proper isolation
    tenant_id = get_tenant_for_object(model)

    with tenant_context(tenant_id):
        # Mark as processing
        model.processing_status = ModelProcessingStatus.PROCESSING
        model.save(update_fields=['processing_status'])

        try:
            import shutil
            import tempfile

            # Store original file info
            original_name = model.file.name
            original_ext = Path(original_name).suffix.lower()

            model.original_filename = Path(original_name).name
            model.original_format = original_ext.lstrip('.')
            model.original_size_bytes = model.file.size

            # Process the model (convert + optimize)
            processor = ModelProcessor(ProcessingConfig(
                target_faces=100_000,
                min_faces=5_000,
                linear_deflection=0.1,
                angular_deflection=0.5,
            ))

            # Through the storage, never a local path: on S3 (prod) a stored file has no
            # path. Download it to a temp folder, process there, and save the .glb back
            # through the storage.
            with tempfile.TemporaryDirectory() as work:
                local_in = Path(work) / f"in{original_ext}"
                with model.file.open('rb') as src, open(local_in, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
                local_out = Path(work) / "out.glb"
                result = processor.process(str(local_in), str(local_out))
                if not result.success:
                    raise Exception(result.error)
                with open(local_out, 'rb') as f:
                    model.file.save(Path(original_name).stem + '.glb', ContentFile(f.read()), save=False)

            # The original goes once the .glb is stored (unless it was saved over it).
            if model.file.name != original_name:
                try:
                    model.file.storage.delete(original_name)
                except Exception as e:
                    logger.warning(f"Could not delete original file {original_name}: {e}")

            # Update model with results
            model.file_type = 'glb'
            model.face_count = result.face_count
            model.vertex_count = result.vertex_count
            model.final_size_bytes = result.final_size
            model.processing_status = ModelProcessingStatus.COMPLETED
            model.processed_at = timezone.now()
            model.processing_error = ''
            model.save()

            logger.info(
                f"Processed 3D model {model_id} ({model.name}): "
                f"{model.original_format}→glb, "
                f"{result.face_count:,} faces, "
                f"{model.original_size_bytes:,}→{result.final_size:,} bytes"
            )

            return {
                'status': 'success',
                'model_id': str(model_id),
                'name': model.name,
                'original_format': model.original_format,
                'face_count': result.face_count,
                'vertex_count': result.vertex_count,
                'original_size': model.original_size_bytes,
                'final_size': result.final_size,
                'compression_ratio': result.compression_ratio,
            }

        except Exception as e:
            logger.exception(f"Failed to process 3D model {model_id}")

            model.processing_status = ModelProcessingStatus.FAILED
            model.processing_error = str(e)[:1000]  # Truncate long errors
            model.save(update_fields=['processing_status', 'processing_error'])

            return {
                'status': 'error',
                'model_id': str(model_id),
                'error': str(e)
            }


# Removed: `send_weekly_order_update_task` and `send_weekly_emails_to_all_customers`.
# Replaced by `tick_notification_schedules` + `fire_one_schedule` + the
# CustomerActiveOrdersProvider. See Tracker/services/core/notifications/schedule.py.


def _prepare_order_data(orders):
    """
    Helper function to prepare order data for email.
    Extracted from management command logic.

    Filters orders to only include those with:
    - Active gate progress (is_in_progress=True), OR
    - Production parts in progress
    """
    from django.db.models import Avg, Max
    from Tracker.models import ProcessStep
    from Tracker.models.mes_lite import PROGRESS_DONE_STATUSES

    order_summaries = []

    for order in orders:
        parts_qs = order.parts.filter(archived=False).select_related('step', 'work_order', 'work_order__process')
        total_parts = parts_qs.count()
        completed_parts = parts_qs.filter(part_status__in=PROGRESS_DONE_STATUSES).count()

        # Calculate progress based on work order's process
        progress = 0
        if total_parts > 0:
            # Get unique processes from work orders
            work_orders = order.related_orders.filter(archived=False).select_related('process')
            if work_orders.exists():
                # Use the first work order's process for progress calculation
                first_wo = work_orders.first()
                if first_wo and first_wo.process:
                    process = first_wo.process
                    max_step = process.process_steps.count()

                    if max_step > 0:
                        # Calculate average step position using ProcessStep
                        step_ids = parts_qs.values_list('step_id', flat=True).distinct()
                        avg_order = ProcessStep.objects.filter(
                            process=process,
                            step_id__in=step_ids
                        ).aggregate(a=Avg('order'))['a'] or 0
                        progress = int(round(100 * (avg_order / max_step)))

        # Get current stage
        # The live parts, as the counts above read them: a deleted part's step was
        # reported as the order's stage to the customer (batch 61, 8).
        current_stage = "Not Started"
        first_part = parts_qs.order_by('created_at', 'pk').first()
        if first_part and first_part.step:
            current_stage = first_part.step.name

        gate_info = order.get_gate_info()

        # Filter: Only include orders with active gate progress OR production progress
        has_gate_progress = gate_info and gate_info.get('is_in_progress', False)
        has_production_progress = total_parts > 0 and current_stage != "Not Started"

        if not (has_gate_progress or has_production_progress):
            # Skip orders in terminal gate states with no production
            logger.debug(f"Skipping order {order.name} - no active progress (gate={has_gate_progress}, production={has_production_progress})")
            continue

        order_summaries.append({
            'name': order.name,
            'status': order.get_order_status_display(),
            'progress': round(progress),
            'current_stage': current_stage,
            'completion_date': order.estimated_completion,
            'original_completion': order.original_completion_date,
            'total_parts': total_parts,
            'completed_parts': completed_parts,
            'gate_info': gate_info,
        })

    return order_summaries


# ============================================================================
# NEW NOTIFICATION SYSTEM TASKS
# ============================================================================

@shared_task(bind=True, base=RetryableEmailTask, ignore_result=True)
def send_notification_task(self, notification_id: int):
    """
    Celery task to send a single notification.
    Uses RetryableEmailTask for automatic retry with exponential backoff.

    This task:
    1. Loads the NotificationTask from the database
    2. Checks if it should send (status, timing, validation)
    3. Gets the appropriate handler and sends the notification
    4. Updates the NotificationTask state (mark_sent)

    Args:
        notification_id: ID of the NotificationTask to send

    Returns:
        dict with status and info
    """
    from django.utils import timezone
    from Tracker.models import NotificationTask as NotificationTaskModel
    from Tracker.notifications import get_notification_handler
    from Tracker.notifications.handlers import SKIPPED

    # Claim the row before sending: the dispatcher queues every ready row every five
    # minutes, so under a backlog the same row could be queued twice and sent twice. One
    # atomic update moves it out of the ready window; a second copy finds nothing to
    # claim. (A retry of this same task already holds the claim.)
    from datetime import timedelta
    if not self.request.retries:
        now = timezone.now()
        claimed = NotificationTaskModel.all_tenants.filter(  # tenant-safe: one row by id
            id=notification_id, status='PENDING', next_send_at__lte=now,
        ).update(next_send_at=now + timedelta(minutes=30))
        if not claimed:
            return {'status': 'skipped', 'reason': 'not ready or claimed by another send'}

    # Initial lookup runs without tenant context (Celery worker). Use
    # all_tenants to bypass SecureManager auto-scoping; tenant_context is
    # entered below for the actual send.
    try:
        task = NotificationTaskModel.all_tenants.get(id=notification_id)
    except NotificationTaskModel.DoesNotExist:
        logger.error(f"NotificationTask {notification_id} not found")
        return {'status': 'error', 'message': 'NotificationTask not found'}
    # The claim (ours, or held by this retry) moved it on; this send is the due one.
    task.next_send_at = timezone.now()

    # Run with tenant context for RLS enforcement
    tenant_id = get_tenant_for_object(task)
    with tenant_context(tenant_id):
        # Check if should send
        if not task.should_send():
            logger.info(f"NotificationTask {notification_id} should not send (status={task.status}, next_send_at={task.next_send_at})")
            return {'status': 'skipped', 'reason': f'status={task.status}'}

        # Get handler and validate
        try:
            handler = get_notification_handler(task.notification_type)
        except ValueError as e:
            # No handler will ever exist for it (a retired type), so retrying is a loop:
            # cancel the row so the dispatcher stops picking it up.
            logger.error(f"Unknown notification type for task {notification_id}: {task.notification_type}; cancelled")
            task.status = 'CANCELLED'
            task.save(update_fields=['status'])
            return {'status': 'cancelled', 'message': str(e)}

        # Additional validation (e.g., CAPA is not closed)
        if not handler.should_send(task):
            logger.info(f"NotificationTask {notification_id} failed validation, status updated to {task.status}")
            return {'status': 'cancelled', 'reason': 'validation_failed'}

        # Send the notification - autoretry handles transient failures
        success = handler.send(task)
        if success == SKIPPED:
            # The channel is off (no email on this deployment): not delivered, so not
            # marked sent; terminal, so not rescheduled or picked up again.
            task.status = 'SKIPPED'
            task.save(update_fields=['status'])
            return {'status': 'skipped', 'notification_id': notification_id, 'reason': 'channel off'}
        task.mark_sent(success=success, sent_at=timezone.now())

        if success:
            logger.info(f"Successfully sent notification {notification_id} (attempt #{task.attempt_count})")
            return {
                'status': 'success',
                'notification_id': notification_id,
                'attempt_count': task.attempt_count,
                'next_send_at': task.next_send_at.isoformat() if task.status == 'PENDING' else None
            }
        else:
            logger.warning(f"Failed to send notification {notification_id}")
            return {'status': 'failed', 'notification_id': notification_id}


@shared_task(bind=True, base=RetryableEmailTask)
def send_invitation_email_task(self, invitation_id: int):
    """
    Celery task to send invitation email to a user.
    Uses RetryableEmailTask for automatic retry with exponential backoff.

    Args:
        invitation_id: UserInvitation ID

    Returns:
        dict with status and info
    """
    from django.core.mail import send_mail
    from django.template.loader import render_to_string
    from django.conf import settings
    from Tracker.models import UserInvitation

    try:
        invitation = UserInvitation.objects.select_related('user', 'invited_by').get(id=invitation_id)
    except UserInvitation.DoesNotExist:
        logger.error(f"UserInvitation {invitation_id} not found")
        return {'status': 'error', 'message': 'Invitation not found'}

    # Check if invitation is still valid
    if not invitation.is_valid():
        logger.warning(f"Invitation {invitation_id} is no longer valid (expired or accepted)")
        return {'status': 'skipped', 'message': 'Invitation no longer valid'}

    frontend_url = getattr(settings, 'FRONTEND_URL', 'http://localhost:5173')
    signup_url = f"{frontend_url}/signup?token={invitation.token}"

    # The organisation inviting them — the person's home one, whose invitation it is —
    # by its notification branding's company name where set (ruling 12/29: never a
    # hard-coded customer name).
    from Tracker.models import TenantNotificationBranding
    tenant = invitation.user.tenant
    branding = (TenantNotificationBranding.unscoped.filter(tenant_id=tenant.pk).first()  # tenant-safe: explicit tenant filter (a worker has no tenant context)
                if tenant is not None else None)
    company_name = ((branding.company_name if branding else '') or (tenant.name if tenant else '')
                    or 'your organisation')

    # Prepare email context
    context = {
        'user': invitation.user,
        'invited_by': invitation.invited_by,
        'signup_url': signup_url,
        'expires_at': invitation.expires_at,
        'company_name': company_name,
    }

    # Render email templates
    subject = f"You've been invited to join {company_name}"

    try:
        html_content = render_to_string('emails/user_invitation.html', context)
        from Tracker.services.core.notifications.render import render_text_template
        text_content = render_text_template('emails/user_invitation.txt', context)
    except Exception as e:
        logger.error(f"Error rendering invitation email templates for invitation {invitation_id}: {e}")
        return {'status': 'error', 'message': f'Template error: {str(e)}'}

    # Send email - autoretry handles SMTP failures
    send_mail(
        subject=subject,
        message=text_content,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[invitation.user.email],
        html_message=html_content,
        fail_silently=False,
    )

    logger.info(f"Successfully sent invitation email to {invitation.user.email}")
    return {
        'status': 'success',
        'invitation_id': invitation_id,
        'user_email': invitation.user.email
    }


@shared_task(ignore_result=True)
def tick_notification_schedules():
    """
    Celery Beat task: scan enabled NotificationSchedules and queue fires
    for any that are due. Runs every 5 minutes via beat_schedule (matches
    the existing notification-dispatch cadence).

    Cross-tenant via `.all_tenants`. Each queued fire re-enters its own
    tenant_context inside `fire_one_schedule`.

    Returns a summary dict for observability — total scanned, queued.
    """
    from django.utils import timezone
    from Tracker.models import NotificationSchedule
    from Tracker.services.core.notifications.schedule import compute_next_fire

    now = timezone.now()
    queued = 0
    scanned = 0

    for sched in (
        NotificationSchedule.all_tenants
        .filter(enabled=True, archived=False)
        .iterator()
    ):
        scanned += 1
        anchor = sched.last_fired_at or sched.created_at
        try:
            next_fire = compute_next_fire(sched, after=anchor)
        except Exception:
            logger.exception(
                "tick_notification_schedules: compute_next_fire failed for %s",
                sched.id,
            )
            continue
        if next_fire <= now:
            fire_one_schedule.delay(str(sched.id))
            queued += 1

    logger.info(
        "tick_notification_schedules: scanned=%d queued=%d",
        scanned, queued,
    )
    return {'status': 'success', 'scanned': scanned, 'queued': queued}


@shared_task(bind=True, max_retries=3, ignore_result=True)
def fire_one_schedule(self, schedule_id):
    """Worker task: fire a single NotificationSchedule by ID.

    Delegates to `services.core.notifications.schedule.fire_schedule()`
    which handles row locking, due-check, last_fired_at update, content
    rendering, and outbox writing.

    `max_retries=3` because celery autoretry on transient DB errors is
    cheap — but `fire_schedule` itself is at-most-once (sets
    last_fired_at BEFORE rendering), so a retry after the lock-and-mark
    phase becomes a no-op via `_lock_and_validate_due` returning None.
    """
    from Tracker.services.core.notifications.schedule import fire_schedule
    try:
        fire_schedule(schedule_id)
    except Exception as exc:
        logger.exception("fire_one_schedule: schedule=%s failed", schedule_id)
        raise self.retry(exc=exc, countdown=60) from exc


@shared_task(ignore_result=True)
def tick_escalations():
    """Celery Beat task: scan pending EscalationInstances whose timer has
    elapsed and queue one `fire_one_escalation` per due instance.

    Cross-tenant via `.all_tenants`. Each queued fire re-enters its own
    tenant_context inside `fire_one_escalation`.

    Runs every minute (CELERY_BEAT_SCHEDULE in settings.py). One
    minute is fine — escalation timers are measured in hours, so the
    sub-minute fan-out tax is small.
    """
    from Tracker.services.core.notifications.escalation import tick_due

    due_ids = tick_due()
    for inst_id in due_ids:
        fire_one_escalation.delay(inst_id)

    logger.info("tick_escalations: queued=%d", len(due_ids))
    return {'status': 'success', 'queued': len(due_ids)}


@shared_task(bind=True, max_retries=3)
def fire_one_escalation(self, instance_id):
    """Worker task: process one EscalationInstance by ID.

    Delegates to `services.core.notifications.escalation.fire_one()` which
    handles row locking (SELECT FOR UPDATE SKIP LOCKED), ack/cancel
    predicate evaluation, step firing, and state advancement.
    """
    from Tracker.services.core.notifications.escalation import fire_one
    try:
        fire_one(instance_id)
    except Exception as exc:
        logger.exception(
            "fire_one_escalation: instance=%s failed", instance_id,
        )
        raise self.retry(exc=exc, countdown=60) from exc


@shared_task(bind=True, max_retries=3)
def advance_lot_task(self, work_order_id, step_id, tenant_id, operator_id=None):
    """Async lot advancement — the deferred path for completing a large load (3d).

    `complete_batch` runs advancement synchronously for small cohorts; for large
    ones it dispatches here so the request stays bounded. Idempotent:
    `try_advance_lot` is safe to re-run, so a retry can't double-advance.
    """
    from Tracker.services.mes.advancement import try_advance_lot

    operator = None
    if operator_id:
        from django.contrib.auth import get_user_model
        with tenant_context(tenant_id):
            operator = get_user_model().objects.filter(id=operator_id).first()
    try:
        try_advance_lot(
            work_order_id=work_order_id,
            step_id=step_id,
            tenant_id=tenant_id,
            operator=operator,
        )
    except Exception as exc:
        logger.exception(
            "advance_lot_task: wo=%s step=%s failed", work_order_id, step_id,
        )
        raise self.retry(exc=exc, countdown=30) from exc


def _queue_notification_send(notification_id):
    """Queue one send. A seam of our own for tests to patch: patching `.delay` on the
    Celery task object corrupts eager-result state for the rest of a test run."""
    send_notification_task.delay(notification_id)


@shared_task(ignore_result=True)
def dispatch_pending_notifications():
    """
    Celery Beat scheduled task to find and dispatch pending notifications.

    This task runs every 5 minutes (CELERY_BEAT_SCHEDULE in settings.py) and:
    1. Finds all NotificationTask records that are ready to send
    2. Queues a send_notification_task for each one

    Note: This task queries across all tenants but doesn't require RLS context
    because it only reads notification IDs and dispatches individual tasks.
    Each dispatched task will set its own tenant context.

    Returns:
        dict with summary of dispatched notifications
    """
    from django.utils import timezone
    from Tracker.models import NotificationTask as NotificationTaskModel

    logger.info("Dispatching pending notifications")

    # Cross-tenant scheduler query. SecureManager auto-scopes to a single
    # tenant via ContextVar; use all_tenants to read IDs across every
    # tenant. Each dispatched task re-enters tenant_context for its own send.
    now = timezone.now()
    # `archived=False`: an archived row is retired. Migration 0046 archived the legacy
    # WEEKLY_REPORT rows but left them PENDING, and without this they were re-sent
    # (and failed) every five minutes, forever.
    ready_notifications = NotificationTaskModel.all_tenants.filter(
        status='PENDING',
        archived=False,
        next_send_at__lte=now
    ).values_list('id', flat=True)

    dispatched_count = 0
    for notification_id in ready_notifications:
        # Queue the send task (will set tenant context from notification)
        _queue_notification_send(notification_id)
        dispatched_count += 1
        logger.info(f"Dispatched notification {notification_id}")

    logger.info(f"Dispatched {dispatched_count} notifications")

    return {
        'status': 'success',
        'dispatched': dispatched_count,
        'timestamp': now.isoformat()
    }


# ============================================================================
# NOTIFICATION CREATION TASKS (Create NotificationTask records for dispatch)
# ============================================================================

# Removed: `create_weekly_report_notifications`.
# Replaced by user-managed personal NotificationSchedule rows. Existing
# legacy subscriptions were migrated in 0046_migrate_weekly_reports.


# A CAPA reminder's cadence by days to due — [more than N days out, every M days], read
# first match (NotificationTask._find_matching_tier): more than 28 days out every 28, more
# than 14 every 7, up to due every 3, overdue daily.
CAPA_REMINDER_TIERS = [[28, 28], [14, 7], [0, 3], [-9999, 1]]


def capa_reminder_interval(days_until_due: int) -> int:
    """The reminder interval for a CAPA due in `days_until_due` days (CAPA_REMINDER_TIERS,
    read as the task reads them)."""
    return next(every for after, every in CAPA_REMINDER_TIERS if days_until_due > after)


@shared_task
def check_capa_reminders():
    """
    Celery Beat scheduled task to create CAPA_REMINDER NotificationTask records.

    Runs daily and creates reminder notifications for CAPAs based on due date proximity.
    Uses escalation tiers:
    - 28+ days out: remind every 28 days
    - 14-28 days out: remind every 7 days
    - 0-14 days out: remind every 3 days
    - Overdue: remind daily

    Returns:
        dict with summary of created notifications
    """
    from django.utils import timezone
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import CAPA, NotificationTask as NotificationTaskModel, Tenant

    logger.info("Checking CAPA reminders")

    created_count = 0
    skipped_count = 0

    capa_ct = ContentType.objects.get_for_model(CAPA)

    # Process each active tenant
    for tenant in Tenant.objects.filter(is_active=True):
        today = tenant_today(tenant)  # this plant's day, not the UTC day
        with tenant_context(tenant.id):
            # Get open CAPAs with due dates and assigned users
            open_capas = CAPA.objects.open().filter(   # CapaQuerySet.open — the one rule
                tenant=tenant,
                assigned_to__isnull=False,
                due_date__isnull=False,
            ).select_related('assigned_to')

            for capa in open_capas:
                if not capa.assigned_to.email:
                    skipped_count += 1
                    continue

                days_until_due = (capa.due_date - today).days
                interval_days = capa_reminder_interval(days_until_due)
                # One reminder per (CAPA, assignee): a reassigned CAPA reminds its new
                # assignee (the old one's is cancelled when it next comes due —
                # validate_capa_send). The reminder reschedules itself by its tiers.
                mine = NotificationTaskModel.objects.filter(
                    notification_type='CAPA_REMINDER',
                    related_content_type=capa_ct,
                    related_object_id=str(capa.id),
                    recipient=capa.assigned_to,
                )
                pending = mine.filter(status='PENDING').first()
                if pending is not None:
                    # Its cadence follows the live due date: a moved due date kept the old
                    # one (daily "overdue" for an extended CAPA, weeks of silence for one
                    # pulled in).
                    deadline = plant_midnight(capa.due_date, tenant)
                    if pending.deadline != deadline:
                        pending.deadline = deadline
                        if pending.last_sent_at:   # a first send is due already
                            pending.next_send_at = pending.calculate_next_send() or pending.next_send_at
                        pending.save(update_fields=['deadline', 'next_send_at', 'updated_at'])
                    skipped_count += 1
                    continue
                # Sent, or skipped because email is off, within the current interval:
                # nothing new yet — with email off a new row was made every day.
                if mine.filter(status__in=('SENT', 'SKIPPED'),
                               updated_at__gte=timezone.now() - timezone.timedelta(days=interval_days)).exists():
                    skipped_count += 1
                    continue

                # Create CAPA reminder notification
                NotificationTaskModel.objects.create(
                    notification_type='CAPA_REMINDER',
                    recipient=capa.assigned_to,
                    channel_type='EMAIL',
                    interval_type='DEADLINE_BASED',
                    # The due date's start on the plant's clock: in the server zone it
                    # was 19:00 the evening before in New York.
                    deadline=plant_midnight(capa.due_date, tenant) if capa.due_date else None,
                    # Its own tiers, so each send schedules the next by days to due
                    # (with none it fell back to daily, forever).
                    escalation_tiers=CAPA_REMINDER_TIERS,
                    status='PENDING',
                    next_send_at=timezone.now(),
                    related_content_type=capa_ct,
                    related_object_id=str(capa.id),
                )
                created_count += 1
                logger.info(f"Created CAPA reminder for {capa.capa_number} (due in {days_until_due} days)")

    logger.info(f"CAPA reminders: {created_count} created, {skipped_count} skipped")

    return {
        'status': 'success',
        'created': created_count,
        'skipped': skipped_count,
    }



@shared_task(bind=True, base=RetryableEmailTask)
def send_approval_request_notification(self, approval_request_id):
    """Send email notifications to all pending approvers.
    Uses RetryableEmailTask for automatic retry with exponential backoff."""
    from .models import ApprovalRequest
    from django.core.mail import send_mail
    from django.conf import settings

    # Initial lookup to get tenant context
    try:
        approval = ApprovalRequest.unscoped.get(id=approval_request_id)  # tenant-safe: learns the tenant (a worker has none)
    except ApprovalRequest.DoesNotExist:
        logger.error(f"ApprovalRequest {approval_request_id} not found")
        return {'status': 'error', 'message': 'Approval request not found'}

    # Run with tenant context for RLS enforcement
    tenant_id = get_tenant_for_object(approval)
    with tenant_context(tenant_id):
        pending_approvers = approval.get_pending_approvers()

        for approver in pending_approvers:
            if approver.email:
                subject = f"Approval Request: {approval.approval_number}"
                message = f"""
You have been assigned to approve: {approval.get_approval_type_display()}

Approval Number: {approval.approval_number}
Requested By: {approval.requested_by.get_full_name() if approval.requested_by else 'System'}
Due Date: {plant_datetime(approval.due_date, approval.tenant_id).strftime('%Y-%m-%d %H:%M') if approval.due_date else 'Not set'}

Reason: {approval.reason or 'No reason provided'}

Please log in to the system to review and respond to this approval request.
                """

                send_mail(
                    subject,
                    message,
                    settings.DEFAULT_FROM_EMAIL,
                    [approver.email],
                    fail_silently=False,
                )

        return {'status': 'success', 'sent_to': len(pending_approvers)}


@shared_task(bind=True, base=RetryableEmailTask)
def send_approval_decision_notification(self, approval_request_id):
    """Send notification to requester when approval is decided.
    Uses RetryableEmailTask for automatic retry with exponential backoff."""
    from .models import ApprovalRequest
    from django.core.mail import send_mail
    from django.conf import settings

    # Initial lookup to get tenant context
    try:
        approval = ApprovalRequest.unscoped.get(id=approval_request_id)  # tenant-safe: learns the tenant (a worker has none)
    except ApprovalRequest.DoesNotExist:
        logger.error(f"ApprovalRequest {approval_request_id} not found")
        return {'status': 'error', 'message': 'Approval request not found'}

    # Run with tenant context for RLS enforcement
    tenant_id = get_tenant_for_object(approval)
    with tenant_context(tenant_id):
        if approval.requested_by and approval.requested_by.email:
            subject = f"Approval Decision: {approval.approval_number}"
            decision = approval.get_status_display()

            message = f"""
Your approval request has been {decision.lower()}.

Approval Number: {approval.approval_number}
Type: {approval.get_approval_type_display()}
Decision: {decision}
Completed At: {plant_datetime(approval.completed_at, approval.tenant_id).strftime('%Y-%m-%d %H:%M') if approval.completed_at else 'N/A'}

You can view the details in the system.
            """

            send_mail(
                subject,
                message,
                settings.DEFAULT_FROM_EMAIL,
                [approval.requested_by.email],
                fail_silently=False,
            )

            return {'status': 'success'}

        return {'status': 'skipped', 'message': 'No email address for requester'}


def _row_safe(sweep: str, row_id, fn) -> bool:
    """Run one row of a beat sweep; True if it went through. A row that raises is logged
    and skipped, so one bad row can't abort the sweep on every tick (the rest of the
    tenants' rows never processed)."""
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001 - one row's failure mustn't stop the sweep
        logger.exception("%s: row %s failed; skipped", sweep, row_id)
        return False


def _sweep_send(subject, message, to_email) -> bool:
    """One email of a cross-tenant sweep; True if it went. A failed send is logged and
    the sweep carries on: retrying the whole sweep re-sent everyone already mailed and
    mailed nobody after the failure. Email off on this deployment: nothing is sent."""
    from django.conf import settings
    from django.core.mail import send_mail
    if not getattr(settings, 'EMAIL_ENABLED', False):
        return False
    try:
        send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [to_email], fail_silently=False)
        return True
    except Exception:  # noqa: BLE001 - one recipient's failure mustn't stop the rest
        logger.exception("sweep email to %s failed: %s", to_email, subject)
        return False


@shared_task(bind=True)
def check_overdue_approvals(self):
    """Daily task to check for overdue approvals and send reminders.
    Uses RetryableEmailTask for automatic retry with exponential backoff.

    This task runs across all tenants, processing each tenant's approvals separately
    to maintain proper tenant isolation.
    """
    from .models import ApprovalRequest, Approval_Status_Type, Tenant
    from django.core.mail import send_mail
    from django.conf import settings
    from django.utils import timezone

    total_reminder_count = 0
    total_overdue_count = 0

    # Process each active tenant separately for RLS compliance
    active_tenants = Tenant.objects.filter(is_active=True)

    for tenant in active_tenants:
        with tenant_context(tenant.id):
            overdue_approvals = ApprovalRequest.objects.filter(
                status=Approval_Status_Type.PENDING,
                due_date__lt=timezone.now(),
                tenant=tenant
            )
            total_overdue_count += overdue_approvals.count()

            for approval in overdue_approvals:
                pending_approvers = approval.get_pending_approvers()

                for approver in pending_approvers:
                    if approver.email:
                        days_overdue = (timezone.now() - approval.due_date).days

                        subject = f"OVERDUE: Approval Request {approval.approval_number}"
                        message = f"""
REMINDER: You have an overdue approval request.

Approval Number: {approval.approval_number}
Type: {approval.get_approval_type_display()}
Due Date: {plant_datetime(approval.due_date, approval.tenant_id).strftime('%Y-%m-%d %H:%M')}
Days Overdue: {days_overdue}

Please respond as soon as possible.
                        """

                        if _sweep_send(subject, message, approver.email):
                            total_reminder_count += 1

    return {
        'status': 'success',
        'reminders_sent': total_reminder_count,
        'overdue_count': total_overdue_count,
        'tenants_processed': active_tenants.count()
    }


@shared_task
def escalate_approvals():
    """
    Check for approvals past escalation_day and create APPROVAL_ESCALATION notifications.

    Creates NotificationTask records which are then dispatched by dispatch_pending_notifications.
    This ensures escalations go through the unified notification system with templates.
    """
    from .models import ApprovalRequest, Approval_Status_Type, NotificationTask as NotificationTaskModel, Tenant
    from django.contrib.contenttypes.models import ContentType
    from django.utils import timezone

    created_count = 0
    skipped_count = 0

    approval_ct = ContentType.objects.get_for_model(ApprovalRequest)

    # Process each active tenant
    for tenant in Tenant.objects.filter(is_active=True):
        today = tenant_today(tenant)  # this plant's day, not the UTC day
        # "Already sent today" = since midnight on the plant's clock (a `__date`
        # lookup would take the day in the server's timezone instead).
        day_start = plant_midnight(today, tenant)
        with tenant_context(tenant.id):
            escalation_approvals = ApprovalRequest.objects.filter(
                status=Approval_Status_Type.PENDING,
                escalation_day__lte=today,
                escalate_to__isnull=False,
                tenant=tenant
            ).select_related('escalate_to')

            for approval in escalation_approvals:
                if not approval.escalate_to.email:
                    skipped_count += 1
                    continue

                # Check if we already sent an escalation today
                already_sent = NotificationTaskModel.objects.filter(
                    notification_type='APPROVAL_ESCALATION',
                    related_content_type=approval_ct,
                    related_object_id=str(approval.id),
                    status='SENT',
                    last_sent_at__gte=day_start
                ).exists()

                if already_sent:
                    skipped_count += 1
                    continue

                # Check for pending escalation already queued
                pending_exists = NotificationTaskModel.objects.filter(
                    notification_type='APPROVAL_ESCALATION',
                    related_content_type=approval_ct,
                    related_object_id=str(approval.id),
                    status='PENDING'
                ).exists()

                if pending_exists:
                    skipped_count += 1
                    continue

                # Create escalation notification
                NotificationTaskModel.objects.create(
                    notification_type='APPROVAL_ESCALATION',
                    recipient=approval.escalate_to,
                    channel_type='EMAIL',
                    interval_type='FIXED',
                    max_attempts=1,  # sent once, not a recurring report
                    status='PENDING',
                    next_send_at=timezone.now(),
                    related_content_type=approval_ct,
                    related_object_id=str(approval.id),
                )
                created_count += 1
                logger.info(f"Created escalation notification for approval {approval.approval_number}")

    logger.info(f"Approval escalations: {created_count} created, {skipped_count} skipped")

    return {
        'status': 'success',
        'created': created_count,
        'skipped': skipped_count,
    }


# send_capa_assignment_notification removed in Phase 6b — replaced by emit()
# of `capa.assigned` from `signals.py:notify_assignment`. See
# `Documents/NOTIFICATION_SYSTEM_DESIGN.md` for the cutover narrative.


@shared_task(bind=True, base=RetryableEmailTask)
def send_capa_task_assignment_notification(self, task_id):
    """Send notification when CAPA task is assigned.
    Uses RetryableEmailTask for automatic retry with exponential backoff."""
    from .models import CapaTasks
    from django.core.mail import send_mail
    from django.conf import settings

    # Cross-tenant lookup to LEARN the tenant (the worker has no context yet);
    # everything after runs inside tenant_context. Using .objects here would raise
    # TenantContextRequired — the chicken-and-egg the tenant_context below resolves.
    try:
        task = CapaTasks.unscoped.get(id=task_id)
    except CapaTasks.DoesNotExist:
        logger.error(f"CapaTasks {task_id} not found")
        return {'status': 'error', 'message': 'Task not found'}

    # Run with tenant context for RLS enforcement
    tenant_id = get_tenant_for_object(task)
    with tenant_context(tenant_id):
        if task.assigned_to and task.assigned_to.email:
            subject = f"CAPA Task Assignment: {task.task_number}"
            message = f"""
You have been assigned a CAPA task.

Task Number: {task.task_number}
CAPA: {task.capa.capa_number}
Type: {task.get_task_type_display()}
Due Date: {task.due_date.strftime('%Y-%m-%d') if task.due_date else 'Not set'}

Description:
{task.description}

Please log in to view details and complete this task.
            """

            send_mail(
                subject,
                message,
                settings.DEFAULT_FROM_EMAIL,
                [task.assigned_to.email],
                fail_silently=False,
            )

            return {'status': 'success'}

        return {'status': 'skipped', 'message': 'No email for assigned user'}


# `send_capa_ready_for_verification_notification` was removed: the
# "CAPA ready for verification" notification now flows through the
# NotificationRule engine via the `capa.ready_for_verification` event
# (emitted from signals.check_capa_ready_for_verification, routed to the
# QA Manager group by a starter rule).


@shared_task(bind=True, base=RetryableEmailTask)
def send_capa_verification_complete_notification(self, capa_id):
    """Notify when CAPA verification is confirmed effective.
    Uses RetryableEmailTask for automatic retry with exponential backoff."""
    from .models import CAPA
    from django.core.mail import send_mail
    from django.conf import settings

    # Cross-tenant lookup to LEARN the tenant (the worker has no context yet);
    # everything after runs inside tenant_context. .objects here would raise
    # TenantContextRequired.
    try:
        capa = CAPA.unscoped.get(id=capa_id)
    except CAPA.DoesNotExist:
        logger.error(f"CAPA {capa_id} not found")
        return {'status': 'error', 'message': 'CAPA not found'}

    # Run with tenant context for RLS enforcement
    tenant_id = get_tenant_for_object(capa)
    with tenant_context(tenant_id):
        recipients = []
        if capa.initiated_by and capa.initiated_by.email:
            recipients.append(capa.initiated_by.email)
        if capa.assigned_to and capa.assigned_to.email:
            recipients.append(capa.assigned_to.email)

        if recipients:
            verification = capa.latest_verification
            verifier = verification.verified_by if verification else None
            subject = f"CAPA Verification Complete: {capa.capa_number}"
            message = f"""
CAPA {capa.capa_number} has been verified as effective and is now {"closed" if capa.status == "CLOSED" else "ready to close"}.

CAPA Number: {capa.capa_number}
Verified By: {(verifier.get_full_name() or verifier.username) if verifier else 'Unknown'}
Result: {verification.get_effectiveness_result_display() if verification else 'N/A'}

{"No further action is needed." if capa.status == "CLOSED" else "You can now close this CAPA."}
            """

            send_mail(
                subject,
                message,
                settings.DEFAULT_FROM_EMAIL,
                list(set(recipients)),
                fail_silently=False,
            )

            return {'status': 'success'}

        return {'status': 'skipped', 'message': 'No recipients'}


@shared_task(bind=True)
def check_overdue_capas(self):
    """Daily task to check for overdue CAPAs and tasks.
    Uses RetryableEmailTask for automatic retry with exponential backoff.

    This task runs across all tenants, processing each tenant's CAPAs separately
    to maintain proper tenant isolation.
    """
    from .models import CAPA, CapaTasks, Tenant
    from django.core.mail import send_mail
    from django.conf import settings

    total_capa_reminders = 0
    total_task_reminders = 0
    total_overdue_capas = 0
    total_overdue_tasks = 0

    # Process each active tenant separately for RLS compliance
    active_tenants = Tenant.objects.filter(is_active=True)

    for tenant in active_tenants:
        today = tenant_today(tenant)  # this plant's day, not the UTC day
        with tenant_context(tenant.id):
            # Overdue: past due and still open (CapaQuerySet.open — live, not closed or
            # cancelled).
            overdue_capas = list(CAPA.objects.open().filter(due_date__lt=today, tenant=tenant))
            total_overdue_capas += len(overdue_capas)

            for capa in overdue_capas:
                if capa.assigned_to and capa.assigned_to.email:
                    days_overdue = (today - capa.due_date).days

                    subject = f"OVERDUE: CAPA {capa.capa_number}"
                    message = f"""
REMINDER: You have an overdue CAPA.

CAPA Number: {capa.capa_number}
Severity: {capa.get_severity_display()}
Due Date: {capa.due_date.strftime('%Y-%m-%d')}
Days Overdue: {days_overdue}

Please complete this CAPA as soon as possible.
                    """

                    if _sweep_send(subject, message, capa.assigned_to.email):
                        total_capa_reminders += 1

            # Check overdue tasks
            # Open tasks of open CAPAs only — the CAPA's own rules (CAPA.objects.open,
            # CAPA.DONE_TASK_STATUSES): a deleted task, or a task of a cancelled or
            # deleted CAPA, nagged daily.
            overdue_tasks = CapaTasks.objects.filter(
                archived=False,
                capa__in=CAPA.objects.open(),
                due_date__lt=today,
                capa__tenant=tenant,
            ).exclude(status__in=CAPA.DONE_TASK_STATUSES)
            total_overdue_tasks += overdue_tasks.count()

            for task in overdue_tasks:
                if task.assigned_to and task.assigned_to.email:
                    days_overdue = (today - task.due_date).days

                    subject = f"OVERDUE: CAPA Task {task.task_number}"
                    message = f"""
REMINDER: You have an overdue CAPA task.

Task Number: {task.task_number}
CAPA: {task.capa.capa_number}
Due Date: {task.due_date.strftime('%Y-%m-%d')}
Days Overdue: {days_overdue}

Please complete this task as soon as possible.
                    """

                    if _sweep_send(subject, message, task.assigned_to.email):
                        total_task_reminders += 1

    return {
        'status': 'success',
        'capa_reminders': total_capa_reminders,
        'task_reminders': total_task_reminders,
        'overdue_capas': total_overdue_capas,
        'overdue_tasks': total_overdue_tasks,
        'tenants_processed': active_tenants.count()
    }


# ============================================================================
# PDF REPORT GENERATION TASKS — moved to Tracker.reports.tasks
# Re-exported below for Celery autodiscover and backwards compatibility.
# ============================================================================


# ============================================================================
# CSV IMPORT TASKS
# ============================================================================

class RetryableImportTask(Task):
    """Base task for import operations with automatic retry."""
    autoretry_for = (ConnectionError, TimeoutError, OSError)
    retry_backoff = True
    retry_backoff_max = 60
    retry_jitter = True
    max_retries = 2
    soft_time_limit = 600  # 10 minutes soft limit
    time_limit = 900  # 15 minutes hard limit


@shared_task(bind=True, base=RetryableImportTask)
def process_import_task(self, rows: List[Dict[str, Any]], model_name: str, mode: str,
                        tenant_id: str, user_id: int, serializer_path: str,
                        api_serializer_path: str | None = None):
    """
    Process CSV/Excel import in background.

    Args:
        rows: List of row dicts from parsed file
        model_name: Target model name
        mode: Import mode ('create', 'update', 'upsert')
        tenant_id: Tenant UUID string
        user_id: User ID who initiated import
        serializer_path: Dotted path to serializer class

    Returns:
        dict with summary and results
    """
    import importlib
    from django.db import transaction
    from Tracker.models import Tenant, User

    logger.info(f"Starting background import: {model_name}, {len(rows)} rows, mode={mode}")

    # Load tenant and user
    try:
        tenant = Tenant.objects.get(id=tenant_id) if tenant_id else None
        user = User.objects.get(id=user_id)
    except (Tenant.DoesNotExist, User.DoesNotExist) as e:
        logger.error(f"Import task failed: {e}")
        return {'status': 'error', 'message': str(e)}

    # Load serializer class
    try:
        # `pkg.mod.Class`, or `viewset:pkg.mod.ViewSet` (see _queue_background_import).
        if serializer_path.startswith('viewset:'):
            # An importer built at runtime: ask the viewset that built it.
            vs_module, vs_name = serializer_path[len('viewset:'):].rsplit('.', 1)
            viewset = getattr(importlib.import_module(vs_module), vs_name)
            serializer_class = viewset().get_csv_import_serializer()
            if serializer_class is None:
                raise AttributeError(serializer_path)
        else:
            module_path, class_name = serializer_path.rsplit('.', 1)
            serializer_class = getattr(importlib.import_module(module_path), class_name)
    except (ValueError, ImportError, AttributeError) as e:
        logger.error(f"Failed to load serializer {serializer_path}: {e}")
        return {'status': 'error', 'message': f'Invalid serializer: {serializer_path}'}

    # The API serializer each row is checked against (see BaseCSVImportSerializer.
    # _check_against_api). Optional only so a task queued before this change still runs.
    api_class = None
    if api_serializer_path:
        try:
            mod_path, cls_name = api_serializer_path.rsplit('.', 1)
            api_class = getattr(importlib.import_module(mod_path), cls_name)
        except (ValueError, ImportError, AttributeError) as e:
            logger.error(f"Failed to load API serializer {api_serializer_path}: {e}")
            return {'status': 'error', 'message': f'Invalid serializer: {api_serializer_path}'}
    # No request in a worker: the context carries who is importing, which is what the
    # serializers' scoping reads.
    from types import SimpleNamespace
    if user is not None and tenant is not None:
        user._current_tenant = tenant   # judged in this tenant, not the home one (hotfix 12/17)
    api_context = {'request': SimpleNamespace(user=user, tenant=tenant, query_params={},
                                              method='POST', data={})}

    # Run with tenant context for RLS enforcement
    with tenant_context(tenant_id):
        # Process rows
        results = []
        created = 0
        updated = 0
        unchanged = 0
        errors = 0

        # Update progress every N rows
        progress_interval = max(1, len(rows) // 20)  # ~5% increments

        with transaction.atomic():
            for i, row in enumerate(rows, start=1):
                if not any(v not in (None, '') for v in row.values()):
                    continue   # a blank line in the sheet, as the inline import skips it
                serializer = serializer_class(
                    data=row,
                    tenant=tenant,
                    user=user,
                    mode=mode,
                    api_serializer_class=api_class,
                    api_context=api_context,
                )

                # A savepoint per row, so one failed row doesn't abort the rest.
                sid = transaction.savepoint()
                try:
                    instance, was_created, warnings = serializer.import_row(row)
                    transaction.savepoint_commit(sid)
                    if was_created:
                        created += 1
                        results.append({'row': i, 'status': 'created', 'id': str(instance.id)})
                    elif getattr(serializer, 'unchanged', False):
                        unchanged += 1
                        results.append({'row': i, 'status': 'unchanged', 'id': str(instance.id)})
                    else:
                        updated += 1
                        results.append({'row': i, 'status': 'updated', 'id': str(instance.id)})

                    if warnings:
                        results[-1]['warnings'] = warnings

                except Exception as e:
                    transaction.savepoint_rollback(sid)
                    errors += 1
                    error_detail = e.detail if hasattr(e, 'detail') else str(e)
                    results.append({'row': i, 'status': 'error', 'errors': error_detail})

                # Progress, written outside the import's transaction (task_progress) so
                # the status endpoint shows it while the import runs.
                if i % progress_interval == 0 or i == len(rows):
                    report_progress(self, {
                        'current': i,
                        'total': len(rows),
                        'created': created,
                        'updated': updated,
                        'errors': errors,
                    })

        logger.info(f"Import complete: {created} created, {updated} updated, {errors} errors")

        return {
            'status': 'completed',
            'summary': {
                'total': len(rows),
                'created': created,
                'updated': updated,
                'unchanged': unchanged,
                'errors': errors,
            },
            'results': results,
        }


@shared_task(bind=True, base=RetryableImportTask)
def run_master_workbook_task(self, rows_by_sheet: Dict[str, List[Dict[str, Any]]],
                             ignored: List[str], tenant_id: str, user_id: int, dry_run: bool):
    """Run a master migration workbook in the background (services.core.master_workbook).

    Takes the parsed rows, not the file: the worker never sees the upload. One
    transaction, as inline — a retry after a dropped connection starts clean.
    """
    from types import SimpleNamespace
    from Tracker.models import Tenant, User
    from Tracker.services.core.master_workbook import run_workbook

    tenant = Tenant.objects.get(id=tenant_id)
    user = User.objects.get(id=user_id)
    # Judged in the tenant it runs for, as TenantMiddleware sets it on a request — left
    # unset, has_tenant_perm read the user's HOME tenant (security hotfix 12/17).
    user._current_tenant = tenant
    # No request in a worker: a stand-in carrying what the viewsets' imports read.
    request = SimpleNamespace(user=user, tenant=tenant, query_params={}, method='POST',
                              data={}, META={}, FILES={})

    def on_sheet(i, n, title):
        report_progress(self, {'current': i, 'total': n, 'sheet': title})

    with tenant_context(tenant_id):
        result = run_workbook(rows_by_sheet, request, dry_run=dry_run, on_sheet=on_sheet)
    result['ignored_sheets'] = ignored
    return result


# Import tasks from Tracker.reports.tasks so Celery's autodiscover picks
# them up when it loads Tracker.tasks. The task is registered under its
# real dotted path (Tracker.reports.tasks.generate_and_email_report);
# this import is only here to trigger that registration.
from Tracker.reports.tasks import generate_and_email_report  # noqa: E402, F401

# Same registration trick for the notification dispatcher's task: without
# this import the WORKER never loads the nested module, so queued
# dispatch_outbox_row messages die with KeyError (the web side can .delay()
# a task it never registered — sending needs no registry, executing does).
from Tracker.services.core.notifications.tasks import dispatch_outbox_row  # noqa: E402, F401
# And the andon's call for a refused start (services/mes/andon.py).
from Tracker.services.mes.andon import notify_start_refused  # noqa: E402, F401


# Thresholds. Not tenant-configurable yet — feature-flag when a real tenant asks.
WORK_ORDER_HOLD_THRESHOLD_HOURS = 48
# Overdue has no grace: a work order is overdue once its expected completion is before
# the plant's today (scan_work_order_holds_and_overdue).


@shared_task(bind=True)
def regenerate_demo_data_task(self, tenant_id: str, acting_user_id: int):
    """Background regenerate-demo-data trigger.

    Hard-refuses on any tenant whose slug isn't 'demo'. The service
    layer also enforces this — defense in depth.
    """
    from Tracker.models import Tenant, User
    from Tracker.services.core.demo_regenerate import (
        regenerate_demo_data,
        DemoRegenerationRefused,
    )

    try:
        tenant = Tenant.objects.get(id=tenant_id)
        acting_user = User.objects.get(id=acting_user_id)
    except (Tenant.DoesNotExist, User.DoesNotExist) as e:
        logger.error(f"regenerate_demo_data_task failed lookup: {e}")
        return {"status": "error", "message": str(e)}

    try:
        result = regenerate_demo_data(tenant, acting_user=acting_user)
    except DemoRegenerationRefused as e:
        logger.error(f"regenerate_demo_data_task refused: {e}")
        return {"status": "refused", "message": str(e)}
    except Exception as e:  # noqa: BLE001 — log and surface
        logger.exception("regenerate_demo_data_task crashed")
        return {"status": "error", "message": str(e)}

    return {"status": "ok", **result}


@shared_task(bind=True)
def bulk_reconcile_users_task(self, rows: List[Dict[str, Any]], tenant_id: str, acting_user_id: int):
    """Background bulk-reconcile of tenant users from a workbook.

    Mirrors the synchronous path in `UserViewSet.bulk_reconcile`: each row
    goes through `reconcile_user_row`, results are aggregated, and the
    Celery result is the same shape the sync endpoint returns (so polling
    consumers don't need a different parser).
    """
    from Tracker.services.core.user_reconcile import reconcile_user_row
    from Tracker.models import Tenant, User
    from Tracker.utils.tenant_context import tenant_context

    try:
        tenant = Tenant.objects.get(id=tenant_id)
        acting_user = User.objects.get(id=acting_user_id)
    except (Tenant.DoesNotExist, User.DoesNotExist) as e:
        logger.error(f"bulk_reconcile_users_task failed lookup: {e}")
        return {"status": "error", "message": str(e)}

    results: List[Dict[str, Any]] = []
    with tenant_context(tenant):
        for i, row in enumerate(rows, start=1):
            try:
                res = reconcile_user_row(row=row, tenant=tenant, acting_user=acting_user)
            except Exception as e:  # noqa: BLE001 - never let one row sink the batch
                res = {"outcome": "error", "error": f"unexpected: {e}"}
            res["row"] = i
            results.append(res)
            if i % 10 == 0:
                report_progress(self, {"current": i, "total": len(rows), "percent": int(i / len(rows) * 100)})

    summary = {
        "total": len(results),
        "created": sum(1 for r in results if r.get("outcome") == "created"),
        "updated": sum(1 for r in results if r.get("outcome") == "updated"),
        "unchanged": sum(1 for r in results if r.get("outcome") == "unchanged"),
        "errors": sum(1 for r in results if r.get("outcome") == "error"),
    }
    return {"summary": summary, "results": results}


@shared_task
def scan_work_order_holds_and_overdue():
    """Hourly scan: emit WORK_ORDER_HELD_TOO_LONG for stale holds and WORK_ORDER_OVERDUE for late WOs.

    Cross-tenant scan; `notify()` requires a per-tenant context so we wrap each
    emission in `tenant_context()`. Each emit is keyed per (hold / work order, plant
    day), so an hourly tick tells once a day, not 24 times.
    """
    from datetime import timedelta
    from django.utils import timezone
    from Tracker.models import Tenant, WorkOrder, WorkOrderHold
    from Tracker.models.order_status_meaning import WO_ENDED
    from Tracker.services.core.notifications import emit
    from Tracker.services.mes.events import (
        WorkOrderHeldPayload,
        WorkOrderOverduePayload,
    )

    now = timezone.now()
    hold_cutoff = now - timedelta(hours=WORK_ORDER_HOLD_THRESHOLD_HOURS)

    # tenant-safe: deliberate cross-tenant sweep; per-row processing
    # below wraps each hold in tenant_context(h['tenant_id']) before
    # touching that tenant's data.
    stale_holds = WorkOrderHold.all_tenants.open().filter(
        placed_at__lte=hold_cutoff,
    ).exclude(
        # An ended order's hold isn't stale work (end_work_order clears it; rows left
        # open before that read as held for good — pattern search 12/17, 3).
        work_order__workorder_status__in=WO_ENDED,
    ).exclude(work_order__archived=True).select_related('work_order').values(
        'id', 'tenant_id', 'work_order_id', 'reason', 'placed_at',
    )

    _, latest_day = _plant_day_bounds()
    today_for = _plant_today_by_tenant()

    held_emitted = 0
    for h in stale_holds:
        with tenant_context(h['tenant_id']):
            wo = WorkOrder.objects.filter(id=h['work_order_id']).first()
            if wo is None:
                continue
            tenant = Tenant.objects.filter(id=h['tenant_id']).first()
            if tenant is None:
                continue
            emit('workorder.held', tenant=tenant, payload=WorkOrderHeldPayload(
                id=str(wo.id),
                tenant_id=str(wo.tenant_id),
                work_order_id=str(wo.id),
                work_order_number=wo.ERP_id or '',
                hold_id=str(h['id']),
                reason=h['reason'] or '',
                placed_at=h['placed_at'],
                hours_open=(
                    (now - h['placed_at']).total_seconds() / 3600.0
                    if h['placed_at'] else None
                ),
            ), idempotency_key=f"workorder.held:{h['id']}:{today_for(h['tenant_id']).isoformat()}")
            held_emitted += 1

    # Overdue: past its expected completion day on ITS plant's clock — due < today, as
    # events and the attention feed read it. The UTC day and `<=` read a New York order
    # overdue all day on its due date, and from 19:00 the evening before (batch 61, 1).
    # Prefiltered to the widest span any plant can be on, then judged per row.
    overdue = WorkOrder.all_tenants.open().filter(
        expected_completion__lt=latest_day,
    ).values('id', 'tenant_id', 'expected_completion')

    overdue_emitted = 0
    for row in overdue:
        if not row['expected_completion'] or row['expected_completion'] >= today_for(row['tenant_id']):
            continue
        with tenant_context(row['tenant_id']):
            wo = WorkOrder.objects.filter(id=row['id']).first()
            if wo is None:
                continue
            tenant = Tenant.objects.filter(id=row['tenant_id']).first()
            if tenant is None:
                continue
            emit('workorder.overdue', tenant=tenant, payload=WorkOrderOverduePayload(
                id=str(wo.id),
                tenant_id=str(wo.tenant_id),
                work_order_id=str(wo.id),
                work_order_number=wo.ERP_id or '',
                expected_completion=(
                    row['expected_completion'].isoformat()
                    if row['expected_completion'] else None
                ),
            ), idempotency_key=f"workorder.overdue:{wo.id}:{today_for(row['tenant_id']).isoformat()}")
            overdue_emitted += 1

    logger.info(
        "scan_work_order_holds_and_overdue: emitted held=%d overdue=%d",
        held_emitted, overdue_emitted,
    )
    return {'held': held_emitted, 'overdue': overdue_emitted}


@shared_task
def recompute_life_status():
    """Celery Beat task: refresh `cached_status` on calendar-based LifeTracking.

    Calendar (shelf-life) life status is wall-clock-derived, but `cached_status`
    is only written on save()/increment — so it goes stale as time passes with no
    write. The `.expired()` / `.warning()` querysets and their API endpoints filter
    on the cached field, so without this sweep they miss time-expired records.
    (The advancement gate reads the live `is_blocked`, so it is unaffected; this
    fixes the cached-field consumers — list endpoints, dashboards, readiness.)
    Cross-tenant read via `.all_tenants`; each refresh runs in its tenant context.
    Returns a summary for observability.
    """
    from Tracker.models import LifeTracking

    updated = 0
    stale = (
        LifeTracking.all_tenants
        .filter(definition__is_calendar_based=True)
        .select_related('definition')
        .iterator()
    )
    for lt in stale:
        def _refresh(lt=lt):
            live = lt.status
            if lt.cached_status == live:
                return False
            with tenant_context(str(lt.tenant_id)):
                LifeTracking.objects.filter(pk=lt.pk).update(cached_status=live)
            return True
        if _row_safe("recompute_life_status", lt.pk, _refresh):
            updated += 1

    logger.info("recompute_life_status: updated=%d", updated)
    return {'status': 'success', 'updated': updated}


@shared_task
def expire_supplier_qualifications():
    """Celery Beat task: flip active SupplierQualifications past their expiry_date
    to EXPIRED. Cross-tenant via `.all_tenants`; each expire runs in its tenant
    context. Returns a summary for observability."""
    from Tracker.models import SupplierQualification
    from Tracker.services.qms import supplier_qualification as svc

    # Prefilter to what could be past expiry on SOME plant's clock, then check each
    # row against its own plant's day.
    _, latest_day = _plant_day_bounds()
    today_for = _plant_today_by_tenant()
    expired = 0
    due = (
        SupplierQualification.all_tenants
        .filter(SupplierQualification.LIVE,
                expiry_date__isnull=False, expiry_date__lt=latest_day)
        .iterator()
    )
    for qual in due:
        if not qual.expiry_date < today_for(qual.tenant_id):
            continue
        def _expire(q=qual):
            with tenant_context(str(q.tenant_id)):
                svc.expire(q)
            return True
        if _row_safe("expire_supplier_qualifications", qual.pk, _expire):
            expired += 1

    logger.info("expire_supplier_qualifications: expired=%d", expired)
    return {'status': 'success', 'expired': expired}


@shared_task
def notify_expiring_qualifications():
    """Celery Beat task: proactively remind on SupplierQualifications approaching
    expiry (within 60 days). The service emits once per 60/30-day window, so daily
    runs don't spam. Cross-tenant via `.all_tenants`; each emit runs in its tenant
    context. Returns a summary for observability."""
    from datetime import timedelta
    from Tracker.models import SupplierQualification
    from Tracker.services.qms import supplier_qualification as svc

    window = timedelta(days=max(svc._EXPIRY_REMINDER_DAYS))
    earliest_day, latest_day = _plant_day_bounds()
    today_for = _plant_today_by_tenant()
    notified = 0
    due = (
        SupplierQualification.all_tenants
        .filter(SupplierQualification.LIVE,
                expiry_date__isnull=False,
                expiry_date__gte=earliest_day, expiry_date__lte=latest_day + window)
        .iterator()
    )
    for qual in due:
        today = today_for(qual.tenant_id)
        if not today <= qual.expiry_date <= today + window:
            continue
        def _notify(q=qual):
            with tenant_context(str(q.tenant_id)):
                return svc.notify_expiring_soon(q)
        if _row_safe("notify_expiring_qualifications", qual.pk, _notify):
            notified += 1

    logger.info("notify_expiring_qualifications: notified=%d", notified)
    return {'status': 'success', 'notified': notified}


@shared_task
def notify_expiring_training():
    """Celery Beat task: proactively remind on TrainingRecords approaching expiry
    (emits training.expiring_soon at the 60/30-day marks) and flag freshly-lapsed
    certs (training.expired). The service emits once per (record, window) so daily
    runs don't spam, and skips records already superseded by a renewal. Cross-tenant
    via `.all_tenants`; each emit runs in its tenant context."""
    from datetime import timedelta
    from Tracker.models import TrainingRecord
    from Tracker.services import training as svc

    ahead = timedelta(days=max(svc._EXPIRY_REMINDER_DAYS))
    behind = timedelta(days=svc._EXPIRED_LOOKBACK_DAYS)
    earliest_day, latest_day = _plant_day_bounds()
    today_for = _plant_today_by_tenant()
    notified = 0
    due = (
        TrainingRecord.all_tenants
        .filter(svc.LIVE_TYPE, archived=False, expires_date__isnull=False,
                expires_date__gte=earliest_day - behind,
                expires_date__lte=latest_day + ahead)
        .select_related('user', 'training_type')
        .iterator()
    )
    for rec in due:
        today = today_for(rec.tenant_id)
        if not today - behind <= rec.expires_date <= today + ahead:
            continue
        def _notify(r=rec):
            with tenant_context(str(r.tenant_id)):
                return svc.notify_expiring_training(r)
        if _row_safe("notify_expiring_training", rec.pk, _notify):
            notified += 1

    logger.info("notify_expiring_training: notified=%d", notified)
    return {'status': 'success', 'notified': notified}


@shared_task
def review_supplier_standings():
    """Celery Beat task (RECOMMEND-ONLY): for each supplier with receiving history,
    read its scorecard and emit `supplier.standing_review` when a qualification review
    is warranted. **Never transitions** a qualification — a human confirms. Cross-tenant
    via `.all_tenants`; each review runs in its tenant context."""
    from Tracker.models import Companies, MaterialLot
    from Tracker.services.qms import supplier_standing as svc
    from Tracker.services.qms.supplier_scorecard import receiving_outcome, scored_lots

    # Suppliers with a receiving outcome on their scorecard (its rules: scored_lots and
    # receiving_outcome), wherever those lots are now.
    lots = scored_lots(MaterialLot.all_tenants.filter(supplier__isnull=False))
    rejected, accepted = receiving_outcome(lots)
    supplier_ids = lots.filter(rejected | accepted).values_list('supplier_id', flat=True).distinct()
    reviewed = 0
    flagged = 0
    # A deleted (archived) supplier isn't reviewed.
    for company in Companies.all_tenants.filter(id__in=list(supplier_ids), archived=False).iterator():
        with tenant_context(str(company.tenant_id)):
            rec = svc.review_and_notify(company)
            reviewed += 1
            if rec.recommended_action != svc.ACTION_NONE:
                flagged += 1

    logger.info("review_supplier_standings: reviewed=%d flagged=%d", reviewed, flagged)
    return {'status': 'success', 'reviewed': reviewed, 'flagged': flagged}


@shared_task
def expire_part_approvals():
    """Celery Beat task: flip active PartApprovals past their expiry_date to
    EXPIRED. Cross-tenant via `.all_tenants`; each expire runs in its tenant
    context. Returns a summary for observability."""
    from Tracker.models import PartApproval
    from Tracker.services.qms import part_approval as svc

    # Prefilter to what could be past expiry on SOME plant's clock, then check each
    # row against its own plant's day.
    _, latest_day = _plant_day_bounds()
    today_for = _plant_today_by_tenant()
    expired = 0
    due = (
        PartApproval.all_tenants
        .filter(PartApproval.LIVE,
                expiry_date__isnull=False, expiry_date__lt=latest_day)
        .iterator()
    )
    for approval in due:
        if not approval.expiry_date < today_for(approval.tenant_id):
            continue
        def _expire(a=approval):
            with tenant_context(str(a.tenant_id)):
                svc.expire(a)
            return True
        if _row_safe("expire_part_approvals", approval.pk, _expire):
            expired += 1

    logger.info("expire_part_approvals: expired=%d", expired)
    return {'status': 'success', 'expired': expired}


@shared_task
def hold_expired_stock():
    """Celery Beat task: put accepted or in-use lots whose shelf life has run out on
    the SHELF_LIFE_EXPIRED hold receipt already uses (receiving_inspection.
    hold_if_expired), so they show as held with a reason rather than as usable stock.
    QA extends (shelf_life.extend_shelf_life clears the hold) or disposes them.
    Idempotent: a held lot is no longer ACCEPTED / IN_USE, so it isn't picked up
    again (user ruling 2026-12-10, reports hunt 2b E1).

    Cross-tenant via `.all_tenants`, prefiltered on the expiration-date mirror, then
    each lot judged by its shelf-life record on ITS plant's day inside its tenant's
    context. Runs hourly so each plant's midnight is caught within the hour."""
    from Tracker.models import MaterialLot
    from Tracker.services.qms.receiving_inspection import hold_if_expired

    _, latest_day = _plant_day_bounds()
    today_for = _plant_today_by_tenant()
    held = 0
    due = (
        MaterialLot.all_tenants
        .filter(archived=False, expiration_date__isnull=False, expiration_date__lte=latest_day)
        .on_hand()   # the shelf as it is — expired lots are what this looks for
        .iterator()
    )
    for lot in due:
        if lot.expiration_date > today_for(lot.tenant_id):
            continue
        with tenant_context(str(lot.tenant_id)):
            if hold_if_expired(lot):   # the shelf-life record's rule decides
                held += 1

    logger.info("hold_expired_stock: held=%d", held)
    return {'status': 'success', 'held': held}
