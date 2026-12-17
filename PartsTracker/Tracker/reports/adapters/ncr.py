"""
Non-Conformance Report (NCR) adapter.

An NCR is the formal record of a nonconformance: what is wrong, where it was
found, its containment, and the decision on each part (or lot quantity) it
covers. In this codebase that is the `NCR` model, with its failed inspection
records (`QualityReports`) and the `QuarantineDisposition` decided for each
thing it covers.

The PDF covers:
- Header: NCR number, severity, state
- Where found: work order, step, the load for a failed batch cycle
- Non-conformance description + per-report defect tables
- Containment actions
- What it covers: one row per part / lot with its decision
- Each decision: who authorized it, notes, customer approval, scrap verification,
  completion
- Closure signatures

Defense-in-depth: every ORM query in build_context() filters by
tenant explicitly, in addition to the param serializer's upstream
check. See Documents/TYPST_MIGRATION_PLAN.md "SPC service methods
and tenant scoping" for the rationale.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, Field
from rest_framework import serializers

from Tracker.reports.adapters.base import ReportAdapter


# ---------------------------------------------------------------------------
# Pydantic context models
# ---------------------------------------------------------------------------


class DefectLine(BaseModel):
    """One row in a quality report's defect breakdown."""
    error_name: str
    count: int = Field(ge=0)
    location: str = ""
    severity: str = ""
    notes: str = ""


class QualityReportRef(BaseModel):
    """A QualityReports row attached to the NCR, plus its defects."""
    report_number: str
    status: str  # PASS / FAIL / PENDING
    detected_by: Optional[str] = None
    detected_at: Optional[datetime] = None
    description: str = ""
    defects: list[DefectLine] = Field(default_factory=list)
    # Its capture voided and re-recorded: printed struck through (round 3, 7).
    superseded: bool = False


class DecisionRef(BaseModel):
    """One thing the NCR covers — a part or a rejected lot quantity — and the decision
    on it (its disposition), if one has been made."""
    subject: str                       # the part's serial, or "Lot L-12 (40 pcs)"
    part_status: Optional[str] = None
    disposition_number: Optional[str] = None
    disposition_type: Optional[str] = None
    current_state: Optional[str] = None
    decision_authorized_by: Optional[str] = None
    decision_authorized_at: Optional[datetime] = None
    rework_attempt_at_step: int = 1
    resolution_notes: str = ""
    assigned_to: Optional[str] = None
    requires_customer_approval: bool = False
    customer_approval_received: bool = False
    customer_approval_reference: str = ""
    customer_approval_date: Optional[date] = None
    scrap_verified: bool = False
    scrap_verification_method: str = ""
    scrap_verified_by: Optional[str] = None
    scrap_verified_at: Optional[datetime] = None
    resolution_completed: bool = False
    resolution_completed_by: Optional[str] = None
    resolution_completed_at: Optional[datetime] = None
    # What the row is (ncr.disposition_reading, the one reading): awaiting | requested |
    # decided | settled | moot | declined | rolled_back | closed_undecided — and its words.
    reading_kind: str = "awaiting"
    reading: str = "Awaiting decision"
    # The first row of its part / lot (ncr.member_key): the table names the member once,
    # with each of its dispositions under it, as the NCR page does.
    first_of_member: bool = True


class NcrContext(BaseModel):
    """Top-level shape passed to the ncr_report.typ template."""

    # ---- Header ----
    ncr_number: str
    state: str                  # OPEN / CLOSED
    severity: str               # CRITICAL / MAJOR / MINOR
    created_at: datetime
    closed_at: Optional[datetime] = None
    raised_by: Optional[str] = None
    # Closed with nothing decided — re-recorded within its accept number, or every
    # failure superseded before a decision (ncr.sync_state). Not "every decision carried
    # out" (reports hunt r1 round 2, R9).
    closed_without_decision: bool = False
    # Closed with no decision of its own, its rows ended otherwise: what ended them.
    closed_ended_otherwise: list[str] = Field(default_factory=list)
    # Closed by being combined into another NCR: that one carries its decisions (N1).
    combined_into: Optional[str] = None

    # ---- Where it was found ----
    work_order_erp_id: Optional[str] = None
    step_name: Optional[str] = None
    part_type_name: Optional[str] = None
    # A failed batch cycle's NCR covers the load.
    batch_load: Optional[str] = None

    # ---- Non-conformance ----
    description: str = ""
    quality_reports: list[QualityReportRef] = Field(default_factory=list)

    # ---- Containment ----
    containment_action: str = ""
    containment_completed_by: Optional[str] = None
    containment_completed_at: Optional[datetime] = None
    # Who physically did it, when someone else; and a correction of the recorded wording —
    # who, when, why, and the first wording (round 3, 9; as the NCR page shows them).
    containment_performed_by: Optional[str] = None
    containment_corrected_by: Optional[str] = None
    containment_corrected_at: Optional[datetime] = None
    containment_correction_reason: str = ""
    containment_original_action: str = ""

    # ---- What it covers, and what was decided ----
    # Parts / lots covered (ncr.member_key) — not disposition rows: a part re-decided
    # during rework is one item (reports hunt round 4, 3).
    covers: int = 0
    decisions: list[DecisionRef] = Field(default_factory=list)

    # ---- Document metadata ----
    tenant_name: str


# ---------------------------------------------------------------------------
# DRF param serializer
# ---------------------------------------------------------------------------


def _resolve_ncr_id(value, tenant):
    """The NCR `value` names — an NCR's id, or a disposition's (printing from a
    disposition prints its NCR). None when neither is in the tenant."""
    from Tracker.models import NCR, QuarantineDisposition
    # tenant-safe: explicit tenant filter
    if NCR.unscoped.filter(id=value, tenant=tenant).exists():
        return value
    # tenant-safe: explicit tenant filter
    return (QuarantineDisposition.unscoped.filter(id=value, tenant=tenant)
            .exclude(ncr__isnull=True).values_list("ncr_id", flat=True).first())


class NcrParamsSerializer(serializers.Serializer):
    """
    Accepts {"id": <uuid>} — an NCR, or a disposition under one — and confirms it
    exists in the requesting user's tenant. Returns the NCR's id in validated_data;
    the adapter re-queries with an explicit tenant filter for defense-in-depth.
    """
    id = serializers.UUIDField()

    def validate_id(self, value):
        user = self.context.get("user") or (
            getattr(self.context.get("request"), "user", None)
        )
        if user is None:
            raise serializers.ValidationError("Authenticated user required.")

        tenant = getattr(user, "_current_tenant", None) or getattr(user, "tenant", None)
        if tenant is None:
            raise serializers.ValidationError("No tenant context on user.")

        ncr_id = _resolve_ncr_id(value, tenant)
        if ncr_id is None:
            raise serializers.ValidationError(f"NCR {value} not found.")
        return ncr_id


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _user_name(user) -> Optional[str]:
    """Render a User FK as 'Full Name' or fallback to email/username."""
    if user is None:
        return None
    full = user.get_full_name() if hasattr(user, "get_full_name") else ""
    return full.strip() or getattr(user, "email", None) or getattr(user, "username", None)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class NcrAdapter(ReportAdapter):
    """Renders an NCR, with every decision under it, as a PDF."""

    name = "ncr_report"
    title = "Non-Conformance Report"
    template_path = "ncr_report.typ"
    context_model_class = NcrContext
    param_serializer_class = NcrParamsSerializer

    def build_context(self, validated_params, user, tenant) -> NcrContext:
        from Tracker.models import NCR

        # tenant-safe: explicit tenant filter (defense-in-depth)
        ncr = (
            NCR.unscoped
            .filter(tenant=tenant)
            .select_related("step", "work_order", "raised_by", "containment_completed_by",
                            "batch_execution__step", "tenant")
            .get(id=validated_params["id"])
        )
        decisions = list(
            ncr.dispositions.filter(archived=False)
            .select_related("part__part_type", "material_lot", "assigned_to",
                            "decision_authorized_by", "scrap_verified_by", "resolution_completed_by",
                            "moot_under")
            .order_by("created_at")
        )
        # What each row is, read once (ncr.disposition_reading; reports hunt r1 round 3).
        from Tracker.services.qms.ncr import disposition_reading, member_key
        readings = {d.pk: disposition_reading(d) for d in decisions}
        # One block per part / lot, its dispositions oldest first (member_key, the
        # grouping the NCR page reads).
        order = {}
        for d in decisions:
            order.setdefault(member_key(d), len(order))
        decisions.sort(key=lambda d: order[member_key(d)])   # stable: created order within
        firsts, seen = set(), set()
        for d in decisions:
            if member_key(d) not in seen:
                seen.add(member_key(d))
                firsts.add(d.pk)
        reports = list(
            ncr.reports.filter(archived=False)
            .prefetch_related("defects__error_type", "personnel_links__user")
            .select_related("detected_by")
            .order_by("created_at")
        )
        batch = ncr.batch_execution
        batch_load = None
        if batch is not None:
            step = batch.step.name if batch.step_id else "Batch"
            batch_load = f"{step} load of {batch.parts.count()} parts"
        part_types = {d.part.part_type.name for d in decisions if d.part_id and d.part.part_type_id}

        def subject(d):
            if d.part_id:
                return d.part.ERP_id
            if d.material_lot_id:
                # In the lot's own stock unit, written normally (N2: "40.0000 pcs" with
                # "pcs" hard-coded whatever the lot was counted in).
                from Tracker.reports.adapters.base import quantity_text
                unit = (d.material_lot.unit_of_measure or "").strip()
                qty = (f" ({quantity_text(d.quantity)}{' ' + unit if unit else ''})"
                       if d.quantity is not None else "")
                return f"Lot {d.material_lot.lot_number}{qty}"
            return "—"

        return NcrContext(
            ncr_number=ncr.ncr_number,
            state=ncr.state,
            severity=ncr.severity,
            created_at=ncr.created_at,
            closed_at=ncr.closed_at,
            raised_by=_user_name(ncr.raised_by),
            combined_into=(ncr.combined_into.ncr_number if ncr.combined_into_id else None),
            # Only what its comment says: nothing decided on any row, and nothing else to
            # say — a row left undecided (open or closed) when the NCR closed on its own
            # counts; a part ended under another NCR (moot), a declined or pending request
            # or a rollback each says what happened, and takes it out (round 3, 1).
            closed_without_decision=(ncr.state == 'CLOSED'
                                     and all(r.undecided for r in readings.values())),
            # Closed with no decision of its own, though something closed its rows — a
            # declined request, a rollback, a part ended under another NCR: says which,
            # rather than "every decision carried out" (reports hunt round 4, 5).
            closed_ended_otherwise=(
                list(dict.fromkeys(r.label for r in readings.values() if r.ended_otherwise))
                if ncr.state == 'CLOSED' and readings
                and not any(r.is_own_decision for r in readings.values())
                and not all(r.undecided for r in readings.values()) else []),

            work_order_erp_id=ncr.work_order.ERP_id if ncr.work_order_id else None,
            step_name=ncr.step.name if ncr.step_id else None,
            part_type_name=part_types.pop() if len(part_types) == 1 else None,
            batch_load=batch_load,

            description=ncr.description,
            quality_reports=[
                QualityReportRef(
                    report_number=qr.report_number or f"QR-{qr.id}",
                    status=qr.status,
                    detected_by=_user_name(qr.primary_detector),
                    detected_at=qr.created_at,
                    description=qr.description or "",
                    superseded=qr.superseded_at is not None,
                    defects=[
                        DefectLine(error_name=d.error_type.error_name, count=d.count,
                                   location=d.location, severity=d.severity, notes=d.notes)
                        # Defects FOUND — a rework's corrections aren't findings
                        # (QualityReportDefect findings(); reports hunt r1 round 2, R5).
                        for d in qr.defects.findings().select_related("error_type")
                    ],
                )
                for qr in reports
            ],

            containment_action=ncr.containment_action,
            containment_completed_by=_user_name(ncr.containment_completed_by),
            containment_completed_at=ncr.containment_completed_at,
            containment_performed_by=_user_name(ncr.containment_performed_by),
            containment_corrected_by=_user_name(ncr.containment_corrected_by),
            containment_corrected_at=ncr.containment_corrected_at,
            containment_correction_reason=ncr.containment_correction_reason or "",
            containment_original_action=ncr.containment_original_action or "",

            decisions=[
                DecisionRef(
                    subject=subject(d),
                    part_status=d.part.part_status if d.part_id else None,
                    disposition_number=d.disposition_number,
                    disposition_type=d.disposition_type,   # the raw type; what it means is `reading`
                    current_state=d.current_state,
                    decision_authorized_by=_user_name(d.decision_authorized_by),
                    decision_authorized_at=d.decision_authorized_at,
                    rework_attempt_at_step=d.rework_attempt_at_step,
                    resolution_notes=d.resolution_notes,
                    assigned_to=_user_name(d.assigned_to),
                    requires_customer_approval=d.requires_customer_approval,
                    customer_approval_received=d.customer_approval_received,
                    customer_approval_reference=d.customer_approval_reference,
                    customer_approval_date=d.customer_approval_date,
                    scrap_verified=d.scrap_verified,
                    scrap_verification_method=d.scrap_verification_method,
                    scrap_verified_by=_user_name(d.scrap_verified_by),
                    scrap_verified_at=d.scrap_verified_at,
                    resolution_completed=d.resolution_completed,
                    resolution_completed_by=_user_name(d.resolution_completed_by),
                    resolution_completed_at=d.resolution_completed_at,
                    reading_kind=readings[d.pk].kind,
                    reading=readings[d.pk].label,
                    first_of_member=d.pk in firsts,
                )
                for d in decisions
            ],
            covers=len(order),

            tenant_name=ncr.tenant.name,
        )

    def get_filename(self, validated_params) -> str:
        return f"ncr_{validated_params.get('id', 'unknown')}.pdf"
