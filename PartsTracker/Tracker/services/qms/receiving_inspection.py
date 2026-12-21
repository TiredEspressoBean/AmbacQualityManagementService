"""
Receiving-inspection orchestration (purchased material, Flow A).

Receiving inspection is modeled as a ``RECEIVING`` Step node in the part type's
process — there is no standalone plan model. A MaterialLot is inspected against
that step:
  - characteristics   = the step's ``required_measurements``
  - acceptance sampling = the step's ``SamplingRuleSet`` resolved by supplier
                          (``(step, supplier)`` → fallback ``(step, supplier=NULL)``)

The inspection is recorded as a ``QualityReports(material_lot=…, step=…)`` (config-only;
no StepExecution yet). Stock-state effects go through the ``services.mes.inventory``
seam; the sample plan comes from the ``acceptance_sampling`` calculator (Phase-1 stub).

Domain errors raise ``ValueError`` (the viewset maps to HTTP 400).
"""
from __future__ import annotations

import logging

from django.db import transaction

from Tracker.services.mes import inventory
from Tracker.services.qms import lot_holds
from Tracker.services.qms.acceptance_sampling import compute_sample_plan

logger = logging.getLogger(__name__)

# MaterialLot.hold_reason vocabulary. A free CharField by design (shops invent
# reasons), but these codes are the ones the SYSTEM sets/reads — the inspection
# inbox sinks held rows and shows the code as the blocked chip. Keep new
# system-set reasons here so the FE can map them to labels.
HOLD_SUPPLIER_UNQUALIFIED = "SUPPLIER_UNQUALIFIED"  # set by check_supplier_qualification
HOLD_PART_UNAPPROVED = "PART_UNAPPROVED"            # set by check_part_approval
HOLD_SHELF_LIFE_EXPIRED = "SHELF_LIFE_EXPIRED"      # set when a lot arrives/turns expired
HOLD_AWAITING_COC = "AWAITING_COC"                  # item requires a CoC; none uploaded yet
HOLD_AWAITING_HEAT_NUMBER = "AWAITING_HEAT_NUMBER"  # item requires a heat number; none entered
HOLD_GAUGE_UNAVAILABLE = "GAUGE_UNAVAILABLE"        # manual: required gauge out for cal
HOLD_QUALITY_GATE = "QUALITY_GATE"                  # a quality gate (sampling ruleset) held it


# Holds that clear themselves once the missing thing is supplied. The rest are
# decisions — an unqualified supplier or unapproved part — and need a person to release
# them, with a reason (`release_hold`).
SELF_CLEARING_HOLDS = (HOLD_AWAITING_COC, HOLD_AWAITING_HEAT_NUMBER, HOLD_SHELF_LIFE_EXPIRED)


def resolve_receiving_step(item):
    """The current RECEIVING step (RIP) for a bought part type or a raw material, or
    None when it has none (the lot goes dock-to-stock)."""
    from Tracker.models import Material, PartTypes, Steps
    if isinstance(item, PartTypes):
        qs = Steps.objects.filter(archived=False, part_type=item, step_type="RECEIVING")
    elif isinstance(item, Material):
        qs = Steps.objects.filter(archived=False, material=item, step_type="RECEIVING")  # tenant-safe: FK to a tenant-scoped Material
    else:
        return None
    # Prefer the current version when the versioning flag is present.
    return qs.filter(is_current_version=True).first() or qs.first()


def resolve_receiving_step_for_lot(lot):
    """The receiving plan a lot is inspected against — its part type's or its raw
    material's — or None."""
    return resolve_receiving_step(lot.item)


def resolve_sampling_ruleset(step, supplier):
    """Active sampling ruleset for (step, supplier), falling back to the
    supplier-agnostic ruleset for the step — the primary one, the highest version
    (sampling_rules.primary_ruleset). Unordered and fallbacks included, it could return
    the FALLBACK rule set by its uuid7 order (batch 61, 9)."""
    from Tracker.services.mes.sampling_rules import primary_ruleset
    return primary_ruleset(step, supplier)


# ── Receiving Inspection Plans (RIPs) — purchased material, process-free ──────
# A RIP is a standalone RECEIVING step (no process membership): the incoming-
# inspection plan for purchased material, authored on the Supply page. RECEIVING
# steps that live ON a process (OSP returns, in-workflow receiving nodes) belong
# to that process and are authored in the flow editor — they are NOT RIPs here.

def create_standalone_receiving_plan(item, name="", user=None):
    """Create a process-free RECEIVING step (a purchased-material RIP) for a bought part
    type or a raw material. Deliberately does NOT reuse an in-process RECEIVING step —
    those belong to their process; a RIP is always standalone."""
    from Tracker.models import Material, Steps
    is_material = isinstance(item, Material)
    return Steps.objects.create(
        tenant=item.tenant,
        part_type=None if is_material else item,
        material=item if is_material else None,
        step_type="RECEIVING",
        name=name or f"Receiving - {item.name}",
        description="Incoming inspection plan for purchased material.",
    )


def _plan_for(lot, step):
    from Tracker.services.qms.severity_switching import effective_severity
    rs = resolve_sampling_ruleset(step, lot.supplier)
    return compute_sample_plan(
        lot_size=int(lot.quantity or 0),
        aql=float(rs.aql) if rs and rs.aql is not None else 1.0,
        inspection_level=(rs.inspection_level if rs and rs.inspection_level else "II"),
        # Effective (runtime) severity from the switching engine, not the ruleset's
        # static starting severity — a tightened/reduced supplier gets the right plan.
        severity=effective_severity(step, lot.supplier, rs),
        strategy=(rs.strategy if rs and rs.strategy else "C0"),
    )


STANDARD_NAMES = {"C0": "C=0 (Squeglia)", "Z14": "ANSI/ASQ Z1.4", "Z19": "ANSI/ASQ Z1.9"}


def plan_snapshot(step, supplier, sp, lot_size=None) -> dict:
    """The plan as it stood when the sample was drawn, for the record (R3): the plan's
    name, the standard, AQL, level and the switching severity — none of which the
    report kept, so a renamed plan or a changed AQL rewrote what the record said. A
    receiving inspection and an outside-process return inspection both keep it."""
    rs = resolve_sampling_ruleset(step, supplier)
    snapshot = {
        "plan": step.name,
        "standard": STANDARD_NAMES.get(sp.strategy, sp.strategy),
        "aql": float(rs.aql) if rs and rs.aql is not None else 1.0,   # as _plan_for reads it
        "inspection_level": sp.inspection_level,
        "severity": sp.severity,
    }
    from Tracker.services.qms.acceptance_sampling import sample_is_the_lot
    if sp.strategy == "Z19" and sample_is_the_lot(sp.sample_size, lot_size):
        # How _evaluate_variables_lot judges it (round 3, 8; round 4, 5).
        snapshot["note"] = ("A lot of one: Z1.9 needs at least two readings, so the piece "
                            "is inspected 100% against the spec limits."
                            if sp.sample_size < 2 else
                            "The sample is the whole lot, so each piece is inspected 100% "
                            "against the spec limits.")
    return snapshot


def sample_plan_for_lot(lot):
    """Resolve + compute the sample plan for a lot (read-only; used by the endpoint)."""
    step = resolve_receiving_step_for_lot(lot)
    if step is None:
        raise ValueError("No receiving inspection plan for this item.")
    return _plan_for(lot, step)


def receiving_execution(lot):
    """The open StepExecution carrying a lot's receiving inspection (the DWI run), if any."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import StepExecution
    ct = ContentType.objects.get_for_model(lot.__class__)
    return (StepExecution.objects
            .filter(archived=False, subject_content_type=ct, subject_id=lot.id,
                    status__in=["PENDING", "CLAIMED", "IN_PROGRESS"])
            .order_by("-entered_at").first())


def _finalize_execution(lot, user):
    from django.utils import timezone
    ex = receiving_execution(lot)
    if ex is not None:
        ex.status = "COMPLETED"
        ex.exited_at = timezone.now()
        # Completed by who inspected it — its holder, else the report's inspector —
        # not whoever pressed Accept / Reject (they're on the report's decision).
        # The standing report: not a deleted one, nor one whose capture was voided
        # (reports hunt r1 round 3, 11's sibling).
        report = lot.quality_reports.all().live().order_by("-created_at").first()
        who = ex.assigned_to or (report.primary_detector if report else None)
        if who is None and user is not None and user.is_authenticated:
            who = user
        if who is not None:
            ex.completed_by = who
        ex.save(update_fields=["status", "exited_at", "completed_by", "updated_at"])


def route_received_lot(lot, user, *, waive=()):
    """Auto-route a freshly RECEIVED lot (standards-compliant default: receipt never
    lands directly in usable stock without a decision).

    - Part type has a RECEIVING step → open inspection (→ AWAITING_INSPECTION).
    - No RECEIVING step (incoming inspection not required) → dock-to-stock (→ ACCEPTED).

    Resilient: if opening the inspection errors, the lot is left RECEIVED so it
    surfaces in the receiving queue for manual handling. (Full scorecard-driven
    skip-lot earning/reversion is a later SQM phase; this is the routing seam.)

    ``waive`` names hold codes a person has already released, so re-routing after a
    release does not immediately re-apply the hold that was lifted.
    """
    if lot.status != "RECEIVED":
        return None
    # Seed the calendar shelf-life record from the CoC date / material-type shelf
    # life so downstream gates and the queue read is_blocked, not the raw scalar.
    from Tracker.services.life_tracking.shelf_life import attach_shelf_life
    attach_shelf_life(lot)
    # Raw-material lots (lot.material set) and bought-part lots (lot.material_type) both
    # get a receiving plan and the supplier-qualification gate (a material qualifies by
    # commodity). Part approval (PPAP / FAI) is for parts only — bulk stock has no part
    # design to approve. The paperwork gates read the lot's item, so apply to both.
    # Supplier-qualification gate (soft hold): a lot from a supplier not qualified
    # for this part type is quarantined and flagged rather than flowing to stock.
    # Customer property isn't bought from a supplier, so the supplier and part-approval
    # gates don't apply to it; inspection, shelf life and paperwork still do.
    is_customer_property = lot.owner_id is not None
    # Every gate is checked, not just the first that fails: a lot from an unqualified
    # supplier that also lacks its CoC carries both holds, each cleared on its own.
    held = False
    if not is_customer_property and HOLD_SUPPLIER_UNQUALIFIED not in waive:
        held |= _held_for_unqualified_supplier(lot)
    # Part-approval gate (soft hold): a lot whose (part type, supplier) has no
    # active part approval (PPAP / FAI) is quarantined and flagged.
    if not is_customer_property and HOLD_PART_UNAPPROVED not in waive:
        held |= _held_for_unapproved_part(lot)
    # Shelf-life gate (soft hold): a lot already past its use-by on arrival is
    # quarantined and flagged rather than routed to inspection/stock.
    if HOLD_SHELF_LIFE_EXPIRED not in waive:
        held |= _held_for_expired_shelf_life(lot)
    # Paperwork gates (soft holds), opt-in per item: the lot waits until the CoC is
    # uploaded / the heat number entered, then clears itself (`reevaluate_hold`).
    if HOLD_AWAITING_COC not in waive:
        held |= _held_for_missing(lot, HOLD_AWAITING_COC)
    if HOLD_AWAITING_HEAT_NUMBER not in waive:
        held |= _held_for_missing(lot, HOLD_AWAITING_HEAT_NUMBER)
    if held:
        return None
    step = resolve_receiving_step_for_lot(lot)
    if step is None:
        inventory.mark_dock_to_stock(lot)
        return None
    try:
        # Routed at receipt: whoever received the lot isn't its inspector.
        return open_inspection(lot, user, attribute=False)
    except ValueError:
        return None  # leave RECEIVED → visible in the queue


def _supplier_unqualified_for(lot) -> bool:
    """Whether ``lot``'s item requires supplier qualification and its supplier has no
    active qualification covering it."""
    from Tracker.services.qms.supplier_qualification import is_supplier_qualified
    part_type = lot.material_type if lot.material_type_id else None
    material = lot.material if lot.material_id else None
    if part_type is not None:
        return (getattr(part_type, "requires_supplier_qualification", False)
                and not is_supplier_qualified(supplier=lot.supplier, part_type=part_type))
    if material is not None:
        # Bulk stock qualifies a supplier by commodity; with none set, any active
        # qualification of the supplier will do.
        return (material.requires_supplier_qualification
                and not is_supplier_qualified(supplier=lot.supplier,
                                              commodity=material.commodity or None))
    return False


def _held_for_unqualified_supplier(lot) -> bool:
    """Soft-hold a received lot whose part type requires supplier qualification and
    whose supplier has no active qualification covering it. Quarantines + emits
    `supplier.unqualified`. Returns True when the lot was held."""
    if not _supplier_unqualified_for(lot):
        return False

    lot_holds.hold(lot, HOLD_SUPPLIER_UNQUALIFIED)
    _emit_supplier_unqualified(lot)
    return True


# The approved-source gates a supplier can fall off and come back onto: (hold, still
# failing?, hold it). One lifecycle for supplier qualifications and part approvals
# (user ruling 2026-12-09): whatever takes a source off the approved list — suspend,
# disqualify, expire, for either — holds that source's undecided dock lots, and a grant
# releases them. Customer-owned lots are exempt, as at receipt (route_received_lot).
def _source_gates():
    return ((HOLD_SUPPLIER_UNQUALIFIED, _supplier_unqualified_for, _held_for_unqualified_supplier),
            (HOLD_PART_UNAPPROVED, _part_unapproved_for, _held_for_unapproved_part))


def hold_supplier_lots_at_dock(supplier, *, part_type=None, commodity=None) -> list:
    """The supplier came off the approved list (a qualification or a part approval
    suspended, disqualified or expired): its lots still at the dock (received, awaiting
    inspection, or held at receiving) get the hold receipt would have given them, so QA
    releases each on its merits. Customer-owned lots aren't bought from it — exempt
    (Q5). Stock already accepted or in use is a separate decision and is untouched.

    A hold a person released on a lot stands unless the lapse concerns that lot's own
    item — `part_type` (a part-type qualification or part approval) or `commodity` (a
    commodity qualification) (user ruling 2026-12-15): an audit finding on shafts
    re-held gears QA had accepted on deviation. Returns the lots held."""
    from Tracker.models import MaterialLot
    held = []
    # At the dock: received, awaiting inspection, or already held at receiving for
    # something else (holds are additive, so it keeps this one when the other clears —
    # a lot held on a whole-lot request went back to inspection unheld). Held stock isn't
    # at the dock, whatever held it: accepted / in-use stock is untouched (round-3 #12).
    # A piece following its delivery isn't a lot of its own: its parent's hold carries it.
    ids = list(MaterialLot.objects  # tenant-safe: .objects auto-scopes
               .our_stock().at_dock().deliveries().filter(archived=False, supplier=supplier)
               .values_list("pk", flat=True))
    for pk in ids:
        # Fresh each time: holding one lot moves the pieces that follow it.
        lot = (MaterialLot.objects.select_related("material_type", "material")  # tenant-safe: .objects auto-scopes
               .filter(pk=pk).first())
        if lot is None:
            continue
        holds = lot_holds.holds(lot)
        released = set(_released_by_a_person(lot))
        concerns = _lapse_concerns(lot, part_type, commodity)
        took = False
        for code, _failing, hold_it in _source_gates():
            if code in holds or (code in released and not concerns):
                continue
            took |= hold_it(lot)
        if took:
            held.append(lot)
    return held


def _lapse_concerns(lot, part_type, commodity) -> bool:
    """Whether a lapse of `part_type` / `commodity` concerns `lot`'s own item — a
    commodity matched as the qualification matches it, ignoring case. With neither named
    (a special-process qualification, which receipt doesn't gate on) it concerns no
    lot's item."""
    if part_type is not None and lot.material_type_id == getattr(part_type, "pk", part_type):
        return True
    return bool(commodity and lot.material_id
                and (lot.material.commodity or "").lower() == commodity.lower())


def release_supplier_lots_at_dock(supplier, user=None) -> list:
    """The supplier is back on the approved list (a qualification or a part approval
    granted): lots held at the dock only because it wasn't come off those holds once
    they're covered — the inverse of hold_supplier_lots_at_dock (corrections #18: a
    grant after a suspension left them held). Other holds stay; a lot with none left
    goes back to its inspection, or is routed on as if just received. Returns the lots
    released."""
    from Tracker.models import MaterialLot
    released = []
    # Deliveries only: a following piece is released with its parent, and released on
    # its own it opened an orphan inspection of its own (round 3, 1).
    ids = list(MaterialLot.objects  # tenant-safe: .objects auto-scopes
               .filter(status="QUARANTINE", archived=False, supplier=supplier).deliveries()
               .exclude(hold_reason="").values_list("pk", flat=True))
    for pk in ids:
        # Fresh each time: releasing one lot moves the pieces that follow it.
        lot = (MaterialLot.objects.select_related("material_type", "material")  # tenant-safe: .objects auto-scopes
               .filter(pk=pk, status="QUARANTINE").first())
        if lot is None:
            continue
        holds = lot_holds.holds(lot)
        clear = [code for code, failing, _hold in _source_gates()
                 if code in holds and not failing(lot)]
        if not clear:
            continue
        with transaction.atomic():
            left = True
            for code in clear:
                left = lot_holds.remove_hold(lot, code)
            if not left:
                release_from_holds(lot, user)
        released.append(lot)
    return released


def _hold_episode(lot) -> str:
    """Which hold a notice is about: when the lot went on hold (held_at). Keyed by the lot
    alone, a lot released and held again never notified the second time (sibling sweep
    12/15, 11)."""
    return lot.held_at.isoformat() if lot.held_at else ''


def _emit_supplier_unqualified(lot) -> None:
    from Tracker.services.core.notifications import emit
    from Tracker.services.qms.events import SupplierUnqualifiedPayload

    supplier = lot.supplier
    part_type = lot.material_type
    payload = SupplierUnqualifiedPayload(
        id=str(lot.id),
        tenant_id=str(lot.tenant_id) if lot.tenant_id else "",
        material_lot_id=str(lot.id),
        lot_number=lot.lot_number,
        supplier_id=str(supplier.id) if supplier else None,
        supplier_name=supplier.name if supplier else "",
        part_type_id=str(part_type.id) if part_type else None,
        # A raw material's lot has no part type; name the material so the message reads.
        part_type_name=part_type.name if part_type else lot.item_name,
    )
    emit(
        "supplier.unqualified",
        tenant=lot.tenant,
        payload=payload,
        correlation_id=f"materiallot:{lot.id}",
        idempotency_key=f"supplier.unqualified:materiallot:{lot.id}:{_hold_episode(lot)}",
    )


def _part_unapproved_for(lot) -> bool:
    """Whether ``lot``'s part type requires part approval (PPAP / FAI) and its (part
    type, supplier) has no active one."""
    part_type = lot.material_type if lot.material_type_id else None
    if part_type is None or not getattr(part_type, "requires_part_approval", False):
        return False
    from Tracker.services.qms.part_approval import is_part_approved
    return not is_part_approved(part_type=part_type, supplier=lot.supplier)


def _held_for_unapproved_part(lot) -> bool:
    """Soft-hold a received lot whose part type requires part approval and whose
    (part type, supplier) has no active part approval (PPAP / FAI). Quarantines +
    emits `part.unapproved`. Returns True when the lot was held."""
    if not _part_unapproved_for(lot):
        return False

    lot_holds.hold(lot, HOLD_PART_UNAPPROVED)
    _emit_part_unapproved(lot)
    return True


def _emit_part_unapproved(lot) -> None:
    from Tracker.services.core.notifications import emit
    from Tracker.services.qms.events import PartUnapprovedPayload

    supplier = lot.supplier
    part_type = lot.material_type
    payload = PartUnapprovedPayload(
        id=str(lot.id),
        tenant_id=str(lot.tenant_id) if lot.tenant_id else "",
        material_lot_id=str(lot.id),
        lot_number=lot.lot_number,
        supplier_id=str(supplier.id) if supplier else None,
        supplier_name=supplier.name if supplier else "",
        part_type_id=str(part_type.id) if part_type else None,
        part_type_name=part_type.name if part_type else "",
    )
    emit(
        "part.unapproved",
        tenant=lot.tenant,
        payload=payload,
        correlation_id=f"materiallot:{lot.id}",
        idempotency_key=f"part.unapproved:materiallot:{lot.id}:{_hold_episode(lot)}",
    )


def _missing(lot, code) -> bool:
    """Whether ``lot``'s item asks for the paperwork ``code`` names and the lot lacks it."""
    item = lot.item
    if code == HOLD_AWAITING_COC:
        return bool(getattr(item, "requires_coc", False)) and not lot.certificate_of_conformance
    if code == HOLD_AWAITING_HEAT_NUMBER:
        return bool(getattr(item, "requires_heat_number", False)) and not (lot.heat_number or "").strip()
    return False


def _held_for_missing(lot, code) -> bool:
    if not _missing(lot, code):
        return False
    lot_holds.hold(lot, code)
    return True


def _hold_still_applies(lot, code) -> bool:
    from Tracker.services.life_tracking.shelf_life import is_lot_shelf_life_expired
    if code == HOLD_SHELF_LIFE_EXPIRED:
        return is_lot_shelf_life_expired(lot)
    return _missing(lot, code)


def _released_by_a_person(lot) -> tuple:
    """Hold codes a person has released on this lot — waived when it is routed again,
    so a released supplier hold isn't re-applied by the next routing."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    return tuple(RecordEdit.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=lot.tenant, content_type=ContentType.objects.get_for_model(lot.__class__),
        object_id=lot.id, field_name="hold_reason").exclude(old_value="")
        .values_list("old_value", flat=True))


def _delivery_head(lot):
    """The delivery a following piece belongs to (the lot it still follows), or None for
    a lot that takes its own decisions (inventory.follows_delivery, the one rule)."""
    return lot.parent_lot if inventory.follows_delivery(lot) else None


def following_refusal(lot) -> str | None:
    """A piece still following its delivery isn't held or released on its own: the
    delivery's hold, release and verdict carry it. Held or released alone, it opened an
    inspection of its own (quality hunt 2 round 4, 2). The one rule every hold / release
    entry point reads."""
    head = _delivery_head(lot)
    if head is None:
        return None
    return (f"Lot {lot.lot_number} follows delivery {head.lot_number}; hold or release the "
            "delivery.")


def reevaluate_hold(lot, user) -> bool:
    """Clear each self-clearing hold whose cause is gone — the CoC was uploaded, the
    heat number entered, the shelf life extended. When no hold is left, the lot is
    routed on as if it had just arrived (which re-checks every other gate). Returns True
    when any hold cleared.

    Called after an edit that could resolve a hold; a no-op for anything else. On a
    following piece it re-evaluates the delivery (following_refusal)."""
    head = _delivery_head(lot)
    if head is not None:
        return reevaluate_hold(head, user)
    if lot.status != "QUARANTINE":
        return False
    cleared = [c for c in lot_holds.holds(lot)
               if c in SELF_CLEARING_HOLDS and not _hold_still_applies(lot, c)]
    if not cleared:
        return False
    remaining = lot_holds.holds(lot)
    for code in cleared:
        remaining = lot_holds.remove_hold(lot, code)
    if not remaining:
        release_from_holds(lot, user)
    return True


MANUAL_HOLD = "MANUAL"
# What a manual hold can be placed on: stock, and a lot still in receiving.
_MANUAL_HOLD_FROM = ("ACCEPTED", "IN_USE", "RECEIVED", "AWAITING_INSPECTION", "QUARANTINE")


def place_manual_hold(lot, user, reason: str):
    """A person holds a suspect lot (user decision 2026-10-28, B12): stock already
    accepted or in use, or a lot still in receiving. The lot is quarantined — no draw
    can take from it — with a MANUAL hold beside any it already has. The reason and the
    person are recorded as an edit of ``hold_reason``, the status change as an edit of
    ``status``; the lot keeps the status it was held from (``held_from``, set by
    lot_holds.hold), so releasing it puts stock back as it was.
    Released through `release_hold`, like every other hold."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the lot is being held")
    if lot.holds_cores:
        # A lot of cores is held unit by unit; there is no lot-level release for it.
        raise ValueError(f"Lot {lot.lot_number} holds cores — hold the units, not the lot")
    refusal = following_refusal(lot)
    if refusal:
        raise ValueError(refusal)
    if lot.status not in _MANUAL_HOLD_FROM:
        raise ValueError(f"Lot {lot.lot_number} is {lot.get_status_display().lower()}; it can't be held")
    if MANUAL_HOLD in lot_holds.holds(lot):
        raise ValueError(f"Lot {lot.lot_number} is already held by hand")
    ct = ContentType.objects.get_for_model(lot.__class__)
    with transaction.atomic():
        if lot.status != "QUARANTINE":
            RecordEdit.objects.create(
                tenant=lot.tenant, content_type=ct, object_id=lot.id, field_name="status",
                old_value=lot.status, new_value="QUARANTINE", reason=reason, edited_by=user)
        RecordEdit.objects.create(
            tenant=lot.tenant, content_type=ct, object_id=lot.id, field_name="hold_reason",
            old_value="", new_value=MANUAL_HOLD, reason=reason, edited_by=user)
        lot_holds.hold(lot, MANUAL_HOLD)
    lot.refresh_from_db()
    return lot


def _held_from_stock(lot) -> str | None:
    """The stock status the lot's holds took it from (ACCEPTED / IN_USE), or None — any
    hold, not only a manual one: the hourly shelf-life sweep holds stock too."""
    from Tracker.models import MaterialLot
    return lot.held_from if lot.held_from in MaterialLot.ON_HAND_STATUSES else None


def remainder_decided_by_partial_reject(lot):
    """The open receiving report of `lot` when a partial reject decided it — its bad
    pieces split off into a rejected lot under a disposition on this report — or None.
    Read off the records, so the remainder's acceptance needs no flag of its own."""
    from Tracker.models import QuarantineDisposition
    report = lot.quality_reports.all().live().order_by("-created_at").first()
    if report is None:
        return None
    decided = QuarantineDisposition.objects.filter(  # tenant-safe: .objects auto-scopes
        quality_reports=report, material_lot__parent_lot_id=lot.pk).exists()
    return report if decided else None


def release_from_holds(lot, user, *, to_inspection: bool = False):
    """The lot's last hold has cleared: put it back where it was held from (quality hunt
    2 round 2, Q1). Every path that clears a last hold calls this — a person's release,
    a shelf-life extension, the paperwork arriving, the supplier back on the list.

    - Held from stock (ACCEPTED / IN_USE) → that status again, not received again.
    - Held mid-inspection (its receiving execution still open, or a declined whole-lot
      request: ``to_inspection``) → back to that same inspection; routing it again
      opened a second report and execution.
    - Otherwise (held at receipt) → routed on as if just received, with every gate a
      person released waived.

    Never on a following piece: its delivery's release carries it (following_refusal)."""
    refusal = following_refusal(lot)
    if refusal:
        raise ValueError(refusal)
    origin = _held_from_stock(lot)
    lot.held_from = ""
    lot.save(update_fields=["held_from", "updated_at"])
    if origin:
        inventory.restore_after_hold(lot, origin)
    elif to_inspection or receiving_execution(lot) is not None:
        inventory.return_to_inspection(lot)
        # The remainder of a partial reject, held when it was decided (expired, or the
        # lot already held): the reject decided it, so it is accepted now — back at a
        # FAIL inspection it was stranded, accept refusing the failure (round 3, 4).
        report = remainder_decided_by_partial_reject(lot)
        # Expired meanwhile: held for its shelf life, as the partial reject itself does —
        # accept raised, a 500 that rolled the release (and the edit that set it off) back
        # (quality hunt 2 round 4, 8).
        if report is not None and not hold_if_expired(lot):
            accept(report, user, remainder=True)
    else:
        inventory.release_hold(lot)
        route_received_lot(lot, user, waive=_released_by_a_person(lot))


def release_hold(lot, user, reason: str, code: str | None = None):
    """A person lifts one receiving hold — accepting stock from an unqualified supplier
    for this lot, say. The decision and its reason are recorded as an edit of
    ``hold_reason`` (old value: the code released). Other holds stay; when this was the
    last, the lot is routed on with every person-released gate waived (the rest still
    apply). ``code`` names the hold when the lot has more than one. Raises ValueError
    for a lot that isn't under a receiving hold."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the hold is being released")
    refusal = following_refusal(lot)
    if refusal:
        raise ValueError(refusal)
    current = lot_holds.holds(lot)
    if lot.status != "QUARANTINE" or not current:
        raise ValueError(f"Lot {lot.lot_number} is not under a receiving hold")
    if code is None:
        if len(current) > 1:
            raise ValueError(f"Lot {lot.lot_number} has {len(current)} holds; say which one is being released")
        code = current[0]
    if code not in current:
        raise ValueError(f"Lot {lot.lot_number} is not held for {code}")
    released = code
    with transaction.atomic():
        RecordEdit.objects.create(
            tenant=lot.tenant,
            content_type=ContentType.objects.get_for_model(lot.__class__),
            object_id=lot.id, field_name="hold_reason",
            old_value=released, new_value="", reason=reason, edited_by=user)
        remaining = lot_holds.remove_hold(lot, released)
        if released == "WHOLE_LOT_REJECT_REQUESTED":
            # Declining an inspector's whole-lot request closes its pending disposition,
            # whatever other holds the lot still has.
            from Tracker.services.qms.lot_reject import decline_whole_lot_request
            decline_whole_lot_request(lot, user, reason)
        if not remaining:
            # Still held for the others: nothing routes yet. A declined whole-lot request
            # goes back to the inspection that asked for it.
            release_from_holds(lot, user, to_inspection=released == "WHOLE_LOT_REJECT_REQUESTED")
    lot.refresh_from_db()
    return lot


def _held_for_expired_shelf_life(lot) -> bool:
    """Soft-hold a received lot that is already shelf-life expired (its use-by is in
    the past on arrival). Quarantines + flags with ``SHELF_LIFE_EXPIRED``. Returns
    True when the lot was held. The extension action can later re-qualify it."""
    from Tracker.services.life_tracking.shelf_life import is_lot_shelf_life_expired

    if not is_lot_shelf_life_expired(lot):
        return False

    lot_holds.hold(lot, HOLD_SHELF_LIFE_EXPIRED)
    return True


def open_inspection(lot, user, *, attribute: bool = True):
    """Open a receiving inspection for ``lot`` against its part type's RECEIVING step.

    Creates a ``StepExecution`` whose polymorphic subject is the lot (the carrier for
    the receiving DWI / substep runtime), a PENDING ``QualityReports`` keyed to the lot
    + step (snapshotting the sample plan), and moves the lot to AWAITING_INSPECTION.
    The same report is appended to by either the bespoke capture flow or DWI inline
    capture.

    ``attribute``: an inspector opening it themselves is its inspector and detector
    (and holds the execution). Opened at receipt (``route_received_lot``, a hold
    release) it names nobody — whoever received the lot isn't who inspects it — and
    the first person to record claims it (``quality_report.claim_inspection``).
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import QualityReports, StepExecution

    if lot.status != "RECEIVED":
        raise ValueError(
            f"Lot {lot.lot_number} is {lot.status}; an inspection can only be "
            f"opened on a RECEIVED lot."
        )
    step = resolve_receiving_step_for_lot(lot)
    if step is None:
        raise ValueError("No receiving inspection plan for this item.")

    sp = _plan_for(lot, step)
    # For a Z1.9 variables plan, snapshot k + the measured characteristic so the
    # evaluator can apply the x̄/s vs k rule. Resolve the ruleset for the characteristic.
    rs = resolve_sampling_ruleset(step, lot.supplier) if sp.method else None
    variables_char = rs.variables_characteristic if rs else None

    from Tracker.services.qms.quality_report import claim_inspection
    inspector = user if (attribute and user is not None and user.is_authenticated) else None
    with transaction.atomic():
        from Tracker.services.mes.parts import open_visit
        open_visit(
            tenant=lot.tenant,
            step=step,
            subject_content_type=ContentType.objects.get_for_model(lot.__class__),
            subject_id=lot.id,
            status="IN_PROGRESS",
            assigned_to=inspector,
        )
        report = QualityReports.objects.create(
            tenant=lot.tenant,
            material_lot=lot,
            step=step,
            status="PENDING",
            sampling_method="receiving_aql",
            sample_size=sp.sample_size,
            accept_number=sp.accept_number,
            reject_number=sp.reject_number,
            acceptability_constant_k=sp.k,
            variables_characteristic=variables_char,
            sampling_plan=plan_snapshot(step, lot.supplier, sp, lot_size=int(lot.quantity)),
        )
        # The inspector is who detects: lists reading the detector (a receiving FAIL's,
        # the inspector's day) see them as for any other report.
        claim_inspection(report, inspector)
        inventory.mark_awaiting_inspection(lot)

    return report


def receiving_characteristics(step):
    """The measurement definitions to capture for a receiving step."""
    return list(step.required_measurements.all()) if step else []


def _detected_by(report, user):
    """An inspection opened at receipt names nobody; whoever records first claims it."""
    from Tracker.services.qms.quality_report import claim_inspection
    claim_inspection(report, user)


def record_inspection(report, measurements, user):
    """Record one sampled unit's readings against a receiving inspection, then evaluate
    the lot against its plan.

    ``measurements`` is an iterable of ``{definition, value_numeric?, value_pass_fail?}``
    — one unit, numbered after those already recorded. It goes through the one capture
    (`record_sample_units`) and the lot's verdict through `evaluate_lot_acceptance`: it used to
    set PASS / FAIL from this call's readings alone, ignoring n / Ac / Re / k, so one
    reading passed a lot (quality hunt 2 round 2, Q4)."""
    if report.material_lot_id is None:
        raise ValueError("Report is not a receiving inspection (no material_lot).")
    numbers = [n for n in report.measurements.values_list("sample_number", flat=True) if n]
    unit = {"sample_number": max(numbers, default=0) + 1, "measurements": list(measurements)}
    return record_sample_units(report, [unit], user)


def assert_recordable(report) -> None:
    """Readings go on a lot still under inspection. Once it has left — accepted,
    rejected, held, returned — a reading re-ran the verdict over a decision already
    taken and flipped the report under it (quality hunt 2 round 3, 6). A FAIL can still
    be corrected while the lot is under inspection.

    An outside-process return is recorded the same way while it is back and under
    inspection (RETURNED): the inspector finishes its sample with the lot's tools —
    per-unit readings or a bulk defectives count (user decision 2026-12-21)."""
    if report.osp_shipment_id is not None:
        shipment = report.osp_shipment
        shipment.refresh_from_db(fields=["status"])
        if shipment.status != "RETURNED":
            raise ValueError(f"{shipment.shipment_number or 'The shipment'} is "
                             f"{shipment.get_status_display().lower()}; its return inspection "
                             f"is decided, so it takes no more readings.")
        return
    if report.material_lot_id is None:
        raise ValueError("Report is not a receiving inspection (no material_lot).")
    lot = report.material_lot
    lot.refresh_from_db(fields=["status"])
    if lot.status != "AWAITING_INSPECTION":
        raise ValueError(f"Lot {lot.lot_number} is {lot.get_status_display().lower()}; its "
                         "inspection is decided, so it takes no more readings.")


def record_sample_units(report, units, user):
    """Record measurements for sampled units and evaluate the AQL decision.

    ``units`` = [{'sample_number': int, 'measurements': [{'definition',
    'value_numeric'?, 'value_pass_fail'?}]}]. Each sample_number is one inspected
    unit; a unit is *defective* if any of its measurements is out of spec.

    Each reading goes through the DWI's capture (inline_capture.record_sample_reading,
    user ruling 2026-12-09): one per unit per characteristic, a resubmitted cell
    corrects its reading — the page resends every cell, and appending them left a
    corrected reading's defect standing (Q2).
    """
    from Tracker.models import MeasurementDefinition
    from Tracker.services.qms.inline_capture import record_sample_reading

    assert_recordable(report)

    with transaction.atomic():
        _detected_by(report, user)
        for unit in units:
            sn = unit.get("sample_number")
            for m in unit.get("measurements", []):
                defn = MeasurementDefinition.unscoped.get(pk=m["definition"])  # tenant-safe: pk from the report's own step
                record_sample_reading(report, defn, sn, value_numeric=m.get("value_numeric"),
                                      value_pass_fail=m.get("value_pass_fail"), user=user)
        evaluate_lot_acceptance(report, user)
    return report


def record_bulk(report, defectives_found, user):
    """Bulk/attribute capture: record the number of defectives found across the
    sample (units not measured individually), then evaluate the AQL decision."""
    assert_recordable(report)
    if defectives_found < 0:
        raise ValueError("defectives_found must be non-negative.")
    with transaction.atomic():
        _detected_by(report, user)
        report.defectives_found = defectives_found
        report.save(update_fields=["defectives_found"])
        evaluate_lot_acceptance(report, user)
    return report


def unit_readings(report) -> dict:
    """{sample_number: {definition_id: reading}} — each unit's latest reading of each
    characteristic. One per unit per characteristic even where older duplicate rows
    exist (written before the shared capture), so nothing counts twice (Q2)."""
    out: dict = {}
    for r in report.measurements.order_by('created_at'):
        out.setdefault(r.sample_number, {})[r.definition_id] = r
    return out


def lot_tally(report) -> tuple[int, int]:
    """(defective units, units inspected) for a receiving lot — the one count the lot's
    verdict and the Z1.4 switching both read (quality hunt 2026-12-09, Q1: switching
    counted readings only and classified a reduced-plan gap lot A instead of G).

    A unit is inspected only when every characteristic the step asks for is recorded
    (Q3: one reading made a unit count, so a half-measured sample decided PASS and
    skipped the accept-incomplete approval); it is defective when any reading is out of
    spec. A bulk tally from the review covers the whole sample and counts — never below
    what the readings failed. A recorded nonconformity makes at least one defective
    (attributes sampling; its count is occurrences, possibly on one piece — user ruling
    2026-11-18)."""
    n = report.sample_size or 0
    by_unit = unit_readings(report)
    if by_unit:
        wanted = {m.pk for m in receiving_characteristics(report.step)}
        units_recorded = sum(1 for readings in by_unit.values()
                             if not wanted or wanted <= set(readings))
        defectives = sum(1 for readings in by_unit.values()
                         if any(r.is_within_spec is False for r in readings.values()))
        if report.defectives_found is not None:
            defectives = max(defectives, report.defectives_found)
            units_recorded = max(units_recorded, n)
    elif report.defectives_found is not None:
        # Bulk/attribute: the whole sample of n was inspected as a batch.
        defectives, units_recorded = report.defectives_found, n
    else:
        defectives, units_recorded = 0, 0
    # Defects FOUND: a rework's corrections aren't findings (QualityReportDefect
    # findings(), F3 ruling).
    if defectives < 1 and report.defects.findings().exists():
        defectives = 1
    return defectives, units_recorded


def evaluate_lot_acceptance(report, user=None):
    """Set report.status from defectives vs the snapshot Ac/Re. ``user``: whose change
    set it off, named when a withdrawn verdict reverts a severity switch.

    Per-unit capture → count defective sampled units. Bulk capture → use the
    recorded defectives_found (the full sample is assumed inspected).

    - defectives ≥ Re  → FAIL (immediate; for C=0 one defective rejects).
    - full sample inspected AND defectives ≤ Ac → PASS.
    - otherwise → PENDING (still inspecting).
    """
    # Z1.9 variables: a non-null k means decide on x̄/s vs k, not defective-count.
    if report.acceptability_constant_k is not None:
        _evaluate_variables_lot(report)
        _fire_lot_gate(report)
        return report

    defectives, units_recorded = lot_tally(report)

    ac = report.accept_number if report.accept_number is not None else 0
    re = report.reject_number if report.reject_number is not None else (ac + 1)
    n = report.sample_size or 0

    if defectives >= re:
        status = "FAIL"
    elif units_recorded >= n and defectives <= ac:
        status = "PASS"
    elif units_recorded >= n and defectives < re:
        # Reduced-inspection accept/reject gap (Re > Ac + 1): accept the lot, but
        # the switching engine reverts this (step, supplier) to normal inspection.
        status = "PASS"
    else:
        status = "PENDING"

    _set_verdict(report, status)
    _fire_lot_gate(report)
    # Z1.4 switching counts LOTS: once, as the lot's final verdict. Every evaluation used
    # to count (hunt 2026-11-05), then only the first decision did, so a corrected
    # FAIL → PASS counted R + A and PASS → FAIL never re-counted (quality hunt 2 round 2,
    # Q2). update_after_lot replaces the lot's entry when its verdict changes.
    if status in ("PASS", "FAIL"):
        from Tracker.services.qms.severity_switching import update_after_lot
        update_after_lot(report, user=user)
    elif report.counted_outcome:
        # Back to Pending (a corrected FAIL, readings taken back): it no longer counts,
        # and a switch it tipped is reverted (round 4, 4).
        from Tracker.services.qms.severity_switching import withdraw_lot
        withdraw_lot(report, user)
    return report


def _set_verdict(report, status):
    """Write a receiving lot's verdict — attribute or Z1.9 alike. A failure re-recorded
    into a pass syncs its NCR: with nothing decided on it, nothing is left to decide
    (services/qms/ncr.sync_state). The Z1.9 branch kept its own copy without the sync, so
    a corrected variables typo left the auto-raised NCR open (quality hunt 2 round 2, Q3)."""
    if status == report.status:
        return
    was_fail = report.status == "FAIL"
    report.status = status
    report.save(update_fields=["status"])
    if was_fail and report.ncr_id:
        from Tracker.services.qms.ncr import sync_state
        sync_state(report.ncr_id)


def _fire_lot_gate(report):
    """Fire the receiving step's quality gate for this lot (auto-SCAR / hold /
    require-approval), mirroring the in-process trigger in `quality_report.py`.
    Best-effort — a gate failure never breaks the acceptance evaluation; idempotent
    per (ruleset, step, lot) via `StepGateFiring`."""
    lot = report.material_lot if report.material_lot_id else None
    step = report.step
    if lot is None or step is None:
        return
    rs = resolve_sampling_ruleset(step, getattr(lot, "supplier", None))
    if rs is None:
        return
    try:
        from Tracker.services.qms.quality_gate import evaluate_step_gate
        evaluate_step_gate(ruleset=rs, material_lot=lot, trigger=report)
    except Exception:
        logger.exception("Lot quality gate failed (report=%s)", report.pk)


def _evaluate_variables_lot(report):
    """Z1.9 verdict: gather the sample's readings for the measured characteristic,
    derive USL/LSL from its tolerances, and apply x̄/s vs k. Stays PENDING until the
    full sample of n is recorded."""
    from Tracker.services.qms.acceptance_sampling import evaluate_variables

    n = report.sample_size or 0
    char = report.variables_characteristic
    if char is None:
        return report  # misconfigured Z1.9 plan (no characteristic) → leave PENDING

    # One value per unit (unit_readings): duplicates counted toward n and into x̄ / s,
    # so a lot could pass on repeated values (quality hunt 2026-12-09, Q2).
    values = [float(readings[char.id].value_numeric) for readings in unit_readings(report).values()
              if char.id in readings and readings[char.id].value_numeric is not None]

    usl = (float(char.nominal) + float(char.upper_tol)) if (char.nominal is not None and char.upper_tol is not None) else None
    lsl = (float(char.nominal) - float(char.lower_tol)) if (char.nominal is not None and char.lower_tol is not None) else None

    from Tracker.services.qms.acceptance_sampling import sample_is_the_lot
    # The lot the plan was drawn for: a receiving lot's quantity, or the parts a shipment
    # brought back (outside_process._plan_for) — the same rule for both.
    if report.material_lot_id:
        lot_size = int(report.material_lot.quantity)
    elif report.osp_shipment_id:
        lot_size = int(report.osp_shipment.quantity or 0)
    else:
        lot_size = None
    if usl is None and lsl is None:
        status = "PENDING"
    elif sample_is_the_lot(n, lot_size):
        # A lot of one: s needs two values, so x̄/s vs k can't be computed and the lot sat
        # PENDING for good. The one piece is the lot — inspected 100% against the spec
        # limits (round 3, 8; the plan snapshot says so). The same whenever n was
        # clipped to the lot: the sample is the lot, each piece against spec (round 4, 5).
        if len(values) < max(n, 1):
            status = "PENDING"
        else:
            within = all((usl is None or v <= usl) and (lsl is None or v >= lsl) for v in values)
            status = "PASS" if within else "FAIL"
    elif len(values) < n:
        status = "PENDING"
    else:
        res = evaluate_variables(values=values, usl=usl, lsl=lsl, k=report.acceptability_constant_k)
        status = "PASS" if res["accept"] else "FAIL"

    _set_verdict(report, status)
    return report


def hold_if_expired(lot) -> bool:
    """Quarantine ``lot`` for shelf life if it expired while awaiting inspection — it
    must not land in usable stock. Returns whether it did."""
    from Tracker.services.life_tracking.shelf_life import is_lot_shelf_life_expired
    if not is_lot_shelf_life_expired(lot):
        return False
    lot_holds.hold(lot, HOLD_SHELF_LIFE_EXPIRED)
    return True


def accept(report, user, *, remainder: bool = False):
    """Accept the inspected lot (AWAITING_INSPECTION → ACCEPTED) + close the execution.

    ``remainder=True`` is the partial reject accepting what's left once the bad pieces
    are split off: the inspection failed for those pieces, not for the rest, so the
    failed-inspection refusal doesn't apply. Only ``lot_reject.reject_lot`` passes it."""
    if report.material_lot_id is None:
        raise ValueError("Report is not a receiving inspection (no material_lot).")
    # A lot that expired while awaiting inspection: quarantined + flagged, not accepted.
    if hold_if_expired(report.material_lot):
        raise ValueError(
            f"Lot {report.material_lot.lot_number} is shelf-life expired; it was "
            f"quarantined instead of accepted. Extend the shelf life or dispose it."
        )
    # A lot whose inspection failed is rejected, not accepted: the disposition the
    # reject opens is where a use-as-is decision is made and recorded.
    if report.status == "FAIL" and not remainder:
        raise ValueError(
            f"Lot {report.material_lot.lot_number} failed its inspection; reject it. "
            f"Its disposition can still decide to use it as is."
        )
    # The sample isn't finished: no verdict to accept on. That takes a reason and an
    # approval — `request_accept_incomplete` (user decision 2026-11-10, N14). Accept used
    # to stamp the report PASS here as though the plan had been met.
    if report.status == "PENDING" and not remainder:
        raise ValueError(
            f"Lot {report.material_lot.lot_number}'s sample isn't complete. Finish it, or "
            f"give the reason to accept it as it stands — that needs approving."
        )
    inventory.mark_lot_accepted(report.material_lot)
    _finalize_execution(report.material_lot, user)
    _cancel_accept_incomplete_requests(report)
    if report.status == "PENDING":
        # The partial reject's remainder (remainder=True): the inspection found bad
        # pieces, so the reject decided it — FAIL, never a default PASS (round-1 #3).
        # Decided now, so it counts for Z1.4 switching.
        report.status = "FAIL"
        report.save(update_fields=["status"])
        from Tracker.services.qms.severity_switching import update_after_lot
        update_after_lot(report, user=user)
    return report


# ── Accept on an unfinished sample (user decision 2026-11-10, N14) ─────────────────
# Allowed only with a reason, and only once someone holding the authority approves it.
# The lot waits, still under inspection, as an ApprovalRequest on its report; a holder
# of the authority approves their own in the same step. The report keeps no verdict
# (PENDING): the plan wasn't met, and the record says the lot was accepted on the
# approved reason with the sample incomplete — never that it passed.
ACCEPT_INCOMPLETE_PERMISSION = "accept_incomplete_sample"
ACCEPT_INCOMPLETE_APPROVAL = "RECEIVING_ACCEPT_INCOMPLETE"
ACCEPTED = "ACCEPTED"
ACCEPT_REQUESTED = "REQUESTED"


def can_accept_incomplete(user, tenant=None) -> bool:
    return bool(user and getattr(user, "is_authenticated", False)
                and user.has_tenant_perm(ACCEPT_INCOMPLETE_PERMISSION, tenant))


def current_report(lot):
    """The lot's receiving inspection: its newest LIVE report. A superseded one (its
    capture voided) or a deleted one is not the inspection to decide — the lot actions
    read the newest of any kind (batch 61, 9)."""
    return lot.quality_reports.all().live().order_by('-created_at').first()


def pending_accept_incomplete(report):
    """The accept-incomplete request waiting on this report, if any."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ApprovalRequest
    return (ApprovalRequest.objects  # tenant-safe: .objects auto-scopes; keyed to the report
            .filter(content_type=ContentType.objects.get_for_model(report.__class__),
                    object_id=str(report.pk), approval_type=ACCEPT_INCOMPLETE_APPROVAL,
                    status="PENDING")
            .order_by("-requested_at").first())


def accepted_incomplete_approval(report):
    """The APPROVED accept-incomplete request the lot was accepted on, if it was."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ApprovalRequest
    return (ApprovalRequest.objects  # tenant-safe: .objects auto-scopes; keyed to the report
            .filter(content_type=ContentType.objects.get_for_model(report.__class__),
                    object_id=str(report.pk), approval_type=ACCEPT_INCOMPLETE_APPROVAL,
                    status="APPROVED")
            .order_by("-completed_at").first())


def _cancel_accept_incomplete_requests(report):
    """The lot was decided another way (sample finished, rejected): a request to accept
    it unfinished has nothing left to decide."""
    from Tracker.services.core.approval import cancel_approval_request
    req = pending_accept_incomplete(report)
    if req is not None:
        cancel_approval_request(req)


def _accept_incomplete_refusal(report) -> str | None:
    shipment = report.osp_shipment if report.osp_shipment_id else None
    if shipment is not None:
        # An outside-process return takes the same route (ruling 2026-12-17).
        if shipment.status != "RETURNED":
            return (f"{shipment.shipment_number or 'The shipment'} is "
                    f"{shipment.get_status_display().lower()}; its return is not under inspection.")
        if report.status != "PENDING":
            return (f"The return inspection has its verdict ({report.get_status_display()}); "
                    f"accept or reject it on that.")
        return None
    lot = report.material_lot
    if lot.status != "AWAITING_INSPECTION":
        return f"Lot {lot.lot_number} is {lot.get_status_display().lower()}; it is not under inspection."
    if report.status != "PENDING":
        return (f"Lot {lot.lot_number}'s inspection has its verdict ({report.get_status_display()}); "
                f"accept or reject it on that.")
    return None


def request_accept_incomplete(report, user, reason: str):
    """Ask to accept a lot whose sample isn't finished. Returns ``(outcome, approval)``:
    ACCEPTED when ``user`` holds the authority (their own approval, in the same step),
    REQUESTED when it waits for someone who does."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import ApprovalRequest, GroupApproverAssignment, TenantGroup
    from Tracker.services.core.approval import (
        add_approver, notify_approvers, submit_approval_response)

    if report.material_lot_id is None and report.osp_shipment_id is None:
        raise ValueError("Report is not a receiving or outside-process return inspection.")
    what = (f"Lot {report.material_lot.lot_number}" if report.material_lot_id
            else report.osp_shipment.shipment_number or "The return")
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise ValueError("Say why it should be accepted with its sample unfinished "
                         "(at least 10 characters).")
    refusal = _accept_incomplete_refusal(report)
    if refusal:
        raise ValueError(refusal)
    if pending_accept_incomplete(report) is not None:
        raise ValueError(f"{what} is already waiting for approval to accept it unfinished.")
    if report.material_lot_id and hold_if_expired(report.material_lot):
        raise ValueError(
            f"Lot {report.material_lot.lot_number} is shelf-life expired; it was "
            f"quarantined instead of accepted. Extend the shelf life or dispose it.")

    tenant = report.tenant
    with transaction.atomic():
        approval = ApprovalRequest.objects.create(
            tenant=tenant,
            approval_number=ApprovalRequest.generate_approval_number(tenant),
            content_type=ContentType.objects.get_for_model(report.__class__),
            object_id=str(report.pk),
            approval_type=ACCEPT_INCOMPLETE_APPROVAL,
            requested_by=user if (user and user.is_authenticated) else None,
            reason=reason,
            flow_type="ANY",
        )
        # Whoever holds the authority may decide it: the groups that carry it.
        for group in (TenantGroup.objects
                      .filter(tenant=tenant, permissions__codename=ACCEPT_INCOMPLETE_PERMISSION)
                      .distinct()):
            GroupApproverAssignment.objects.create(approval_request=approval, group=group)
        if can_accept_incomplete(user, tenant):
            # A holder approves their own in the same step; their reason is the
            # justification. (A superuser holds it without a group.)
            if not approval.is_eligible_somewhere(user):
                add_approver(approval, user, is_required=False)
            submit_approval_response(approval, user, "APPROVED", comments=reason)
            approval.refresh_from_db()
            return ACCEPTED, approval
    notify_approvers(approval)
    return ACCEPT_REQUESTED, approval


def complete_accept_incomplete(report, approver):
    """The accept-incomplete request was approved: accept the lot, its report left
    without a verdict. Called from the approval cascade."""
    refusal = _accept_incomplete_refusal(report)
    if refusal:
        # Decided some other way while the request waited — nothing to accept.
        logger.info("Accept-incomplete approved for report %s, not applied: %s", report.pk, refusal)
        return report
    if report.osp_shipment_id:
        # The return's parts advance; the report keeps no verdict (never PASS).
        from Tracker.services.mes.outside_process import accept_return
        return accept_return(report, approver, incomplete_approved=True)
    if hold_if_expired(report.material_lot):
        return report
    inventory.mark_lot_accepted(report.material_lot)
    _finalize_execution(report.material_lot, approver)
    # Accepted on an unfinished sample, it has no verdict to count: an R left from an
    # earlier evaluation comes out of the window (round 4, 4).
    from Tracker.services.qms.severity_switching import withdraw_lot
    withdraw_lot(report, approver)
    return report


def reject(report, user):
    """Reject the inspected lot (→ REJECTED). **A primitive — prefer
    ``lot_reject.reject_lot``.**

    This moves the lot and nothing else. It opens no ``QuarantineDisposition``, so a lot
    rejected through here alone is a dead end: ``Ship back`` is gated on an open
    RETURN_TO_SUPPLIER disposition, and nothing would ever open one.

    ``lot_reject.reject_lot`` is the whole decision — it splits a partial reject, honours
    the ``reject_whole_lot`` permission (holding the lot as a request without it), opens
    the disposition and applies it to the lot. It calls this function as one step of
    that. Every caller in the product goes through it; the one seeder that didn't
    produced a lot in a state no user could reach.
    """
    if report.material_lot_id is None:
        raise ValueError("Report is not a receiving inspection (no material_lot).")
    inventory.mark_lot_rejected(report.material_lot)
    _finalize_execution(report.material_lot, user)
    _cancel_accept_incomplete_requests(report)
    if report.status == "PENDING":
        report.status = "FAIL"
        report.save(update_fields=["status"])
    # A rejected lot, for Z1.4 switching — whatever its sample said: rejected before the
    # sample decided it, or the whole lot rejected after a passing sample (which counted
    # A; quality hunt 2 round 2, Q2). Its entry is replaced, not added.
    from Tracker.services.qms.severity_switching import update_after_lot
    update_after_lot(report, outcome="R", user=user)
    return report
