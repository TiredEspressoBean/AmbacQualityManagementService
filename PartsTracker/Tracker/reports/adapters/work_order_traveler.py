"""
Work Order Traveler adapter.

The traveler (a.k.a. router / job packet) is THE #1 printed shop-floor
document: it accompanies a work order through every operation, carrying the
routing and a place for operators and inspectors to sign off each step as the
job moves down the line. It is the paper counterpart to the on-screen Digital
Traveler.

The PDF (landscape US-letter) covers:
- Title block: work order number, part being built, process, qty, dates
- A scannable Code 128 barcode of the work-order ERP id in the header, so an
  operator/inspector can scan the paper traveler to pull the job up on screen
  (the shop-floor scan box resolves the WO and lands on WO Control).
- Order/customer reference + drawing reference (number + revision)
- Routing table — one row per operation in process order:
    Seq | Operation (+desc) | Type (+std time) | Controls & Specs |
    Operator / Date | Inspector / Date | Acc/Rej | Remarks
  The sign-off / acc-rej / remarks cells are blank for wet-ink capture.
- Final-release footer: final inspection sign-off, qty accepted / rejected /
  scrapped, date completed, QA release stamp (all blank wet-ink fields).

Routing is resolved via WorkOrder → Processes → ProcessStep (ordered by
`order`). Per-step control flags are summarised into short "control" tags and
each step's measurement definitions become printable characteristic specs.

The drawing number + revision are resolved from a controlled Document of a
"Drawing" DocumentType (code DWG/DRAWING) attached to the part type; when none
is attached the fields render as "—" (honest gap rather than a fake number).

Defense-in-depth: every ORM query in build_context() filters by tenant
explicitly, in addition to the param serializer's upstream check. See
Documents/TYPST_MIGRATION_PLAN.md "SPC service methods and tenant scoping".
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field
from rest_framework import serializers

from Tracker.reports.adapters.base import ReportAdapter
from Tracker.services.core.clock import tenant_today
from Tracker.reports.services.barcodes import render_barcode_svg, render_qr_svg, work_order_url


# ---------------------------------------------------------------------------
# Pydantic context models
# ---------------------------------------------------------------------------


class TravelerOperation(BaseModel):
    """One routing row (operation) in the traveler."""

    seq: str                       # ProcessStep.order, rendered as a string
    op_number: Optional[str] = None  # Steps.operation_number; falls back to seq
    step_name: str
    step_type: str                 # human-readable step-type label
    description: Optional[str] = None      # short step description
    std_time: Optional[str] = None         # expected duration, e.g. "2h 30m"
    controls: list[str] = Field(default_factory=list)  # short control tags
    specs: list[str] = Field(default_factory=list)     # measurement characteristics
    is_outside_process: bool = False

    # ---- As-built actuals (optional) ----
    # When populated, the row's sign-off cells render filled instead of blank.
    # The live adapter leaves these None (blank form for hand-fill); they exist
    # so an "as-built" render can show recorded operator/inspector/result data.
    operator: Optional[str] = None      # e.g. "M. Ops · 7/12"
    inspector: Optional[str] = None     # e.g. "S. Chen · 7/13"
    acc_rej: Optional[str] = None       # e.g. "ACC" / "REJ"
    remarks: Optional[str] = None
    # As-built traceability for the resolved serial (2026-10-08): what was
    # actually measured, which lots went in, how many visits, any override.
    recorded: list[str] = Field(default_factory=list)   # "Torque 25 Nm ✓ · M. Ops 10/6"
    materials: list[str] = Field(default_factory=list)  # "Lot STOCK-CRI-SOL · Solenoid Coil × 1"
    visits: int = 0                                     # >1: revisited
    # Why it was revisited, from each revisit's recorded cause: "reworked", "corrected"
    # (a rollback or a correction), or "" — plain visits (a revisit opened before the
    # cause was recorded).
    revisit: str = ""
    overrides: list[str] = Field(default_factory=list)  # "Training expired — approved S. Chen"


class TravelerSerial(BaseModel):
    """One serial on the work order, for the traveler's per-serial lines."""

    serial: str
    step: Optional[str] = None
    status: str
    open_ncrs: int = 0
    shipped: bool = False


class WorkOrderTravelerContext(BaseModel):
    """Top-level shape passed to the work_order_traveler.typ template."""

    # ---- Work order header ----
    wo_number: str
    part_number: str
    part_name: str
    process_name: str
    revision: Optional[str] = None      # part_type.version — e.g. "Rev 3"
    serial: Optional[str] = None        # the resolved part's ERP id (as-built)
    drawing_number: Optional[str] = None    # from attached Drawing document
    drawing_revision: Optional[str] = None  # from attached Drawing document
    quantity: int
    priority: str
    status: str
    start_date: Optional[datetime.date] = None
    due_date: Optional[datetime.date] = None

    # ---- Order / customer reference ----
    order_number: Optional[str] = None
    order_name: Optional[str] = None
    customer_name: Optional[str] = None

    # ---- Routing ----
    operations: list[TravelerOperation] = Field(default_factory=list)
    total_operations: int

    # ---- Encoded media ----
    barcode_svg: str                    # Code 128 SVG encoding the WO ERP id
    qr_svg: str                         # QR SVG → the WO's on-screen URL (phone scan)

    # ---- Final-release actuals (optional) ----
    # Populated only for an "as-built" render; blank on the job-release form.
    qty_accepted: Optional[str] = None
    qty_rejected: Optional[str] = None
    qty_scrapped: Optional[str] = None
    date_completed: Optional[str] = None
    final_signoff: Optional[str] = None
    qa_release: Optional[str] = None
    date_released: Optional[str] = None

    # ---- Traceability (2026-10-08) ----
    # The resolved serial's nonconformances and how each was dispositioned.
    nonconformances: list[str] = Field(default_factory=list)
    # One line per serial on the work order — where each unit is, and whether it
    # carries an open nonconformance. Empty on a single-serial work order.
    serials: list["TravelerSerial"] = Field(default_factory=list)
    serials_truncated: int = 0          # serials beyond the printed cap

    # ---- Document metadata ----
    tenant_name: str
    generated_date: datetime.date


# ---------------------------------------------------------------------------
# DRF param serializer
# ---------------------------------------------------------------------------


class WorkOrderTravelerParamsSerializer(serializers.Serializer):
    """
    Accepts {"id": <uuid>} identifying the WorkOrder to print a traveler for.
    Confirms the WorkOrder exists in the requesting user's tenant. The adapter
    re-queries with an explicit tenant filter for defense-in-depth.

    WorkOrder uses a UUID primary key (SecureModel default), so the id field
    is a UUIDField, not IntegerField.
    """

    id = serializers.UUIDField()
    # Optional: render the as-built history for a specific part on the WO.
    # Omitted → the adapter auto-uses the sole part on a single-part WO, else
    # renders the blank job-release form.
    part = serializers.UUIDField(required=False)

    def _tenant(self):
        user = self.context.get("user") or (
            getattr(self.context.get("request"), "user", None)
        )
        if user is None:
            raise serializers.ValidationError("Authenticated user required.")
        tenant = getattr(user, "_current_tenant", None) or getattr(user, "tenant", None)
        if tenant is None:
            raise serializers.ValidationError("No tenant context on user.")
        return tenant

    def validate_id(self, value):
        from Tracker.models.mes_lite import WorkOrder

        tenant = self._tenant()
        # tenant-safe: explicit tenant filter
        exists = WorkOrder.unscoped.filter(id=value, tenant=tenant).exists()
        if not exists:
            raise serializers.ValidationError(f"WorkOrder {value} not found.")
        return value

    def validate_part(self, value):
        from Tracker.models.mes_lite import Parts

        tenant = self._tenant()
        # tenant-safe: explicit tenant filter
        if not Parts.unscoped.filter(id=value, tenant=tenant).exists():
            raise serializers.ValidationError(f"Part {value} not found.")
        return value


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


from Tracker.reports.adapters.base import quantity_text as _fmt_dec  # noqa: E402 — the one formatter


def _fmt_duration(td) -> Optional[str]:
    """Format a timedelta as a compact 'Nh Mm' string; None if empty."""
    if not td:
        return None
    total = int(td.total_seconds())
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    if minutes:
        return f"{minutes}m"
    return None


def _short_name(user) -> Optional[str]:
    """Compact person label: 'First L.' or username/email-local."""
    if not user:
        return None
    full = (user.get_full_name() or "").strip() if hasattr(user, "get_full_name") else ""
    if full:
        parts = full.split()
        return f"{parts[0]} {parts[-1][0]}." if len(parts) >= 2 else full
    handle = getattr(user, "username", "") or getattr(user, "email", "") or ""
    return handle.split("@")[0] or None


def _short_date(dt) -> Optional[str]:
    """Compact 'M/D' date label from a date/datetime, on the plant's clock; None if
    empty. Read off a stored (UTC) datetime, an evening sign-off in New York printed
    tomorrow's date (reports hunt 2026-12-09, T1)."""
    if not dt:
        return None
    if getattr(dt, "tzinfo", None) is not None:
        from Tracker.services.core.clock import plant_date
        dt = plant_date(dt)
    return f"{dt.month}/{dt.day}"


def _join_person_date(user, dt) -> Optional[str]:
    label = " · ".join(x for x in (_short_name(user), _short_date(dt)) if x)
    return label or None


def _step_controls(step) -> list[str]:
    """Summarise a step's control flags into short printable tags."""
    tags: list[str] = []
    if getattr(step, "requires_qa_signoff", False):
        tags.append("QA sign-off")
    if getattr(step, "requires_first_piece_inspection", False):
        tags.append("First piece")
    if getattr(step, "sampling_required", False):
        rate = getattr(step, "min_sampling_rate", 0) or 0
        # min_sampling_rate is stored as a whole-number percent (e.g. 25.0)
        tags.append(f"Sampling {rate:g}%")
    if getattr(step, "is_outside_process", False):
        supplier = getattr(step, "outside_supplier", None)
        tags.append(f"Outside: {supplier.name}" if supplier else "Outside process")
    if getattr(step, "is_decision_point", False) and step.decision_type:
        tags.append(f"Decision: {step.get_decision_type_display()}")
    if getattr(step, "is_terminal", False):
        tags.append("Terminal")
    return tags


def _fmt_measurement(m) -> str:
    """Render a MeasurementDefinition as a compact characteristic spec string,
    e.g. 'Spray Angle 12.5 ±0.5° (N-12)'."""
    parts = [m.label]
    unit = f"{m.unit}" if m.unit else ""
    if m.nominal is not None:
        nom = _fmt_dec(m.nominal)
        if (
            m.upper_tol is not None
            and m.lower_tol is not None
            and m.upper_tol == m.lower_tol
        ):
            parts.append(f"{nom} ±{_fmt_dec(m.upper_tol)}{unit}")
        elif m.upper_tol is not None or m.lower_tol is not None:
            up = f"+{_fmt_dec(m.upper_tol)}" if m.upper_tol is not None else ""
            lo = f"-{_fmt_dec(m.lower_tol)}" if m.lower_tol is not None else ""
            parts.append(f"{nom} {up}/{lo}{unit}".strip())
        elif unit:
            parts.append(f"{nom}{unit}")
        else:
            parts.append(nom)
    elif unit:
        parts.append(f"({unit})")
    label = " ".join(parts)
    char = m.characteristic_number
    if char:
        label += f" ({char})"
    return label


def _fmt_recorded(m) -> str:
    """A recorded StepExecutionMeasurement, e.g. 'Assembly Torque 25 Nm ✓ · M. Ops 10/6'."""
    d = m.measurement_definition
    label = d.label if d else "Measurement"
    if m.value is not None:
        value = _fmt_dec(m.value) + (f" {d.unit}" if d and d.unit else "")
    else:
        value = (m.string_value or "—").strip()
    verdict = {True: " ✓", False: " ✗ OUT OF SPEC"}.get(m.is_within_spec, "")
    who = _join_person_date(m.recorded_by, m.recorded_at)
    return f"{label} {value}{verdict}" + (f" · {who}" if who else "")


def _revisit_reading(causes: list) -> str:
    """A step's revisits, from why each was opened: any rework → "reworked"; else
    rollbacks / corrections → "corrected"; any opened before the cause was recorded → ""
    (printed as plain visits rather than guessed)."""
    from Tracker.models import StepExecution
    O = StepExecution.OpenedBy
    if '' in causes:
        return ""
    if O.REWORK in causes or O.NORMAL in causes:
        return "reworked"
    return "corrected"


def _fmt_usage(u) -> str:
    """A material draw at a step, e.g. 'Lot STOCK-CRI-SOL · Solenoid Coil × 1'."""
    lot = u.lot
    if lot is not None:
        item = getattr(getattr(lot, "material", None), "name", None) or             getattr(getattr(lot, "material_type", None), "name", None) or ""
        text = f"Lot {lot.lot_number}" + (f" · {item}" if item else "")
    elif u.harvested_component_id:
        text = f"Harvested {u.harvested_component}"
    else:
        text = "Material"
    qty = _fmt_dec(u.qty_consumed) if u.qty_consumed is not None else None
    if qty:
        text += f" × {qty}"
    if u.is_substitute:
        text += " (substitute)"
    return text


def _fmt_override(o) -> str:
    """A step override, e.g. 'Training expired — approved S. Chen 10/6: <reason>'."""
    kind = o.get_block_type_display() if hasattr(o, "get_block_type_display") else str(o.block_type)
    state = o.get_status_display() if hasattr(o, "get_status_display") else str(o.status)
    who = _join_person_date(o.approved_by, o.approved_at)
    text = f"{kind} — {state.lower()}" + (f" {who}" if who else "")
    reason = (o.reason or "").strip()
    return text + (f": {reason}" if reason else "")


def _fmt_disposition(d) -> str:
    """A nonconformance and its disposition, e.g. 'NCR-2026-000012 · Use as is · Closed ·
    authorised S. Chen 10/6'. The box is "NCR #": the NCR record's number (ruling
    2026-11-17), the decision's own only when it has none (reports hunt 2026-12-09, T4)."""
    from Tracker.services.qms.ncr import disposition_reading
    number = (d.ncr.ncr_number if d.ncr_id and d.ncr.ncr_number else None) \
        or d.disposition_number or "Disposition"
    # What the row is, in the one reading (ncr.disposition_reading): a moot row printed
    # "Undecided · Closed · authorised X" (reports hunt r1 round 3, 3).
    reading = disposition_reading(d)
    if reading.kind in ('decided', 'settled'):
        state = d.get_current_state_display() if hasattr(d, "get_current_state_display") else str(d.current_state)
        text = f"{number} · {reading.label} · {state}"
        who = _join_person_date(d.decision_authorized_by, d.decision_authorized_at)
        if who:
            text += f" · authorised {who}"
        return text
    return f"{number} · {reading.label}"


def _resolve_drawing(part_type) -> tuple[Optional[str], Optional[str]]:
    """Resolve (drawing_number, drawing_revision) from a controlled Document
    of a 'Drawing' DocumentType attached to the part type.

    Returns (None, None) when no such document is attached — the traveler then
    renders "—" rather than a fabricated drawing number. Populating this
    requires a DocumentType with code DWG/DRAWING and a drawing attached to
    the part type (see the gaps note in REPORT_CONTENT_SPECS.md)."""
    if part_type is None:
        return None, None
    try:
        # The revision in force (Documents.in_force: released, not deleted) — a current-
        # version filter printed a draft or in-review revision as the drawing (R3).
        drawing = (
            part_type.documents
            .in_force()
            .filter(document_type__code__in=["DWG", "DRAWING"])
            .select_related("document_type")
            .order_by("-version")
            .first()
        )
    except Exception:  # noqa: BLE001 — a resolution failure must not break the traveler
        return None, None
    if drawing is None:
        return None, None
    number = drawing.file_name or None
    revision = f"Rev {drawing.version}" if getattr(drawing, "version", None) else None
    return number, revision


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class WorkOrderTravelerAdapter(ReportAdapter):
    """
    Renders a Work Order Traveler PDF for a given WorkOrder.

    The routing is resolved via WorkOrder → Processes → ProcessStep (ordered).
    If the WO has no process, the operations list is empty and the template
    renders a "no routing" note gracefully.
    """

    name = "work_order_traveler"
    title = "Work Order Traveler"
    template_path = "work_order_traveler.typ"
    context_model_class = WorkOrderTravelerContext
    param_serializer_class = WorkOrderTravelerParamsSerializer

    def build_context(self, validated_params, user, tenant) -> WorkOrderTravelerContext:
        from Tracker.models.mes_lite import ProcessStep, Parts, WorkOrder

        today = tenant_today(tenant)

        # tenant-safe: explicit tenant filter (defense-in-depth)
        wo = (
            WorkOrder.objects
            .filter(tenant=tenant)
            .select_related(
                "process__part_type",
                "related_order__company",
                "tenant",
            )
            .get(id=validated_params["id"])
        )

        process = wo.process
        part_type = process.part_type if (process and process.part_type) else None

        # ERP_id is nullable: a part type with no part number printed nothing but a 500.
        part_number = (part_type.ERP_id or "") if part_type else ""
        part_name = part_type.name if part_type else "-"
        revision: Optional[str] = None
        if part_type and getattr(part_type, "version", None):
            revision = f"Rev {part_type.version}"
        drawing_number, drawing_revision = _resolve_drawing(part_type)

        # As-built target part: an explicit `part` param, else the sole part on a
        # single-part WO. When resolved, routing rows are filled from that part's
        # StepExecution + QualityReports history; otherwise cells stay blank
        # (the job-release form). tenant-safe: explicit tenant filter.
        target_part = self._resolve_part(wo, tenant, validated_params.get("part"))
        exec_by_step, qr_by_step, inspected_by, out_of_spec = self._history_maps(target_part, tenant)
        trace_by_step = self._trace_maps(target_part, tenant)
        signoff_by_step = self._signoff_map(wo, tenant) if target_part else {}

        # Routing — ProcessStep rows are scoped through the (tenant-checked)
        # process; ProcessStep itself is not a SecureModel.
        operations: list[TravelerOperation] = []
        if process is not None:
            process_steps = (
                ProcessStep.objects
                .filter(process=process)
                .select_related("step", "step__outside_supplier")
                .prefetch_related("step__measurement_definitions")
                .order_by("order")
            )
            for ps in process_steps:
                step = ps.step
                # Current and live, as steps.py reads a step's characteristics: a deleted
                # one printed as a spec to meet (reports hunt r1 round 2, R8).
                specs = [
                    _fmt_measurement(m)
                    for m in step.measurement_definitions.all()
                    if getattr(m, "is_current_version", True) and not getattr(m, "archived", False)
                ]
                description = (step.description or "").strip() or None
                execution = exec_by_step.get(step.id)
                operator, inspector, acc_rej, remarks = self._step_actuals(
                    execution, qr_by_step.get(step.id),
                    _signoff_for_serial(signoff_by_step.get(step.id), execution),
                    inspected_by=inspected_by.get(step.id),
                    out_of_spec=step.id in out_of_spec,
                )
                trace = trace_by_step.get(step.id, {})
                operations.append(TravelerOperation(
                    seq=str(ps.order),
                    op_number=(getattr(step, "operation_number", "") or "").strip() or None,
                    step_name=step.name,
                    step_type=step.get_step_type_display(),
                    description=description,
                    std_time=_fmt_duration(step.expected_duration),
                    controls=_step_controls(step),
                    specs=specs,
                    is_outside_process=bool(getattr(step, "is_outside_process", False)),
                    operator=operator,
                    inspector=inspector,
                    acc_rej=acc_rej,
                    remarks=remarks,
                    recorded=trace.get("recorded", []),
                    materials=trace.get("materials", []),
                    visits=trace.get("visits", 0),
                    revisit=trace.get("revisit", ""),
                    overrides=trace.get("overrides", []),
                ))

        order = wo.related_order
        order_number = None
        order_name = None
        customer_name = None
        if order is not None:
            order_number = order.order_number or None
            order_name = order.name or None
            if order.company is not None:
                customer_name = order.company.name

        return WorkOrderTravelerContext(
            wo_number=wo.ERP_id,
            part_number=part_number,
            part_name=part_name,
            process_name=process.name if process else "-",
            revision=revision,
            serial=(target_part.ERP_id if target_part else None),
            drawing_number=drawing_number,
            drawing_revision=drawing_revision,
            quantity=wo.quantity,
            priority=wo.get_priority_display(),
            status=wo.get_workorder_status_display(),
            start_date=wo.expected_start,
            due_date=wo.expected_completion,
            order_number=order_number,
            order_name=order_name,
            customer_name=customer_name,
            operations=operations,
            total_operations=len(operations),
            barcode_svg=render_barcode_svg(wo.ERP_id or "UNKNOWN", module_height=8.0),
            # The work order's page — it was a placeholder domain, a dead link on
            # paper that no scan box resolved.
            qr_svg=render_qr_svg(work_order_url(wo)),
            nonconformances=self._nonconformances(target_part, tenant),
            **self._serials(wo, tenant),
            tenant_name=tenant.name,
            generated_date=today,
        )

    # A work order's per-serial lines stop here; the rest are counted, not listed.
    SERIAL_CAP = 200

    def _trace_maps(self, part, tenant) -> dict:
        """Per step, for the resolved serial: recorded measurements, lots drawn,
        number of visits, and step overrides. Empty when no part is resolved."""
        if part is None:
            return {}
        from Tracker.models import MaterialUsage, StepExecutionMeasurement, StepOverride

        out: dict = {}

        def slot(step_id):
            return out.setdefault(step_id, {"recorded": [], "materials": [], "visits": 0, "overrides": [],
                                            "revisit": ""})

        shipments: dict = {}   # outside-process shipment id -> the step its visit was at
        causes: dict = {}      # step id -> why each revisit was opened
        for ex in part.step_executions.all().order_by("entered_at"):
            s = slot(ex.step_id)
            s["visits"] += 1
            if s["visits"] > 1:
                causes.setdefault(ex.step_id, []).append(ex.opened_by_cause)
            if ex.outside_process_shipment_id:
                shipments[ex.outside_process_shipment_id] = ex.step_id
        # Revisits read from why each was opened, as recorded (reports hunt round 4, 1) —
        # not from a ROLLED_BACK status, which marks the visit a part LEFT.
        for step_id, opened in causes.items():
            out[step_id]["revisit"] = _revisit_reading(opened)
        # tenant-safe: every query below is keyed to the tenant-checked part.
        # The readings that stand (counting()): a voided one is taken back (S2).
        for m in (StepExecutionMeasurement.objects.counting()
                  .filter(tenant=tenant, step_execution__part=part)
                  .select_related("measurement_definition", "recorded_by", "step_execution")
                  .order_by("recorded_at")):
            slot(m.step_execution.step_id)["recorded"].append(_fmt_recorded(m))
        # Readings taken at the return inspection are on the shipment's own execution.
        if shipments:
            from django.contrib.contenttypes.models import ContentType
            from Tracker.models import OutsideProcessShipment
            ct = ContentType.objects.get_for_model(OutsideProcessShipment)
            for m in (StepExecutionMeasurement.objects.counting()
                      .filter(tenant=tenant, step_execution__subject_content_type=ct,
                              step_execution__subject_id__in=list(shipments))
                      .select_related("measurement_definition", "recorded_by", "step_execution")
                      .order_by("recorded_at")):
                step_id = shipments.get(m.step_execution.subject_id)
                if step_id is not None and m.step_execution.step_id == step_id:
                    slot(step_id)["recorded"].append(_fmt_recorded(m))
        for u in (MaterialUsage.objects
                  .filter(tenant=tenant, part=part)
                  .select_related("lot__material", "lot__material_type", "harvested_component")
                  .order_by("consumed_at")):
            if u.step_id:
                slot(u.step_id)["materials"].append(_fmt_usage(u))
        for o in (StepOverride.objects
                  .filter(tenant=tenant, step_execution__part=part)
                  .select_related("approved_by", "step_execution")
                  .order_by("requested_at")):
            slot(o.step_execution.step_id)["overrides"].append(_fmt_override(o))
        return out

    def _nonconformances(self, part, tenant) -> list[str]:
        """The resolved serial's dispositions, oldest first."""
        if part is None:
            return []
        from Tracker.models import QuarantineDisposition
        # tenant-safe: explicit tenant filter
        return [_fmt_disposition(d) for d in (
            QuarantineDisposition.objects
            .filter(tenant=tenant, part=part, archived=False)   # deleted ones aren't on the record
            .select_related("decision_authorized_by", "ncr")
            .order_by("created_at"))]

    def _serials(self, wo, tenant) -> dict:
        """One line per serial on a multi-serial work order (empty for a single one)."""
        from django.db.models import Count, Q
        from Tracker.models import Parts

        # tenant-safe: explicit tenant filter
        qs = (Parts.objects.live().filter(tenant=tenant, work_order=wo)
              .select_related("step")
              # Distinct open NCRs on the part — not its open disposition rows: a part
              # re-decided during rework has two rows on one NCR (reports hunt round 4, 3).
              .annotate(open_ncrs=Count(
                  "quarantinedisposition__ncr",
                  filter=(~Q(quarantinedisposition__ncr__state="CLOSED")
                          & Q(quarantinedisposition__archived=False)), distinct=True))
              .order_by("ERP_id"))
        total = qs.count()
        if total < 2:
            return {"serials": [], "serials_truncated": 0}
        rows = [TravelerSerial(
            serial=p.ERP_id,
            step=(p.step.name if p.step_id else None),
            status=p.get_part_status_display(),
            open_ncrs=p.open_ncrs,
            shipped=(p.part_status == "SHIPPED"),
        ) for p in qs[:self.SERIAL_CAP]]
        return {"serials": rows, "serials_truncated": max(0, total - self.SERIAL_CAP)}

    def _resolve_part(self, wo, tenant, part_id):
        """The part whose as-built history fills the routing rows: an explicit
        `part_id`, else the sole part on a single-part WO, else None."""
        from Tracker.models.mes_lite import Parts

        if part_id:
            return (
                Parts.objects
                .filter(tenant=tenant, work_order=wo, id=part_id)
                .select_related("part_type")
                .first()
            )
        parts = list(
            Parts.objects.live().filter(tenant=tenant, work_order=wo)
            .select_related("part_type")[:2]
        )
        return parts[0] if len(parts) == 1 else None

    def _history_maps(self, part, tenant):
        """Prefetch a part's executions + quality reports keyed by step id
        (avoids per-row queries). Empty dicts when no part is resolved."""
        if part is None:
            return {}, {}, {}, set()

        from Tracker.models.qms import QualityReports

        exec_by_step: dict = {}
        for ex in (
            part.step_executions
            .select_related("completed_by", "assigned_to", "step")
            .order_by("visit_number", "entered_at")
        ):
            exec_by_step[ex.step_id] = ex  # keep the latest visit

        # One report per step: the verdict of the LATEST visit (the one exec_by_step
        # keeps), by the rule routing reads — quality_report.visit_verdict: that visit's
        # live reports (never a superseded or voided one), the worst winning. Ranked
        # across every visit, a unit that failed visit 1 and passed its re-inspection
        # printed REJ with visit 1's finding (T2), and a voided false FAIL outranked its
        # PASS re-capture (T3; reports hunt 2026-12-09).
        from Tracker.services.qms.quality_report import visit_verdict
        qr_by_step: dict = {}
        for step_id, ex in exec_by_step.items():
            _verdict, qr = visit_verdict(part, ex.step, ex)
            if qr is not None:
                qr_by_step[step_id] = qr

        # An outside-process visit is inspected on its return, and that report is the
        # shipment's (osp_shipment), not the part's — the link the advancement gate
        # reads (advancement_gate._accepted_return_completions). Its inspector is who
        # completed the shipment's inspection when the report itself names nobody.
        inspected_by: dict = {}
        from django.contrib.contenttypes.models import ContentType
        from Tracker.models import OutsideProcessShipment, StepExecution, StepExecutionMeasurement
        osp_ct = ContentType.objects.get_for_model(OutsideProcessShipment)
        for step_id, ex in exec_by_step.items():
            if not ex.outside_process_shipment_id:
                continue
            ret = (StepExecution.objects  # tenant-safe: explicit tenant filter
                   .filter(tenant=tenant, subject_content_type=osp_ct,
                           subject_id=ex.outside_process_shipment_id)
                   .select_related("completed_by").order_by("-entered_at").first())
            if ret is not None and ret.completed_by_id:
                inspected_by[step_id] = ret.completed_by
        for step_id, ex in exec_by_step.items():
            if step_id in qr_by_step or not ex.outside_process_shipment_id:
                continue
            # The return inspection's verdict by the rule routing reads (quality_report.
            # visit_verdict): its live reports, the WORST winning, the latest carrying it.
            # This called a `_rank` the visit_verdict refactor removed — a NameError with
            # two live reports on one shipment (reports hunt r1 round 2, R4).
            from Tracker.services.qms.quality_report import VERDICT_ORDER
            live = list(
                QualityReports.objects  # tenant-safe: explicit tenant filter
                .filter(tenant=tenant, osp_shipment_id=ex.outside_process_shipment_id,
                        step_id=step_id, archived=False, superseded_at__isnull=True)
                .select_related("detected_by", "verified_by")
                .prefetch_related("personnel_links__user")
                .order_by("-created_at"))
            worst = next((r for v in VERDICT_ORDER for r in live if r.status == v), None)
            if worst is not None:
                qr_by_step[step_id] = worst

        # A reading out of spec on the step's latest visit rejects it, whatever a report says.
        out_of_spec = set(
            StepExecutionMeasurement.objects.counting()  # tenant-safe: explicit tenant filter
            .filter(tenant=tenant, step_execution_id__in=[e.id for e in exec_by_step.values()],
                    is_within_spec=False)
            .values_list("step_execution__step_id", flat=True))
        return exec_by_step, qr_by_step, inspected_by, out_of_spec

    def _signoff_map(self, wo, tenant) -> dict:
        """The QA sign-off (QaApproval) of each step on this work order, by step id."""
        from Tracker.models import QaApproval
        # tenant-safe: explicit tenant filter
        return {a.step_id: a for a in (
            QaApproval.objects.filter(tenant=tenant, work_order=wo, archived=False)
            .select_related("qa_staff").order_by("created_at"))}

    def _step_actuals(self, execution, quality_report, qa_signoff=None, *,
                      inspected_by=None, out_of_spec=False):
        """(operator, inspector, acc_rej, remarks) for one routing row, from the
        step's latest StepExecution + QualityReports, else its QA sign-off. All None
        when absent.

        Inspector is whoever inspected — the report's verifier/detector, or on a QA
        sign-off step with no report, the QaApproval's signer. It used to come only from
        a report, so a signed-off step printed its inspector nowhere (2026-10-08)."""
        operator = inspector = acc_rej = remarks = None

        if execution is not None:
            # Operator means who did the work: whoever completed it, or — once the visit
            # was worked — whoever it's assigned to. An assignment alone (pending, claimed,
            # skipped, cancelled) isn't work done. A visit can complete or be rolled back
            # without Start Work ever being pressed, so started_at alone isn't the test.
            started = execution.started_at is not None or execution.status in (
                "IN_PROGRESS", "COMPLETED", "ROLLED_BACK")
            who = execution.completed_by or (execution.assigned_to if started else None)
            when = execution.exited_at or execution.started_at or execution.entered_at
            # Nobody on it (a visit that's only been entered) is no operator — printing
            # its entry date alone read as a sign-off by "10/20".
            operator = _join_person_date(who, when) if who is not None else None

        if quality_report is not None:
            # A signed second signature is a VERIFIED_BY role; the detector falls back to
            # the inspector (QualityReports.primary_verifier / primary_detector).
            who = quality_report.primary_verifier or quality_report.primary_detector or inspected_by
            # A date with no name reads as a sign-off by nobody; print neither.
            inspector = _join_person_date(who, quality_report.created_at) if who is not None else None
            status = getattr(quality_report, "status", None)
            if status == "PASS":
                acc_rej = "ACC"
            elif status == "FAIL":
                acc_rej = "REJ"
            elif status == "REPAIR":
                # A reman check's planned-repair result: not a reject, not an accept.
                # RPR is the repair code of MRB disposition shorthand (UAI/RWK/RPR/SCR).
                acc_rej = "RPR"
            # Full text — the Remarks box grows to fit; clipping a
            # nonconformance finding mid-sentence loses traceability.
            desc = (quality_report.description or "").strip()
            if desc:
                remarks = desc
        elif qa_signoff is not None:
            inspector = _join_person_date(qa_signoff.qa_staff, qa_signoff.created_at)
            acc_rej = "ACC"  # a QA sign-off is the step's acceptance

        # An out-of-spec reading is a rejection on paper, whatever a report or sign-off
        # says — the row must not print ACC next to "✗ OUT OF SPEC".
        if out_of_spec and acc_rej == "ACC":
            acc_rej = "REJ"
        return operator, inspector, acc_rej, remarks

    def get_filename(self, validated_params) -> str:
        return f"work_order_traveler_{validated_params.get('id', 'unknown')}.pdf"


def _signoff_for_serial(signoff, execution):
    """A step's QA sign-off, as it applies to one serial.

    QaApproval is per work order and step, not per part — a first-piece buy-off on one
    serial signs the step off for the job. On a serial's as-built row it counts only
    once that serial has itself completed the step; a serial still pending there was
    not inspected, and crediting it would put a name on work that hasn't happened."""
    if signoff is None or execution is None:
        return None
    return signoff if execution.status == "COMPLETED" else None
