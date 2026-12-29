"""
Inventory stock-state seam.

This is the deliberate boundary between receiving-inspection orchestration and
how stock state is actually represented. **Phase 1 implementation simply flips
`MaterialLot.status`** (status is a non-versioning operational field, so flips do
not mint new versions). **Phase 2 replaces these bodies with postings to the
append-only inventory ledger** — callers and signatures stay fixed, so the swap is
contained here and nowhere else.

Functions take a MaterialLot instance (matching `services/mes/material_lot.py`),
lock the row, validate the source state, and persist. Domain errors raise
``ValueError`` (the viewset translates to HTTP 400).
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal

from django.db import transaction

from Tracker.models.lot_status_meaning import ON_HAND

# The release decision a status change below is (reports hunt round 4, 2): set by the
# transitions that ARE decisions — accept or reject on inspection, reject from stock,
# accept on concession, dock-to-stock — and stamped on the lot's audit entry
# (MaterialLot.get_additional_data). Every other status change (a voided shipment, a
# returned or rejoined piece, a correction undoing a decision) is stamped with none, so
# the receiving record lists decisions only, with no list of exceptions to keep up.
ACCEPTED, REJECTED, CONCESSION, DOCK_TO_STOCK = 'ACCEPTED', 'REJECTED', 'CONCESSION', 'DOCK_TO_STOCK'
_release_decision: ContextVar[str] = ContextVar('lot_release_decision', default='')


def release_decision() -> str:
    """The release decision being made now ('' for none)."""
    return _release_decision.get()


@contextmanager
def _deciding(kind: str):
    token = _release_decision.set(kind)
    try:
        yield
    finally:
        _release_decision.reset(token)


# A piece split off a delivery before its decision (a partial move to the lab, say) is
# still that delivery: it waits for the same decision and takes it — accepted, rejected,
# returned or scrapped with the rest, held and released with it — and never opens an
# inspection of its own (user ruling 2026-11-19). These are the states a piece follows
# its parent out of. Stock that has been accepted splits into lots of its own, so a
# move of the parent's stock (shipped, rejected from stock) doesn't carry its pieces.
FOLLOW_FROM = ("RECEIVED", "AWAITING_INSPECTION", "QUARANTINE", "REJECTED")


def following_children(lot) -> list:
    """The pieces of ``lot`` still following it: split off, in the state it's in, and
    not decided on their own — a piece rejected in a partial reject has a disposition
    of its own and goes where that sends it, not where the rest of the lot goes."""
    from Tracker.models import MaterialLot
    if lot.status not in FOLLOW_FROM:
        return []
    # MaterialLotQuerySet.following: split off before the decision, in the parent's state,
    # no decision of its own. A piece of accepted stock held on its own merely shares the
    # status (inventory hunt 2026-12-08 #2).
    from Tracker.models.mes_standard import MaterialLotQuerySet
    return list(MaterialLot.all_tenants.filter(  # tenant-safe: scoped by the parent FK
        parent_lot_id=lot.pk, archived=False).filter(MaterialLotQuerySet.following()))


def follows_delivery(lot) -> bool:
    """``lot`` still follows its delivery: split off before the decision and not decided
    on its own — the rule following_children reads from the parent's side. A piece a
    partial reject gave its own disposition has left (quality hunt 2 round 5, 2)."""
    return bool(lot.follows_parent and lot.parent_lot_id and not lot.dispositions.exists())


def delivery_quantity(lot):
    """What's left of the delivery ``lot`` heads: its own remaining and that of every
    piece still following it — what one decision on it covers."""
    return lot.quantity_remaining + sum(
        (delivery_quantity(child) for child in following_children(lot)), 0)


def _delivery_pieces(lot) -> list:
    """``lot`` and every piece still following it, down the tree."""
    out = [lot]
    for child in following_children(lot):
        out.extend(_delivery_pieces(child))
    return out


def delivery_roots(lot_ids) -> dict:
    """{lot id: the delivery it came from} — the top of its split tree, up every
    parent_lot (a piece of a piece of a delivery: two location moves, then a reject)."""
    from Tracker.models import MaterialLot
    parent = {}
    frontier = set(lot_ids)
    while frontier:
        rows = dict(MaterialLot.all_tenants  # tenant-safe: ids of the caller's scoped lots and their parents
                    .filter(pk__in=frontier).values_list('id', 'parent_lot_id'))
        parent.update(rows)
        frontier = {p for p in rows.values() if p is not None and p not in parent}

    def root(lot_id):
        seen = set()
        while parent.get(lot_id) is not None and lot_id not in seen:
            seen.add(lot_id)
            lot_id = parent[lot_id]
        return lot_id
    return {lid: root(lid) for lid in lot_ids}


def delivery_family_ids(root_ids) -> set:
    """The deliveries `root_ids` and every lot split off them, down the tree, however
    each piece was decided — one delivery's family, for what belongs to the delivery as
    a whole (its receiving outcome, its SCAR)."""
    from Tracker.models import MaterialLot
    family = set(root_ids)
    frontier = set(root_ids)
    while frontier:
        frontier = set(MaterialLot.all_tenants  # tenant-safe: children of the caller's scoped lots
                       .filter(parent_lot_id__in=frontier).values_list('id', flat=True)) - family
        family |= frontier
    return family


def empty_delivery(lot, transition):
    """Carry the delivery ``lot`` heads out with ``transition`` (scrap_lot,
    mark_lot_returned) and empty it — its own remaining and every following piece's.
    Returns what the delivery held (delivery_quantity), for a replacement receipt. The
    one rule every terminal lot transition that empties the lot reads: the pieces were
    carried to RETURNED / SCRAPPED with their quantity still on the books, and a
    replacement was expected for the head's share only (quality hunt 2 round 4, 1)."""
    pieces = _delivery_pieces(lot)        # before the transition frees them
    held = delivery_quantity(lot)
    with transaction.atomic():
        transition(lot)
        for piece in pieces:
            piece.refresh_from_db()
            piece.quantity_remaining = Decimal("0")
            piece.save(update_fields=["quantity_remaining", "updated_at"])
    lot.refresh_from_db()
    return held


def delivery_record(lot) -> list:
    """Each piece of the delivery ``lot`` heads, as it stands — {id, qty, follows} — for
    restore_delivery to put back (a lot decision's effect record)."""
    return [{'id': str(p.pk), 'qty': str(p.quantity_remaining), 'follows': bool(p.follows_parent)}
            for p in _delivery_pieces(lot)]


def restore_delivery(pieces) -> None:
    """empty_delivery's counterpart: a corrected lot decision puts each piece of the
    delivery back as the decision found it (delivery_record) — REJECTED, its own quantity,
    following its parent again — so the corrected decision carries the same delivery
    (quality hunt 1 round 6, E1). The head alone came back before, its pieces left
    scrapped or accepted."""
    from Tracker.models import MaterialLot
    with transaction.atomic():
        for p in pieces:
            locked = MaterialLot.objects.select_for_update().get(pk=p['id'])  # tenant-safe: .objects auto-scopes
            if locked.status not in ("ACCEPTED", "SCRAPPED", "REJECTED"):
                raise ValueError(f"Lot {locked.lot_number} is {locked.status}; it can't be put back.")
            locked.status = "REJECTED"
            locked.quantity_remaining = Decimal(p['qty'])
            locked.follows_parent = bool(p.get('follows'))
            locked.save(update_fields=["status", "quantity_remaining", "follows_parent", "updated_at"])


def _transition(lot, *, allowed_from, to):
    """Lock ``lot``, assert its status is in ``allowed_from``, set it to ``to`` — and
    take every piece still following it along (``FOLLOW_FROM``)."""
    from Tracker.models import MaterialLot

    with transaction.atomic():
        locked = MaterialLot.all_tenants.select_for_update().get(pk=lot.pk)
        if locked.status not in allowed_from:
            raise ValueError(
                f"Lot {locked.lot_number} is {locked.status}; "
                f"expected one of {', '.join(sorted(allowed_from))}."
            )
        children = following_children(locked)
        locked.status = to
        locked.save(update_fields=["status", "updated_at"])
        for child in children:
            _transition(child, allowed_from=(child.status,), to=to)
            if to not in FOLLOW_FROM:
                # Decided with the parent: a lot of its own from here, like any piece of
                # decided stock.
                MaterialLot.all_tenants.filter(pk=child.pk).update(  # tenant-safe: a child of the locked lot
                    follows_parent=False)
        lot.refresh_from_db()
    return lot


def mark_expected_lot_received(lot):
    """ON_ORDER → RECEIVED (an expected receipt physically arrived).

    Deliberately lands at RECEIVED, not ACCEPTED: incoming inspection still owns the
    decision about whether the stock is usable."""
    return _transition(lot, allowed_from=("ON_ORDER",), to="RECEIVED")


def mark_awaiting_inspection(lot):
    """RECEIVED → AWAITING_INSPECTION (an inspection has been opened for the lot)."""
    return _transition(lot, allowed_from=("RECEIVED",), to="AWAITING_INSPECTION")


def mark_lot_accepted(lot):
    """AWAITING_INSPECTION → ACCEPTED (passed receiving inspection; available to use)."""
    with _deciding(ACCEPTED):
        return _transition(lot, allowed_from=("AWAITING_INSPECTION",), to="ACCEPTED")


def mark_lot_rejected(lot):
    """AWAITING_INSPECTION/QUARANTINE → REJECTED (failed; pending disposition in Phase 2)."""
    with _deciding(REJECTED):
        return _transition(lot, allowed_from=("AWAITING_INSPECTION", "QUARANTINE"), to="REJECTED")


def quarantine_lot(lot):
    """Any non-terminal state → QUARANTINE (hold pending disposition)."""
    return _transition(
        lot,
        allowed_from=("RECEIVED", "AWAITING_INSPECTION", "ACCEPTED", "IN_USE"),
        to="QUARANTINE",
    )


def restore_after_hold(lot, to: str):
    """QUARANTINE → ACCEPTED / IN_USE: a manual hold on stock is lifted and the lot is
    what it was before — not received again."""
    if to not in ON_HAND:
        raise ValueError(f"A held lot goes back to stock, not to {to}.")
    return _transition(lot, allowed_from=("QUARANTINE",), to=to)


def release_hold(lot):
    """QUARANTINE → RECEIVED: a receiving hold is lifted and the lot goes back through
    routing (inspection or dock-to-stock), exactly as if it had just arrived. Only a
    receiving soft-hold is released this way; a lot held by a disposition is not."""
    return _transition(lot, allowed_from=("QUARANTINE",), to="RECEIVED")


def cancel_expected(lot):
    """ON_ORDER -> CANCELLED: an expected receipt that won't come (see
    `material_lot.cancel_expected_receipt`, which records why)."""
    return _transition(lot, allowed_from=("ON_ORDER",), to="CANCELLED")


def return_to_inspection(lot):
    """QUARANTINE → AWAITING_INSPECTION: a declined whole-lot reject request. The lot
    goes back to the inspection that asked for it — its report and execution are
    still open — rather than through routing, which opened a second one."""
    return _transition(lot, allowed_from=("QUARANTINE",), to="AWAITING_INSPECTION")


def reject_from_stock(lot):
    """ACCEPTED/IN_USE → REJECTED: a quality decision taken after the lot reached stock
    — escalating a partial reject to the whole lot."""
    with _deciding(REJECTED):
        return _transition(lot, allowed_from=ON_HAND, to="REJECTED")


def accept_on_concession(lot):
    """REJECTED/QUARANTINE → ACCEPTED: a use-as-is disposition puts nonconforming stock
    into use, on a recorded concession."""
    with _deciding(CONCESSION):
        return _transition(lot, allowed_from=("REJECTED", "QUARANTINE"), to="ACCEPTED")


def reopen_decision(lot):
    """ACCEPTED (use as is) / SCRAPPED / REJECTED → REJECTED: a QA manager's correction of
    a lot decision undoes its effect before the corrected one is applied
    (disposition.correct_decision, the only caller)."""
    return _transition(lot, allowed_from=("ACCEPTED", "SCRAPPED", "REJECTED"), to="REJECTED")


def scrap_lot(lot):
    """REJECTED/QUARANTINE → SCRAPPED (a scrap disposition)."""
    return _transition(lot, allowed_from=("REJECTED", "QUARANTINE"), to="SCRAPPED")


def mark_lot_shipped(lot):
    """ACCEPTED/IN_USE → SHIPPED: sent to a customer on a shipment — their property going
    back, or our material sold or kitted. No longer stock."""
    return _transition(lot, allowed_from=ON_HAND, to="SHIPPED")


def unship_lot(lot):
    """SHIPPED → ACCEPTED: a shipment recorded by mistake was voided; the lot never left."""
    return _transition(lot, allowed_from=("SHIPPED",), to="ACCEPTED")


def mark_lot_returned(lot):
    """REJECTED → RETURNED: shipped back to the supplier on a return-to-supplier
    disposition. The goods exist, at the vendor; they are no longer stock."""
    return _transition(lot, allowed_from=("REJECTED",), to="RETURNED")


def mark_dock_to_stock(lot):
    """RECEIVED → ACCEPTED for material that needs no incoming inspection
    (dock-to-stock). The basis (no RECEIVING step / skip-lot exemption) is the
    caller's to record."""
    with _deciding(DOCK_TO_STOCK):
        return _transition(lot, allowed_from=("RECEIVED",), to="ACCEPTED")
