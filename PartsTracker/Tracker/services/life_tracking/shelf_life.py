"""
Material shelf-life, unified under LifeTracking.

A material lot's shelf life is tracked with a calendar-based ``LifeTracking``
record (the same machinery as part life limits), NOT the raw
``MaterialLot.expiration_date`` scalar. That gives lots the pre-expiry WARNING
window, the live ``is_blocked`` gate, and governed extensions-with-approver for
free, and puts materials on the one status system shared with parts/cores.

Data flow:
  * ``expiration_date`` remains the receipt *input* (what the supplier's CoC
    states). ``attach_shelf_life`` seeds a LifeTracking record FROM it so the
    record — not the scalar — is the runtime authority for gating/status.
  * When the supplier gives no absolute date but the material type carries a
    calendar (shelf-life) ``LifeLimitDefinition``, the definition's ``hard_limit``
    (days) drives expiry and we derive ``expiration_date`` for display.
  * ``extend_shelf_life`` is the governed change: it writes a per-instance
    override (reason + approver) via ``apply_life_override`` and keeps the
    ``expiration_date`` mirror in sync.

Materials with no shelf life (no absolute date and no calendar definition on the
type — bar stock, castings) get no record and are never gated.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

SHELF_LIFE_DEFINITION_NAME = "Shelf Life"


def get_or_create_shelf_life_definition(tenant):
    """The tenant's canonical calendar ``Shelf Life`` definition, created on first
    use (mirrors the values the seeders use: days, warn at 270, expire at 365), or
    revived if it was deleted."""
    from Tracker.models import LifeLimitDefinition
    from Tracker.services.core.soft_delete import revive

    # Deliberately NOT `archived=False`: the name is unique among current versions,
    # archived ones included, so a deleted definition can't be re-created alongside
    # it. It is REVIVED instead — un-archived in place (same row, same history, the
    # values it had) — so the lot is not tracked against a deleted definition.
    existing = LifeLimitDefinition.objects.filter(
        tenant=tenant, name=SHELF_LIFE_DEFINITION_NAME, is_current_version=True
    ).first()
    if existing is not None:
        if existing.archived:
            revive(existing)
        return existing
    return LifeLimitDefinition.objects.create(
        tenant=tenant,
        name=SHELF_LIFE_DEFINITION_NAME,
        unit="days",
        unit_label="Days",
        is_calendar_based=True,
        soft_limit=Decimal("270"),
        hard_limit=Decimal("365"),
    )


def resolve_lot_shelf_life_definition(lot):
    """A calendar life-limit definition configured for the lot's material type
    (via ``PartTypeLifeLimit``), or ``None``. This lets a tenant use a per-type
    shelf life (e.g. 12 months for adhesive X) instead of the default."""
    if not lot.material_type_id:
        return None
    from Tracker.models import PartTypeLifeLimit

    link = (
        PartTypeLifeLimit.objects.filter(archived=False,
            part_type_id=lot.material_type_id,
            definition__is_calendar_based=True,
            definition__is_current_version=True,
            # A deleted definition doesn't apply to new lots (R6): the link's own flag
            # isn't enough (archiving handles what points at it).
            definition__archived=False,
        )
        .select_related("definition")
        # Deterministic if a part type ever carries two calendar limits (which should
        # win is an open question — the same one each time, meanwhile).
        .order_by("definition__name", "pk")
        .first()
    )
    return link.definition if link else None


def attach_shelf_life(lot):
    """Attach a calendar ``LifeTracking`` record to ``lot`` at receipt, if it has a
    shelf life. Idempotent (``for_object`` is get-or-create). Returns the record,
    or ``None`` when the material has no shelf life.
    """
    from Tracker.models import LifeTracking

    definition = resolve_lot_shelf_life_definition(lot)
    # No shelf life at all: no per-type calendar definition AND no supplier date.
    if definition is None and lot.expiration_date is None:
        return None

    reference_date = lot.manufacture_date or lot.received_date
    source = LifeTracking.Source.OEM  # supplier/CoC-provided
    override = None

    if lot.expiration_date is not None:
        # Supplier gave an absolute use-by date: express it as a per-instance
        # limit (days from the reference date) so is_blocked flips exactly then.
        # A lot received already past its date lands negative → immediately EXPIRED.
        if definition is None:
            definition = get_or_create_shelf_life_definition(lot.tenant)
        # In the definition's own unit (days_per_unit): days against a limit in months
        # or years let expired material pass (R4).
        override = (Decimal((lot.expiration_date - reference_date).days)
                    / definition.days_per_unit)
    else:
        # Derive the display date from the type's shelf-life duration, in its unit
        # (12 months is ~365 days, not 12). FEFO orders by this mirror.
        source = LifeTracking.Source.CALCULATED
        if definition.hard_limit is not None:
            days = int(round(definition.hard_limit * definition.days_per_unit))
            lot.expiration_date = reference_date + timedelta(days=days)
            lot.save(update_fields=["expiration_date", "updated_at"])

    # The record expires on the lot's date, compared as a date (LifeTracking.expires_on):
    # the one rule MaterialLotQuerySet.usable() reads (reman round 4, 9).
    tracking, _created = LifeTracking.for_object(
        lot,
        definition,
        reference_date=reference_date,
        source=source,
        hard_limit_override=override,
        expires_on=lot.expiration_date,
    )
    return tracking


def copy_shelf_life(parent, child):
    """Give a lot split off `parent` the same shelf life: its own calendar record, the
    same definition, start, accumulated life and any approved extension — so it expires
    when the parent does. Returns the record, or None when the parent has none."""
    from Tracker.models import LifeTracking

    lt = lot_shelf_life_tracking(parent)
    if lt is None:
        return None
    tracking, _created = LifeTracking.for_object(
        child, lt.definition,
        tenant=child.tenant, accumulated=lt.accumulated, reference_date=lt.reference_date,
        source=lt.source, cached_status=lt.cached_status,
        hard_limit_override=lt.hard_limit_override, soft_limit_override=lt.soft_limit_override,
        override_reason=lt.override_reason, pending_hard_limit=lt.pending_hard_limit,
        override_approved_by=lt.override_approved_by, expires_on=lt.expires_on)
    return tracking


def lot_shelf_life_tracking(lot):
    """The lot's calendar shelf-life ``LifeTracking`` record, or ``None``.

    Uses the prefetched ``lot.life_tracking`` GenericRelation when available (list
    views prefetch it) to avoid an N+1; falls back to a query otherwise.
    """
    cache = getattr(lot, "_prefetched_objects_cache", None)
    if cache is not None and "life_tracking" in cache:
        for lt in lot.life_tracking.all():
            if lt.definition.is_calendar_based:
                return lt
        return None
    from Tracker.models import LifeTracking

    return (
        LifeTracking.objects.for_object(lot)
        .select_related("definition")
        .filter(definition__is_calendar_based=True)
        .first()
    )


def shelf_life_status(lot):
    """Live ``OK``/``WARNING``/``EXPIRED`` for the lot, or ``None`` if not tracked."""
    lt = lot_shelf_life_tracking(lot)
    return lt.status if lt is not None else None


def is_lot_shelf_life_expired(lot) -> bool:
    """True when the lot has a shelf-life record and it is past its (possibly
    extended) hard limit."""
    lt = lot_shelf_life_tracking(lot)
    return bool(lt is not None and lt.is_blocked)


def assert_lot_usable(lot) -> None:
    """Raise ``ValueError`` if the lot is shelf-life-expired. The single gate the
    acceptance and consumption paths call before letting material be used."""
    if is_lot_shelf_life_expired(lot):
        raise ValueError(
            f"Lot {lot.lot_number} is shelf-life expired and cannot be used. "
            f"Extend the shelf life (with evidence) or dispose of the lot."
        )


def extend_shelf_life(lot, new_expiration_date: date, reason: str, approved_by=None):
    """Governed shelf-life extension: engineering/quality re-tests the material and
    approves a new use-by date. Writes a per-instance override (reason + approver,
    captured by auditlog) and keeps the ``expiration_date`` mirror in sync.
    """
    from Tracker.services.life_tracking.life_tracking import apply_life_override

    lt = lot_shelf_life_tracking(lot)
    if lt is None:
        raise ValueError(f"Lot {lot.lot_number} has no shelf-life tracking to extend.")
    if not reason:
        raise ValueError("A reason is required to extend shelf life.")

    reference_date = lt.reference_date or lot.manufacture_date or lot.received_date
    # In the definition's unit (R4): days written to a months/years limit.
    new_limit = Decimal((new_expiration_date - reference_date).days) / lt.definition.days_per_unit
    apply_life_override(
        lt,
        hard_limit=new_limit,
        soft_limit=lt.soft_limit_override,
        reason=reason,
        approved_by=approved_by,
        expires_on=new_expiration_date,   # flips exactly on the new date (round 4, 9)
    )
    lot.expiration_date = new_expiration_date
    lot.save(update_fields=["expiration_date", "updated_at"])
    from Tracker.services.qms import lot_holds
    from Tracker.services.qms.receiving_inspection import HOLD_SHELF_LIFE_EXPIRED, release_from_holds
    if (
        lot.status == "QUARANTINE"
        and HOLD_SHELF_LIFE_EXPIRED in lot_holds.holds(lot)
        and not lt.is_blocked
    ):
        # Its other holds, if any, still stand; with none left it goes back where it was
        # held from — stock to stock, a lot mid-inspection to its inspection. It went to
        # RECEIVED whatever it had been (quality hunt 2 round 2, Q1).
        if not lot_holds.remove_hold(lot, HOLD_SHELF_LIFE_EXPIRED):
            release_from_holds(lot, approved_by)
    return lt
