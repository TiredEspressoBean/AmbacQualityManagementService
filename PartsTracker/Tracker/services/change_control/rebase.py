"""A process change proposed against a routing that has since moved on.

When two changes target the same routing and one ships first, the other's draft is
anchored at a version that's no longer current. The author redoes the change on the
current routing (user ruling 2026-12-09) — nothing is replayed automatically:

- `find_current_approved(process)` — the routing line's live approved version.
- `pcr_out_of_date(pcr)` — why the change no longer applies as approved, or None.
  approve_pcr and implement_pco refuse with it.
- `bring_pcr_up_to_date(pcr, user=)` — forks a fresh draft from the current approved
  version, repoints the change at it, keeps what was proposed before
  (`previous_change_diff`) for the author to re-make, and sends it for approval again.

The automatic replay this replaced lost added steps' identity and edges, didn't carry
substeps or process fields, raised on machines and tooling, let abandoned approved
siblings block later changes, and kept signatures through a conflict (change-control
hunt 2026-12-09). A regulated change to a controlled specification is the author's to
redo, on the routing as it now stands.
"""
from __future__ import annotations

from django.db import transaction

from Tracker.models import Processes, ProcessChangeRequest, ProcessStatus

OUT_OF_DATE = "The routing changed since this was proposed — bring the change up to date."


def find_current_approved(baseline_process: Processes) -> Processes:
    """Return the latest APPROVED row in `baseline_process`'s version
    line. Handles branched chains — multiple open PCRs sibling-forking
    from the same baseline produce a tree, and the answer is the most
    recently-promoted APPROVED node anywhere in that tree.

    Filters out archived rows and prefers `is_current_version=True`
    candidates so a branched tree where one sibling approved and
    flipped the baseline can't accidentally return a deeper,
    superseded APPROVED node. Falls back to `baseline_process` when
    no descendant is APPROVED (typical state during in-flight PCRs
    that haven't been implemented yet — the baseline itself is still
    the live spec).
    """
    visited: set = set()
    queue: list = [baseline_process]
    chain: list = []
    while queue:
        node = queue.pop(0)
        if node.id in visited:
            continue
        visited.add(node.id)
        chain.append(node)
        # tenant-safe: anchored on previous_version=<in-tenant Process>.
        # Walk THROUGH archived rows: approve_process archives a superseded APPROVED
        # version, so stopping at archived rows ended the walk at the first one and,
        # with two changes shipped while a third was open, returned a stale version
        # (change-control hunt 2026-12-09, C1). Archived rows are never candidates
        # (filtered below).
        for successor in (
            Processes.objects
            .filter(previous_version=node)
            .exclude(id__in=visited)
        ):
            queue.append(successor)
        if len(visited) > 100:  # Defensive bound on tree exploration.
            break

    # A temporary change is APPROVED and not archived, but it is a deviation for named
    # work orders, never the line's live spec — excluded outright rather than left to
    # the is_current preference, or a later permanent PCR could build on it and make
    # the deviation permanent.
    approved = [
        p for p in chain
        if p.status == ProcessStatus.APPROVED and not p.archived
        and not getattr(p, 'is_temporary', False)
    ]
    if not approved:
        return baseline_process
    # Prefer rows still marked `is_current_version=True`. In a healthy
    # branched tree exactly one APPROVED node carries that flag once
    # `approve_process` has flipped the predecessor; older APPROVED
    # ancestors are no longer current. Fall through to latest-by-
    # version only when no candidate carries the flag (legacy data
    # from before the flip was wired up).
    current = [p for p in approved if getattr(p, 'is_current_version', False)]
    pool = current or approved
    return max(pool, key=lambda p: p.version or 0)


def pcr_out_of_date(pcr: ProcessChangeRequest) -> str | None:
    """Why `pcr` no longer applies to its routing as proposed — its target is no longer
    the line's current approved version — or None. An extension of a temporary change
    has no routing of its own to be out of date with."""
    if pcr.extends_request_id is not None or pcr.target_process_id is None:
        return None
    current = find_current_approved(pcr.target_process)
    return OUT_OF_DATE if current.pk != pcr.target_process_id else None


def bring_pcr_up_to_date(pcr: ProcessChangeRequest, *, user) -> ProcessChangeRequest:
    """Re-anchor `pcr` on the routing as it now stands (user ruling 2026-12-09): fork a
    fresh draft from the current approved version and point the change at it, keeping
    what it proposed before (`previous_change_diff`) for the author to re-make on the
    new draft. The old draft is archived.

    The same at every status. A submitted change stays under review: the approvals
    already given are withdrawn under the draft-refresh rule (the diff changed). An
    approved one goes back to SUBMITTED with a new approval request, and its order back
    to DRAFT until it is approved again. A draft change just moves.

    Raises:
        ValueError: the change has ended, is an extension, or is already up to date.
    """
    from Tracker.services.change_control.diff import compute_process_diff
    from Tracker.services.mes.processes import create_new_process_version

    S = ProcessChangeRequest.Status
    if pcr.status not in (S.DRAFT, S.SUBMITTED, S.UNDER_REVIEW, S.APPROVED):
        raise ValueError(f"{pcr.artifact_number} is {pcr.get_status_display().lower()}; "
                         "there is nothing to bring up to date.")
    if pcr.extends_request_id is not None:
        raise ValueError("An extension moves a temporary change's end date; it has no "
                         "routing of its own to bring up to date.")
    order = getattr(pcr, 'order', None)
    if order is not None and order.status not in ('DRAFT', 'APPROVED'):
        raise ValueError(f"{order.artifact_number} is {order.get_status_display().lower()}; "
                         "it can't be brought up to date.")
    target = pcr.target_process
    current = find_current_approved(target)
    if current.pk == target.pk:
        raise ValueError(f"{pcr.artifact_number} is already on the current routing.")

    with transaction.atomic():
        old_draft = pcr.draft_process_version
        previous = pcr.proposed_change_diff or (
            compute_process_diff(target, old_draft) if old_draft is not None else {})
        new_draft = create_new_process_version(
            current, user=user, allow_multiple_drafts=True, supersede_source=False,
            change_description=(f"{pcr.artifact_number} brought up to date: "
                                f"v{target.version} → v{current.version}"))
        if old_draft is not None and old_draft.status == ProcessStatus.DRAFT and not old_draft.archived:
            old_draft.archived = True
            old_draft.is_current_version = False
            old_draft.save(update_fields=['archived', 'is_current_version', 'updated_at'])

        pcr.previous_change_diff = previous
        pcr.target_process = current
        pcr.baseline_version_id = current.pk
        pcr.draft_process_version = new_draft
        pcr.save(update_fields=['previous_change_diff', 'target_process', 'baseline_version_id',
                                'draft_process_version', 'updated_at'])

        if pcr.status in (S.SUBMITTED, S.UNDER_REVIEW):
            # The diff under review changed (to nothing yet): approvals given are
            # withdrawn and the approvers told, as for any edit of a submitted draft.
            from Tracker.services.change_control.draft_refresh import refresh_submitted_change
            refresh_submitted_change(new_draft.pk, user=user)
        elif pcr.status == S.APPROVED:
            from Tracker.models import ApprovalRequest, ApprovalTemplate
            pcr.status = S.SUBMITTED
            pcr.proposed_change_diff = compute_process_diff(current, new_draft)
            pcr.save(update_fields=['status', 'proposed_change_diff', 'updated_at'])
            if order is not None:
                order.status = 'DRAFT'
                order.draft_process_version = new_draft
                order.save(update_fields=['status', 'draft_process_version', 'updated_at'])
            template = ApprovalTemplate.default_for('PCR_APPROVAL')
            if template is None:
                raise ValueError("PCR_APPROVAL approval template not found.")
            ApprovalRequest.create_from_template(
                content_object=pcr, template=template, requested_by=user,
                reason=f"PCR brought up to date: {pcr.artifact_number} - {pcr.title}")
        else:
            pcr.proposed_change_diff = compute_process_diff(current, new_draft)
            pcr.save(update_fields=['proposed_change_diff', 'updated_at'])
    return pcr
