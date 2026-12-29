"""
Part-approval lifecycle + resolution.

A `PartApproval` says a `(part_type, supplier)` is approved for production via
PPAP (auto/IATF) or FAI / AS9102 (aero), with a status and expiry. The receiving
gate checks for an active, in-date APPROVED/CONDITIONAL record — resolved here,
not stored.

Lifecycle transitions live here (not in `save()`): open -> grant/submit ->
suspend / disqualify / expire. The grant can ride the approval engine
(`submit_for_approval`), or be applied directly by an authorized user (`grant`).

Simpler than supplier qualification: there is no scope-type union — the scope is
always the `(part_type, supplier)` pair.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from Tracker.models import PartApproval
from Tracker.services.core.clock import tenant_today


@dataclass(frozen=True)
class PartApprovalStatus:
    """Resolved standing of a (part_type, supplier) pair."""
    approved: bool
    status: str | None
    approval_type: str | None
    expiry_date: object | None          # datetime.date | None
    days_to_expiry: int | None
    record_id: str | None


# ---------------------------------------------------------------------------
# Resolution (the approval query)
# ---------------------------------------------------------------------------

def _active_qs(part_type, supplier):
    from django.db.models import Q
    today = tenant_today(supplier.tenant_id)
    return (
        PartApproval.objects
        .filter(PartApproval.LIVE, part_type=part_type, supplier=supplier)
        .filter(Q(effective_date__isnull=True) | Q(effective_date__lte=today))
        .filter(Q(expiry_date__isnull=True) | Q(expiry_date__gte=today))
        .order_by('-effective_date', '-created_at')
    )


def approving_record_for(*, part_type, supplier):
    """Return the active part approval covering (part_type, supplier), or None."""
    if part_type is None or supplier is None:
        return None
    return _active_qs(part_type, supplier).first()


def is_part_approved(*, part_type, supplier) -> bool:
    return approving_record_for(part_type=part_type, supplier=supplier) is not None


def resolve_status(*, part_type, supplier) -> PartApprovalStatus:
    record = approving_record_for(part_type=part_type, supplier=supplier)
    if record is None:
        return PartApprovalStatus(False, None, None, None, None, None)
    days = None
    if record.expiry_date:
        days = (record.expiry_date - tenant_today(record.tenant)).days
    return PartApprovalStatus(
        approved=True, status=record.status, approval_type=record.approval_type,
        expiry_date=record.expiry_date, days_to_expiry=days, record_id=str(record.id),
    )


# ---------------------------------------------------------------------------
# Lifecycle transitions
# ---------------------------------------------------------------------------

def open_approval(*, part_type, supplier, approval_type=PartApproval.APPROVAL_PPAP,
                  reference='', user=None, notes='') -> PartApproval:
    """Create a PENDING part-approval record."""
    if part_type is None:
        raise ValueError("A part approval requires a part_type.")
    if supplier is None:
        raise ValueError("A part approval requires a supplier.")
    return PartApproval.objects.create(
        part_type=part_type, supplier=supplier, approval_type=approval_type,
        reference=reference, notes=notes,
        approved_by=user if (user and getattr(user, 'is_authenticated', False)) else None,
    )


def grant(approval, *, user=None, conditional=False, effective_date=None, expiry_date=None):
    """Directly grant a part approval (-> APPROVED, or CONDITIONAL). Used after an
    approval completes, or by an authorized user. Idempotent on the target status."""
    if approval.status == 'DISQUALIFIED':
        raise ValueError("A disqualified part approval must be re-opened, not granted.")
    from Tracker.services.qms.supplier_qualification import assert_live_expiry
    assert_live_expiry(expiry_date if expiry_date is not None else approval.expiry_date,
                       approval.tenant)
    approval.status = 'CONDITIONAL' if conditional else 'APPROVED'
    approval.effective_date = effective_date or approval.effective_date or tenant_today(approval.tenant)
    if expiry_date is not None:
        approval.expiry_date = expiry_date
    if user and getattr(user, 'is_authenticated', False):
        approval.approved_by = user
    approval.save(update_fields=['status', 'effective_date', 'expiry_date', 'approved_by', 'updated_at'])
    # Back on the approved list: lots held at the dock for it come off that hold (one
    # lifecycle with supplier qualifications, user ruling 2026-12-09 — Q6).
    from Tracker.services.qms.receiving_inspection import release_supplier_lots_at_dock
    release_supplier_lots_at_dock(approval.supplier,
                                  user if getattr(user, 'is_authenticated', False) else None)
    return approval


def submit_for_approval(approval, *, template, user):
    """Route the grant through the approval engine. Status stays PENDING until the
    approval completes (completion -> call `grant`)."""
    from Tracker.services.core.approval import create_approval_from_template

    with transaction.atomic():
        request = create_approval_from_template(
            content_object=approval, template=template, requested_by=user,
            reason=f"Approve {approval.part_type.name} from {approval.supplier.name}.",
        )
        approval.approval_request = request
        approval.save(update_fields=['approval_request', 'updated_at'])
    return request


def suspend(approval, *, user=None, reason=''):
    approval.status = 'SUSPENDED'
    if reason:
        approval.notes = (approval.notes + f"\n[SUSPENDED] {reason}").strip()
    approval.save(update_fields=['status', 'notes', 'updated_at'])
    _hold_lots_at_dock(approval)
    return approval


def disqualify(approval, *, user=None, reason=''):
    approval.status = 'DISQUALIFIED'
    if reason:
        approval.notes = (approval.notes + f"\n[DISQUALIFIED] {reason}").strip()
    approval.save(update_fields=['status', 'notes', 'updated_at'])
    _hold_lots_at_dock(approval)
    return approval


@transaction.atomic
def expire(approval):
    """Expire it and hold its lots at the dock as one unit: a failing hold left it
    EXPIRED (no longer swept) with the lots never held."""
    approval.status = 'EXPIRED'
    approval.save(update_fields=['status', 'updated_at'])
    _hold_lots_at_dock(approval)
    return approval


def _hold_lots_at_dock(approval) -> None:
    """Off the approved list: the supplier's undecided dock lots take the hold receipt
    would have given them — the one lifecycle shared with supplier qualifications (user
    ruling 2026-12-09; a part approval's suspension, disqualification or expiry left
    them acceptable — Q6)."""
    from Tracker.services.qms.receiving_inspection import hold_supplier_lots_at_dock
    # The lapse covers this part type: a hold a person released on another part's lot
    # stands (user ruling 2026-12-15).
    hold_supplier_lots_at_dock(approval.supplier, part_type=approval.part_type)
