"""
"Needs you" — what is waiting on a person, from every area, in one list.

The home page's top card and the Inbox read this one definition (user's backlog doc,
"Needs You" Home; built 2026-12-01). An area registers a SOURCE: a cheap query for what
is waiting, the permission needed to ACT on it (the one the acting viewset checks — no
role or group-name logic), how its due date is worked out, and where to act.

Whose an item is:
- assigned to someone: theirs alone — never offered to anyone else (the work-queue
  ownership rule, Up next 2026-11-04);
- unassigned: everyone who holds the source's permission.

Urgency is the due date against the plant's today: overdue, due today, this week
(within 7 days), upcoming (later, or no due date).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Iterable

from Tracker.models import lot_status_meaning
from Tracker.services.core.clock import plant_tz, tenant_today

# A source lists at most this many; the home card shows 8, the Inbox the lot.
SOURCE_CAP = 50


@dataclass(frozen=True)
class AttentionItem:
    kind: str                 # the source's key
    object_id: str
    title: str
    detail: str
    due: date | None
    link: str                 # where to act (an app path)
    assignee_id: int | None   # None = unassigned: anyone with the source's perm
    record: object = None     # the row itself, for kinds the Inbox renders in full


@dataclass(frozen=True)
class Source:
    kind: str
    label: str
    perm: str | None          # held to see UNASSIGNED items; None = always the user's own
    items: Callable           # (tenant, user) -> Iterable[AttentionItem]


def _local_date(dt, tenant):
    """A moment's date on the plant's calendar."""
    return dt.astimezone(plant_tz(tenant)).date() if dt else None


# ---- Sources -----------------------------------------------------------------------

def _held_lots(tenant, user) -> Iterable[AttentionItem]:
    """Lots on hold — at receiving, or held by hand from stock; any hold needs clearing.
    Overdue once the shop's grace has passed since the hold was placed. Acting:
    releasing the hold (approve_disposition)."""
    from django.db.models import F
    from Tracker.models import MaterialLot
    from Tracker.services.qms.lot_holds import hold_label
    grace = timedelta(days=tenant.receiving_grace_days)
    lots = (MaterialLot.objects  # tenant-safe: explicit tenant filter
            .filter(tenant=tenant, archived=False, status='QUARANTINE')
            .exclude(hold_reason='')
            # A piece split off before the decision follows its delivery: one hold
            # (MaterialLotQuerySet.deliveries). A piece held on its own is its own hold,
            # whatever its parent's status.
            .deliveries()
            .select_related('material', 'material_type', 'supplier')
            # Oldest first, those from before held_at was recorded first of all: the cap
            # mustn't cut the longest-waiting.
            .order_by(F('held_at').asc(nulls_first=True), 'received_date')[:SOURCE_CAP])
    for lot in lots:
        since = _local_date(lot.held_at, tenant) or lot.received_date
        what = (lot.material.name if lot.material_id else
                lot.material_type.name if lot.material_type_id else '')
        reasons = ", ".join(hold_label(c) for c in (lot.hold_reasons or [lot.hold_reason]))
        yield AttentionItem(
            kind='held_lot', object_id=str(lot.id),
            title=f"Lot {lot.lot_number} is on hold",
            detail=" · ".join(p for p in (what, reasons,
                                           lot.supplier.name if lot.supplier_id else '') if p),
            due=since + grace if since else None,
            link=f"/production/material-lots/{lot.id}", assignee_id=None)


def _awaiting_inspection(tenant, user) -> Iterable[AttentionItem]:
    """Lots received and waiting for incoming inspection — due the shop's grace after
    they arrived. Acting: accepting or rejecting (inspect_materiallot)."""
    from Tracker.models import MaterialLot
    from Tracker.services.qms.incoming_inspection import awaiting_inspection
    grace = timedelta(days=tenant.receiving_grace_days)
    # The inspection queue's own definition (no bulk core lots, no split pieces following
    # their parent), narrowed to lots waiting for inspection — held ones are _held_lots.
    lots = (awaiting_inspection(MaterialLot.objects.filter(tenant=tenant))  # tenant-safe: explicit tenant filter
            .filter(status__in=lot_status_meaning.PENDING_DECISION)
            .select_related('material', 'material_type', 'supplier')
            .order_by('received_date', 'lot_number')[:SOURCE_CAP])
    for lot in lots:
        what = (lot.material.name if lot.material_id else
                lot.material_type.name if lot.material_type_id else '')
        yield AttentionItem(
            kind='awaiting_inspection', object_id=str(lot.id),
            title=f"Inspect lot {lot.lot_number}",
            detail=" · ".join(p for p in (what, lot.supplier.name if lot.supplier_id else '') if p),
            due=lot.received_date + grace if lot.received_date else None,
            link=f"/production/receiving-inspection/{lot.id}", assignee_id=None)


def _late_deliveries(tenant, user) -> Iterable[AttentionItem]:
    """Expected receipts late or due today — the supplier's promised date. Acting:
    chasing the supplier (chase_materiallot). Only the cheap lot query, not the late-
    deliveries page's BOM walk."""
    from Tracker.models import MaterialLot
    today = tenant_today(tenant)
    lots = (MaterialLot.objects  # tenant-safe: explicit tenant filter
            .filter(tenant=tenant, archived=False).awaited()
            .filter(promised_date__lte=today)
            .select_related('material', 'material_type', 'supplier')
            .order_by('promised_date', 'lot_number')[:SOURCE_CAP])
    for lot in lots:
        what = (lot.material.name if lot.material_id else
                lot.material_type.name if lot.material_type_id else '')
        late = (today - lot.promised_date).days
        yield AttentionItem(
            kind='late_delivery', object_id=str(lot.id),
            title=(f"{lot.supplier.name if lot.supplier_id else 'Supplier'}: "
                   f"{'due today' if late == 0 else f'{late} day' + ('s' if late != 1 else '') + ' late'}"),
            detail=" · ".join(p for p in (what, lot.lot_number) if p),
            due=lot.promised_date,
            link=f"/production/material-lots/{lot.id}", assignee_id=None)


def _training_due_me(tenant, user) -> Iterable[AttentionItem]:
    """The user's own required training that is missing or overdue (training_due)."""
    from Tracker.services.training import training_due
    for item in training_due(tenant, user=user, expiring_within_days=None)[:SOURCE_CAP]:
        yield AttentionItem(
            kind='training_due', object_id=item.training_type_id,
            title=f"{item.training_name}: {item.status_text.lower()}",
            detail="Required training",
            due=item.due_date,
            link="/quality/training/due", assignee_id=user.pk)


def _capa_tasks(tenant, user) -> Iterable[AttentionItem]:
    """CAPA tasks assigned to the user still to do, on open CAPAs — the overdue sweep's
    rule (open_capa_tasks): a cancelled task, or a task of a cancelled CAPA, isn't
    waiting on anyone."""
    from Tracker.models import CapaTasks
    from Tracker.services.qms.capa import open_capa_tasks
    tasks = (open_capa_tasks(CapaTasks.objects.for_user(user).filter(tenant=tenant))  # tenant-safe: explicit tenant filter
             .filter(assigned_to=user)
             .select_related('capa').order_by('due_date')[:SOURCE_CAP])
    for t in tasks:
        yield AttentionItem(
            kind='capa_task', object_id=str(t.id),
            # Whole: the list shortens it with an ellipsis (a cut here read as a typo).
            title=f"{t.task_number}: {t.description}" if t.description else t.task_number,
            detail=t.capa.capa_number if t.capa_id else '',
            due=t.due_date, link=f"/quality/capas/{t.capa_id}" if t.capa_id else "/inbox",
            assignee_id=user.pk, record=t)


def _approvals(tenant, user) -> Iterable[AttentionItem]:
    """Approval requests waiting on the user to decide (pending_approvals_for — the same
    definition as the approvals inbox endpoint)."""
    from Tracker.models import ApprovalRequest
    from Tracker.services.core.approval import pending_approvals_for
    qs = (pending_approvals_for(ApprovalRequest.objects.for_user(user).filter(tenant=tenant), user, tenant)  # tenant-safe: explicit tenant filter
          .select_related('requested_by', 'content_type')
          .prefetch_related('responses', 'approver_assignments', 'group_assignments')
          .order_by('due_date')[:SOURCE_CAP])
    for a in qs:
        yield AttentionItem(
            kind='approval', object_id=str(a.id),
            title=f"Approve {a.approval_number}",
            detail=a.get_approval_type_display() if hasattr(a, 'get_approval_type_display') else '',
            due=_local_date(a.due_date, tenant),
            link="/inbox", assignee_id=user.pk, record=a)


def _disposition_rows(tenant, user, *, assigned_to, whole_lot_requests=True):
    from django.db.models import Q
    from Tracker.models import QuarantineDisposition
    from Tracker.services.qms.lot_reject import HOLD_WHOLE_LOT_REJECT_REQUESTED
    qs = (QuarantineDisposition.objects.for_user(user).filter(tenant=tenant)  # tenant-safe: explicit tenant filter
          .open().select_related('ncr'))
    if assigned_to is not None:
        qs = qs.filter(assigned_to=assigned_to)
    else:
        # Nobody's yet: only what waits on a decision — undecided (the dashboard's
        # undecided()), or an open whole-lot request (lot_reject._open_request's rule)
        # for whoever may confirm it. A decided disposition still being carried out (an
        # operator's send-to-rework) isn't waiting on a lead.
        requests = qs.filter(material_lot__status='QUARANTINE',
                             material_lot__hold_reasons__contains=[HOLD_WHOLE_LOT_REJECT_REQUESTED],
                             decision_authorized_by__isnull=True).values('pk')
        waiting = Q(pk__in=qs.undecided().values('pk'))
        qs = qs.filter(assigned_to__isnull=True)
        qs = (qs.filter(waiting | Q(pk__in=requests)) if whole_lot_requests
              else qs.filter(waiting).exclude(pk__in=requests))
    for d in qs.order_by('due_date')[:SOURCE_CAP]:
        yield AttentionItem(
            kind='disposition', object_id=str(d.id),
            # Assigned and already decided: what's left is to carry it out.
            title=f"{'Carry out' if d.is_decided else 'Decide'} {d.disposition_number}",
            detail=(d.ncr.description if d.ncr_id else '') or '',
            due=d.due_date, link=f"/production/dispositions/{d.id}/edit",
            assignee_id=assigned_to.pk if assigned_to is not None else None, record=d)


def _dispositions(tenant, user) -> Iterable[AttentionItem]:
    """Dispositions assigned to the user and still open — what the Inbox listed."""
    return _disposition_rows(tenant, user, assigned_to=user)


def _unassigned_dispositions(tenant, user) -> Iterable[AttentionItem]:
    """Open dispositions nobody has taken — for QA and leads (change_ncr, the "NCRs to
    take" line; ruling 2026-12-01). Gone from everyone's list once someone takes one.
    An open whole-lot reject request is offered only to whoever may confirm it
    (reject_whole_lot) — "Decide" it, and the confirm refused everyone else."""
    from Tracker.services.qms.lot_reject import can_reject_whole_lot
    return _disposition_rows(tenant, user, assigned_to=None,
                             whole_lot_requests=can_reject_whole_lot(user, tenant))


SOURCES: tuple[Source, ...] = (
    Source('held_lot', 'Lots on hold', 'approve_disposition', _held_lots),
    Source('awaiting_inspection', 'Lots waiting for inspection', 'inspect_materiallot',
           _awaiting_inspection),
    Source('late_delivery', 'Late deliveries', 'chase_materiallot', _late_deliveries),
    Source('training_due', 'Your training', None, _training_due_me),
    Source('capa_task', 'CAPA tasks', None, _capa_tasks),
    Source('approval', 'Approvals', None, _approvals),
    Source('disposition', 'Dispositions', None, _dispositions),
    Source('disposition_unassigned', 'Dispositions to take', 'change_ncr', _unassigned_dispositions),
)

BUCKETS = ('overdue', 'due_today', 'this_week', 'upcoming')


def bucket_of(due: date | None, today: date) -> str:
    if due is None:
        return 'upcoming'
    if due < today:
        return 'overdue'
    if due == today:
        return 'due_today'
    if due <= today + timedelta(days=7):
        return 'this_week'
    return 'upcoming'


def needs_you(tenant, user, *, limit: int | None = None) -> dict:
    """What's waiting on ``user``: {bucket: [AttentionItem…]} plus the total, each bucket
    soonest-due first. ``limit`` keeps the first N across the buckets in order — overdue
    first (the home card); None keeps them all (the Inbox)."""
    from Tracker.utils.tenant_context import tenant_context
    today = tenant_today(tenant)
    mine: list[AttentionItem] = []
    # The tenant is explicit, request or not (a digest, a Celery task): permissions are
    # checked in IT, and the sources' for_user() reads it as the request would set it.
    previous = getattr(user, '_current_tenant', None)
    user._current_tenant = tenant
    try:
        with tenant_context(tenant.pk):
            for source in SOURCES:
                if source.perm is not None and not user.has_tenant_perm(source.perm, tenant):
                    continue
                for item in source.items(tenant, user):
                    # Assigned to someone else: never offered to this user.
                    if item.assignee_id is not None and item.assignee_id != user.pk:
                        continue
                    mine.append(item)
    finally:
        user._current_tenant = previous
    grouped: dict[str, list[AttentionItem]] = {b: [] for b in BUCKETS}
    for item in mine:
        grouped[bucket_of(item.due, today)].append(item)
    for b in BUCKETS:
        grouped[b].sort(key=lambda i: (i.due is None, i.due or today, i.title))
    total = len(mine)
    if limit is not None:
        left = limit
        for b in BUCKETS:
            grouped[b] = grouped[b][:max(left, 0)]
            left -= len(grouped[b])
    return {'buckets': grouped, 'total': total, 'today': today}
