"""A change's draft stays editable — and nothing unreviewed is ever approved (user rulings
2026-11-16 and, for the change order's round, 2026-12-16).

The request's round: any edit to the draft of a SUBMITTED / UNDER_REVIEW process change
(step content, gates, machines, tooling, routing, the process's own fields) refreshes
the change's proposed-changes diff. When the diff actually changed, the approvals already
given are withdrawn — each a RecordEdit naming the edit — the change's history records
the refresh, and the approvers are notified again.

The order's round (REGULATED mode): while a change order's approval is pending, or given
and not yet implemented, an edit that moves its draft from what the approval covered
(`approved_diff`), or an edit to its plan, withdraws the order's approvals and sends it
back for review — an approved order goes back to draft for a fresh round. Recorded and
told the same way; implementation refuses a draft that no longer matches. SIMPLIFIED mode
keeps edit-then-implement (Pattern C).

"Has this content moved since it was approved?" is one helper, changed_since_approval,
both rounds read. Edits reach here through signals (Tracker/signals.py) on the rows a
draft is made of; a save that touches many rows refreshes once, after it commits.
"""
from __future__ import annotations

import logging

from django.db import transaction

logger = logging.getLogger(__name__)

_REVIEW_STATUSES = ('SUBMITTED', 'UNDER_REVIEW')
_ORDER_ROUND = ('DRAFT', 'APPROVED')


def changed_since_approval(target, draft, reviewed):
    """The draft's diff now, when it differs from `reviewed` (what was approved); None
    when it hasn't moved. The one answer both rounds read."""
    from Tracker.services.change_control.diff import compute_process_diff, normalise_refs
    new = compute_process_diff(target, draft)
    # References compared by their stable identity on both sides: a diff stored before
    # 49 holds row ids (normalise_refs; change-control round 6, 5 follow-up).
    cache = {}
    return None if normalise_refs(new, cache) == normalise_refs(reviewed or {}, cache) else new


def _drafts_in_a_round(process_ids) -> set:
    """Of `process_ids` (drafts), those whose change is under review, or whose order is
    in its approval round."""
    from Tracker.models import ProcessChangeOrder, ProcessChangeRequest
    ids = set(process_ids)
    if not ids:
        return set()
    out = set(ProcessChangeRequest.objects.filter(  # tenant-safe: .objects auto-scopes
        draft_process_version_id__in=ids, status__in=_REVIEW_STATUSES)
        .values_list('draft_process_version_id', flat=True))
    out |= set(ProcessChangeOrder.objects.filter(  # tenant-safe: .objects auto-scopes
        draft_process_version_id__in=ids, status__in=_ORDER_ROUND)
        .values_list('draft_process_version_id', flat=True))
    return out


def drafts_under_review_for_step(step_id) -> set:
    """The DRAFT processes using this step row whose change is under review, or whose
    order is in its approval round."""
    from Tracker.models import ProcessStep
    return _drafts_in_a_round(ProcessStep.objects.filter(  # tenant-safe: .objects auto-scopes
        step_id=step_id, process__status='DRAFT').values_list('process_id', flat=True))


def draft_in_a_round(process_id) -> bool:
    return bool(_drafts_in_a_round([process_id]))


def schedule_refresh(process_ids, user=None) -> None:
    """Refresh each draft's change and order once the current transaction commits — in
    the tenant of the edit, which may no longer be current by then."""
    from Tracker.utils.tenant_context import get_current_tenant_id, tenant_context
    tenant_id = get_current_tenant_id()

    def run(pid):
        with tenant_context(tenant_id):
            refresh_submitted_change(pid, user=user)
            refresh_change_order(pid, user=user)

    for pid in set(process_ids or ()):
        transaction.on_commit(lambda pid=pid: run(pid))


def _who(user) -> str:
    return ((user.get_full_name() or user.get_username()) if user is not None
            else "A script or task outside the app")


def _withdraw_approvals(requests, actor, reason) -> int:
    """Withdraw every APPROVED answer on `requests` (pending ones), each a RecordEdit with
    `reason`, and ask the approvers again. Returns how many."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ApprovalDecision, RecordEdit
    withdrawn = 0
    for request in requests:
        for response in request.responses.filter(decision=ApprovalDecision.APPROVED):
            RecordEdit.objects.create(
                tenant=response.tenant,
                content_type=ContentType.objects.get_for_model(type(response)),
                object_id=response.id, field_name='decision',
                old_value=ApprovalDecision.APPROVED, new_value=ApprovalDecision.WITHDRAWN,
                edited_by=actor, reason=reason)
            response.decision = ApprovalDecision.WITHDRAWN
            response.save(update_fields=['decision'])
            withdrawn += 1
        try:
            request.notify_approvers()
        except Exception:  # noqa: BLE001 - the refresh stands whatever the notice does
            logger.exception("draft refresh: could not notify approvers of %s", request.approval_number)
    return withdrawn


def _requests_for(obj, *, statuses):
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ApprovalRequest
    return ApprovalRequest.objects.filter(  # tenant-safe: .objects auto-scopes
        content_type=ContentType.objects.get_for_model(type(obj)),
        object_id=str(obj.id), status__in=statuses, archived=False)


def refresh_submitted_change(process_id, user=None) -> int:
    """Recompute the diff of the change under review whose draft is `process_id`. When
    it differs from what reviewers saw: withdraw the approvals given, record the
    refresh, notify the approvers. Returns the approvals withdrawn."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ProcessChangeRequest, RecordEdit

    withdrawn = 0
    for pcr in (ProcessChangeRequest.objects  # tenant-safe: .objects auto-scopes
                .filter(draft_process_version_id=process_id, status__in=_REVIEW_STATUSES)
                .select_related('target_process', 'draft_process_version')):
        new = changed_since_approval(pcr.target_process, pcr.draft_process_version,
                                     pcr.proposed_change_diff)
        if new is None:
            continue
        # Outside a request (a script, a task) the edit has no user: the change's
        # submitter stands in, the history saying so.
        actor = user or pcr.submitted_by
        who = _who(user)
        with transaction.atomic():
            pcr.proposed_change_diff = new
            pcr.save(update_fields=['proposed_change_diff', 'updated_at'])
            withdrawn_here = _withdraw_approvals(
                _requests_for(pcr, statuses=('PENDING',)), actor,
                f"{pcr.artifact_number}'s draft was edited by {who} after this approval; it "
                f"must be approved again on the changes as they stand.")
            # The change's history (shown on its page): who edited, and what it undid.
            RecordEdit.objects.create(
                tenant=pcr.tenant, content_type=ContentType.objects.get_for_model(ProcessChangeRequest),
                object_id=pcr.id, field_name='proposed_change_diff', old_value='(as reviewed)',
                new_value='(refreshed)', edited_by=actor,
                reason=(f"{who} edited the draft; "
                        + (f"{withdrawn_here} approval{'s' if withdrawn_here != 1 else ''} withdrawn."
                           if withdrawn_here else "no approvals had been given.")))
            withdrawn += withdrawn_here
    return withdrawn


def refresh_change_order(process_id, user=None, *, plan_edited: str = '') -> int:
    """The order's round for every change order whose draft is `process_id`
    (refresh_order). Returns the approvals withdrawn."""
    from Tracker.models import ProcessChangeOrder
    return sum(refresh_order(pco, user, plan_edited=plan_edited)
               for pco in (ProcessChangeOrder.objects  # tenant-safe: .objects auto-scopes
                           .filter(draft_process_version_id=process_id, status__in=_ORDER_ROUND)
                           .select_related('request__target_process', 'draft_process_version')))


def refresh_order(pco, user=None, *, plan_edited: str = '') -> int:
    """The order's round (REGULATED), keyed by the ORDER — an extension order has no
    draft (change-control round 6, 3): while its approval is pending or given (not yet
    implemented), when its draft has moved from what the approval covered — or its plan
    was edited (`plan_edited`: what) — withdraw its approvals and send it back for
    review: a pending request asks again; an approved order goes back to DRAFT, its round
    retired, to be sent for approval anew. Recorded on the order (who, what changed).
    Returns the approvals withdrawn."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ProcessChangeOrder, RecordEdit
    from Tracker.services.change_control.process_change import (
        ChangeControlMode, resolve_change_control_mode,
    )

    withdrawn = 0
    for pco in [pco]:
        if pco.status not in _ORDER_ROUND:
            continue
        if resolve_change_control_mode(pco.tenant) != ChangeControlMode.REGULATED:
            continue
        live = _requests_for(pco, statuses=('PENDING', 'APPROVED'))
        if not live.exists():
            continue   # not sent for approval yet: edit away
        new = (changed_since_approval(pco.request.target_process, pco.draft_process_version,
                                      pco.approved_diff)
               if pco.draft_process_version_id else None)
        if new is None and not plan_edited:
            continue
        actor = user or pco.authored_by or pco.request.submitted_by
        who = _who(user)
        what = plan_edited or "its draft routing"
        with transaction.atomic():
            # Pending or given: every approval on the round comes back.
            withdrawn_here = _withdraw_approvals(
                live, actor,
                f"{pco.artifact_number}: {who} edited {what} after this approval; it must be "
                f"approved again on the order as it stands.")
            # Asked again on the order as it stands: everything implementation checks is
            # re-snapshotted, the plan as well as the draft (snapshot_order_approval, the one
            # home; round 7, 1) — the plan alone stayed stale and stranded the order.
            from Tracker.services.change_control.process_change import snapshot_order_approval
            fields = ['updated_at'] + snapshot_order_approval(pco)
            if pco.status == ProcessChangeOrder.Status.APPROVED:
                # Approved, not yet implemented: back for a fresh round.
                from Tracker.services.change_control.rebase import _retire_approvals
                _retire_approvals(pco)
                pco.status = ProcessChangeOrder.Status.DRAFT
                pco.approved_at = None
                pco.approved_by = None
                fields += ['status', 'approved_at', 'approved_by']
            pco.save(update_fields=fields)
            RecordEdit.objects.create(
                tenant=pco.tenant, content_type=ContentType.objects.get_for_model(ProcessChangeOrder),
                object_id=pco.id, field_name='approved_diff', old_value='(as approved)',
                new_value='(sent back for review)', edited_by=actor,
                reason=(f"{who} edited {what} after the order's approval; "
                        + (f"{withdrawn_here} approval{'s' if withdrawn_here != 1 else ''} withdrawn."
                           if withdrawn_here else "it goes back for approval.")))
            withdrawn += withdrawn_here
    return withdrawn
