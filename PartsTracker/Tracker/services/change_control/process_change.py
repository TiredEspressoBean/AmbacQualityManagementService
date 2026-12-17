"""
Process change control lifecycle services — PCR → PCO → PCN.

These services orchestrate state transitions across the three-stage
artifact chain. Validation rules and side effects (ApprovalRequest
creation, version creation, WO migration, PCN auto-generation) live
here, not on the model. Models hold data and `__str__` / `is_open`
accessors only.

Mode-conditional behavior:

- SIMPLIFIED: PCO and PCN auto-generate from upstream approvals/
  implementations and downstream services proceed without separate
  signature collection.
- REGULATED: PCO requires explicit author + approve gates with
  separation-of-duties enforcement. PCN requires explicit release.

Mode is passed as a parameter — the viewset layer reads tenant config
to determine which to pass. Tenants in REGULATED mode that haven't
configured PCO_APPROVAL templates will get a clear ValueError at the
PCO approval transition. PCN release is currently a state flip — no
approval template required — but the REGULATED contract allows a
future PCN_RELEASE workflow without changing call sites.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from Tracker.models import (
    ApprovalRequest,
    ApprovalTemplate,
    Processes,
    ProcessChangeRequest,
    ProcessChangeOrder,
    ProcessChangeNotice,
    ProcessChangeMigrationDisposition,
    ProcessStatus,
    WorkOrder,
)
from Tracker.services.change_control.diff import compute_process_diff, diff_has_changes
from Tracker.services.change_control.impact_analysis import (
    list_affected_workorders,
    snapshot_affected_workorders,
)
from Tracker.services.change_control.sequencing import next_artifact_number
from Tracker.services.mes.processes import (
    approve_process,
    create_new_process_version,
)


# ---------------------------------------------------------------------------
# Mode constants
# ---------------------------------------------------------------------------

class ChangeControlMode:
    SIMPLIFIED = 'SIMPLIFIED'
    REGULATED = 'REGULATED'


# What a person may edit on a PCR, and only while it is DRAFT. The target and the
# draft process are fixed when the change is proposed, and the diff is computed at
# submit — editing any of them afterwards would change what an approver signed.
PCR_EDITABLE_FIELDS = frozenset({
    'title', 'proposed_change', 'justification', 'risk_analysis', 'priority',
    'customer_notification_required',
    # A temporary change (deviation) and the customer's answer to it.
    'is_temporary', 'temporary_until', 'customer_agreement',
})


def assert_pcr_editable(pcr: ProcessChangeRequest, fields) -> None:
    """Refuse an edit to a field nobody edits on a PCR. (That it is locked once it
    leaves DRAFT is the shared approval lock — services/core/approval_lock.py.)

    Raises:
        ValueError: ``fields`` names a field outside PCR_EDITABLE_FIELDS.
    """
    locked = set(fields) - PCR_EDITABLE_FIELDS
    if locked:
        raise ValueError(
            f"{', '.join(sorted(locked))} can't be edited: the target and draft process are "
            "set when the change is proposed, and the diff is computed at submit.")


def resolve_change_control_mode(tenant) -> str:
    """Resolve the change-control mode for a tenant.

    Single source of truth consumed by both the viewset layer (HTTP
    requests) and the approval-signature cascade (which runs from a
    post_save signal with no request in scope). Without sharing this,
    the cascade defaulted to SIMPLIFIED and auto-approved PCOs for
    REGULATED tenants — silently bypassing the PCO author/approve
    separation-of-duties chain.

    Defaults to SIMPLIFIED when the tenant is None (e.g. requests on
    tenant-exempt paths) or predates the field.
    """
    if tenant is None:
        return ChangeControlMode.SIMPLIFIED
    return getattr(tenant, 'change_control_mode', None) or ChangeControlMode.SIMPLIFIED


# ---------------------------------------------------------------------------
# PCR — ProcessChangeRequest lifecycle
# ---------------------------------------------------------------------------

def submit_pcr(
    pcr: ProcessChangeRequest,
    *,
    user,
) -> ApprovalRequest:
    """Submit a draft PCR for review.

    Transitions DRAFT → SUBMITTED, snapshots affected in-flight WOs,
    captures the baseline_version_id, and creates an ApprovalRequest
    via the tenant's PCR_APPROVAL template.

    Raises:
        ValueError: PCR is not in DRAFT, missing required fields, or
            the PCR_APPROVAL template is not configured for the tenant.
    """
    if pcr.status != ProcessChangeRequest.Status.DRAFT:
        raise ValueError(
            f"Cannot submit PCR with status {pcr.status}. Must be DRAFT."
        )

    _require_text(pcr, ('title', 'proposed_change', 'justification', 'risk_analysis'))

    from Tracker.services.change_control.temporary import validate_temporary_request
    validate_temporary_request(pcr)

    if pcr.target_process_id is None:
        raise ValueError("PCR must reference a target process.")

    # `is_current_version=True` is load-bearing — ApprovalTemplate is
    # versioned, so editing the template creates a new row with the
    # same approval_type. Without this filter the lookup raises
    # `MultipleObjectsReturned` the moment any admin edits the template.
    # The type's default template — a type may have several (user decision 2026-10-29).
    template = ApprovalTemplate.default_for('PCR_APPROVAL')
    if template is None:
        raise ValueError(
            "PCR_APPROVAL approval template not found. "
            "Please configure approval templates."
        )

    with transaction.atomic():
        pcr.affected_workorders_snapshot = snapshot_affected_workorders(pcr.target_process)
        pcr.baseline_version_id = pcr.target_process_id

        update_fields = [
            'affected_workorders_snapshot',
            'baseline_version_id',
            'submitted_at',
            'submitted_by',
            'status',
            'updated_at',
        ]

        # Compute + persist the structured diff against the engineer's
        # DRAFT, if one is attached (new "Propose Change" flow). Legacy
        # text-only PCRs without a draft attached skip this step.
        if pcr.draft_process_version_id is not None:
            pcr.proposed_change_diff = compute_process_diff(
                pcr.target_process,
                pcr.draft_process_version,
            )
            empty = empty_change_refusal(pcr, diff=pcr.proposed_change_diff, doing='review')
            if empty:
                raise ValueError(empty)
            update_fields.append('proposed_change_diff')

        pcr.submitted_at = timezone.now()
        pcr.submitted_by = user
        pcr.status = ProcessChangeRequest.Status.SUBMITTED
        pcr.save(update_fields=update_fields)

        approval_request = ApprovalRequest.create_from_template(
            content_object=pcr,
            template=template,
            requested_by=user,
            reason=f"PCR Submission: {pcr.artifact_number} - {pcr.title}",
        )

    return approval_request


class NothingToApprove(ValueError):
    """The change's draft is the same as the routing it changes."""


def empty_change_refusal(pcr: ProcessChangeRequest, *, diff=None, doing: str = 'approve') -> str | None:
    """Why `pcr` can't be reviewed or approved because it changes nothing, or None — the
    one rule submit and approve read (change-control round 4, 6: a draft emptied after
    submission was approved and implemented, changing nothing). A change with nothing in
    it would go through review and implementation and change nothing. An extension is
    the exception: it moves a temporary change's end date and carries no process edit; a
    legacy text-only change has no draft to compare."""
    if pcr.extends_request_id is not None or pcr.draft_process_version_id is None:
        return None
    if diff is None:
        diff = compute_process_diff(pcr.target_process, pcr.draft_process_version)
    if diff_has_changes(diff):
        return None
    if doing == 'review':
        return ("The draft is the same as the approved routing — there is nothing to "
                "review. Make the change in the draft first.")
    return (f"{pcr.artifact_number}'s draft is the same as the approved routing — there's "
            f"nothing to {doing} yet. The author re-makes the change first.")


def emptied_order_refusal(pco, *, doing: str) -> str | None:
    """The order round's empty-change rule (change-control round 6, 7): a change reviewed
    with content (its proposed diff had changes) whose draft no longer changes anything
    is refused, in either mode. A change reviewed as text alone — its draft made when the
    order was — goes by the order's own round as before."""
    pcr = pco.request
    if not diff_has_changes(pcr.proposed_change_diff or {}):
        return None
    return empty_change_refusal(pcr, doing=doing)


def approve_pcr(
    pcr: ProcessChangeRequest,
    *,
    user,
    mode: str = ChangeControlMode.SIMPLIFIED,
    approval_request=None,
) -> ProcessChangeOrder:
    """Approve a submitted PCR and create the downstream PCO.

    REGULATED: the two-person rule (two_person_refusal) reads `approval_request`'s
    approvals — the request completing — else the change's live request's.

    Called when the PCR's ApprovalRequest reaches its approved state.
    Transitions SUBMITTED → APPROVED and triggers PCO creation
    (auto-approved + DRAFT version pre-created in SIMPLIFIED mode;
    DRAFT-only in REGULATED mode awaiting explicit author).

    A change whose routing moved on since it was proposed (another change shipped)
    is refused: its author brings it up to date — a fresh draft on the current
    routing — and it is approved on that (user ruling 2026-12-09; nothing is replayed).

    Raises:
        ValueError: PCR is not in SUBMITTED or UNDER_REVIEW status.
        PcrOutOfDate: the PCR's target is no longer the current approved version.
    """
    valid_pre_states = (
        ProcessChangeRequest.Status.SUBMITTED,
        ProcessChangeRequest.Status.UNDER_REVIEW,
    )
    if pcr.status not in valid_pre_states:
        raise ValueError(
            f"Cannot approve PCR with status {pcr.status}. "
            f"Must be SUBMITTED or UNDER_REVIEW."
        )
    from Tracker.services.change_control.rebase import pcr_out_of_date
    stale = pcr_out_of_date(pcr)
    if stale:
        raise PcrOutOfDate(stale)
    empty = empty_change_refusal(pcr)
    if empty:
        raise NothingToApprove(empty)
    if two_person_applies(pcr.tenant, mode):
        if approval_request is None:
            from django.contrib.contenttypes.models import ContentType
            approval_request = (ApprovalRequest.objects  # tenant-safe: .objects auto-scopes
                                .filter(content_type=ContentType.objects.get_for_model(ProcessChangeRequest),
                                        object_id=str(pcr.pk), archived=False,
                                        status__in=('PENDING', 'APPROVED'))
                                .order_by('-created_at').first())
        refusal = two_person_refusal(pcr, approval_request, user, mode=mode)
        if refusal:
            raise ValueError(refusal)

    with transaction.atomic():
        pcr.status = ProcessChangeRequest.Status.APPROVED
        pcr.save(update_fields=['status', 'updated_at'])

        # The SIMPLIFIED single-click path approves the PCR without the AR ever
        # transitioning; in the REGULATED cascade path the AR is already APPROVED.
        close_open_approval_requests(pcr)

        existing = getattr(pcr, 'order', None)
        if existing is not None and existing.status == ProcessChangeOrder.Status.DRAFT:
            # Approved again after it was brought up to date: its order carries on, on
            # the fresh draft (bring_pcr_up_to_date pointed it there) — approved at
            # once in SIMPLIFIED mode, awaiting its own approval in REGULATED.
            existing.draft_process_version = pcr.draft_process_version
            fields = ['draft_process_version', 'updated_at']
            if mode == ChangeControlMode.SIMPLIFIED:
                existing.status = ProcessChangeOrder.Status.APPROVED
                existing.approved_at = timezone.now()
                existing.approved_by = user
                fields += ['status', 'approved_at', 'approved_by']
            existing.save(update_fields=fields)
            return existing
        pco = create_pco_from_approved_pcr(pcr, user=user, mode=mode)
    return pco


class PcrOutOfDate(ValueError):
    """The change's routing moved on since it was proposed: approving or implementing it
    is refused until its author brings it up to date (rebase.bring_pcr_up_to_date)."""


def close_open_approval_requests(obj) -> int:
    """Close `obj`'s still-PENDING approval requests (CANCELLED) when it reaches a terminal
    state — approved by the single-click path, rejected, cancelled. The one rule for every
    terminal transition: reject_pcr, cancel_pcr and cancel_pco left theirs PENDING in
    approvers' inboxes for good (approvals hunt 2026-12-09, A6). `.update()` deliberately
    bypasses signals so the approval cascade doesn't re-fire on this bookkeeping. Returns
    how many were closed."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import Approval_Status_Type
    # tenant-safe: .objects auto-scopes to the request tenant; bound to obj via object_id
    return ApprovalRequest.objects.filter(
        archived=False,
        content_type=ContentType.objects.get_for_model(type(obj)),
        object_id=str(obj.pk),
        status=Approval_Status_Type.PENDING,
    ).update(status=Approval_Status_Type.CANCELLED, completed_at=timezone.now())


def reject_pcr(
    pcr: ProcessChangeRequest,
    *,
    user,
    reason: str,
) -> ProcessChangeRequest:
    """Reject a submitted PCR with a reason.

    Terminal state. Retry requires a new PCR; the rejected one can
    optionally be linked from the new attempt via
    `superseded_by_request_*`.

    Raises:
        ValueError: PCR is not in a rejectable status, or reason blank.
    """
    valid_pre_states = (
        ProcessChangeRequest.Status.SUBMITTED,
        ProcessChangeRequest.Status.UNDER_REVIEW,
    )
    if pcr.status not in valid_pre_states:
        raise ValueError(
            f"Cannot reject PCR with status {pcr.status}. "
            f"Must be SUBMITTED or UNDER_REVIEW."
        )
    if not reason or not reason.strip():
        raise ValueError("Rejection reason is required.")

    pcr.status = ProcessChangeRequest.Status.REJECTED
    pcr.rejected_reason = reason.strip()
    pcr.save(update_fields=['status', 'rejected_reason', 'updated_at'])
    _archive_attached_draft(pcr.draft_process_version)
    close_open_approval_requests(pcr)
    _cancel_draft_order(pcr, user, f"{pcr.artifact_number} rejected: {reason.strip()}")

    return pcr


def _cancel_draft_order(pcr, user, reason: str) -> None:
    """A change that ends (rejected, cancelled) ends its order too: one sent back to
    DRAFT by a bring-up was left approvable on an archived draft (K1). The reason is
    stored on the order (cancel_change)."""
    order = getattr(pcr, 'order', None)
    if order is not None and order.status in _ORDER_CANCELLABLE:
        cancel_change(order, user=user, reason=reason)


_REQUEST_ENDED = (ProcessChangeRequest.Status.REJECTED, ProcessChangeRequest.Status.CANCELLED)
_ORDER_CANCELLABLE = (ProcessChangeOrder.Status.DRAFT, ProcessChangeOrder.Status.APPROVED)


def cancel_change(obj, *, user, reason: str):
    """Cancel a change — from its request or its order, it's one change (user ruling
    2026-12-10: cancelling is a normal outcome). At any state before implementation:
    the request and its order (if any) both end CANCELLED with the reason, their open
    approval requests close, and the live draft is archived. A request already
    rejected keeps its rejection; its order is cancelled with the reason given.

    It used to end only the half it was called on: cancelling an approved request's
    order left the request SUBMITTED, approvable into a second order, and the order's
    reason was thrown away (change-control hunt round 3, 3).

    Raises ValueError: no reason, already implemented, or already ended."""
    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the change is being cancelled.")
    if isinstance(obj, ProcessChangeRequest):
        pcr, pco = obj, getattr(obj, 'order', None)
    else:
        pcr, pco = getattr(obj, 'request', None), obj
    if pco is not None and pco.status in (ProcessChangeOrder.Status.IN_IMPLEMENTATION,
                                          ProcessChangeOrder.Status.IMPLEMENTED):
        raise ValueError(f"{pco.artifact_number} is {pco.get_status_display().lower()}; a "
                         f"change already being put in can't be cancelled.")
    request_open = pcr is not None and pcr.status not in _REQUEST_ENDED
    order_open = pco is not None and pco.status in _ORDER_CANCELLABLE
    if not (request_open or order_open):
        raise ValueError(f"{(pcr or pco).artifact_number} has already ended.")
    with transaction.atomic():
        if request_open:
            pcr.status = ProcessChangeRequest.Status.CANCELLED
            pcr.rejected_reason = f"Cancelled: {reason}"
            pcr.save(update_fields=['status', 'rejected_reason', 'updated_at'])
            _archive_attached_draft(pcr.draft_process_version)
            close_open_approval_requests(pcr)
        if order_open:
            pco.status = ProcessChangeOrder.Status.CANCELLED
            pco.cancel_reason = reason
            pco.save(update_fields=['status', 'cancel_reason', 'updated_at'])
            _archive_attached_draft(pco.draft_process_version)
            close_open_approval_requests(pco)
    return obj


def cancel_pcr(
    pcr: ProcessChangeRequest,
    *,
    user,
    reason: str = '',
) -> ProcessChangeRequest:
    """Cancel a change from its request (cancel_change: the request and its order)."""
    return cancel_change(pcr, user=user, reason=reason)


def _archive_attached_draft(draft) -> None:
    """Archive a DRAFT Process attached to a terminated PCR/PCO.

    Keeps the row in place for audit (FKs from any pre-existing
    children still resolve) but flips `archived` + `is_current_version`
    so live-process pickers stop surfacing it, and takes its step forks off
    the line (processes.archive_draft — the one rule). No-op when there is no
    draft or the draft is no longer DRAFT (e.g. PCR cancelled after
    the draft was already promoted by some other path).
    """
    from Tracker.services.mes.processes import archive_draft
    archive_draft(draft)


# ---------------------------------------------------------------------------
# PCO — ProcessChangeOrder lifecycle
# ---------------------------------------------------------------------------

def create_pco_from_approved_pcr(
    pcr: ProcessChangeRequest,
    *,
    user,
    mode: str = ChangeControlMode.SIMPLIFIED,
) -> ProcessChangeOrder:
    """Create a PCO from an approved PCR (Pattern C).

    Always creates a DRAFT process version copying the current state of
    target_process and links it via `pco.draft_process_version`. The
    DRAFT is the artifact PCO authors edit and PCO approvers sign off
    on (in REGULATED mode).

    SIMPLIFIED mode: PCO is auto-approved at creation. The user goes
    straight to editing the DRAFT version + implementing.

    REGULATED mode: PCO sits in DRAFT awaiting `author_pco` + then
    `approve_pco` by a different user (separation of duties).

    Raises:
        ValueError: PCR is not APPROVED, or PCO already exists for it.
    """
    if pcr.status != ProcessChangeRequest.Status.APPROVED:
        raise ValueError(
            f"Cannot create PCO from PCR in status {pcr.status}. Must be APPROVED."
        )

    if hasattr(pcr, 'order') and pcr.order is not None:
        raise ValueError(
            f"PCO already exists for PCR {pcr.artifact_number}: "
            f"{pcr.order.artifact_number}."
        )

    with transaction.atomic():
        # Reuse the DRAFT process the engineer already authored against
        # (created at PCR-propose time via `propose_process_change`).
        # Legacy text-only PCRs without a draft attached get one forked
        # here on the fly and the FK is stamped back onto the PCR so any
        # retry / double-approve replay is idempotent.
        if pcr.draft_process_version_id is not None:
            draft_version = pcr.draft_process_version
        elif pcr.extends_request_id is not None:
            # An extension changes a temporary change's end date, not the process.
            draft_version = None
        else:
            draft_version = create_new_process_version(
                pcr.target_process,
                user=user,
                change_description=(
                    f"PCR {pcr.artifact_number}: {pcr.title}\n\n"
                    f"{pcr.proposed_change}\n\n"
                    f"Justification: {pcr.justification}"
                ),
                # A temporary change must leave its baseline current - the fork must
                # not supersede it, as the Propose Change flow already doesn't.
                **({'supersede_source': False, 'allow_multiple_drafts': True}
                   if pcr.is_temporary else {}),
            )
            pcr.draft_process_version = draft_version
            pcr.save(update_fields=['draft_process_version', 'updated_at'])

        artifact_number = next_artifact_number(
            tenant_id=pcr.tenant_id,
            artifact_type='PCO',
        )

        pco = ProcessChangeOrder(
            tenant=pcr.tenant,
            artifact_number=artifact_number,
            request=pcr,
            draft_process_version=draft_version,
            implementation_plan=_default_implementation_plan(pcr),
            created_by=user,
            data_origin=pcr.data_origin,
        )

        if mode == ChangeControlMode.SIMPLIFIED:
            pco.status = ProcessChangeOrder.Status.APPROVED
            pco.approved_at = timezone.now()
            pco.approved_by = user
        else:
            pco.status = ProcessChangeOrder.Status.DRAFT

        pco.save()

    return pco


def author_pco(
    pco: ProcessChangeOrder,
    *,
    user,
    implementation_plan: Optional[str] = None,
    effective_date=None,
) -> ProcessChangeOrder:
    """Update a draft PCO's authoring fields (REGULATED mode).

    The PCO author edits the linked draft_process_version separately
    via the existing process editor; this service captures the textual
    implementation plan and the planned effective date.

    Raises:
        ValueError: PCO is not in DRAFT.
    """
    # REGULATED: an approved order not yet implemented may be edited too — the edit sends
    # it back for review (change-control round 5, 1). SIMPLIFIED approves at creation.
    late_edit = (pco.status == ProcessChangeOrder.Status.APPROVED
                 and resolve_change_control_mode(pco.tenant) == ChangeControlMode.REGULATED)
    if pco.status != ProcessChangeOrder.Status.DRAFT and not late_edit:
        raise ValueError(
            f"Cannot author PCO with status {pco.status}. Must be DRAFT."
        )

    # What actually changed: a save that moves nothing withdraws nothing — the form sends
    # the plan every time, and an identical re-save withdrew every approval with a false
    # "edited its implementation plan" on the record (change-control round 7, 2).
    plan_changed = (implementation_plan is not None
                    and implementation_plan.strip() != (pco.implementation_plan or '').strip())
    date_changed = effective_date is not None and effective_date != pco.effective_date
    update_fields = ['updated_at']
    if plan_changed:
        pco.implementation_plan = implementation_plan
        pco.authored_by = user
        update_fields += ['implementation_plan', 'authored_by']
    if date_changed:
        pco.effective_date = effective_date
        update_fields.append('effective_date')

    pco.save(update_fields=update_fields)
    # The plan is what the order's approval covers too: edited while its approval is
    # pending or given, the approvals are withdrawn (REGULATED; change-control round 5, 1)
    # — draft or no draft: an extension order has none (round 6, 3).
    if plan_changed or date_changed:
        from Tracker.services.change_control.draft_refresh import refresh_order
        what = " and ".join(w for w, v in (("its implementation plan", plan_changed),
                                           ("its effective date", date_changed)) if v)
        refresh_order(pco, user=user, plan_edited=what)
    return pco


def snapshot_order_approval(pco) -> list:
    """Record what the order's approval covers — the one home (change-control round 7, 1):
    its draft's diff (approved_diff) and its plan (approved_plan), the two things
    implement_pco checks. Sent for approval (approve_pco) and asked again after an edit
    (draft_refresh.refresh_order) both take it here, so the snapshot and the check can't
    diverge: re-asked, the plan wasn't re-snapshotted and the re-approved order was refused
    at implementation. Sets the fields; returns their names for the caller's save."""
    fields = ['approved_plan']
    if pco.draft_process_version_id is not None:
        from Tracker.services.change_control.diff import compute_process_diff
        pco.approved_diff = compute_process_diff(pco.request.target_process, pco.draft_process_version)
        fields.append('approved_diff')
    pco.approved_plan = order_plan(pco)
    return fields


def order_plan(pco) -> dict:
    """What an order's approval covers besides its draft: the plan and its date — kept
    when it is sent for approval (approved_plan) and checked at implementation."""
    return {'implementation_plan': (pco.implementation_plan or '').strip(),
            'effective_date': pco.effective_date.isoformat() if pco.effective_date else None}


def assert_request_approved(pco: ProcessChangeOrder) -> None:
    """The one rule for an order acting: it may be approved, marked approved or
    implemented ONLY while its change request is APPROVED. Checking the order's own
    status alone let a change sent back for re-approval (bring up to date, its order
    back to DRAFT) be approved and implemented by itself (change-control hunt round 2,
    K1). The viewset gates call it too.

    Raises:
        ValueError: the request isn't APPROVED.
    """
    pcr = pco.request
    if pcr.status != ProcessChangeRequest.Status.APPROVED:
        raise ValueError(
            f"{pcr.artifact_number} is {pcr.get_status_display().lower()}; "
            f"{pco.artifact_number} can't go ahead until it is approved again.")


def approve_pco(
    pco: ProcessChangeOrder,
    *,
    user,
) -> ApprovalRequest:
    """Submit a drafted PCO for separate approval (REGULATED mode).

    Creates an ApprovalRequest from the tenant's PCO_APPROVAL template.
    The PCO does not transition until the ApprovalRequest is fully
    signed; the final transition runs through `mark_pco_approved`.

    The two-person rule (user ruling 2026-12-16, REGULATED mode): the author may sign, but
    the order is approved only with an approval from someone else (two_person_refusal,
    read when the request completes).

    Raises:
        ValueError: PCO is not in DRAFT, the PCO_APPROVAL template is
            missing, or the same user authored the implementation_plan.
    """
    if pco.status != ProcessChangeOrder.Status.DRAFT:
        raise ValueError(
            f"Cannot submit PCO with status {pco.status} for approval. "
            f"Must be DRAFT."
        )
    assert_request_approved(pco)
    # An emptied draft changes nothing: the order round refuses it as the request round
    # does (change-control round 6, 7).
    empty = emptied_order_refusal(pco, doing='approve')
    if empty:
        raise ValueError(empty)
    # One request at a time (round 6, 8): a second sat beside the first.
    from django.contrib.contenttypes.models import ContentType
    if ApprovalRequest.objects.filter(  # tenant-safe: .objects auto-scopes
            content_type=ContentType.objects.get_for_model(ProcessChangeOrder),
            object_id=str(pco.id), status='PENDING', archived=False).exists():
        raise ValueError(f"{pco.artifact_number} is already waiting on its approval.")

    if not pco.implementation_plan or not pco.implementation_plan.strip():
        raise ValueError("PCO must have an implementation_plan before approval.")

    # An extension of a temporary change has no draft — it extends the versions in force
    # (create_pco_from_approved_pcr) — so a REGULATED extension could never be approved
    # (approvals hunt 2026-12-09, A8).
    if pco.draft_process_version_id is None and pco.request.extends_request_id is None:
        raise ValueError(
            "PCO must reference a draft_process_version before approval."
        )

    # The type's default template — a type may have several (user decision 2026-10-29).
    template = ApprovalTemplate.default_for('PCO_APPROVAL')
    if template is None:
        raise ValueError(
            "PCO_APPROVAL approval template not found. "
            "Please configure approval templates."
        )

    # What this approval covers: the draft as it stands now (approved_diff). A later edit
    # that moves it withdraws the approvals (draft_refresh.refresh_change_order).
    # And its plan, draft or not (snapshot_order_approval, the one home; round 7, 1).
    pco.save(update_fields=snapshot_order_approval(pco) + ['updated_at'])
    return ApprovalRequest.create_from_template(
        content_object=pco,
        template=template,
        requested_by=user,
        reason=f"PCO Approval: {pco.artifact_number}",
    )


def pco_author_id(pco: ProcessChangeOrder):
    """The order's author: whoever wrote its implementation plan (author_pco), else the
    change's requester — never `created_by`, which on the signature path is the
    request's first approver (change-control round 4, 7)."""
    pcr = pco.request
    return pco.authored_by_id or pcr.submitted_by_id or pcr.created_by_id


# The approvals the two-person rule governs in REGULATED mode: a change's request and its
# order (user rulings 2026-12-16, order; 2026-12-17, request). The one list both
# two_person_refusal and the approval service (approval._two_person_governs) read.
TWO_PERSON_APPROVAL_TYPES = ('PCR_APPROVAL', 'PCO_APPROVAL')


def two_person_applies(tenant, mode: str | None = None) -> bool:
    """The two-person rule is in force: REGULATED mode (`mode`, else the tenant's). In
    SIMPLIFIED the author may approve their own change alone."""
    return (mode or resolve_change_control_mode(tenant)) == ChangeControlMode.REGULATED


def _change_author_id(obj):
    if isinstance(obj, ProcessChangeOrder):
        return pco_author_id(obj)
    return obj.submitted_by_id or obj.created_by_id


def two_person_refusal(obj, approval_request=None, user=None, *, mode: str | None = None) -> str | None:
    """The two-person rule for a change's request or order (user rulings 2026-12-16 and
    2026-12-17): its author may be an approver, but it is approved only if at least one
    approval comes from someone else, whatever the signing order. Replaces the
    final-approver check, which refused an order the author happened to sign first and
    passed one only the author had signed last. Approvers: ``approval_request``'s APPROVED
    answers, and the one approving (``user``) — the author never counts, so adding the
    actor can't pass an author-only approval.

    REGULATED mode only (two_person_applies)."""
    from Tracker.models import ApprovalDecision
    if not two_person_applies(obj.tenant, mode):
        return None
    author = _change_author_id(obj)
    if author is None:
        return None
    approvers = {getattr(user, 'id', None)} - {None}
    if approval_request is not None:
        approvers |= set(approval_request.responses.filter(decision=ApprovalDecision.APPROVED)
                         .values_list('approver_id', flat=True))
    if not approvers - {author}:
        what = "order" if isinstance(obj, ProcessChangeOrder) else "change"
        return (f"Two-person rule: the {what} needs an approval from someone other than its "
                "author.")
    return None


def mark_pco_approved(
    pco: ProcessChangeOrder,
    *,
    user,
    approval_request=None,
) -> ProcessChangeOrder:
    """Transition a DRAFT PCO to APPROVED.

    Called when the PCO's ApprovalRequest is fully approved (REGULATED mode), with that
    request: the two-person rule reads its approvals (two_person_refusal).

    Raises:
        ValueError: PCO not in DRAFT, or the two-person rule unmet.
    """
    if pco.status != ProcessChangeOrder.Status.DRAFT:
        raise ValueError(
            f"Cannot approve PCO with status {pco.status}. Must be DRAFT."
        )
    assert_request_approved(pco)

    refusal = two_person_refusal(pco, approval_request, user)
    if refusal:
        raise ValueError(refusal)

    pco.status = ProcessChangeOrder.Status.APPROVED
    pco.approved_at = timezone.now()
    pco.approved_by = user
    pco.save(update_fields=['status', 'approved_at', 'approved_by', 'updated_at'])

    return pco


def implement_pco(
    pco: ProcessChangeOrder,
    *,
    user,
    migration_disposition: str,
    migration_reason: str = '',
    selected_workorder_ids: Optional[list[UUID]] = None,
    stranded_resolutions: Optional[dict] = None,
    mode: str = ChangeControlMode.SIMPLIFIED,
) -> ProcessChangeNotice:
    """Implement an approved PCO.

    Runs:
      1. `approve_process` on the linked DRAFT version, flipping it
         to APPROVED via the existing process versioning service.
      2. WO migrations per the disposition (Path A action: in-place
         update of WorkOrder.process to the new version, audited via
         auditlog on the FK change).
      3. PCO transitions APPROVED → IN_IMPLEMENTATION → IMPLEMENTED.
      4. Auto-creates the downstream PCN (auto-released in
         SIMPLIFIED mode, drafted in REGULATED).

    migration_disposition values:
      - MIGRATE_ALL: every in-flight WO on the old version migrates.
      - MIGRATE_SELECTED: only WOs in `selected_workorder_ids` migrate.
      - KEEP_ALL: no WOs migrate; they remain pinned to the old version.

    Raises:
        ValueError: PCO not APPROVED; disposition invalid;
            disposition=MIGRATE_SELECTED but selected_workorder_ids
            empty/missing; PCO has no draft_process_version.
    """
    if pco.status != ProcessChangeOrder.Status.APPROVED:
        raise ValueError(
            f"Cannot implement PCO with status {pco.status}. Must be APPROVED."
        )
    assert_request_approved(pco)

    # REGULATED: the plan must still be what the order's approval covered — an extension
    # order's too, which has no draft (change-control round 6, 3).
    if (mode == ChangeControlMode.REGULATED and pco.approved_plan is not None
            and order_plan(pco) != pco.approved_plan):
        raise ValueError(f"{pco.artifact_number}'s plan has changed since the order was "
                         "approved; it goes back for approval on the plan as it stands.")

    pcr = pco.request
    if pcr.extends_request_id is not None:
        return _implement_extension(pco, user=user, mode=mode)

    if pco.draft_process_version_id is None:
        raise ValueError("PCO has no linked draft_process_version to implement.")
    from Tracker.services.change_control.temporary import ended_before_implement
    ended = ended_before_implement(pcr)   # user ruling 2026-12-17
    if ended:
        raise ValueError(ended)
    empty = emptied_order_refusal(pco, doing='implement')   # emptied since (round 6, 7)
    if empty:
        raise ValueError(empty)

    # Another change shipped since this was approved: implementing it would overwrite
    # that one. Its author brings it up to date and it is approved again.
    from Tracker.services.change_control.rebase import pcr_out_of_date
    stale = pcr_out_of_date(pcr)
    if stale:
        raise PcrOutOfDate(stale)
    # REGULATED: the draft must still be what the order's approval covered — edited since,
    # it goes back for review (change-control round 5, 1).
    if mode == ChangeControlMode.REGULATED and pco.approved_diff is not None:
        from Tracker.services.change_control.draft_refresh import changed_since_approval
        if changed_since_approval(pcr.target_process, pco.draft_process_version, pco.approved_diff) is not None:
            raise ValueError(f"{pco.artifact_number}'s draft has changed since the order was "
                             "approved; it goes back for approval on the change as it stands.")

    if migration_disposition not in ProcessChangeMigrationDisposition.values:
        raise ValueError(
            f"Invalid migration_disposition: {migration_disposition!r}. "
            f"Expected one of {ProcessChangeMigrationDisposition.values}."
        )
    if migration_disposition == ProcessChangeMigrationDisposition.PENDING:
        raise ValueError(
            "migration_disposition cannot remain PENDING at implementation."
        )

    if migration_disposition == ProcessChangeMigrationDisposition.MIGRATE_SELECTED:
        if not selected_workorder_ids:
            raise ValueError(
                "selected_workorder_ids required when "
                "migration_disposition=MIGRATE_SELECTED."
            )

    # A temporary change applies only to the work orders it names: the baseline stays
    # current, so "keep all" would put nothing on it and "migrate all" would make it
    # the baseline in all but name.
    if pcr.is_temporary and migration_disposition != ProcessChangeMigrationDisposition.MIGRATE_SELECTED:
        raise ValueError(
            "A temporary change applies to the work orders it names - choose them "
            "(MIGRATE_SELECTED).")

    with transaction.atomic():
        pco.status = ProcessChangeOrder.Status.IN_IMPLEMENTATION
        pco.save(update_fields=['status', 'updated_at'])

        new_version = approve_process(
            pco.draft_process_version, user=user,
            temporary_until=pcr.temporary_until if pcr.is_temporary else None)

        if pcr.is_temporary:
            # A deviation follows each work order to its own version of the chain.
            from Tracker.services.change_control.temporary import put_in_force
            migrated_ids = put_in_force(
                pcr, pco.draft_process_version, new_version, selected_workorder_ids or [],
                user=user, resolutions=stranded_resolutions)
        else:
            migrated_ids = _apply_workorder_migrations(
                old_version=pcr.target_process,
                new_version=new_version,
                disposition=migration_disposition,
                selected_workorder_ids=selected_workorder_ids or [],
                resolutions=stranded_resolutions,
                user=user, why=f"process change {pco.artifact_number}",
            )

        pco.migration_disposition = migration_disposition
        pco.migration_reason = migration_reason or ''
        pco.migrated_workorder_ids = [str(wid) for wid in migrated_ids]
        pco.status = ProcessChangeOrder.Status.IMPLEMENTED
        pco.implemented_at = timezone.now()
        pco.implemented_by = user
        pco.save(update_fields=[
            'migration_disposition',
            'migration_reason',
            'migrated_workorder_ids',
            'status',
            'implemented_at',
            'implemented_by',
            'updated_at',
        ])

        pcn = create_pcn_from_implemented_pco(pco, user=user, mode=mode)

    return pcn


def _implement_extension(pco: ProcessChangeOrder, *, user, mode) -> ProcessChangeNotice:
    """Implement an extension PCR: move its temporary change's end date. No process
    edit and no migration - the work orders already on the temporary version stay."""
    from Tracker.services.change_control.temporary import temporary_versions_of
    pcr = pco.request
    versions = temporary_versions_of(pcr.extends_request)
    if not versions:
        raise ValueError(
            f"{pcr.extends_request.artifact_number} isn't a temporary change in force.")
    # An extension moves the end date later, never sooner: two extensions approved side
    # by side, the later implemented first, then the earlier pulled it back
    # (change-control hunt round 3, 8).
    # Read from the rows, not the versions as they were loaded (a cached relation).
    from Tracker.models import Processes
    in_force = max((d for d in Processes.objects  # tenant-safe: .objects auto-scopes
                    .filter(pk__in=[v.pk for v in versions])
                    .values_list('temporary_until', flat=True) if d), default=None)
    if in_force and pcr.temporary_until <= in_force:
        raise ValueError(
            f"{pcr.artifact_number} would end {pcr.extends_request.artifact_number} on "
            f"{pcr.temporary_until:%Y-%m-%d}, not after {in_force:%Y-%m-%d}, the date it ends "
            f"now.")
    with transaction.atomic():
        # One deviation, one end date: every version it's in force on moves together.
        for version in versions:
            version.temporary_until = pcr.temporary_until
            version.save(update_fields=['temporary_until', 'updated_at'])
        pco.migration_disposition = ProcessChangeMigrationDisposition.KEEP_ALL
        pco.status = ProcessChangeOrder.Status.IMPLEMENTED
        pco.implemented_at = timezone.now()
        pco.implemented_by = user
        pco.save(update_fields=['migration_disposition', 'status', 'implemented_at',
                                'implemented_by', 'updated_at'])
        return create_pcn_from_implemented_pco(pco, user=user, mode=mode)


def propose_temporary_extension(temporary_pcr: ProcessChangeRequest, *, user,
                                temporary_until, justification: str = '') -> ProcessChangeRequest:
    """Raise the PCR that extends a temporary change. It goes through the normal
    submit -> approve -> implement path; implementing it moves the end date."""
    from Tracker.services.change_control.temporary import temporary_version_of
    version = temporary_version_of(temporary_pcr)
    if version is None:
        raise ValueError(
            f"{temporary_pcr.artifact_number} isn't a temporary change in force, so there "
            f"is nothing to extend.")
    # Refused here, not first at submit: an extension that ends sooner can never be
    # submitted, so it shouldn't be raised.
    if version.temporary_until and temporary_until <= version.temporary_until:
        raise ValueError(
            f"An extension must end after {version.temporary_until:%Y-%m-%d}, the date "
            f"{temporary_pcr.artifact_number} ends now.")
    # One extension at a time (change-control hunt round 3, 8): a second, open beside the
    # first, could be implemented in either order.
    open_one = next((e for e in ProcessChangeRequest.objects  # tenant-safe: .objects auto-scopes
                     .filter(extends_request=temporary_pcr)
                     .exclude(status__in=_REQUEST_ENDED).select_related('order')
                     if not (getattr(e, 'order', None) is not None
                             and e.order.status in (ProcessChangeOrder.Status.IMPLEMENTED,
                                                    ProcessChangeOrder.Status.CANCELLED))), None)
    if open_one is not None:
        raise ValueError(
            f"{open_one.artifact_number} already extends {temporary_pcr.artifact_number}; "
            f"finish or cancel it first.")
    number = next_artifact_number(tenant_id=temporary_pcr.tenant_id, artifact_type='PCR')
    return ProcessChangeRequest.objects.create(
        tenant=temporary_pcr.tenant,
        artifact_number=number,
        target_process=version,
        extends_request=temporary_pcr,
        temporary_until=temporary_until,
        title=f"Extend {temporary_pcr.artifact_number} to {temporary_until:%Y-%m-%d}",
        proposed_change=(f"Extend temporary change {temporary_pcr.artifact_number} "
                         f"(now ending {version.temporary_until:%Y-%m-%d}) to "
                         f"{temporary_until:%Y-%m-%d}. No change to the process."),
        justification=justification,
        risk_analysis="No process edit: the deviation already approved continues, for the "
                      "same work orders, until the new date.",
        customer_notification_required=temporary_pcr.customer_notification_required,
        status=ProcessChangeRequest.Status.DRAFT,
        created_by=user,
    )


def cancel_pco(
    pco: ProcessChangeOrder,
    *,
    user,
    reason: str = '',
) -> ProcessChangeOrder:
    """Cancel a change from its order (cancel_change: the order and its request). The
    linked DRAFT process version is archived, kept for audit."""
    return cancel_change(pco, user=user, reason=reason)


# ---------------------------------------------------------------------------
# PCN — ProcessChangeNotice lifecycle
# ---------------------------------------------------------------------------

def create_pcn_from_implemented_pco(
    pco: ProcessChangeOrder,
    *,
    user,
    mode: str = ChangeControlMode.SIMPLIFIED,
) -> ProcessChangeNotice:
    """Create a PCN from an implemented PCO.

    SIMPLIFIED mode: auto-released. Notification dispatch fires via
    existing `notify()` infrastructure on `PCN_RELEASED` event (when
    that event registry entry is wired up; for Phase 1 the release
    state transition is recorded but no event is emitted).

    REGULATED mode: PCN sits in DRAFT awaiting `release_pcn` by the
    quality manager (separate signature).

    Raises:
        ValueError: PCO not IMPLEMENTED, or PCN already exists.
    """
    if pco.status != ProcessChangeOrder.Status.IMPLEMENTED:
        raise ValueError(
            f"Cannot create PCN from PCO in status {pco.status}. "
            f"Must be IMPLEMENTED."
        )

    if hasattr(pco, 'notice') and pco.notice is not None:
        raise ValueError(
            f"PCN already exists for PCO {pco.artifact_number}: "
            f"{pco.notice.artifact_number}."
        )

    pcr = pco.request

    artifact_number = next_artifact_number(
        tenant_id=pco.tenant_id,
        artifact_type='PCN',
    )

    pcn = ProcessChangeNotice(
        tenant=pco.tenant,
        artifact_number=artifact_number,
        order=pco,
        notice_content=_default_notice_content(pcr, pco),
        created_by=user,
        data_origin=pco.data_origin,
    )

    if mode == ChangeControlMode.SIMPLIFIED:
        pcn.status = ProcessChangeNotice.Status.RELEASED
        pcn.released_at = timezone.now()
        pcn.released_by = user
    else:
        pcn.status = ProcessChangeNotice.Status.DRAFT

    pcn.save()
    return pcn


def _approved_order(pco, user) -> bool:
    """`user` gave an APPROVED answer on any of the order's approval requests."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ApprovalResponse
    return ApprovalResponse.objects.filter(  # tenant-safe: .objects auto-scopes
        approval_request__content_type=ContentType.objects.get_for_model(ProcessChangeOrder),
        approval_request__object_id=str(pco.id), approver=user, decision='APPROVED').exists()


def release_pcn(
    pcn: ProcessChangeNotice,
    *,
    user,
) -> ProcessChangeNotice:
    """Release a drafted PCN (REGULATED mode).

    Separation-of-duties: the PCN releaser must not be the same user
    who approved the upstream PCO.

    Raises:
        ValueError: PCN not in DRAFT, or separation-of-duties violated.
    """
    if pcn.status != ProcessChangeNotice.Status.DRAFT:
        raise ValueError(
            f"Cannot release PCN with status {pcn.status}. Must be DRAFT."
        )

    # Anyone who approved the order — under the two-person rule there are two, and
    # approved_by names only the latest (change-control round 7, 3).
    if user is not None and (pcn.order.approved_by_id == getattr(user, 'id', None)
                             or _approved_order(pcn.order, user)):
        raise ValueError(
            "Separation of duties: the PCN releaser cannot be someone "
            "who approved the upstream PCO."
        )

    pcn.status = ProcessChangeNotice.Status.RELEASED
    pcn.released_at = timezone.now()
    pcn.released_by = user
    pcn.save(update_fields=['status', 'released_at', 'released_by', 'updated_at'])

    return pcn


def close_pcn(
    pcn: ProcessChangeNotice,
    *,
    user,
    closure_evidence: str,
) -> ProcessChangeNotice:
    """Close a released PCN with effectiveness verification evidence.

    Terminal. Records the user-supplied closure_evidence narrative.
    Phase 5 will add structured effectiveness metrics.

    Raises:
        ValueError: PCN not RELEASED, or closure_evidence blank.
    """
    if pcn.status != ProcessChangeNotice.Status.RELEASED:
        raise ValueError(
            f"Cannot close PCN with status {pcn.status}. Must be RELEASED."
        )
    if not closure_evidence or not closure_evidence.strip():
        raise ValueError("closure_evidence is required.")

    pcn.status = ProcessChangeNotice.Status.CLOSED
    pcn.closure_evidence = closure_evidence.strip()
    pcn.closed_at = timezone.now()
    pcn.closed_by = user
    pcn.save(update_fields=[
        'status',
        'closure_evidence',
        'closed_at',
        'closed_by',
        'updated_at',
    ])

    return pcn


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _require_text(obj, field_names: tuple[str, ...]) -> None:
    missing = [f for f in field_names if not (getattr(obj, f, '') or '').strip()]
    if missing:
        raise ValueError(f"Missing required fields: {', '.join(missing)}")


def _default_implementation_plan(pcr: ProcessChangeRequest) -> str:
    return (
        f"Implementation of PCR {pcr.artifact_number}: {pcr.title}\n\n"
        f"Proposal:\n{pcr.proposed_change}\n\n"
        f"Justification:\n{pcr.justification}"
    )


def _default_notice_content(
    pcr: ProcessChangeRequest,
    pco: ProcessChangeOrder,
) -> str:
    return (
        f"Notice of approved process change.\n\n"
        f"Source PCR: {pcr.artifact_number} - {pcr.title}\n"
        f"Authorizing PCO: {pco.artifact_number}\n"
        f"Effective: {pco.effective_date or 'on release'}\n\n"
        f"Summary of change:\n{pcr.proposed_change}"
        + _temporary_notice_lines(pcr, pco)
    )


def _temporary_notice_lines(pcr, pco) -> str:
    from Tracker.services.change_control.temporary import notice_lines
    return notice_lines(pcr, pco)


def _apply_workorder_migrations(
    *,
    old_version: Processes,
    new_version: Processes,
    disposition: str,
    selected_workorder_ids: list[UUID],
    resolutions: dict | None = None,
    user=None,
    why: str = "a process change",
) -> list[UUID]:
    """Apply WO process FK migrations per the disposition.

    Each migration swaps `WorkOrder.process` to the new version **and** re-points
    its in-flight parts to the corresponding steps by `Steps.identity_id` — parts
    whose step survives (unchanged or modified) auto-port; parts stranded at a
    *removed* step need a resolution in `resolutions` (keyed by `str(part_id)`).
    If any stranded part lacks a resolution the whole migration is rejected via
    `StrandedPartsNeedResolution`, and the caller's transaction rolls back so no
    partial migration commits. Returns the list of WO IDs migrated. Each FK swap
    is audited via auditlog.
    """
    from Tracker.services.change_control.part_remap import (
        StrandedPartsNeedResolution,
        remap_workorder_parts,
    )

    if disposition == ProcessChangeMigrationDisposition.KEEP_ALL:
        return []

    qs = list_affected_workorders(old_version)

    if disposition == ProcessChangeMigrationDisposition.MIGRATE_SELECTED:
        selected_set = {str(wid) for wid in selected_workorder_ids}
        qs = [wo for wo in qs if str(wo.id) in selected_set]

    migrated: list[UUID] = []
    unresolved: list[dict] = []
    for wo in qs:
        wo.process = new_version
        wo.save(update_fields=['process', 'updated_at'])
        unresolved.extend(remap_workorder_parts(wo, new_version, resolutions, user=user, why=why))
        migrated.append(wo.id)

    if unresolved:
        raise StrandedPartsNeedResolution(unresolved)

    return migrated


# ---------------------------------------------------------------------------
# Propose Change — the engineer-driven PCR creation entry point
# ---------------------------------------------------------------------------

def propose_process_change(
    target_process: Processes,
    *,
    user,
    title: str = "",
    proposed_change: str = "",
    justification: str = "",
    risk_analysis: str = "",
    priority: str = "NORMAL",
    customer_notification_required: bool = False,
) -> tuple[ProcessChangeRequest, Processes]:
    """Start a PCR by forking a DRAFT process version up-front.

    Replaces the prior "file a text-only PCR then wait for approval to
    get a draft" flow. Matches how engineers actually work: click
    "Propose Change" on an approved process → DRAFT forks immediately
    → engineer edits the DRAFT → submits the PCR with the diff attached.

    Args:
        target_process: the APPROVED process the engineer wants to change.
        user: engineer triggering the proposal.
        title/proposed_change/justification/risk_analysis/priority/
        customer_notification_required: optional PCR fields the engineer
            can populate up-front; defaults are blank/NORMAL and the
            engineer fills them in on the submit modal at the end.

    Returns:
        (pcr, draft_process) tuple. The PCR is in DRAFT status with
        `draft_process_version` linked to the forked process. The
        engineer should be redirected to the DRAFT's editor.

    Raises:
        ValueError: target_process is not APPROVED, or `create_new_
            process_version` rejects (e.g. existing DRAFT successor).
    """
    if target_process.status != ProcessStatus.APPROVED:
        raise ValueError(
            f"Cannot propose change against process in status "
            f"{target_process.status}. Must be APPROVED."
        )
    if target_process.is_temporary:
        raise ValueError(
            "A temporary change can't be the base of another change. Extend it, or change "
            "the baseline it deviates from.")

    with transaction.atomic():
        # Fork the DRAFT first — `create_new_process_version` handles
        # version chain (previous_version FK), step + edge copies, and
        # signal dispatch. Requires a non-empty change_description for
        # IATF audit; we use the title as a placeholder. Engineer can
        # refine this at submit time.
        draft_version = create_new_process_version(
            target_process,
            user=user,
            change_description=(
                title.strip()
                or f"PCR proposal against {target_process.name} v{target_process.version}"
            ),
            # Multiple open PCRs against the same target are permitted.
            # Conflicts resolved at approval time by the rebase service.
            allow_multiple_drafts=True,
            # The DRAFT proposal doesn't replace the baseline — both
            # coexist until something actually approves and implements.
            # Leaving is_current_version=True on the source means sibling
            # PCR forks can still be created.
            supersede_source=False,
        )

        artifact_number = next_artifact_number(
            tenant_id=target_process.tenant_id,
            artifact_type='PCR',
        )

        pcr = ProcessChangeRequest.objects.create(
            tenant=target_process.tenant,
            artifact_number=artifact_number,
            target_process=target_process,
            draft_process_version=draft_version,
            title=title,
            proposed_change=proposed_change,
            justification=justification,
            risk_analysis=risk_analysis,
            priority=priority,
            customer_notification_required=customer_notification_required,
            status=ProcessChangeRequest.Status.DRAFT,
            created_by=user,
        )

    return pcr, draft_version
