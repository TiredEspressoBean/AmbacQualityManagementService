"""
Receiving Inspection Record adapter — the retained evidence that a lot of purchased
material was verified before release.

ISO 9001 §8.6 asks for documented information on the release of product: evidence of
conformity with the acceptance criteria, and traceability to the person(s) who
authorized the release. For a received lot that is:

    - WHAT was received — item, lot, supplier + supplier lot, heat number, source,
      quantity (and what was counted: "3 boxes"), CoC on file
    - AGAINST WHAT — the receiving plan (RIP) and its sampling plan: strategy, sample
      size, accept / reject numbers or the variables constant k
    - THE RESULT — each measurement recorded, and every checklist answer from the
      inspection run ("Is the CoC present and correct?" — yes)
    - THE DECISION — accepted or rejected, by whom and when (from the audit log of the
      lot's status), plus any receiving hold a person released, with their reason

The record is regenerated from live data on request — nothing here is a stored copy.
Rendered PDFs are byte-unstable for identical content (Typst stamps a timestamped
document id), so don't hash them to detect change.

Defense-in-depth: build_context() filters by tenant explicitly, in addition to the
param serializer's upstream check.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel
from rest_framework import serializers

from Tracker.reports.adapters.base import ReportAdapter
from Tracker.models import lot_status_meaning
from Tracker.services.core.clock import tenant_today


class InspectionMeasurementRow(BaseModel):
    sample: Optional[int] = None
    characteristic: str
    balloon: Optional[str] = None
    spec: str = ""
    value: str
    result: str               # "OK" / "OUT"


class ChecklistAnswerRow(BaseModel):
    question: str
    answer: str
    by: Optional[str] = None


class ReleaseEventRow(BaseModel):
    what: str                 # "Accepted", "Rejected", "Hold released (Unqualified supplier)"
    by: Optional[str] = None
    at: Optional[datetime] = None
    note: Optional[str] = None


class ReceivingInspectionRecordContext(BaseModel):
    lot_number: str
    item_name: str
    part_number: Optional[str] = None
    supplier_name: Optional[str] = None
    supplier_lot_number: Optional[str] = None
    heat_number: Optional[str] = None
    source_type: Optional[str] = None
    quantity: str
    received_as: Optional[str] = None
    received_date: Optional[date] = None
    received_by: Optional[str] = None
    erp_po: Optional[str] = None
    coc_on_file: bool = False
    status: str

    plan_name: Optional[str] = None
    report_number: Optional[str] = None
    strategy: Optional[str] = None
    # The plan as it stood at inspection (QualityReports.sampling_plan, R3); None on a
    # report from before the snapshot was kept.
    aql: Optional[float] = None
    inspection_level: Optional[str] = None
    severity: Optional[str] = None
    sample_size: Optional[int] = None
    accept_number: Optional[int] = None
    reject_number: Optional[int] = None
    k: Optional[float] = None
    defectives_found: Optional[int] = None
    # PASS / FAIL / PENDING, INCOMPLETE (accepted on an approved reason with the sample
    # unfinished), or None with no inspection
    verdict: Optional[str] = None
    inspected_by: Optional[str] = None
    # A split child carries the inspection of the lot it came from: that lot's number
    # (R2). None when the inspection is the lot's own.
    inspected_as: Optional[str] = None
    # Why a lot with no inspection is held at the dock — it isn't dock-to-stock, it is
    # waiting (R2).
    held_reasons: list[str] = []
    # Why stock is held after it was released (a manual or shelf-life hold from stock).
    held_from_stock: list[str] = []

    measurements: list[InspectionMeasurementRow] = []
    checklist: list[ChecklistAnswerRow] = []
    events: list[ReleaseEventRow] = []

    tenant_name: str
    generated_date: date


class ReceivingInspectionRecordParamsSerializer(serializers.Serializer):
    """{"lot_id": <uuid>} — the material lot to document."""
    lot_id = serializers.UUIDField()

    def validate_lot_id(self, value):
        from Tracker.models import MaterialLot
        user = self.context.get("user") or getattr(self.context.get("request"), "user", None)
        if user is None:
            raise serializers.ValidationError("Authenticated user required.")
        tenant = getattr(user, "_current_tenant", None) or getattr(user, "tenant", None)
        if tenant is None:
            raise serializers.ValidationError("No tenant context on user.")
        # tenant-safe: explicit tenant filter
        if not MaterialLot.unscoped.filter(id=value, tenant=tenant).exists():
            raise serializers.ValidationError(f"Lot {value} not found.")
        return value


def _name(user) -> Optional[str]:
    if user is None:
        return None
    full = user.get_full_name() if hasattr(user, "get_full_name") else ""
    return (full or "").strip() or getattr(user, "email", None) or getattr(user, "username", None)


from Tracker.reports.adapters.base import quantity_text as _num  # the one formatter


def _lot_tally(report):
    from Tracker.services.qms.receiving_inspection import lot_tally
    return lot_tally(report)


def _spec(defn) -> str:
    if defn is None or defn.nominal is None:
        return ""
    lo = f" −{_num(defn.lower_tol)}" if defn.lower_tol is not None else ""
    hi = f" +{_num(defn.upper_tol)}" if defn.upper_tol is not None else ""
    return f"{_num(defn.nominal)}{hi}{lo} {defn.unit or ''}".strip()


_DECISION_LABELS = {
    "ACCEPTED": "Accepted", "REJECTED": "Rejected",
    "CONCESSION": "Accepted on concession", "DOCK_TO_STOCK": "Accepted to stock (dock-to-stock)",
}


def _status_events(lot) -> list[ReleaseEventRow]:
    """The lot's release decisions, from its audit log — the one place that records who
    made one and when. Only changes stamped as a decision by the service that made it
    (inventory.release_decision, on the entry's additional data) are listed: a status
    flip alone is no decision — a voided shipment, a returned or rejoined piece, a
    correction undoing one all move a lot into ACCEPTED (reports hunt round 4, 2).
    Entries from before the stamp existed carry none and read as they did."""
    from auditlog.models import LogEntry
    events = []
    for entry in LogEntry.objects.get_for_object(lot).order_by("timestamp"):
        if entry.action == LogEntry.Action.CREATE:
            continue
        change = (entry.changes_dict or {}).get("status") if hasattr(entry, "changes_dict") else None
        if not change or len(change) != 2:
            continue
        data = entry.additional_data if isinstance(entry.additional_data, dict) else {}
        if "release_decision" in data:
            label = _DECISION_LABELS.get(data["release_decision"] or "")
        elif change[0] != "SHIPPED" and change[1] in lot_status_meaning.RECEIVING_OUTCOMES:
            # Recorded before decisions were stamped.
            label = _DECISION_LABELS[change[1]]
        else:
            label = None
        if label:
            events.append(ReleaseEventRow(what=label, by=_name(entry.actor), at=entry.timestamp))
    return events


def _hold_labels(lot) -> list[str]:
    from Tracker.services.qms import lot_holds
    return ([lot_holds.hold_label(c) for c in lot_holds.holds(lot)]
            or ([lot.get_status_display()] if lot.status == "QUARANTINE" else []))


def _hold_releases(lot) -> list[ReleaseEventRow]:
    """Receiving holds a person released, with the reason they gave (a concession)."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    # The one map of hold labels (lot_holds.HOLD_LABELS), not a copy that drifts (H2).
    from Tracker.services.qms.lot_holds import HOLD_LABELS as labels
    # old_value="" is a hold being PLACED (place_manual_hold writes "" → MANUAL), not
    # released: it printed as "Hold released ()" (hunt 2026-11-10, N3).
    edits = RecordEdit.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=lot.tenant, content_type=ContentType.objects.get_for_model(lot.__class__),
        object_id=lot.id, field_name="hold_reason").exclude(old_value="").select_related(
        "edited_by").order_by("edited_at")
    return [ReleaseEventRow(what=f"Hold released ({labels.get(e.old_value, e.old_value)})",
                            by=_name(e.edited_by), at=e.edited_at, note=e.reason) for e in edits]


def _signer(sig, tenant) -> Optional[str]:
    """'Name, YYYY-MM-DD HH:MM' for a stored signature — never its drawing."""
    if not isinstance(sig, dict):
        return None
    who = sig.get("display_name") or sig.get("signer_name") or sig.get("username")
    when = sig.get("signed_at")
    if when:
        from django.utils.dateparse import parse_datetime
        from Tracker.services.core.clock import plant_datetime
        moment = parse_datetime(str(when))
        when = plant_datetime(moment, tenant).strftime("%Y-%m-%d %H:%M") if moment else None
    if not who and not when:
        return "Signed" if sig.get("data_uri") or sig.get("confirmed") else None
    return ", ".join(x for x in (who, when) if x)


def _structured_answer(kind, data, tenant) -> str:
    """A structured capture as words for the record. It printed str() of the JSON —
    "{'status': 'PASS'}", "{'confirm': True}", signature dicts with their base64
    drawing and UTC times (reports hunt 2026-12-09, R1). Never a drawing or a raw dict."""
    if not isinstance(data, dict):
        return "Recorded"
    if kind == "status" or "status" in data and len(data) <= 2:
        return {"PASS": "Pass", "FAIL": "Fail", "PENDING": "Pending",
                "REPAIR": "Needs repair"}.get(str(data.get("status")).upper(), "Recorded")
    if kind == "attestation":
        signed = _signer(data.get("signature"), tenant)
        if signed:
            return f"Signed — {signed}"
        return "Confirmed" if data.get("confirm") or data.get("confirmed") else "Not confirmed"
    if kind == "signatures":
        parts = [f"{label} {s}" for label, s in (
            ("found by", _signer(data.get("detected"), tenant)),
            ("verified by", _signer(data.get("verified"), tenant))) if s]
        text = "; ".join(parts) or "Signed"
        return text[:1].upper() + text[1:]   # not capitalize(): it lowercases the names
    rows = data.get("rows")
    if isinstance(rows, list):
        return f"{len(rows)} recorded" if rows else "None recorded"
    for key in ("value", "result", "elapsed_seconds"):
        if data.get(key) not in (None, ""):
            return str(data[key])
    return "Recorded"


def build_receiving_inspection_record_context(lot, tenant) -> ReceivingInspectionRecordContext:
    """Caller is responsible for tenant filtering on the MaterialLot query."""
    from Tracker.services.qms.receiving_inspection import receiving_execution

    item = lot.item
    # A lot split off another was inspected as part of it (reports hunt 2026-12-09, R2):
    # a piece still following its source (`follows_parent`, split before the decision)
    # takes the source's inspection whenever it was made; one split off decided stock
    # takes only the inspection made before the split — a later one didn't look at it.
    # The inspection that stands: not a deleted report, nor one whose capture was voided
    # and re-recorded (reports hunt r1 round 3, 11).
    def standing(lot_):
        return lot_.quality_reports.all().live()

    source, cutoff = lot, None
    report = standing(lot).select_related("step", "detected_by").order_by("-created_at").first()
    while report is None and source.parent_lot_id:
        if not source.follows_parent:
            cutoff = source.created_at if cutoff is None else min(cutoff, source.created_at)
        source = source.parent_lot
        reports = standing(source).select_related("step", "detected_by")
        if cutoff is not None:
            reports = reports.filter(created_at__lte=cutoff)
        report = reports.order_by("-created_at").first()
    if report is None:
        source = lot

    measurements = []
    if report is not None:
        for m in (report.measurements.select_related("definition")
                  .order_by("sample_number", "definition__label")):
            d = m.definition
            value = _num(m.value_numeric) if m.value_numeric is not None else (m.value_pass_fail or "")
            measurements.append(InspectionMeasurementRow(
                sample=m.sample_number, characteristic=d.label if d else "—",
                balloon=(d.characteristic_number or None) if d else None, spec=_spec(d),
                value=value, result="OK" if m.is_within_spec else "OUT"))

    checklist = []
    execution = receiving_execution(source)
    if execution is None:
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import StepExecution
        # The run is closed once the lot is decided; the latest one is the inspection.
        execution = (StepExecution.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=lot.tenant, subject_content_type=ContentType.objects.get_for_model(lot.__class__),
            subject_id=source.id).order_by("-entered_at").first())
    if execution is not None:
        from Tracker.models import SubstepCompletion, SubstepResponse
        # A substep whose completion was voided and not yet captured again: its answer
        # stays on the run until the re-capture, and prints as voided, with why
        # (reports hunt round 4, 9) — not as a standing answer.
        done = SubstepCompletion.objects.filter(step_execution=execution)  # tenant-safe: FK to a tenant-scoped execution
        live = set(done.filter(is_voided=False).values_list("substep_id", flat=True))
        voided = {c.substep_id: c.void_reason for c in done.filter(is_voided=True).order_by("voided_at")
                  if c.substep_id not in live}
        for r in (SubstepResponse.objects.filter(step_execution=execution)  # tenant-safe: FK to a tenant-scoped execution
                  .select_related("substep", "responded_by").order_by("responded_at")):
            answer = r.value_text or ("Document attached" if r.value_document_id else "")
            if not answer and r.value_json:
                from Tracker.services.dwi.operator_capture import stored_payload
                answer = _structured_answer(r.kind, stored_payload(r.kind, r.value_json), lot.tenant)
            answer = answer or "—"
            if r.substep_id in voided:
                why = (voided[r.substep_id] or "").strip()
                answer = f"Voided (was: {answer})" + (f" — {why}" if why else "")
            checklist.append(ChecklistAnswerRow(
                question=getattr(r.substep, "title", None) or getattr(r.substep, "name", None) or r.node_id,
                answer=answer, by=_name(r.responded_by)))

    received_as = None
    if lot.received_as_quantity is not None and lot.received_as_unit not in ("", "STOCK"):
        one, many = {"BOX": ("box", "boxes"), "LB": ("lb", "lb")}[lot.received_as_unit]
        received_as = f"{_num(lot.received_as_quantity)} {one if lot.received_as_quantity == 1 else many}"

    plan = (report.sampling_plan or {}) if report is not None else {}
    events = _hold_releases(lot) + _status_events(lot)
    if source.pk != lot.pk:
        # Inspected as part of its source: the source's release decisions before the split
        # are this lot's too (reports hunt r1 round 3, 6) — "No release decision recorded
        # yet" printed for a piece of accepted stock.
        split_at = lot.created_at
        events = [ReleaseEventRow(what=f"{e.what} — released as part of {source.lot_number}",
                                  by=e.by, at=e.at, note=e.note)
                  for e in _hold_releases(source) + _status_events(source)
                  if e.at is None or split_at is None or e.at <= split_at] + events
    verdict = report.status if report is not None else None
    # Accepted with the sample unfinished, on an approved reason (N14): no verdict was
    # reached, and the record says so — with who asked, why, and who approved it.
    from Tracker.services.qms.receiving_inspection import accepted_incomplete_approval
    concession = accepted_incomplete_approval(report) if report is not None else None
    if concession is not None and verdict == "PENDING":
        verdict = "INCOMPLETE"
        events.append(ReleaseEventRow(
            what="Accepted with the sample unfinished",
            by=_name(concession.get_primary_approver()), at=concession.completed_at,
            note=(f"{concession.reason} (asked by {_name(concession.requested_by) or '—'}; "
                  f"approval {concession.approval_number})")))
    events = sorted(events, key=lambda e: e.at or datetime.min)

    return ReceivingInspectionRecordContext(
        lot_number=lot.lot_number,
        item_name=lot.item_name or "—",
        part_number=(getattr(item, "part_number", None) or getattr(item, "ERP_id", None) or None)
        if item is not None else None,
        supplier_name=lot.supplier.name if lot.supplier_id else None,
        supplier_lot_number=lot.supplier_lot_number or None,
        heat_number=lot.heat_number or None,
        source_type=lot.get_source_type_display() if lot.source_type else None,
        quantity=f"{_num(lot.quantity)} {lot.unit_of_measure}".strip(),
        received_as=received_as,
        received_date=lot.received_date,
        received_by=_name(lot.received_by),
        erp_po=(f"{lot.erp_po_number}{' / ' + lot.erp_po_line if lot.erp_po_line else ''}"
                if lot.erp_po_number else None),
        coc_on_file=bool(lot.certificate_of_conformance),
        status=lot.get_status_display(),
        # The plan as kept at inspection; a report from before the snapshot falls back
        # to today's plan name and its sampling method.
        plan_name=plan.get("plan") or (report.step.name if report is not None and report.step_id else None),
        report_number=report.report_number or None if report is not None else None,
        strategy=plan.get("standard") or (report.sampling_method if report is not None else None),
        aql=plan.get("aql"),
        inspection_level=plan.get("inspection_level"),
        severity=plan.get("severity"),
        sample_size=report.sample_size if report is not None else None,
        accept_number=report.accept_number if report is not None else None,
        reject_number=report.reject_number if report is not None else None,
        k=report.acceptability_constant_k if report is not None else None,
        # The count the verdict read (receiving_inspection.lot_tally): readings, the
        # review's bulk tally and a recorded finding. The bulk tally alone printed 0 or
        # blank beside a REJECT decided on readings (sibling sweep 12/15, 3).
        defectives_found=_lot_tally(report)[0] if report is not None else None,
        verdict=verdict,
        # The detector, which on a receiving inspection is the inspector who opened it.
        inspected_by=_name(report.primary_detector) if report is not None else None,
        inspected_as=source.lot_number if source is not lot else None,
        # Held at the dock, waiting for its receiving decision (MaterialLot.is_at_dock):
        # "not inspected yet". Stock held after it was released isn't waiting — it keeps
        # its basis and says it was held from stock (reports hunt round 4, 4).
        held_reasons=(_hold_labels(lot) if report is None and lot.is_at_dock else []),
        held_from_stock=(_hold_labels(lot) if lot.status == "QUARANTINE" and not lot.is_at_dock
                         else []),
        measurements=measurements,
        checklist=checklist,
        events=events,
        tenant_name=tenant.name,
        generated_date=tenant_today(tenant),
    )


class ReceivingInspectionRecordAdapter(ReportAdapter):
    """The inspection-and-release record for one received lot."""

    name = "receiving_inspection_record"
    title = "Receiving Inspection Record"
    template_path = "receiving_inspection_record.typ"
    context_model_class = ReceivingInspectionRecordContext
    param_serializer_class = ReceivingInspectionRecordParamsSerializer

    def build_context(self, validated_params, user, tenant) -> ReceivingInspectionRecordContext:
        from Tracker.models import MaterialLot
        # tenant-safe: explicit tenant filter (defense-in-depth)
        lot = (MaterialLot.unscoped.filter(tenant=tenant)
               .select_related("material", "material_type", "supplier", "received_by")
               .get(id=validated_params["lot_id"]))
        return build_receiving_inspection_record_context(lot, tenant)

    def get_filename(self, validated_params) -> str:
        return f"receiving_inspection_{validated_params.get('lot_id', 'unknown')}.pdf"
