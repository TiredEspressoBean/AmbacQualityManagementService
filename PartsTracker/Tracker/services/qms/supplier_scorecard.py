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


def compute_supplier_scorecard(supplier) -> SupplierScorecard:
    from django.db.models import Exists, OuterRef, Q
    from Tracker.models import MaterialLot, CAPA, QualityReports, QuarantineDisposition

    # Customer property is not a purchase: it says nothing about the supplier.
    # Received means arrived: an expected receipt still ON_ORDER (or cancelled) isn't a
    # lot from them yet, and counting it understated CoC compliance too.
    # The lots received — not the pieces split off them (a partial reject, an issue),
    # which counted as more lots from the supplier.
    lots = (MaterialLot.objects  # tenant-safe: runs in request/tenant_context; SecureManager auto-scopes
            .filter(archived=False, supplier=supplier, received_date__isnull=False,
                    parent_lot__isnull=True).our_stock()
            .exclude(status__in=lot_status_meaning.NEVER_HERE))
    received = lots.count()
    # The inspection's outcome, not where the lot is now: an accepted lot goes on to
    # IN_USE / CONSUMED and a rejected one to RETURNED / SCRAPPED, and counting only
    # ACCEPTED / REJECTED dropped both — the reject rate and rating drifted as stock was
    # used or sent back (hunt 2026-11-05). Rejected = a reject decision on the lot or a
    # piece split off it (a declined whole-lot request decides nothing), or still
    # REJECTED / RETURNED. Accepted = the rest that got past inspection.
    # Confirmed and live: a whole-lot request nobody confirmed asks for an outcome, it
    # isn't a reject (is_decided: an authoriser), and a deleted row isn't one either
    # (pattern search 12/17).
    reject_decision = QuarantineDisposition.objects.filter(  # tenant-safe: correlated to scoped lots
        disposition_type__in=("RETURN_TO_SUPPLIER", "SCRAP", "USE_AS_IS"),
        archived=False, decision_authorized_by__isnull=False)
    is_rejected = (Q(status__in=("REJECTED", "RETURNED"))
                   | Exists(reject_decision.filter(material_lot=OuterRef("pk")))
                   | Exists(reject_decision.filter(material_lot__parent_lot=OuterRef("pk"))))
    passed = QualityReports.objects.live().filter(  # tenant-safe: correlated to scoped lots
        material_lot=OuterRef("pk"), status="PASS")
    rejected = lots.filter(is_rejected).count()
    accepted = (lots.exclude(is_rejected)
                .filter(Q(status__in=lot_status_meaning.PASSED)
                        | Q(status="SCRAPPED") & Exists(passed))
                .count())
    inspected = accepted + rejected

    with_coc = lots.exclude(certificate_of_conformance="").count()

    promised = lots.filter(promised_date__isnull=False)
    promised_n = promised.count()
    # Against the FIRST promise: a re-promise moves promised_date, and judging against
    # that would score a supplier who slipped twice as on time.
    on_time = (promised.annotate(_first_promise=Coalesce("original_promised_date", "promised_date"))
               .filter(received_date__lte=F("_first_promise")).count())

    open_scars = (
        CAPA.objects.filter(archived=False, supplier=supplier, capa_type="SUPPLIER")  # tenant-safe: runs in request/tenant_context; SecureManager auto-scopes
        .exclude(status__in=["CLOSED", "CANCELLED"]).count()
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
