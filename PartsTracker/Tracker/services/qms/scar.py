"""Supplier Corrective Action Request (SCAR).

A SCAR rides the existing CAPA engine: a CAPA with ``capa_type='SUPPLIER'`` tagged
with the ``supplier`` it's raised against (and optionally linked to the triggering
receiving QualityReport). This keeps the full CAPA lifecycle (root cause, tasks,
verification, closure) without a parallel model.
"""
from __future__ import annotations

from django.db import transaction


def open_scar(*, supplier, problem_statement, severity="MAJOR",
              quality_report=None, material_lot=None, user=None,
              assigned_to=None, disposition=None):
    """Open a SCAR (a supplier-tagged CAPA). Returns the CAPA.

    Args:
        supplier: Companies the SCAR is against.
        problem_statement: required CAPA problem text.
        severity: CapaSeverity (CRITICAL/MAJOR/MINOR).
        quality_report: optional triggering receiving QualityReport to link.
        material_lot: optional lot for a default problem statement.
        user: initiator. Pass None for a machine-raised SCAR so the record
            reads as System-initiated rather than attributing it to whoever
            happened to trip an automated gate — see
            ``services.qms.quality_gate._raise_capa_or_scar``.
        assigned_to: owner. Callers driven by an explicit human action can
            leave this None (the initiator is the accountable party);
            machine-raised SCARs should set it so the record lands in a real
            queue and emits ``capa.assigned``.
        disposition: optional disposition the SCAR acts on (a lot with no receiving
            report is found again through it — lot_scars).
    """
    from Tracker.models import CAPA

    if supplier is None:
        raise ValueError("A SCAR requires a supplier.")

    with transaction.atomic():
        capa = CAPA.objects.create(
            tenant=supplier.tenant,
            capa_type="SUPPLIER",
            supplier=supplier,
            severity=severity,
            status="OPEN",
            problem_statement=problem_statement,
            initiated_by=user if (user and getattr(user, "is_authenticated", False)) else None,
            assigned_to=assigned_to,
        )
        if disposition is not None:
            capa.dispositions.add(disposition)
        if quality_report is not None:
            capa.quality_reports.add(quality_report)
        if quality_report is not None or disposition is not None:
            # The NCR behind the report or disposition: its CAPA decision is this SCAR,
            # as for any CAPA raised from one.
            from Tracker.services.qms.capa_decision import stamp_promoted
            stamp_promoted(capa, user)
    return capa


def _inspection_lot_ids(lot) -> set:
    """The lot's whole delivery (inventory.delivery_family_ids from its root): a piece
    split off it, at any depth, shares its receiving inspection, and so its SCAR."""
    from Tracker.services.mes.inventory import delivery_family_ids, delivery_roots
    return delivery_family_ids({delivery_roots([lot.pk])[lot.pk]})


def lot_scars(lot):
    """The SCARs raised on this lot, deleted ones aside: linked through a receiving
    report or a disposition anywhere in its delivery (_inspection_lot_ids) — a
    dock-to-stock lot has no report. The one lookup for "this lot's SCAR"."""
    from django.db.models import Q
    from Tracker.models import CAPA
    ids = _inspection_lot_ids(lot)
    return (CAPA.objects.filter(  # tenant-safe: explicit tenant filter
                tenant_id=lot.tenant_id, capa_type="SUPPLIER", archived=False)
            .filter(Q(quality_reports__material_lot_id__in=ids)
                    | Q(dispositions__material_lot_id__in=ids))
            .distinct())


def open_scar_on_lot(lot):
    """The SCAR still open against this lot (lot_scars), or None. Closed and cancelled
    ones don't count — a recurrence after closure is a new SCAR."""
    return lot_scars(lot).open().order_by("created_at").first()


def open_scar_for_lot(lot, user=None, severity="MAJOR"):
    """Convenience: raise a SCAR for a rejected/received lot's supplier, linked to its
    receiving inspection (the live report of the lot, or of the delivery it came from)
    and to the lot's open disposition. One open SCAR per delivery: if one is already
    open it is returned rather than a second raised."""
    if lot.supplier_id is None:
        raise ValueError("Lot has no supplier; cannot raise a SCAR.")
    existing = open_scar_on_lot(lot)
    if existing is not None:
        return existing
    from Tracker.models import MaterialLot, QuarantineDisposition
    from Tracker.services.mes.inventory import delivery_roots
    from Tracker.services.qms.receiving_inspection import current_report
    root_id = delivery_roots([lot.pk])[lot.pk]
    report = current_report(lot) or (
        current_report(MaterialLot.objects.get(pk=root_id)) if root_id != lot.pk else None)  # tenant-safe: the lot's own root
    disposition = (QuarantineDisposition.objects.open()  # tenant-safe: scoped by the lot FK
                   .filter(material_lot=lot).order_by("-created_at").first())
    problem = (
        f"Receiving inspection issue on lot {lot.lot_number} "
        f"({lot.item_name})."
    )
    return open_scar(supplier=lot.supplier, problem_statement=problem,
                     severity=severity, quality_report=report, material_lot=lot, user=user,
                     disposition=disposition)
