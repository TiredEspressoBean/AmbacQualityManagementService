"""
CAPA aggregate services.

Business operations for CAPA, CapaTasks, and CapaVerification. Phase 3b
extraction from model methods — the model methods now delegate here so
logic lives in one place.

Function signatures take model instances rather than IDs, matching how
the callers (viewsets, tests, the model methods themselves) already
operate. Callers run inside a request or TenantTestCase, so auto-scoping
provides tenant safety. Services are plain functions for now;
SecureService-style base class is a Phase 5 decision.
"""
from __future__ import annotations

import logging

from django.core.exceptions import ValidationError
from django.utils import timezone
from Tracker.services.core.clock import tenant_today

from Tracker.models import (
    ApprovalRequest,
    ApprovalTemplate,
    CAPA,
    CapaStatus,
    CapaStatusTransition,
    CapaTaskCompletionMode,
    CapaTaskStatus,
    CapaTaskType,
    CapaTaskAssignee,
    CapaTasks,
    CapaVerification,
    EffectivenessResult,
    RcaReviewStatus,
)

# Refusal when effectiveness is checked against a root cause nobody verified.
ROOT_CAUSE_UNVERIFIED = "The root cause must be verified before effectiveness can be checked"


def transition_capa(capa: CAPA, new_status, user, notes: str | None = None) -> CAPA:
    """
    Transition a CAPA to a new status with validation.

    Valid transitions:
        OPEN -> IN_PROGRESS, CANCELLED
        IN_PROGRESS -> PENDING_VERIFICATION, CANCELLED
        PENDING_VERIFICATION -> CLOSED, IN_PROGRESS (reopen), CANCELLED
        CLOSED -> (terminal)
        CANCELLED -> (terminal)

    Args:
        capa: CAPA instance to transition
        new_status: Target status (CapaStatus enum value or string)
        user: User performing the transition
        notes: Optional notes/reason for the transition

    Raises:
        ValueError: If transition is not allowed or requirements not met
    """
    # Normalize new_status to enum value (accept string or enum)
    if isinstance(new_status, str):
        try:
            new_status = CapaStatus[new_status]
        except KeyError:
            new_status = CapaStatus(new_status.lower())

    allowed_transitions = {
        CapaStatus.OPEN: [CapaStatus.IN_PROGRESS, CapaStatus.CANCELLED],
        CapaStatus.IN_PROGRESS: [CapaStatus.PENDING_VERIFICATION, CapaStatus.CANCELLED],
        CapaStatus.PENDING_VERIFICATION: [
            CapaStatus.CLOSED,
            CapaStatus.IN_PROGRESS,
            CapaStatus.CANCELLED,
        ],
        CapaStatus.CLOSED: [],
        CapaStatus.CANCELLED: [],
    }

    current = CapaStatus(capa.status) if isinstance(capa.status, str) else capa.status
    allowed = allowed_transitions.get(current, [])

    if new_status not in allowed:
        raise ValueError(
            f"Cannot transition from {current.value} to {new_status.value}. "
            f"Allowed transitions: {[s.value for s in allowed]}"
        )

    # Validate requirements for specific transitions
    if current == CapaStatus.OPEN and new_status == CapaStatus.IN_PROGRESS:
        # Work begins only once the plan is approved (ruling 2026-10-20: QA Manager
        # approval gates Major/Critical CAPAs). The status reached In progress beside
        # "needs approval before work can begin" (walk 2026-12-02). Containment is
        # tasks, worked regardless.
        if capa_plan_refusal(capa):
            raise ValueError(
                f"This {capa.get_severity_display()} CAPA needs QA Manager approval before "
                f"work begins; containment can go ahead.")
    if new_status == CapaStatus.PENDING_VERIFICATION:
        if not capa.rca_complete():
            raise ValueError("Cannot move to PENDING_VERIFICATION: RCA not completed")
        if not capa.rca_verified():
            raise ValueError(ROOT_CAUSE_UNVERIFIED)

    if new_status == CapaStatus.CLOSED:
        blockers = capa.get_blocking_items()
        if blockers:
            raise ValueError(f"Cannot close CAPA: {', '.join(blockers)}")

    capa.status = new_status.value
    if new_status == CapaStatus.CLOSED:
        capa.completed_date = tenant_today(capa.tenant)
    capa.save()

    # tenant auto-filled from ContextVar via SecureModel.save() — no
    # need for explicit tenant= here. The ContextVar equals capa.tenant
    # in normal flow (middleware/tenant_context set it to the current
    # request/task tenant).
    CapaStatusTransition.objects.create(
        capa=capa,
        from_status=current.value,
        to_status=new_status.value,
        transitioned_by=user,
        notes=notes or '',
    )
    return capa


def capa_plan_refusal(capa) -> str | None:
    """Why the CAPA's plan can't be worked yet, or None if it can.

    A Major/Critical CAPA's plan is approved by a QA Manager (user, 2026-10-20;
    Production Manager removed 2026-10-28):
    while its approval is PENDING or was REJECTED, corrective and preventive work and
    the root-cause analysis wait. Containment never waits — stopping the immediate
    harm can't hang on a sign-off — so callers check this for everything else. A CAPA
    that needs no approval (no template, or a minor severity) is never held.

    One rule (change-control hunt round 3, 1): a CAPA that needs approval and isn't
    APPROVED is held, whatever its status — withdrawing a pending request puts it back
    to "required, not requested" (approval._revert_capa), and the gate, which held only
    PENDING / REJECTED, opened."""
    if capa is None or not capa.approval_required or capa.approval_status == 'APPROVED':
        return None
    if capa.approval_status == 'REJECTED':
        return (f"{capa.capa_number}'s plan was rejected; revise it and request approval "
                f"again. Only containment can be worked until it's approved.")
    if capa.approval_status == 'PENDING':
        return (f"{capa.capa_number}'s plan is awaiting approval (a QA Manager). Only "
                f"containment can be worked until then.")
    return (f"{capa.capa_number} needs plan approval; request it. Only containment can be "
            f"worked until it's approved.")


def self_verification_switch_refusal(user, capa, new_value) -> str | None:
    """Why `user` may not set the CAPA's allow_self_verification to `new_value`, or None.

    The switch lets the CAPA's own people verify its effectiveness, so it is a QA
    call (verify_capa: QA Manager, Tenant Admin), not anyone who can edit the CAPA.
    A QA holder may set it on a CAPA they own (user, 2026-10-28): in a shop with one
    QA Manager there is nobody else. `capa` is None on create."""
    current = capa.allow_self_verification if capa is not None else False
    if bool(new_value) == current or user.has_tenant_perm('verify_capa'):
        return None
    return "Only QA (who can verify CAPAs) can change whether this CAPA allows self-verification."


def open_capa_tasks(tasks):
    """The tasks in `tasks` (a CapaTasks queryset, already scoped) still to do: live, not
    completed or cancelled (CAPA.DONE_TASK_STATUSES), on a CAPA still open
    (CapaQuerySet.open). The one rule Needs you, My tasks, ?overdue and the overdue
    sweep read — a cancelled task, or one of a cancelled CAPA, stayed on lists forever."""
    return (tasks.filter(archived=False, capa__in=CAPA.unscoped.open())  # tenant-safe: narrows `tasks`, already scoped
            .exclude(status__in=CAPA.DONE_TASK_STATUSES))


def task_work_refusal(task) -> str | None:
    """`capa_plan_refusal` for working a task: containment is always workable."""
    if task.task_type == CapaTaskType.CONTAINMENT:
        return None
    return capa_plan_refusal(task.capa)


def complete_capa_task(
    task: CapaTasks,
    user,
    notes: str,
    signature_data: str | None = None,
    password: str | None = None,
) -> CapaTasks:
    """
    Complete a CAPA task with validation.

    Behavior depends on task.completion_mode:
        SINGLE_OWNER: Task completed directly
        ANY_ASSIGNEE: Any one assignee can complete
        ALL_ASSIGNEES: All assignees must complete

    If task.requires_signature is True, signature_data and password are
    required and the password is verified against the user's credentials.

    Raises:
        ValueError: If signature requirements are unmet or password invalid
    """
    # A finished task is a record: completing it again rewrote who did it and when; a
    # cancelled one isn't work (quality hunt 2026-12-09, P3).
    if task.status == CapaTaskStatus.COMPLETED:
        raise ValueError(f"{task.task_number} is already completed.")
    if task.status == CapaTaskStatus.CANCELLED:
        raise ValueError(f"{task.task_number} was cancelled; it can't be completed.")
    refusal = task_work_refusal(task)
    if refusal:
        raise ValueError(refusal)

    if task.requires_signature:
        if not signature_data:
            raise ValueError("Signature is required for this task")
        if not password:
            raise ValueError("Password is required for identity verification")
        from Tracker.services.core.second_person import verify_own_password
        refusal = verify_own_password(tenant=task.tenant, user=user, password=password,
                                      throttle_prefix='capa_task_reauth')
        if refusal:
            raise ValueError(refusal)

    if task.completion_mode == CapaTaskCompletionMode.SINGLE_OWNER:
        task.status = CapaTaskStatus.COMPLETED
        task.completed_date = tenant_today(task.tenant)
        task.completed_by = user
        task.completion_notes = notes
        if task.requires_signature:
            task.completion_signature = signature_data
        task.save()
    else:
        # Multi-assignee modes use CapaTaskAssignee rows. tenant is
        # auto-filled by SecureModel.save() on the create branch.
        # tenant-safe: scoped via task FK (CapaTask is tenant-scoped)
        assignee, _ = CapaTaskAssignee.objects.get_or_create(
            task=task,
            user=user,
        )
        assignee.status = CapaTaskStatus.COMPLETED
        assignee.completed_at = timezone.now()
        assignee.completion_notes = notes
        assignee.save()

        assignees = task.assignees.all()

        if task.completion_mode == CapaTaskCompletionMode.ANY_ASSIGNEE:
            if assignees.filter(status=CapaTaskStatus.COMPLETED).exists():
                task.status = CapaTaskStatus.COMPLETED
                task.completed_date = tenant_today(task.tenant)
                task.completed_by = user
                if task.requires_signature:
                    task.completion_signature = signature_data
        elif task.completion_mode == CapaTaskCompletionMode.ALL_ASSIGNEES:
            total = assignees.count()
            completed = assignees.filter(status=CapaTaskStatus.COMPLETED).count()
            if total > 0 and completed == total:
                task.status = CapaTaskStatus.COMPLETED
                task.completed_date = tenant_today(task.tenant)
                task.completed_by = user
                if task.requires_signature:
                    task.completion_signature = signature_data

        if task.status == CapaTaskStatus.COMPLETED:
            task.save()

    # Phase 3 TODO: next-stage notification trigger (currently noop in both
    # the old model method and here).
    return task


def verify_capa_effectiveness(
    verification: CapaVerification,
    user,
    confirmed: bool,
    notes: str,
    verification_date=None,
) -> CapaVerification:
    """
    Complete the verification step for a CAPA.

    ``verification_date`` is when the verification was done — the company's record of
    it, which may be earlier than today (verified by others while the QA manager was
    away: user decision 2026-11-10, N6). Not in the future, not before the CAPA was
    opened; today when omitted. The audit log keeps when it was entered.

    If confirmed=True, closes the CAPA and logs a status transition.
    If confirmed=False, moves the CAPA back to IN_PROGRESS, marks RCA
    for review, and creates a follow-up CORRECTIVE task due in 30 days.

    Raises:
        ValidationError: Self-verification rules violated (user is the
            initiator/assignee and either self-verification is disabled
            or justification notes are insufficient).
    """
    capa = verification.capa

    # A decided verification is the record of that decision: re-verifying it rewrote the
    # result and, via the API, could reopen a CLOSED CAPA (Corrections #16). A new check
    # is a new verification.
    if verification.effectiveness_decided_at is not None:
        raise ValidationError(
            "This verification has already been decided "
            f"({verification.get_effectiveness_result_display()}). Record a new verification "
            "rather than changing this one.")
    if capa.status == CapaStatus.CLOSED:
        raise ValidationError("This CAPA is closed; its effectiveness has been decided.")
    # A cancelled CAPA has no effectiveness to judge: confirming closed it, not effective
    # reopened it (quality hunt 2026-12-09, B).
    if capa.status == CapaStatus.CANCELLED:
        raise ValidationError("This CAPA was cancelled; there is no effectiveness to verify.")

    # Effectiveness is checked against a verified cause — recording it here closed or
    # reopened the CAPA whatever its RCA said, so the transition gate alone was
    # walkable-around.
    if not capa.rca_verified():
        raise ValidationError(ROOT_CAUSE_UNVERIFIED)

    today = tenant_today(capa.tenant)
    if verification_date is None:
        verification_date = today
    if verification_date > today:
        raise ValidationError("The verification date can't be in the future.")
    if capa.initiated_date and verification_date < capa.initiated_date:
        raise ValidationError(
            f"The verification date can't be before the CAPA was opened "
            f"({capa.initiated_date:%Y-%m-%d}).")

    if confirmed:
        # Confirming closes the CAPA, so it answers to the close gate: closing through
        # transition_capa refused open tasks and an unapproved plan, and this path closed
        # past both (hunt #5). The verification blockers are this very act.
        refusal = capa_plan_refusal(capa)
        if refusal:
            raise ValidationError(refusal)
        open_tasks = capa._open_tasks().count()
        if open_tasks:
            raise ValidationError(
                f"Cannot close CAPA: {open_tasks} task(s) still pending. Complete them before "
                f"confirming effectiveness.")

    # Self-verification check
    is_self_verification = (user == capa.initiated_by or user == capa.assigned_to)
    if is_self_verification:
        if not capa.allow_self_verification:
            raise ValidationError("Self-verification is not permitted for this CAPA")
        if not notes or len(notes.strip()) < 10:
            raise ValidationError(
                "Justification required for self-verification (minimum 10 characters)"
            )

    verification.verified_by = user
    verification.verification_date = verification_date
    verification.effectiveness_result = (
        EffectivenessResult.CONFIRMED if confirmed else EffectivenessResult.NOT_EFFECTIVE
    )
    verification.effectiveness_decided_at = timezone.now()
    verification.verification_notes = notes
    verification.self_verified = is_self_verification
    verification.save()

    old_status = capa.status

    if verification.effectiveness_result == EffectivenessResult.CONFIRMED:
        capa.status = CapaStatus.CLOSED
        # Closed when its effectiveness was verified, which may be an earlier day.
        capa.completed_date = verification_date
        capa.save(update_fields=['status', 'completed_date'])

        CapaStatusTransition.objects.create(
            capa=capa,
            from_status=old_status,
            to_status=CapaStatus.CLOSED,
            transitioned_by=user,
            notes=f"Effectiveness verified: {notes}" if notes else "Effectiveness verified",
        )
    else:
        rca = capa.rca_records.first()
        if rca:
            rca.rca_review_status = RcaReviewStatus.REQUIRED
            # The cause didn't hold: reopen it for review. Left VERIFIED, the RCA stayed
            # locked and rca_verified() true, so the CAPA went back to verification with
            # the cause never re-reviewed (round-3 #3). The audit log keeps who verified it.
            from Tracker.models.qms import RootCauseVerificationStatus
            rca.root_cause_verification_status = RootCauseVerificationStatus.UNVERIFIED
            rca.root_cause_verified_by = None
            rca.root_cause_verified_at = None
            rca.save()

        capa.status = CapaStatus.IN_PROGRESS
        capa.save()

        CapaStatusTransition.objects.create(
            capa=capa,
            from_status=old_status,
            to_status=CapaStatus.IN_PROGRESS,
            transitioned_by=user,
            notes=(
                f"Effectiveness not confirmed, reopened for review: {notes}"
                if notes
                else "Effectiveness not confirmed, reopened for review"
            ),
        )

        # Create follow-up task (task_number auto-generated by CapaTasks.save()).
        # tenant auto-filled from ContextVar.
        CapaTasks.objects.create(
            capa=capa,
            task_type=CapaTaskType.CORRECTIVE,
            description=f"Review and update RCA due to failed verification: {notes}",
            assigned_to=capa.assigned_to,
            due_date=tenant_today(capa.tenant) + timezone.timedelta(days=30),
        )

    return verification


logger = logging.getLogger(__name__)

# A severity's own template, if the tenant keeps one. Either way CAPA_APPROVAL is the
# fallback, so a tenant that only keeps the generic template is routed exactly as before.
_SEVERITY_TEMPLATE_TYPE = {
    'CRITICAL': 'CAPA_CRITICAL',
    'MAJOR': 'CAPA_MAJOR',
}


def capa_approval_template(capa: CAPA) -> ApprovalTemplate | None:
    """The approval template for this CAPA: its severity's own (CAPA_CRITICAL /
    CAPA_MAJOR) when the tenant has a current one, else the generic CAPA_APPROVAL.
    None when the tenant keeps neither."""
    types = [_SEVERITY_TEMPLATE_TYPE[capa.severity]] if capa.severity in _SEVERITY_TEMPLATE_TYPE else []
    types.append('CAPA_APPROVAL')
    for approval_type in types:
        # tenant-safe: SecureManager .objects auto-scopes to the current tenant
        template = ApprovalTemplate.default_for(approval_type)
        if template is not None:
            return template
    return None


PLAN_APPROVAL_SEVERITIES = ('CRITICAL', 'MAJOR')


def capa_severity_set(capa: CAPA, previous_severity=None, *, created: bool) -> ApprovalRequest | None:
    """The one rule for a CAPA's severity being set (created, or changed by any path):
    a CAPA created at, or RAISED into, Major / Critical needs its plan approved — the
    approval is requested (auto_request_capa_approval) unless one was already requested.
    Ruled edge cases (12/29): already APPROVED and raised Major -> Critical keeps its
    approval; lowered while PENDING leaves the request (a QA Manager may withdraw it).
    Raising an existing CAPA requested nothing before."""
    if created and (capa.approval_required or capa.approval_status not in ('', None, 'NOT_REQUIRED')):
        # A new CAPA starts with no approval, whatever was sent (an import, a direct
        # create): approval moves only through the approval service.
        type(capa).unscoped.filter(pk=capa.pk).update(  # tenant-safe: this CAPA's own row (a create may run with no context)
            approval_required=False, approval_status='NOT_REQUIRED')
        capa.approval_required, capa.approval_status = False, 'NOT_REQUIRED'
    if capa.severity not in PLAN_APPROVAL_SEVERITIES:
        return None
    if not created and previous_severity in PLAN_APPROVAL_SEVERITIES:
        return None   # already at a level that needed approval: not a raise into it
    # Only an open CAPA asks: a closed or cancelled one has no plan left to approve
    # (ruling 12/29).
    if not created and not capa.is_open:
        return None
    # Requested already = an approval PENDING, APPROVED or REJECTED. A withdrawn request
    # (approval_required left True, status back to NOT_REQUIRED) is not one: a later raise
    # asks again (ruling 12/29). On create, any incoming state was reset above.
    if not created and capa.approval_status in ('PENDING', 'APPROVED', 'REJECTED'):
        return None
    return auto_request_capa_approval(capa)


def auto_request_capa_approval(capa: CAPA) -> ApprovalRequest | None:
    """Create an approval request for a Critical/Major CAPA at creation time.

    The template follows severity (see `capa_approval_template`). A tenant with no
    CAPA approval template has chosen not to approve CAPA plans, so the CAPA goes
    ahead without one and this returns None — logged, not refused. Used by the
    post_save signal so the signal body stays thin.

    Sets approval_required=True and approval_status='PENDING' on the CAPA
    after creating the request.
    """
    template = capa_approval_template(capa)
    if template is None:
        logger.warning(
            "No CAPA approval template configured for tenant %s; %s (%s) proceeds "
            "without an approval request.",
            capa.tenant_id, capa.capa_number, capa.severity,
        )
        return None

    approval_request = ApprovalRequest.create_from_template(
        content_object=capa,
        template=template,
        requested_by=capa.initiated_by,
        reason=f"CAPA Approval: {capa.capa_number} - {capa.get_severity_display()}",
    )

    capa.approval_required = True
    capa.approval_status = 'PENDING'
    capa.save(update_fields=['approval_required', 'approval_status'])

    return approval_request


def request_capa_approval(capa: CAPA, user) -> ApprovalRequest:
    """Create an ApprovalRequest for a CAPA.

    Uses the template for the CAPA's severity (see `capa_approval_template`),
    spins up an approval request via `ApprovalRequest.create_from_template`,
    and flips the CAPA's approval fields to PENDING.

    Raises:
        ValueError: CAPA already approved / approval already pending /
            template not configured.
    """
    if capa.approval_status == 'APPROVED':
        raise ValueError("CAPA is already approved")
    if capa.approval_status == 'PENDING':
        raise ValueError("CAPA approval is already pending")

    template = capa_approval_template(capa)
    if template is None:
        raise ValueError(
            "No CAPA approval template is configured. Add one in approval templates."
        )

    approval_request = ApprovalRequest.create_from_template(
        content_object=capa,
        template=template,
        requested_by=user,
        reason=f"CAPA Approval: {capa.capa_number} - {capa.get_severity_display()}",
    )

    capa.approval_required = True
    capa.approval_status = 'PENDING'
    capa.save(update_fields=['approval_required', 'approval_status'])

    return approval_request
