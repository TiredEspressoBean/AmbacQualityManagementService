"""Supplier scorecard — a read-only quality rollup over receiving-inspection data.

Pure aggregation: no new state. Metrics come from MaterialLot (per supplier) +
the SCAR CAPAs raised against the supplier. PPM (defectives-per-million) is a
follow-on once per-sample defect capture is routine; v1 uses lot-level rates.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.db.models import F
from django.db.models.functions import Coalesce

from Tracker.models import lot_status_meaning


@dataclass(frozen=True)
class SupplierScorecard:
    supplier_id: str
    lots_received: int
    lots_accepted: int
    lots_rejected: int
    lots_inspected: int
    reject_rate: float            # rejected / inspected (0..1)
    coc_compliance: float         # lots with a CoC / received (0..1)
    on_time_rate: float | None    # received_date <= promised_date / lots with a promised_date
    promised_lots: int
    open_scar_count: int
    rating: str | None            # 'A' | 'B' | 'C' overall tier, or None when no data
    rating_reason: str            # short driver of the tier (for the UI tooltip)


def _rating(*, inspected, reject_rate, on_time_rate, coc_compliance, open_scar_count):
    """Roll the metrics into an A/B/C tier. None when there's no inspection history.

    C (action needed): an open SCAR, reject rate >= 10%, on-time < 85%.
    A (preferred): reject <= 2%, CoC >= 99%, on-time >= 95% (or no promise data).
    B otherwise. Thresholds are deliberately simple/explicit for a small shop.
    """
    if inspected == 0:
        return None, "No inspection history yet"
    if open_scar_count > 0:
        return "C", f"{open_scar_count} open SCAR(s)"
    if reject_rate >= 0.10:
        return "C", f"Reject rate {round(reject_rate * 100)}%"
    if on_time_rate is not None and on_time_rate < 0.85:
        return "C", f"On-time {round(on_time_rate * 100)}%"
    on_time_ok = on_time_rate is None or on_time_rate >= 0.95
    if reject_rate <= 0.02 and coc_compliance >= 0.99 and on_time_ok:
        return "A", "Within all thresholds"
    return "B", "Minor metrics below target"


def scored_lots(lots):
    """Of `lots` (a MaterialLot queryset), the ones a supplier's scorecard counts: lots we
    bought (MaterialLot bought(): not customer property, not returned cores) that arrived
    (not still on order or cancelled), as delivered — not the pieces split off them, and
    not opening balances the Stock on Hand sheet loaded (received_here: they never came
    across the dock, as the dock's receipts and rejects read it)."""
    return (lots.bought().received_here()
            .filter(archived=False, received_date__isnull=False, parent_lot__isnull=True)
            .exclude(status__in=lot_status_meaning.NEVER_HERE))


def _lot_decisions(*, concession=True):
    """Confirmed, live decisions that act on a lot: a reject (RETURN / SCRAP) or, with
    `concession`, a use-as-is concession. A whole-lot request nobody confirmed asks; it
    isn't one."""
    from Tracker.models import QuarantineDisposition
    kinds = ("RETURN_TO_SUPPLIER", "SCRAP") + (("USE_AS_IS",) if concession else ())
    return QuarantineDisposition.unscoped.filter(  # tenant-safe: callers correlate to scoped lots
        disposition_type__in=kinds, archived=False, decision_authorized_by__isnull=False)


def supply_rejects():
    """Confirmed, live rejects (RETURN / SCRAP) of supply: decided at receiving, or after
    acceptance and marked supplier-caused — not accepted stock damaged in house (an
    internal nonconformance, user ruling 2026-12-21), and not a whole-lot request nobody
    confirmed. What the dock's reject count and PPM read, as the scorecard does."""
    return _lot_decisions(concession=False).exclude(supplier_caused=False)


def piece_rejected(*, concession_is_reject=True):
    """A Q over MaterialLots: this piece itself was rejected as supply — a decision on it
    made at receiving inspection, or after acceptance marked supplier-caused (user ruling
    2026-12-21); or REJECTED / RETURNED with no decision saying otherwise. Accepted stock
    scrapped later, not the supplier's doing, isn't. The piece-level rule receiving_outcome
    rolls up per delivery, and Z1.4 switching reads.

    A use-as-is concession counts against the supplier (the scorecard, by ruling), but
    the goods were TAKEN INTO STOCK: the ERP receipts sheet passes
    concession_is_reject=False, so a concession reads accepted there."""
    from django.db.models import Exists, OuterRef, Q
    decided = _lot_decisions(concession=concession_is_reject)
    theirs = decided.exclude(supplier_caused=False).filter(material_lot=OuterRef("pk"))
    not_theirs = decided.filter(supplier_caused=False, material_lot=OuterRef("pk"))
    return Q(Exists(theirs)) | (Q(status__in=lot_status_meaning.REJECTED_OR_RETURNED)
                                & ~Exists(not_theirs))


def receiving_outcome(lots):
    """(rejected, accepted): Q's over `lots` (scored_lots — deliveries) for their
    receiving OUTCOME, wherever the lot is now — accepted stock goes on to IN_USE /
    CONSUMED, gets held, or is scrapped later; rejected goes on to RETURNED / SCRAPPED.
    A lot still waiting at the dock for its decision has neither.

    Rejected: a confirmed, live reject decision anywhere in the delivery (a piece split
    off it at any depth: inventory.delivery_family_ids) — one decided at receiving
    inspection, or one after acceptance marked supplier-caused (user ruling 2026-12-21)
    — or still REJECTED / RETURNED with no decision saying otherwise. A whole-lot request
    nobody confirmed asks for an outcome; it isn't one.
    Accepted: not rejected, decided, and it passed receiving — a passing status, held
    from one (`held_from`), a live PASS report (stock since scrapped or returned), or a
    reject after acceptance not the supplier's."""
    from django.db.models import Exists, OuterRef, Q
    from Tracker.models import MaterialLot, QualityReports
    from Tracker.models.mes_standard import MaterialLotQuerySet
    from Tracker.services.mes.inventory import delivery_family_ids, delivery_roots
    family = delivery_family_ids(set(lots.values_list("pk", flat=True)))
    # A delivery is rejected when any piece of it is (piece_rejected), at any depth.
    rejected_pieces = set(MaterialLot.unscoped.filter(  # tenant-safe: ids of the caller's lots' family
        pk__in=family).filter(piece_rejected()).values_list("pk", flat=True))
    rejected = Q(pk__in=set(delivery_roots(rejected_pieces).values()))
    not_theirs = _lot_decisions().filter(supplier_caused=False, material_lot=OuterRef("pk"))
    passed_report = QualityReports.unscoped.live().filter(  # tenant-safe: correlated to scoped lots
        material_lot=OuterRef("pk"), status="PASS")
    passed = (Q(status__in=lot_status_meaning.PASSED)
              | Q(held_from__in=lot_status_meaning.PASSED)
              | Exists(passed_report) | Exists(not_theirs))
    return Q(rejected), ~Q(rejected) & Q(passed) & ~MaterialLotQuerySet.AT_DOCK


def compute_supplier_scorecard(supplier) -> SupplierScorecard:
    from Tracker.models import MaterialLot, CAPA

    lots = scored_lots(MaterialLot.objects.filter(supplier=supplier))  # tenant-safe: runs in request/tenant_context; SecureManager auto-scopes
    received = lots.count()
    is_rejected, is_accepted = receiving_outcome(lots)
    rejected = lots.filter(is_rejected).count()
    accepted = lots.filter(is_accepted).count()
    inspected = accepted + rejected

    with_coc = lots.exclude(certificate_of_conformance="").count()

    promised = lots.filter(promised_date__isnull=False)
    promised_n = promised.count()
    # Against the FIRST promise: a re-promise moves promised_date, and judging against
    # that would score a supplier who slipped twice as on time.
    on_time = (promised.annotate(_first_promise=Coalesce("original_promised_date", "promised_date"))
               .filter(received_date__lte=F("_first_promise")).count())

    open_scars = (
        CAPA.objects.open().filter(archived=False, supplier=supplier, capa_type="SUPPLIER")  # tenant-safe: runs in request/tenant_context; SecureManager auto-scopes
        .count()
    )

    reject_rate = (rejected / inspected) if inspected else 0.0
    coc_compliance = (with_coc / received) if received else 0.0
    on_time_rate = (on_time / promised_n) if promised_n else None
    rating, rating_reason = _rating(
        inspected=inspected, reject_rate=reject_rate, on_time_rate=on_time_rate,
        coc_compliance=coc_compliance, open_scar_count=open_scars,
    )

    return SupplierScorecard(
        supplier_id=str(supplier.id),
        lots_received=received,
        lots_accepted=accepted,
        lots_rejected=rejected,
        lots_inspected=inspected,
        reject_rate=reject_rate,
        coc_compliance=coc_compliance,
        on_time_rate=on_time_rate,
        promised_lots=promised_n,
        open_scar_count=open_scars,
        rating=rating,
        rating_reason=rating_reason,
    )
