"""Sequential approvals as ordered stages (user decision 2026-10-29).

A SEQUENTIAL request runs in stages. Each stage is the request's user assignments
and group assignments that share a `sequence_order`; an assignment with no order (a
legacy group, or a role user added without one) belongs to a final stage after the
numbered ones. The stages come from the template's `approval_stages` when the request
is made (`assign_from_template`), so a template edit never re-orders a request in
flight.

- **A stage is done** when every user assigned to it has approved, and each group in
  it has a member who claimed it (a user assignment at the same order, source CLAIMED)
  — that member's approval is then part of "every user". A member named in the same
  stage covers the group too. A group stage is required.
- **Only the open stage acts.** The open stage is the first one not done. Approve and
  reject are refused for anyone outside it ("Not your turn — waiting on …"), as
  21 CFR 11.10(f) expects out-of-sequence steps to be blocked. A group member
  answering the open stage claims it in the same act.
- **One person, one stage.** A response is per person per request already; a member
  of a group is also refused the group if they're named in another stage.
- **Reject** at any stage ends the request (check_approval_status). **Withdraw** is
  refused once a later stage has answered.
- Only the open stage is notified, and the next one when it opens.

PARALLEL requests don't come through here.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# Orderless assignments sort after every numbered stage.
FINAL = 10 ** 6


@dataclass
class Stage:
    order: int
    user_ids: list = field(default_factory=list)       # required user assignments at this order
    claimed_ids: list = field(default_factory=list)    # of those, the ones claimed from a group
    group_ids: list = field(default_factory=list)
    covered_ids: list = field(default_factory=list)    # groups a delegated seat covers
    bound_ids: list = field(default_factory=list)      # users holding a seat for one group


def _order(value) -> int:
    return FINAL if value is None else value


def _as_group_id(value):
    """A group id kept in JSON (a string), as the UUID group_ids hold."""
    import uuid
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def stages(request) -> list[Stage]:
    """The request's stages, in order."""
    from Tracker.models import ApproverAssignmentSource
    by_order: dict[int, Stage] = {}
    for a in request.approver_assignments.filter(is_required=True):
        st = by_order.setdefault(_order(a.sequence_order), Stage(_order(a.sequence_order)))
        st.user_ids.append(a.user_id)
        if a.assignment_source == ApproverAssignmentSource.CLAIMED:
            st.claimed_ids.append(a.user_id)
        if a.covers_groups is not None:
            # A delegated seat: exactly the groups it was handed, none by the delegate's
            # own membership (round 6, 4a).
            st.covered_ids.extend(_as_group_id(g) for g in a.covers_groups)
            st.bound_ids.append(a.user_id)
        elif a.for_group_id:
            st.covered_ids.append(a.for_group_id)
            st.bound_ids.append(a.user_id)
    for g in request.group_assignments.all():
        st = by_order.setdefault(_order(g.sequence_order), Stage(_order(g.sequence_order)))
        st.group_ids.append(g.group_id)
    return [by_order[k] for k in sorted(by_order)]


def _approved_ids(request) -> set:
    from Tracker.models import ApprovalDecision
    return set(request.responses.filter(decision=ApprovalDecision.APPROVED)
               .values_list('approver_id', flat=True))


def _members(group_ids) -> dict:
    """{group_id: set(user ids)}"""
    from Tracker.models import UserRole
    out: dict = {g: set() for g in group_ids}
    for gid, uid in UserRole.objects.filter(group_id__in=list(group_ids)).values_list('group_id', 'user_id'):
        out.setdefault(gid, set()).add(uid)
    return out


def _unclaimed_groups(stage: Stage, members: dict) -> list:
    """Groups in the stage that no member covers yet. A member assigned to the same
    stage — named, or claimed from the group — covers it: they must approve for the
    stage to be done anyway, and a second member would only be asked to sign the same
    stage twice over. So does a seat delegated for the group (its `for_group`): the
    delegate holds the member's place, not a second one (user ruling 2026-12-10) — and
    only that place: their own membership doesn't also cover another group in the stage,
    one person filling two seats (round 4, 2b)."""
    present = set(stage.user_ids) - set(stage.bound_ids)
    return [g for g in stage.group_ids
            if g not in stage.covered_ids and not (members.get(g, set()) & present)]


def open_stage(request) -> Stage | None:
    """The first stage not yet done; None when every stage is."""
    approved = _approved_ids(request)
    all_stages = stages(request)
    members = _members({g for st in all_stages for g in st.group_ids})
    for st in all_stages:
        if any(u not in approved for u in st.user_ids) or _unclaimed_groups(st, members):
            return st
    return None


def _named_elsewhere(request, user_id, order) -> bool:
    return request.approver_assignments.filter(user_id=user_id).exclude(
        sequence_order=None if order == FINAL else order).exists()


def turn(request, user):
    """(may_act, group_to_claim, refusal) for `user` on `request`'s open stage.

    `group_to_claim` is the group a member's answer will claim (None when they're named
    in the stage). `refusal` is the message when they may not act.
    """
    st = open_stage(request)
    if st is None:
        return False, None, "Every stage of this approval is done."
    if user.id in st.user_ids:
        return True, None, None
    members = _members(st.group_ids)
    for gid in _unclaimed_groups(st, members):
        if user.id in members.get(gid, set()) and not _named_elsewhere(request, user.id, st.order):
            return True, gid, None
    return False, None, f"Not your turn — waiting on {waiting_on(request, st)}."


def waiting_on(request, st: Stage) -> str:
    """Who the open stage is waiting on, in words."""
    from Tracker.models import TenantGroup, User
    approved = _approved_ids(request)
    names = [u.get_full_name() or u.get_username()
             for u in User.objects.filter(id__in=[u for u in st.user_ids if u not in approved])]
    members = _members(st.group_ids)
    groups = TenantGroup.objects.filter(id__in=_unclaimed_groups(st, members))  # tenant-safe: the request's groups
    names += [g.name for g in groups]
    return ", ".join(names) or "the current stage"


def pending_users(request) -> list:
    """Who the open stage waits on: its named users who haven't approved, and the
    members of its unclaimed groups who aren't named in another stage."""
    from Tracker.models import User
    st = open_stage(request)
    if st is None:
        return []
    approved = _approved_ids(request)
    ids = {u for u in st.user_ids if u not in approved}
    members = _members(st.group_ids)
    for gid in _unclaimed_groups(st, members):
        ids |= {u for u in members.get(gid, set()) if not _named_elsewhere(request, u, st.order)}
    # Not the requester where they may not decide it: they were notified about their own
    # request (change-control round 5, 5).
    requester = request.requested_by
    if requester is not None and requester.pk in ids:
        from Tracker.services.core.approval import self_approval_permitted
        if not self_approval_permitted(request, requester):
            ids.discard(requester.pk)
    # Working staff only (tenant_membership.active_staff): a suspended member isn't
    # waited on (change-control hunt round 2, K3 sibling).
    from Tracker.services.core.tenant_membership import active_staff
    return list(active_staff(request.tenant_id).filter(id__in=ids))


def claim_for_turn(request, user, group_id):
    """Turn a group member's answer into a claim on the open stage: a required user
    assignment at that stage's order."""
    from Tracker.models import ApproverAssignment, ApproverAssignmentSource
    st = open_stage(request)
    ApproverAssignment.objects.get_or_create(
        approval_request=request, user=user,
        defaults=dict(is_required=True, sequence_order=None if st.order == FINAL else st.order,
                      assignment_source=ApproverAssignmentSource.CLAIMED, assigned_by=user))


def withdraw_refusal(request, approver_id) -> str | None:
    """A response stands once a later stage has answered."""
    from Tracker.models import ApprovalDecision
    mine = request.approver_assignments.filter(user_id=approver_id).first()
    if mine is None:
        return None
    k = _order(mine.sequence_order)
    later = [a.user_id for a in request.approver_assignments.all() if _order(a.sequence_order) > k]
    if request.responses.filter(approver_id__in=later).exclude(
            decision=ApprovalDecision.WITHDRAWN).exists():
        return "A later stage has already answered, so this response stands."
    return None


def assign_from_template(request, template, tenant) -> None:
    """Lay a SEQUENTIAL request's stages out from the template.

    `approval_stages` gives the order. A template without stages keeps the old shape:
    its default approvers in order, its groups after them. The template's auto-assign
    role becomes one final stage — every member required under ALL_REQUIRED, any one
    member (the role's group) otherwise. A template without stages puts the role in its
    groups' final stage instead.
    """
    from Tracker.models import (
        ApprovalFlows, ApproverAssignment, ApproverAssignmentSource, GroupApproverAssignment,
        TenantGroup, User,
    )
    raw = [s for s in (template.approval_stages or []) if (s.get('users') or s.get('groups'))]
    legacy = not raw
    if legacy:
        raw = [{'users': [u.id]} for u in template.default_approvers.all()]
        group_ids = list(template.default_groups.values_list('id', flat=True))
        if group_ids:
            raw.append({'groups': group_ids})

    # Who may be assigned: one rule with the parallel path (approval.assignable_approvers)
    # — working staff, and not the requester where they can't decide it themselves —
    # judged over the named stage users and the role's members together.
    from Tracker.services.core.approval import assignable_approvers
    from Tracker.services.core.tenant_membership import active_role_members
    role_members = (list(active_role_members(tenant, template.auto_assign_by_role))
                    if template.auto_assign_by_role else [])
    named = [uid for stage in raw for uid in (stage.get('users') or [])]
    allowed = {u.pk for u in assignable_approvers(request, named + role_members)}

    for i, stage in enumerate(raw):
        for uid in stage.get('users') or []:
            if int(getattr(uid, 'pk', uid)) not in allowed:   # ids may come as strings
                continue
            ApproverAssignment.objects.get_or_create(
                approval_request=request, user_id=uid,
                defaults=dict(is_required=True, sequence_order=i,
                              assignment_source=ApproverAssignmentSource.TEMPLATE_DEFAULT))
        for gid in stage.get('groups') or []:
            GroupApproverAssignment.objects.create(
                approval_request=request, group_id=gid, sequence_order=i,
                assignment_source=ApproverAssignmentSource.TEMPLATE_GROUP)

    if template.auto_assign_by_role:
        group = TenantGroup.objects.filter(tenant=tenant, name=template.auto_assign_by_role).first()  # tenant-safe
        # The role joins the stage its group is already in — staged templates as well as
        # legacy ones (A2): a later stage of the same people barred them from their
        # group's stage ("named elsewhere") and the request deadlocked. Saving the seeded
        # PCR/PCO templates in the editor makes exactly this shape. A legacy template
        # keeps its role in its groups' final stage, as before.
        in_stage = next((i for i, s in enumerate(raw) if group is not None
                         and str(group.id) in {str(g) for g in (s.get('groups') or [])}), None)
        if in_stage is not None:
            final = in_stage
        else:
            final = len(raw) - 1 if (legacy and raw and raw[-1].get('groups')) else len(raw)
        if template.approval_flow_type == ApprovalFlows.ALL_REQUIRED or group is None:
            for user in role_members:
                if user.pk not in allowed:
                    continue
                ApproverAssignment.objects.get_or_create(
                    approval_request=request, user=user,
                    defaults=dict(is_required=True, sequence_order=final,
                                  assignment_source=ApproverAssignmentSource.TEMPLATE_GROUP))
        else:
            # Already routed to the group by its stage: once (the unique constraint).
            GroupApproverAssignment.objects.get_or_create(
                approval_request=request, group=group,
                defaults=dict(sequence_order=final,
                              assignment_source=ApproverAssignmentSource.TEMPLATE_GROUP))


def describe(request) -> list[dict]:
    """The request's stages for display, in order: each with its number, whether it's
    the open one or done, and its people and groups with where they stand.

    A closed request (approved in one click, cancelled, withdrawn) has no open stage, and
    whoever never answered is NOT_ASKED, not PENDING: its card read "Cancelled — nobody
    is waiting" over a stage "Waiting on this stage" (walk 2026-12-09, W1)."""
    from Tracker.models import ApprovalDecision, TenantGroup, User
    all_stages = stages(request)
    st_open = open_stage(request)
    decisions = dict(request.responses.exclude(decision=ApprovalDecision.WITHDRAWN)
                     .values_list('approver_id', 'decision'))
    members = _members({g for st in all_stages for g in st.group_ids})
    users = {u.id: u for u in User.objects.filter(id__in={u for st in all_stages for u in st.user_ids})}
    groups = {g.id: g for g in TenantGroup.objects.filter(  # tenant-safe: the request's own groups
        id__in={g for st in all_stages for g in st.group_ids})}
    closed = request.status != 'PENDING'
    unanswered = 'NOT_ASKED' if closed else 'PENDING'
    open_order = None if closed else (st_open.order if st_open else None)
    from Tracker.services.core.approval import delegations
    handed = delegations(request)
    out = []
    for n, st in enumerate(all_stages, start=1):
        rows = []
        for uid in st.user_ids:
            u = users.get(uid)
            claimed_for = [groups[g].name for g in st.group_ids
                           if uid in members.get(g, set()) and uid in st.claimed_ids and g in groups]
            hand = handed.get(uid) or {}
            rows.append({'kind': 'user', 'id': str(uid),
                         'name': (u.get_full_name() or u.get_username()) if u else str(uid),
                         'status': decisions.get(uid, unanswered),
                         'for_group': claimed_for[0] if claimed_for else None,
                         # "B — on behalf of A", with why (a delegated seat).
                         'on_behalf_of': hand.get('on_behalf_of'),
                         'delegation_reason': hand.get('reason')})
        # The coverage rule open_stage reads (_unclaimed_groups, bound seats included): the
        # card said COVERED where the stage still waited (change-control round 5, 8).
        uncovered = set(_unclaimed_groups(st, members))
        for gid in st.group_ids:
            covered_by = gid not in uncovered
            rows.append({'kind': 'group', 'id': str(gid),
                         'name': groups[gid].name if gid in groups else str(gid),
                         'status': 'COVERED' if covered_by else unanswered, 'for_group': None,
                         'on_behalf_of': None, 'delegation_reason': None})
        if closed:
            done = all(r['status'] not in ('PENDING', 'NOT_ASKED') for r in rows)
        else:
            done = open_order is None or st.order < open_order
        out.append({'number': n, 'open': open_order is not None and st.order == open_order,
                    'done': done, 'members': rows})
    return out


def viewer_turn_refusal(request, user) -> str | None:
    """Why `user` can't answer `request` now, when the reason is the turn: they're an
    approver on it, but not in the open stage. None otherwise."""
    if request.sequence_type != 'SEQUENTIAL' or request.status != 'PENDING' or user is None:
        return None
    if not request.is_eligible_somewhere(user):
        return None
    may, _, refusal = turn(request, user)
    return None if may else refusal
