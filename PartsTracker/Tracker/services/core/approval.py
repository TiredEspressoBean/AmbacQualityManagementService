"""
Approval workflow services.

Covers both `ApprovalRequest` (the parent — approvers, status tallying,
notifications, escalation) and `ApprovalResponse` (decision submission
and delegation). The two aggregates call each other internally (a
submitted response drives the request's status update → cascade to
content object → notification), so they live in one module to keep
that flow visible in one place.

Plain functions; no service class. The per-call `request` or `response`
is the state; nothing is shared across calls.

Sequencing note: `_check_sequential_status` is module-private and only
consumed by `check_approval_status`. Not re-exported.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from Tracker.services.core.clock import tenant_today

logger = logging.getLogger(__name__)

from Tracker.models import (
    Approval_Status_Type,
    ApprovalDecision,
    ApprovalDelegation,
    ApprovalFlows,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalTemplate,
    ApproverAssignment,
    ApproverAssignmentSource,
    GroupApproverAssignment,
    NotificationTask,
    SequenceTypes,
    User,
    VerificationMethod,
)


# =========================================================================
# ApprovalRequest — approver assignment
# =========================================================================

def cancel_approval_request(request: ApprovalRequest) -> ApprovalRequest:
    """Withdraw a request still waiting on its approvers.

    A decided request is a record of who signed what — cancelling it would erase
    that the decision happened, so only PENDING ones can be withdrawn.

    Raises:
        ValueError: the request is no longer pending.
    """
    if request.status != Approval_Status_Type.PENDING:
        raise ValueError(
            f"{request.approval_number} is {request.get_status_display().lower()}; only a "
            "pending approval can be cancelled.")
    request.status = Approval_Status_Type.CANCELLED
    request.save(update_fields=['status'])
    # What it asked about goes back to where it can be edited and submitted again — on
    # every cancel, the DELETE path's too: only the requester's withdraw reverted, so a
    # manager's cancel left a document UNDER_REVIEW or a CAPA PENDING with no request
    # (change-control hunt round 2, plausible).
    revert = _REVERT_ON_WITHDRAW.get(type(request.content_object).__name__)
    if revert is not None:
        revert(request.content_object, request)
    return request


def add_approver(
    request: ApprovalRequest,
    user,
    is_required: bool = True,
    sequence_order=None,
    assignment_source=None,
    assigned_by=None,
):
    """Add an approver with full audit trail."""
    if assignment_source is None:
        assignment_source = ApproverAssignmentSource.MANUAL

    return ApproverAssignment.objects.get_or_create(
        approval_request=request,
        user=user,
        defaults={
            'is_required': is_required,
            'sequence_order': sequence_order,
            'assignment_source': assignment_source,
            'assigned_by': assigned_by,
        }
    )


def remove_approver(request: ApprovalRequest, user):
    """Remove an approver from this request."""
    return ApproverAssignment.objects.filter(
        approval_request=request,
        user=user,
    ).delete()


def set_approvers(
    request: ApprovalRequest,
    users,
    is_required: bool = True,
    assignment_source=None,
    assigned_by=None,
):
    """Replace all approvers of a given type with a new list."""
    if assignment_source is None:
        assignment_source = ApproverAssignmentSource.MANUAL

    ApproverAssignment.objects.filter(
        approval_request=request,
        is_required=is_required,
    ).delete()

    for i, user in enumerate(users):
        ApproverAssignment.objects.create(
            approval_request=request,
            user=user,
            is_required=is_required,
            sequence_order=i if request.sequence_type == SequenceTypes.SEQUENTIAL else None,
            assignment_source=assignment_source,
            assigned_by=assigned_by,
        )


def claim_approval(request: ApprovalRequest, user) -> ApproverAssignment:
    """Claim a group-routed approval: the user self-assigns as its approver.

    Group assignment means "any member may respond"; before a claim, requests
    routed only to a group sit in every member's queue and rot when everyone
    assumes someone else has them. A claim converts that shared eligibility
    into individual ownership (is_required=True → in ALL_REQUIRED flows the
    claimer becomes the completer).

    Only purely group-routed requests are claimable: if any individual
    assignment already exists (template, manual, or a prior claim), adding a
    required approver would change someone else's completion contract.
    """
    if request.status != Approval_Status_Type.PENDING:
        raise ValidationError("Only pending approvals can be claimed.")

    # The requester doesn't take their own request where it can't be self-approved
    # (a life-limit extension, say) — claiming it would only stall it (training walk
    # 2026-11-16). In a sequential request too: a stage they claimed deadlocked it
    # (change-control round 5, 4).
    if request.requested_by_id == user.id and not self_approval_permitted(request, user):
        raise PermissionDenied("You asked for this approval; someone else approves it.")

    if request.sequence_type == SequenceTypes.SEQUENTIAL:
        # A group stage is claimed by its member when it is the open stage.
        from Tracker.services.core.approval_stages import claim_for_turn, turn
        may, group_id, refusal = turn(request, user)
        if not may or group_id is None:
            raise ValidationError(refusal or "You're already an approver at this stage.")
        claim_for_turn(request, user, group_id)
        return request.approver_assignments.get(user=user)

    user_groups = user.get_tenant_groups() if hasattr(user, 'get_tenant_groups') else []
    if not request.group_assignments.filter(group_id__in=[g.id for g in user_groups]).exists():
        raise PermissionDenied("You are not in any group eligible for this approval.")

    if request.approver_assignments.exists():
        raise ValidationError("This approval is already claimed or individually assigned.")

    if request.responses.filter(approver=user).exclude(decision=ApprovalDecision.WITHDRAWN).exists():
        raise ValidationError("You have already responded to this approval.")

    assignment, _created = add_approver(
        request, user,
        is_required=True,
        assignment_source=ApproverAssignmentSource.CLAIMED,
        assigned_by=user,
    )
    return assignment


def _answered_by(user):
    """Exists: `user` has a live answer on the request — a WITHDRAWN one (an approval
    taken back when the draft changed) doesn't count. The one rule for "already
    answered", as claim_approval and get_pending_approvers read it: excluding any
    response dropped users whose only answer was withdrawn from their inbox
    (approvals hunt 2026-12-09, A4)."""
    from django.db.models import Exists, OuterRef
    from Tracker.models import ApprovalDecision, ApprovalResponse
    return Exists(ApprovalResponse.objects  # tenant-safe: correlated to a tenant-scoped request
                  .filter(approval_request=OuterRef('pk'), approver=user)
                  .exclude(decision=ApprovalDecision.WITHDRAWN))


def claimable_approvals(queryset, user):
    """Filter a (tenant-scoped) ApprovalRequest queryset to what `user` can claim:
    PENDING, routed to one of their groups, no individual assignment yet,
    and not already responded to by them — nor their own request, unless it may be
    self-approved."""
    user_groups = user.get_tenant_groups() if hasattr(user, 'get_tenant_groups') else []
    qs = queryset.filter(
        status=Approval_Status_Type.PENDING,
        group_assignments__group_id__in=[g.id for g in user_groups],
        approver_assignments__isnull=True,
    ).annotate(_answered=_answered_by(user)).exclude(_answered=True).distinct()
    own_barred = [r.pk for r in qs.filter(requested_by=user)
                  if not self_approval_permitted(r, user)]
    return qs.exclude(pk__in=own_barred) if own_barred else qs


def pending_approvals_for(queryset, user, tenant=None):
    """Filter a (tenant-scoped) ApprovalRequest queryset to what's waiting on `user` to
    decide: PENDING, routed to them or one of their groups, not yet answered by them —
    leaving out their own request where they may not approve it (PM walk 2026-10-21),
    a group request someone else has claimed (review 2026-12-01), and a sequential
    request whose open stage isn't theirs. One definition, read by the approvals inbox
    endpoint and the "Needs you" list. ``tenant``: whose groups count (default: the
    request's / the user's home tenant)."""
    from django.db.models import Exists, OuterRef, Q
    from Tracker.models import ApprovalDecision, ApprovalResponse, ApproverAssignment
    user_groups = user.get_tenant_groups(tenant) if hasattr(user, 'get_tenant_groups') else []
    group_ids = [g.id for g in user_groups]
    mine = ApproverAssignment.objects.filter(  # tenant-safe: correlated to a tenant-scoped request
        approval_request=OuterRef('pk'), user=user)
    # Claimed = another member of my group took it (Claim) or answered it — not any other
    # assignment: a named or role approver on the request hid it from every group member,
    # common with the default templates (approvals hunt 2026-12-09, A3).
    # A mate in a group THIS request is routed to — the same role row is both one of my
    # groups and one the request names (one filter() call, one join). Matched on all my
    # groups, a multi-role user lost their turn to a mate from a group the request never
    # asked (change-control hunt round 2, K9).
    claimed = ApproverAssignment.objects.filter(  # tenant-safe: correlated to a tenant-scoped request
        approval_request=OuterRef('pk'),
        assignment_source=ApproverAssignmentSource.CLAIMED,
        user__user_roles__group_id__in=group_ids,
        user__user_roles__group__approval_assignments__approval_request=OuterRef('pk'),
    ).exclude(user=user)
    answered_by_mate = (ApprovalResponse.objects  # tenant-safe: correlated to a tenant-scoped request
                        .filter(approval_request=OuterRef('pk'),
                                approver__user_roles__group_id__in=group_ids,
                                approver__user_roles__group__approval_assignments__approval_request=OuterRef('pk'))
                        .exclude(approver=user).exclude(decision=ApprovalDecision.WITHDRAWN))
    qs = (queryset.filter(status=Approval_Status_Type.PENDING)
          .annotate(_mine=Exists(mine), _claimed=Exists(claimed),
                    _mate_answered=Exists(answered_by_mate), _answered=_answered_by(user))
          .filter(Q(_mine=True) | Q(group_assignments__group_id__in=group_ids))
          # Routed to a group I'm in, but taken by someone else in it: theirs now.
          .exclude(Q(_mine=False) & (Q(_claimed=True) | Q(_mate_answered=True)))
          .exclude(_answered=True).distinct())
    own_undecidable = [a.pk for a in qs.filter(requested_by=user)
                       if not self_approval_permitted(a, user)]
    if own_undecidable:
        qs = qs.exclude(pk__in=own_undecidable)
    not_yet = [a.pk for a in qs.filter(sequence_type='SEQUENTIAL') if not a.can_approve(user)]
    if not_yet:
        qs = qs.exclude(pk__in=not_yet)
    return qs


# =========================================================================
# ApprovalRequest — factory
# =========================================================================

def assignable_approvers(request: ApprovalRequest, users) -> list:
    """Who of `users` (Users or ids) may be assigned as a required approver on
    `request` — the one rule for both template paths (create_approval_from_template,
    approval_stages.assign_from_template):

    - working staff only (tenant_membership.active_staff) — named default approvers and
      stage users as well as role members;
    - never the requester where they may not decide it themselves. Assigned, a QA
      Manager who submitted a Regulated PCR was a required approver who could never
      approve, and the request deadlocked (change-control hunt round 3, 4). The template
      allowing self-approval keeps them; so does a CAPA plan's sole approver — nobody
      else among these to decide it (self_approval_permitted's rule)."""
    from Tracker.services.core.tenant_membership import active_staff
    ids = [getattr(u, 'pk', u) for u in users]
    staff = list(active_staff(request.tenant_id).filter(pk__in=ids))
    requester = request.requested_by_id
    if requester is None or requester not in {u.pk for u in staff}:
        return staff
    template = request.get_template()
    if template is not None and template.allow_self_approval:
        return staff
    if _two_person_governs(request):
        return staff   # the author signs as one of two (round 7, 7)
    others = [u for u in staff if u.pk != requester]
    if request.approval_type in SOLE_APPROVER_SELF_APPROVAL_TYPES and not others:
        return staff
    return others


def create_approval_from_template(
    content_object,
    template: ApprovalTemplate,
    requested_by,
    reason: str | None = None,
) -> ApprovalRequest:
    """Create an approval request from a template with auto-assignment.

    Assigns users, groups, and role-based approvers per the template,
    then immediately notifies pending approvers. Notification is done
    here rather than via signal because post_save fires before M2M
    assignments are written.
    """
    tenant = getattr(content_object, 'tenant', None) or getattr(requested_by, 'tenant', None)

    approval = ApprovalRequest.objects.create(
        approval_number=ApprovalRequest.generate_approval_number(tenant),
        tenant=tenant,
        content_object=content_object,
        approval_type=template.approval_type,
        template=template,
        requested_by=requested_by,
        reason=reason,
        flow_type=template.approval_flow_type,
        sequence_type=template.approval_sequence,
        threshold=template.default_threshold if template.approval_flow_type == ApprovalFlows.THRESHOLD else None,
        delegation_policy=template.delegation_policy,
        escalation_day=tenant_today(tenant) + timedelta(days=template.escalation_days) if template.escalation_days else None,
        escalate_to=template.escalate_to,
        due_date=timezone.now() + timedelta(days=template.default_due_days),
    )

    if template.approval_sequence == SequenceTypes.SEQUENTIAL:
        # Ordered stages, copied onto the request (services/core/approval_stages.py).
        from Tracker.services.core.approval_stages import assign_from_template
        assign_from_template(approval, template, tenant)
        notify_approvers(approval)
        return approval

    # Who may be assigned: one rule (assignable_approvers) for the named defaults and the
    # role's members together, so the requester's place is judged against both.
    named = list(template.default_approvers.all())
    role = []
    if template.auto_assign_by_role:
        from Tracker.services.core.tenant_membership import active_role_members
        role = list(active_role_members(tenant, template.auto_assign_by_role))
    allowed = {u.pk for u in assignable_approvers(approval, named + role)}

    set_approvers(
        approval,
        [u for u in named if u.pk in allowed],
        is_required=True,
        assignment_source=ApproverAssignmentSource.TEMPLATE_DEFAULT,
    )

    for group in template.default_groups.all():
        GroupApproverAssignment.objects.create(
            approval_request=approval,
            group=group,
            assignment_source=ApproverAssignmentSource.TEMPLATE_GROUP,
        )

    for user in role:
        if user.pk in allowed:
            add_approver(
                approval,
                user,
                is_required=True,
                assignment_source=ApproverAssignmentSource.TEMPLATE_GROUP,
            )

    notify_approvers(approval)
    return approval


# =========================================================================
# ApprovalRequest — status resolution
# =========================================================================

def check_approval_status(request: ApprovalRequest):
    """Classify an approval request's current status from its responses.

    Returns (status, pending_approvers).
    Any rejection short-circuits to REJECTED regardless of flow type.
    """
    responses = request.responses.all()

    if responses.filter(decision=ApprovalDecision.REJECTED).exists():
        return (Approval_Status_Type.REJECTED, [])

    approvals = responses.filter(decision=ApprovalDecision.APPROVED)

    if request.sequence_type == SequenceTypes.SEQUENTIAL:
        return _check_sequential_status(request, approvals)

    if request.flow_type == ApprovalFlows.ANY:
        if approvals.exists():
            return (Approval_Status_Type.APPROVED, [])
        return (Approval_Status_Type.PENDING, list(request.get_pending_approvers()))

    if request.flow_type == ApprovalFlows.THRESHOLD:
        threshold = request.threshold or 0
        if threshold > 0 and approvals.count() >= threshold:
            return (Approval_Status_Type.APPROVED, [])
        return (Approval_Status_Type.PENDING, list(request.get_pending_approvers()))

    # Default: ALL_REQUIRED (parallel)
    approved_by = set(approvals.values_list('approver_id', flat=True))
    required = set(request.required_approvers.values_list('id', flat=True))
    pending_ids = required - approved_by

    if not pending_ids:
        return (Approval_Status_Type.APPROVED, [])

    pending = User.objects.filter(id__in=pending_ids)
    return (Approval_Status_Type.PENDING, list(pending))


def _check_sequential_status(request: ApprovalRequest, approvals):
    """Sequential: approved once every stage is done (services/core/approval_stages)."""
    from Tracker.services.core.approval_stages import open_stage, pending_users
    if open_stage(request) is None:
        return (Approval_Status_Type.APPROVED, [])
    return (Approval_Status_Type.PENDING, pending_users(request))


def update_approval_status(request: ApprovalRequest) -> ApprovalRequest:
    """Recompute status from responses and persist it. Saving a changed status
    cascades it to the content object, through the handle_approval_decision
    receiver — once. This used to cascade a second time here too, harmless for a
    document or CAPA (the same fields rewritten) but fatal for a process, whose
    second approve() refused it as no longer pending."""
    new_status, _pending = check_approval_status(request)

    if new_status != request.status:
        request.status = new_status
        if new_status in [Approval_Status_Type.APPROVED, Approval_Status_Type.REJECTED]:
            request.completed_at = timezone.now()
        request.save()

    return request


def trigger_content_object_update(request: ApprovalRequest, status):
    """Cascade the approval outcome to the referenced content object.

    Delegates to `apply_approval_decision_to_content_object` — kept for
    backward compatibility with callers that imported this name directly.
    """
    apply_approval_decision_to_content_object(request, status)


def apply_approval_decision_to_content_object(request: ApprovalRequest, status):
    """Cascade an APPROVED or REJECTED decision to the content object.

    Handles content-object types:
    - Documents: sets status/approved_by/approved_at or reverts to DRAFT.
    - CAPA: sets approval_status/approved_by/approved_at, or REJECTED — still
      required, so the plan gate holds until a new request is approved.
    - Processes: delegates to the model's approve()/reject_approval()
      methods (those models manage their own state machine).
    - ProcessChangeRequest: fires `approve_pcr` (which runs rebase +
      creates PCO) on APPROVED; `reject_pcr` on REJECTED. This is the
      load-bearing path for REGULATED-mode change control —
      `/api/process-change-requests/{id}/approve/` becomes a finalizer
      that only succeeds after signatures complete, but the actual
      state transition is automatic on signature completion.
    - ProcessChangeOrder: fires `mark_pco_approved` on APPROVED. PCN
      release follows on PCO implementation, which is a separate gate.

    No-op when `content_object` is None or an unrecognised type.
    """
    obj = request.content_object
    if not obj:
        return

    # Archive is the soft-delete signal that says "this row is no
    # longer participating in workflows". Running the cascade against
    # it would corrupt the state of a record that shouldn't be active
    # in any approval pipeline. Skip uniformly across content types,
    # logging so the attempted cascade is visible in observability.
    if getattr(obj, 'archived', False):
        logger.warning(
            "Skipping approval cascade for archived %s id=%s (AR=%s)",
            type(obj).__name__, getattr(obj, 'pk', None), request.pk,
        )
        return

    obj_type = type(obj).__name__

    if obj_type == 'Documents':
        if status == Approval_Status_Type.APPROVED:
            obj.status = 'APPROVED'
            obj.approved_by = request.get_primary_approver()
            obj.approved_at = request.completed_at
            obj.save(update_fields=['status', 'approved_by', 'approved_at'])
        elif status == Approval_Status_Type.REJECTED:
            obj.status = 'DRAFT'
            obj.save(update_fields=['status'])

    elif obj_type == 'CAPA':
        if status == Approval_Status_Type.APPROVED:
            obj.approval_status = 'APPROVED'
            obj.approved_by = request.get_primary_approver()
            obj.approved_at = request.completed_at
            obj.save(update_fields=['approval_status', 'approved_by', 'approved_at'])
        elif status == Approval_Status_Type.REJECTED:
            # approval_required stays: a rejected plan still needs one, and the plan gate
            # (capa_plan_refusal) holds the work until it is approved. Clearing it
            # opened the gate on a rejection (change-control hunt round 4, 1).
            # Re-submission reads only the status (request_capa_approval).
            obj.approval_status = 'REJECTED'
            obj.save(update_fields=['approval_status', 'updated_at'])

    elif obj_type == 'LifeTracking' and request.approval_type == 'LIFE_LIMIT_EXTENSION':
        # Approved: the item's hard limit is raised. Rejected: the asked-for limit drops.
        from Tracker.services.life_tracking.extension import decided
        if status in (Approval_Status_Type.APPROVED, Approval_Status_Type.REJECTED):
            decided(obj, request, approved=status == Approval_Status_Type.APPROVED)

    elif obj_type == 'QualityReports' and request.approval_type == 'RECEIVING_ACCEPT_INCOMPLETE':
        # Approved: the lot is accepted, its report left without a verdict. Rejected:
        # nothing changes — the lot stays under inspection.
        if status == Approval_Status_Type.APPROVED:
            from Tracker.services.qms.receiving_inspection import complete_accept_incomplete
            complete_accept_incomplete(obj, request.get_primary_approver())

    elif obj_type == 'PartApproval':
        # Part-approval gate (PPAP / FAI): a completed approval grants the
        # (part_type, supplier) record. Rejection suspends it so it can be
        # re-opened. State transitions live in services.qms.part_approval.
        from Tracker.services.qms import part_approval as part_approval_svc
        if status == Approval_Status_Type.APPROVED:
            part_approval_svc.grant(obj, user=request.get_primary_approver())
        elif status == Approval_Status_Type.REJECTED:
            part_approval_svc.suspend(
                obj, user=request.get_primary_approver(),
                reason='Rejected during approval.',
            )

    elif obj_type == 'Processes':
        if status == Approval_Status_Type.APPROVED:
            obj.approve(user=request.get_primary_approver())
        elif status == Approval_Status_Type.REJECTED:
            obj.reject_approval()

    elif obj_type == 'ProcessChangeRequest':
        # Lazy import to avoid a circular dependency with change_control
        # services (which import from core).
        from Tracker.services.change_control.process_change import (
            approve_pcr, reject_pcr, PcrOutOfDate,
            resolve_change_control_mode,
        )
        approver = request.get_primary_approver()
        if status == Approval_Status_Type.APPROVED:
            try:
                # Mode must come from the tenant, not the SIMPLIFIED
                # default — for REGULATED tenants the PCO created here
                # must stay DRAFT awaiting its own author/approve
                # cycle, not auto-approve.
                approve_pcr(
                    obj, user=approver, approval_request=request,
                    mode=resolve_change_control_mode(obj.tenant),
                )
            except PcrOutOfDate:
                # The routing moved on while signatures were being collected.
                # Roll BOTH the PCR back to UNDER_REVIEW and the
                # ApprovalRequest back to PENDING — leaving the AR at
                # APPROVED would let the REGULATED `/approve/` gate
                # immediately re-fire `approve_pcr` and loop on the
                # same refusal with no escape path for the engineer.
                # Its author brings it up to date (a fresh draft on the
                # current routing), which withdraws the signatures given:
                # they were collected against the prior baseline.
                obj.status = obj.Status.UNDER_REVIEW
                obj.save(update_fields=['status', 'updated_at'])
                request.status = Approval_Status_Type.PENDING
                request.completed_at = None
                request.save(update_fields=['status', 'completed_at', 'updated_at'])
            except ValueError as exc:
                # Still under review: a real refusal (an empty change — round 4, 6). The
                # answer that completed the request is refused with the reason, rather
                # than the request reading APPROVED over a change that wasn't. Judged on
                # the row as stored: approve_pcr sets APPROVED in memory before the call
                # that failed, which read as a replay (change-control round 7, 5).
                obj.refresh_from_db(fields=['status'])
                if obj.status in (obj.Status.SUBMITTED, obj.Status.UNDER_REVIEW):
                    raise ValidationError(str(exc)) from exc
                # Otherwise a replay over a change that already moved on (the
                # single-click path approving before its request closes). Logged.
                logger.exception(
                    "PCR cascade transition failed for AR %s / PCR %s",
                    request.pk, obj.pk,
                )
        elif status == Approval_Status_Type.REJECTED:
            reject_pcr(obj, user=approver, reason='Rejected during signature collection.')

    elif obj_type == 'ProcessChangeOrder':
        from Tracker.services.change_control.process_change import (
            mark_pco_approved, cancel_pco,
        )
        approver = request.get_primary_approver()
        if status == Approval_Status_Type.APPROVED:
            try:
                mark_pco_approved(obj, user=approver, approval_request=request)
            except ValueError as exc:
                # The order still DRAFT is a real refusal (separation of duties, its
                # request not approved): say so, rather than leave the request APPROVED
                # over a draft order (change-control round 4, 7). Judged on the row as
                # stored, as the PCR branch is (round 7, 5's sibling).
                obj.refresh_from_db(fields=['status'])
                if obj.status == obj.Status.DRAFT:
                    raise ValidationError(str(exc)) from exc
                logger.exception(
                    "PCO cascade transition failed for AR %s / PCO %s",
                    request.pk, obj.pk,
                )
        elif status == Approval_Status_Type.REJECTED:
            cancel_pco(obj, user=approver, reason='Rejected during signature collection.')


# =========================================================================
# ApprovalRequest — notifications & escalation
# =========================================================================

def notify_approvers(request: ApprovalRequest):
    """Send a notification task to each pending approver."""
    from Tracker.services.core.notification import enqueue_approval_notification

    for approver in request.get_pending_approvers():
        enqueue_approval_notification(approver, request)


def notify_status_change(request: ApprovalRequest, new_status):
    """Notify the requester that a decision has been made.

    Falls back to the approved object's assignee when there is no
    requester on record. The FK is nullable for two legitimate reasons —
    the requesting account was deleted, or a system process opened the
    request (a tripped quality gate raising a CAPA or a REQUIRE_APPROVAL,
    where recording the incidental tripping user as requester would be a
    mis-attribution). Those system-raised requests still have someone
    accountable for the work: the assignee. Telling nobody the outcome
    would leave a rejected approval sitting unread on a record its owner
    is waiting on.

    Still a no-op when neither exists — without that guard the
    NotificationTask insert hits a NOT NULL constraint and the raw DB
    error aborts the approver's response submission.
    """
    from Tracker.services.core.notification import enqueue_decision_notification

    recipient = request.requested_by
    if recipient is None:
        # `assigned_to` is the ownership field on the objects that get
        # system-raised approvals (CAPA); absent on others (e.g.
        # StepGateFiring), where there is no owner to tell and the
        # approvers are themselves the actors.
        recipient = getattr(request.content_object, 'assigned_to', None)
    if recipient is None:
        logger.info(
            "Skipping decision notification for AR %s - no requester and no "
            "assignee on the approved object",
            request.pk,
        )
        return
    enqueue_decision_notification(recipient, request)


def escalate_approval(request: ApprovalRequest):
    """Queue an escalation notification for the configured escalate_to user.

    No-op when no escalate_to is configured on the request.
    """
    if not request.escalate_to:
        return

    from Tracker.services.core.notification import enqueue_escalation_notification

    enqueue_escalation_notification(request.escalate_to, request)


# =========================================================================
# ApprovalResponse — submission and delegation
# =========================================================================

# A CAPA plan's approval may fall back to self-approval when the requester is the only
# one who can approve it: one QA Manager, no Production Manager (user, 2026-10-20).
SOLE_APPROVER_SELF_APPROVAL_TYPES = ('CAPA_MAJOR', 'CAPA_CRITICAL', 'CAPA_APPROVAL')


def other_eligible_approvers(approval_request: ApprovalRequest, approver):
    """Working staff other than `approver` who could approve this request: its assigned
    approvers and the members of its approver groups. The tenant's working staff
    (tenant_membership.active_staff) — a suspended member counted, so a sole QA
    Manager couldn't self-approve a Major/Critical CAPA (change-control hunt round 2,
    K3; the copy batch 19's A1 missed)."""
    from django.db.models import Q
    from Tracker.services.core.tenant_membership import active_staff
    group_ids = list(approval_request.group_assignments.values_list('group_id', flat=True))
    return (active_staff(approval_request.tenant_id)
            .filter(Q(user_roles__group_id__in=group_ids)
                    | Q(approval_assignments__approval_request=approval_request))
            .exclude(pk=approver.pk).distinct())


def _two_person_governs(approval_request) -> bool:
    """A change's request or order approval in REGULATED mode: the two-person rule decides
    it (process_change.two_person_refusal, at completion) — the author may sign as one of
    the two, whatever the template's self-approval flag says (user rulings 2026-12-16 and
    2026-12-17; change-control round 7, 7 and 9)."""
    from Tracker.services.change_control.process_change import (
        TWO_PERSON_APPROVAL_TYPES, two_person_applies,
    )
    return (approval_request.approval_type in TWO_PERSON_APPROVAL_TYPES
            and two_person_applies(approval_request.tenant))


def self_approval_permitted(approval_request: ApprovalRequest, approver) -> bool:
    """Whether the requester may decide their own request (always with a justification).

    The template's allow_self_approval permits it outright, as does the two-person rule
    on a REGULATED change order (_two_person_governs). A CAPA plan's approval also
    permits it when nobody else can approve — otherwise a QA Manager in a shop with no
    second approver could never get her own CAPA past the plan gate."""
    template = approval_request.get_template()
    if template and template.allow_self_approval:
        return True
    if _two_person_governs(approval_request):
        return True
    # Accepting a lot on an unfinished sample: someone holding that authority approves
    # their own request in one step (user decision 2026-11-10, N14).
    if approval_request.approval_type == 'RECEIVING_ACCEPT_INCOMPLETE':
        from Tracker.services.qms.receiving_inspection import can_accept_incomplete
        return can_accept_incomplete(approver, approval_request.tenant)
    return (approval_request.approval_type in SOLE_APPROVER_SELF_APPROVAL_TYPES
            and not other_eligible_approvers(approval_request, approver).exists())


# One unit: the response, the request's new status and the cascade onto its object. A
# cascade that refused (approve_process on a routing the validator rejects) left the
# request saved APPROVED and the object stranded — the viewset caught the error, the
# request committed (change-control hunt round 2, plausible). Now the refusal rolls the
# whole answer back before the caller sees it.
@transaction.atomic
def submit_approval_response(
    approval_request: ApprovalRequest,
    approver,
    decision,
    comments: str | None = None,
    signature_data: str | None = None,
    signature_meaning: str | None = None,
    password: str | None = None,
    ip_address: str | None = None,
    require_signature: bool = False,
    decided_at=None,
    delegate_to=None,
) -> ApprovalResponse:
    """Record an approval decision with signature capture + password
    re-auth. After creating the response, recomputes the parent
    request's status (which may cascade to the content object).

    A rejection always needs its reason. `require_signature` makes an approval
    need a drawn signature and the approver's password: the API passes it, since a
    person approving through it signs. In-process callers (seeds) record what they
    did, which is NONE when no password was given. `decided_at` is for seeds
    recording a past decision; the API never passes it.

    Raises:
        PermissionDenied: approver is not authorized for this request.
        ValidationError: duplicate response, self-approval not permitted
            (or insufficient justification), a rejection without a reason, a
            missing signature, or password verification failed or throttled.

    A DELEGATED decision hands the approver's place to `delegate_to` (required) through
    delegate_approval — it is never a final answer: recorded as one, it was dropped on the
    floor with nobody assigned, and a group-only ALL_REQUIRED request then APPROVED with
    no approval (approvals hunt 2026-12-09, A5).
    """
    if decision == ApprovalDecision.DELEGATED:
        # One guarded path (delegate_approval), the endpoint's as well as this one.
        response = (approval_request.responses.filter(approver=approver).first()
                    or ApprovalResponse(tenant=approval_request.tenant,
                                        approval_request=approval_request, approver=approver))
        return delegate_approval(response, delegate_to, comments)

    sequential = approval_request.sequence_type == SequenceTypes.SEQUENTIAL
    claim_group = None
    stage_before = None
    if sequential and decision in (ApprovalDecision.APPROVED, ApprovalDecision.REJECTED):
        # Out-of-sequence approval or rejection is refused, not just discouraged
        # (21 CFR 11.10(f); user decision 2026-10-29).
        from Tracker.services.core.approval_stages import open_stage, turn
        may, claim_group, refusal = turn(approval_request, approver)
        if not may:
            if approval_request.is_eligible_somewhere(approver):
                raise ValidationError(refusal)
            raise PermissionDenied("You are not authorized to approve this request")
        stage_before = open_stage(approval_request)
    elif not approval_request.can_approve(approver):
        raise PermissionDenied("You are not authorized to approve this request")

    existing = ApprovalResponse.objects.filter(  # tenant-safe: scoped by the request FK
        approval_request=approval_request,
        approver=approver,
    ).first()
    if existing is not None and existing.decision != ApprovalDecision.WITHDRAWN:
        raise ValidationError("You have already responded to this approval")
    if approval_request.status != Approval_Status_Type.PENDING:
        raise ValidationError(f"{approval_request.approval_number} is "
                              f"{approval_request.get_status_display().lower()}; it takes no more responses.")

    is_self_approval = (approval_request.requested_by == approver)
    if is_self_approval:
        if not self_approval_permitted(approval_request, approver):
            if approval_request.approval_type in SOLE_APPROVER_SELF_APPROVAL_TYPES:
                raise ValidationError(
                    "You requested this approval, and someone else can decide it — "
                    "it waits for them.")
            raise ValidationError("Self-approval is not permitted for this approval type")
        if not comments or len(comments.strip()) < 10:
            raise ValidationError("Justification required for self-approval (minimum 10 characters)")

    if decision == ApprovalDecision.REJECTED and not (comments or '').strip():
        raise ValidationError("Say why you are rejecting it.")

    if require_signature and decision == ApprovalDecision.APPROVED:
        if not signature_data:
            raise ValidationError("Sign to approve.")
        if not password:
            raise ValidationError("Enter your password to approve.")

    verification_method = VerificationMethod.NONE
    verified_at = None
    if password:
        # Throttled like every other re-authentication, so an open session isn't a
        # password oracle.
        from Tracker.services.core.second_person import verify_own_password
        refusal = verify_own_password(tenant=approval_request.tenant, user=approver,
                                      password=password, throttle_prefix='approval_reauth')
        if refusal:
            raise ValidationError(refusal)
        verification_method = VerificationMethod.PASSWORD
        verified_at = timezone.now()

    if claim_group is not None:
        # A group member answering the open stage claims it in the same act.
        from Tracker.services.core.approval_stages import claim_for_turn
        claim_for_turn(approval_request, approver, claim_group)

    fields = dict(
        decision=decision,
        comments=comments,
        signature_data=signature_data,
        signature_meaning=signature_meaning,
        verified_at=verified_at,
        verification_method=verification_method,
        ip_address=ip_address,
        self_approved=is_self_approval,
    )
    with transaction.atomic():
        if existing is not None:
            # Answering again after withdrawing: the same row (one response per approver),
            # the withdrawn answer kept in its RecordEdit and the audit log — and the new
            # answer, with the comment it replaces, kept beside it.
            from Tracker.models import RecordEdit
            RecordEdit.objects.create(
                tenant=existing.tenant, content_type=ContentType.objects.get_for_model(ApprovalResponse),
                object_id=existing.id, field_name='decision', old_value=ApprovalDecision.WITHDRAWN,
                new_value=decision,
                reason=(f"Answered again (earlier comment: {existing.comments})" if existing.comments
                        else "Answered again"),
                edited_by=approver)
            for k, v in fields.items():
                setattr(existing, k, v)
            existing.decision_date = decided_at or timezone.now()
            existing.save()
            response = existing
        else:
            when = decided_at or timezone.now()
            response = ApprovalResponse.objects.create(
                approval_request=approval_request, approver=approver,
                decision_date=when, created_at=when, **fields)
        # The two-person rule bites at signing (change-control round 7, 9 follow-up): an
        # answer that would complete a change's request with no approval from anyone but
        # its author is refused, the answer undone — refused only later, in the cascade,
        # the request had read APPROVED over a change still under review.
        if decision == ApprovalDecision.APPROVED and _two_person_governs(approval_request):
            completing, _ = check_approval_status(approval_request)
            if completing == Approval_Status_Type.APPROVED:
                from Tracker.services.change_control.process_change import two_person_refusal
                refusal = two_person_refusal(approval_request.content_object, approval_request)
                if refusal:
                    raise ValidationError(refusal)

    update_approval_status(approval_request)
    if (sequential and decision == ApprovalDecision.APPROVED
            and approval_request.status == Approval_Status_Type.PENDING):
        # The next stage hears about it only when it opens.
        from Tracker.services.core.approval_stages import open_stage
        stage_after = open_stage(approval_request)
        if stage_after is not None and (stage_before is None or stage_after.order != stage_before.order):
            notify_approvers(approval_request)
    return response


def withdraw_response(response: ApprovalResponse, user, reason: str) -> ApprovalResponse:
    """An approver takes back their own response while the request is still open (user
    decision 2026-10-26, Corrections #17) — to answer differently, or not yet. The
    answer given and the reason are kept as a RecordEdit of `decision`; the approver is
    waited on again and may respond anew.

    Raises:
        PermissionDenied: not the approver's own response.
        ValidationError: no reason, the request is decided, or nothing to withdraw.
    """
    from Tracker.models import RecordEdit
    reason = (reason or '').strip()
    if response.approver_id != getattr(user, 'id', None):
        raise PermissionDenied("Only the approver can withdraw their own response.")
    if not reason:
        raise ValidationError("Say why the response is being withdrawn.")
    with transaction.atomic():
        # Read fresh and locked: the request may have been decided since this response
        # was loaded, and a decided request's responses stand.
        request = ApprovalRequest.objects.select_for_update().get(pk=response.approval_request_id)  # tenant-safe: .objects auto-scopes
        response.refresh_from_db()
        if request.status != Approval_Status_Type.PENDING:
            raise ValidationError(f"{request.approval_number} is {request.get_status_display().lower()}; "
                                  "a decided request's responses stand.")
        if response.decision not in (ApprovalDecision.APPROVED, ApprovalDecision.REJECTED):
            raise ValidationError("There is no answer here to withdraw.")
        if request.sequence_type == SequenceTypes.SEQUENTIAL:
            from Tracker.services.core.approval_stages import withdraw_refusal
            refusal = withdraw_refusal(request, response.approver_id)
            if refusal:
                raise ValidationError(refusal)
        RecordEdit.objects.create(
            tenant=response.tenant, content_type=ContentType.objects.get_for_model(ApprovalResponse),
            object_id=response.id, field_name='decision', old_value=response.decision,
            new_value=ApprovalDecision.WITHDRAWN, reason=reason, edited_by=user)
        response.decision = ApprovalDecision.WITHDRAWN
        response.save(update_fields=['decision'])
    return response


def withdraw_approval_request(request: ApprovalRequest, user, reason: str) -> ApprovalRequest:
    """The requester takes back a request still waiting on its approvers — to change
    what was submitted, then submit again. The reason is kept as a RecordEdit of
    `status`. A document under review goes back to draft so it can be edited.

    Raises:
        PermissionDenied: not the requester.
        ValidationError: no reason.
        ValueError: the request is no longer pending.
    """
    from Tracker.models import RecordEdit
    reason = (reason or '').strip()
    if request.requested_by_id != getattr(user, 'id', None):
        raise PermissionDenied("Only the person who asked for this approval can withdraw it.")
    if not reason:
        raise ValidationError("Say why the request is being withdrawn.")
    with transaction.atomic():
        request = ApprovalRequest.objects.select_for_update().get(pk=request.pk)  # tenant-safe: .objects auto-scopes
        cancel_approval_request(request)   # reverts what it asked about (one rule)
        RecordEdit.objects.create(
            tenant=request.tenant, content_type=ContentType.objects.get_for_model(ApprovalRequest),
            object_id=request.id, field_name='status', old_value=Approval_Status_Type.PENDING,
            new_value=Approval_Status_Type.CANCELLED, reason=reason, edited_by=user)
    return request


# What a withdrawn request gives back to the thing it asked about: back to where it can
# be edited and submitted again. One rule per content type — a Process stayed PENDING_
# APPROVAL and a PCR stayed SUBMITTED, both stuck, when only documents and life limits
# were handled (approvals hunt 2026-12-09, A7).

def _revert_document(obj, request) -> None:
    if obj.status == 'UNDER_REVIEW':
        obj.status = 'DRAFT'
        obj.save(update_fields=['status'])


def _revert_life_tracking(obj, request) -> None:
    # A withdrawn life-limit extension: the asked-for limit drops.
    if request.approval_type == 'LIFE_LIMIT_EXTENSION':
        from Tracker.services.life_tracking.extension import decided
        decided(obj, request, approved=False)


def _revert_process(obj, request) -> None:
    if obj.status == 'PENDING_APPROVAL':
        obj.status = 'DRAFT'
        obj.save(update_fields=['status', 'updated_at'])


def _revert_pcr(obj, request) -> None:
    if obj.status in ('SUBMITTED', 'UNDER_REVIEW'):
        obj.status = 'DRAFT'
        obj.save(update_fields=['status', 'updated_at'])


def _revert_capa(obj, request) -> None:
    # A withdrawn plan approval: back to where request_capa_approval can run again — it
    # refuses PENDING, so the CAPA was stuck awaiting a request that no longer existed
    # (change-control hunt round 2, K4). approval_required stays: it still needs one.
    if obj.approval_status == 'PENDING':
        obj.approval_status = 'NOT_REQUIRED'
        obj.save(update_fields=['approval_status', 'updated_at'])


# Every content type whose submit moves it (status → under review / pending). Part
# approvals and supplier qualifications stay PENDING through their request and resubmit
# freely; a gate firing's request is the system's, not withdrawn; an order's (PCO)
# leaves it DRAFT.
_REVERT_ON_WITHDRAW = {
    'CAPA': _revert_capa,
    'Documents': _revert_document,
    'LifeTracking': _revert_life_tracking,
    'Processes': _revert_process,
    'ProcessChangeRequest': _revert_pcr,
}


@transaction.atomic
def delegate_approval(response: ApprovalResponse, delegatee, reason: str):
    """Hand an approval on (user ruling 2026-12-10: a plain hand-off, as QMS practice
    has it). The delegate takes the delegator's exact seat — the same stage, required or
    optional as it was, and the group it covered when the delegator held it for one — so
    the request's quorum and sign-off count don't change. The delegator's response is
    recorded as DELEGATED: a hand-off record, never a vote.

    The one guarded path, for submit_approval_response's DELEGATED answer and the
    ApprovalResponse delegate endpoint alike. The seat is taken BEFORE the hand-off is
    recorded: saving the DELEGATED response recomputes the request, and an ALL_REQUIRED
    one with no named approver then APPROVED on nobody's approval.

    Raises ValidationError (readable) when it can't be delegated, PermissionDenied when
    the delegator holds no seat on it."""
    from Tracker.services.core.tenant_membership import active_staff
    request = response.approval_request
    delegator = response.approver
    reason = (reason or '').strip()
    if request.status != Approval_Status_Type.PENDING:
        raise ValidationError(f"{request.approval_number} is "
                              f"{request.get_status_display().lower()}; it can't be delegated.")
    delegatee_id = getattr(delegatee, 'pk', delegatee)
    delegatee = (active_staff(request.tenant_id).filter(pk=delegatee_id).first()
                 if delegatee_id else None)
    if delegatee is None:
        raise ValidationError("Choose who to delegate this approval to — someone on staff here.")
    if delegatee.pk == delegator.pk:
        raise ValidationError("You can't delegate an approval to yourself.")
    # A saved answer (pk is a uuid7 default, set before saving: ask the row's state).
    if not response._state.adding and response.decision != ApprovalDecision.WITHDRAWN:
        raise ValidationError("You have already responded to this request.")
    if request.delegation_policy == ApprovalDelegation.DISABLED:
        raise ValidationError("Delegation not allowed for this approval type")
    if not reason:
        raise ValidationError("Say why you're handing this approval on.")
    who = delegatee.get_full_name() or delegatee.get_username()
    if delegatee.pk == request.requested_by_id and not self_approval_permitted(request, delegatee):
        raise ValidationError(f"{who} asked for this approval; it can't be handed to them.")
    if not delegatee.has_tenant_perm('respond_to_approval', request.tenant):
        raise ValidationError(f"{who} can't approve requests here.")
    # Already on it: assigned, or answered (anything but a withdrawn answer). A hand-off
    # back to its delegator, or onto someone who already answered, filled the seat with
    # an earlier answer (change-control hunt round 4, 2c).
    if (request.approver_assignments.filter(user=delegatee).exists()
            or request.responses.filter(approver=delegatee)
               .exclude(decision=ApprovalDecision.WITHDRAWN).exists()):
        raise ValidationError(f"{who} is already an approver on this request.")
    # A member of a group routed on the request is on it too: handed a seat, they could
    # be the only cover of their own group's stage as well (round 6, 4c).
    from Tracker.models import UserRole
    routed = set(request.group_assignments.values_list('group_id', flat=True))
    if routed and UserRole.objects.filter(  # tenant-safe: the delegate's own roles
            user=delegatee, group_id__in=routed).exists():
        raise ValidationError(f"{who} is in a group this request is routed to, so is already "
                              "on it; choose someone else.")
    # A requester who may not decide the request holds no seat to hand on (round 6, 4b) —
    # the guard claim_approval has.
    if delegator.pk == request.requested_by_id and not self_approval_permitted(request, delegator):
        raise PermissionDenied("You asked for this approval; you can't hand a seat on it on.")

    original, order, is_required, groups = _delegators_seat(request, delegator)
    ApproverAssignment.objects.create(
        approval_request=request, user=delegatee, is_required=is_required,
        sequence_order=order, assignment_source=ApproverAssignmentSource.DELEGATION,
        assigned_by=delegator, delegated_from=original,
        for_group_id=groups[0] if groups else None,
        covers_groups=[str(g) for g in groups])
    if original is not None:
        original.delete()

    response.decision = ApprovalDecision.DELEGATED
    response.delegated_to = delegatee
    response.comments = reason
    response.save()
    # The normal ask, to the delegate only.
    from Tracker.services.core.notification import enqueue_approval_notification
    enqueue_approval_notification(delegatee, request)
    return response


def delegations(request) -> dict:
    """{delegate's user id: {'on_behalf_of': delegator's name, 'reason': why}} — the
    request's hand-offs, for showing "B — on behalf of A" beside the delegate."""
    out = {}
    for r in (request.responses.filter(decision=ApprovalDecision.DELEGATED,
                                       delegated_to__isnull=False)
              .select_related('approver')):
        name = r.approver.get_full_name() or r.approver.get_username()
        out[r.delegated_to_id] = {'on_behalf_of': name, 'reason': r.comments or ''}
    return out


def _delegators_seat(request, delegator):
    """(their assignment or None, stage order, required, group covered) — the seat
    `delegator` holds on `request`. Named, role-assigned or claimed: their assignment,
    and the group it covers — recorded, or the stage's group they're a member of, which
    their presence covered and which the delegate now covers instead (round 4, 2a: a
    sole QA Manager's hand-off left the group unclaimed with nobody to claim it).
    Answering for a group with no assignment: that group, at its stage — required in a
    sequential stage, optional in a parallel request, where a group member's answer
    never counted toward ALL_REQUIRED (round 4, 2d: the quorum stays as it was).
    PermissionDenied when they hold none."""
    from Tracker.models import UserRole
    from Tracker.services.core.approval_stages import FINAL, open_stage
    theirs = set(UserRole.objects.filter(user=delegator)  # tenant-safe: the delegator's own roles
                 .values_list('group_id', flat=True))
    mine = request.approver_assignments.filter(user=delegator).first()
    if mine is not None:
        # Exactly the groups this seat covered (round 6, 4a): the ones it was bound to,
        # else every group at its stage the delegator's presence covered — several, or
        # none — never one picked of several, and never more by the delegate's membership.
        if mine.covers_groups is not None:
            groups = list(mine.covers_groups)
        elif mine.for_group_id:
            groups = [mine.for_group_id]
        else:
            groups = list(request.group_assignments.filter(
                group_id__in=theirs, sequence_order=mine.sequence_order)
                .values_list('group_id', flat=True))
        return mine, mine.sequence_order, mine.is_required, groups
    # No assignment: only a group seat that is still open — unclaimed and uncovered, at
    # the OPEN stage — is theirs to hand on. A group at a finished stage, or one someone
    # already holds, added a required seat nobody needed (change-control round 5, 3).
    from Tracker.services.core.approval_stages import _members, _unclaimed_groups
    sequential = request.sequence_type == SequenceTypes.SEQUENTIAL
    st = open_stage(request)
    open_groups = _unclaimed_groups(st, _members(st.group_ids)) if st is not None else []
    gid = next((g for g in open_groups if g in theirs), None)
    if gid is None:
        raise PermissionDenied("You don't hold a seat on this request.")
    # Parallel: optional beside named required approvers, whose answers decide it; required
    # when nobody else is, or ALL_REQUIRED over no one approved it on the hand-off alone.
    required = sequential or not request.approver_assignments.filter(is_required=True).exists()
    return None, (None if st.order == FINAL else st.order), required, [gid]
