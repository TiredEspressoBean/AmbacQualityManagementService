"""Holds on a material lot — all of them at once.

A lot can be held for several reasons together: no CoC, no heat number, an unqualified
supplier. Each is cleared on its own (the paperwork arrives, a person releases the
supplier hold), and the lot leaves quarantine only when none is left.

`MaterialLot.hold_reasons` is the list; `hold_reason` mirrors its first entry so every
filter, badge and metric that reads a single reason keeps working. These functions are
the only writers of either, so the two never disagree.
"""
from __future__ import annotations

# How each hold code reads to a person (the UI's components/receiving/lotStatus HOLD_LABELS).
HOLD_LABELS = {
    "SUPPLIER_UNQUALIFIED": "Unqualified supplier",
    "PART_UNAPPROVED": "Unapproved part",
    "SHELF_LIFE_EXPIRED": "Shelf life expired",
    "AWAITING_COC": "Awaiting CoC",
    "AWAITING_HEAT_NUMBER": "Awaiting heat number",
    "WHOLE_LOT_REJECT_REQUESTED": "Whole-lot reject requested",
    "GAUGE_UNAVAILABLE": "Gauge unavailable",
    "QUALITY_GATE": "Held by a quality gate",
    "MANUAL": "Held by QA",
}


def hold_label(code: str) -> str:
    return HOLD_LABELS.get(code, code.replace("_", " ").capitalize())


def holds(lot) -> list[str]:
    codes = list(lot.hold_reasons or [])
    if not codes and lot.hold_reason:  # a row from before the list existed
        codes = [lot.hold_reason]
    return codes


def _write(lot, codes: list[str]) -> None:
    from Tracker.services.mes.inventory import following_children
    # Pieces still following the lot (inventory.FOLLOW_FROM) carry its holds too:
    # held, released and cleared with it, as its status is.
    from django.utils import timezone
    children = following_children(lot)
    was_held = bool(holds(lot))
    lot.hold_reasons = codes
    lot.hold_reason = codes[0] if codes else ""
    # When it went on hold: stamped by the first hold, kept while any remain.
    if codes and not was_held:
        lot.held_at = timezone.now()
    elif not codes:
        lot.held_at = None
    lot.save(update_fields=["hold_reasons", "hold_reason", "held_at", "updated_at"])
    for child in children:
        _write(child, list(codes))


def add_hold(lot, code: str) -> None:
    codes = holds(lot)
    if code not in codes:
        _write(lot, codes + [code])


def remove_hold(lot, code: str) -> list[str]:
    """Drop ``code``; returns the holds that remain."""
    codes = [c for c in holds(lot) if c != code]
    _write(lot, codes)
    return codes


def clear_holds(lot) -> None:
    if holds(lot):
        _write(lot, [])


def hold(lot, code: str) -> None:
    """Put ``lot`` on hold for ``code``: quarantined (if it isn't already) and the
    reason added beside any it already has."""
    from Tracker.services.mes import inventory
    if lot.status != "QUARANTINE":
        # Where it was held from, so the last hold to clear puts it back there
        # (receiving_inspection.release_from_holds).
        origin = lot.status
        inventory.quarantine_lot(lot)
        lot.refresh_from_db(fields=["status"])
        lot.held_from = origin
        lot.save(update_fields=["held_from", "updated_at"])
    add_hold(lot, code)
