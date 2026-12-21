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
              assigned_to=None):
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
        if quality_report is not None:
            capa.quality_reports.add(quality_report)
            # The report's CAPA decision is this SCAR, as for any CAPA raised from a
            # report — it kept reading undecided (hunt #13).
            from Tracker.services.qms.capa_decision import stamp_promoted
            stamp_promoted(capa, user)
    return capa


def open_scar_on_lot(lot):
    """The SCAR still open against this lot (linked through one of its receiving
    reports), or None. Closed and cancelled ones don't count — a recurrence after
    closure is a new SCAR."""
    from Tracker.models import CAPA
    return (CAPA.objects.filter(tenant_id=lot.tenant_id, capa_type="SUPPLIER",
                                quality_reports__in=lot.quality_reports.all())
            .exclude(status__in=["CLOSED", "CANCELLED"])
            .order_by("created_at").first())


def open_scar_for_lot(lot, user=None, severity="MAJOR"):
    """Convenience: raise a SCAR for a rejected/received lot's supplier, linking the
    lot's most recent receiving QualityReport. One open SCAR per lot: if one is
    already open it is returned rather than a second raised."""
    if lot.supplier_id is None:
        raise ValueError("Lot has no supplier; cannot raise a SCAR.")
    existing = open_scar_on_lot(lot)
    if existing is not None:
        return existing
    from Tracker.services.qms.receiving_inspection import current_report
    report = current_report(lot)   # the live one (batch 61, 9)
    problem = (
        f"Receiving inspection issue on lot {lot.lot_number} "
        f"({lot.item_name})."
    )
    return open_scar(supplier=lot.supplier, problem_statement=problem,
                     severity=severity, quality_report=report, material_lot=lot, user=user)
