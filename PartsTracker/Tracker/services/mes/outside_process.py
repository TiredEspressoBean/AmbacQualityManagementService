"""
Outside-processing (subcontract) orchestration — Flow B.

An outside-process step (``Steps.is_outside_process``) is a node in the part
type's process where the parts leave the building for a vendor operation (heat
treat, plating, grinding). This service models the outbound + inbound legs:

  - ``send_parts_out``   — group the parts into an ``OutsideProcessShipment``,
                           stamp their ``StepExecution`` membership, and move the
                           parts to ``AT_OUTSIDE_PROCESS``.
  - ``receive_parts_back`` — stamp the return, move the parts to ``AWAITING_QA``,
                           and open a return inspection (a ``QualityReports``
                           keyed to the *shipment*, carried by a shipment-subject
                           ``StepExecution``). That report then runs the SAME DWI
                           receiving-inspection runtime as Flow A — the only
                           difference is the subject (shipment vs. lot), so the
                           acceptance math (``receiving_inspection.
                           evaluate_lot_acceptance``) and the sample-plan
                           calculator are reused verbatim (§13.4 subject-agnostic).
  - ``accept_return`` / ``reject_return`` — the divergent leg: unlike a lot's
                           inventory flip, accepting advances the parts past the
                           step and rejecting quarantines them (rework / scrap).

Domain errors raise ``ValueError`` (the viewset maps to HTTP 400).
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from Tracker.models import order_status_meaning
from Tracker.services.qms.acceptance_sampling import compute_sample_plan
from Tracker.services.qms.receiving_inspection import (
    evaluate_lot_acceptance,
    plan_snapshot,
    resolve_sampling_ruleset,
)

logger = logging.getLogger(__name__)


# ── Sample plan (return inspection) ──────────────────────────────────────────

def _plan_for(shipment):
    """Compute the acceptance sample plan for a returned shipment — lot size is
    the number of parts that came back."""
    rs = resolve_sampling_ruleset(shipment.step, shipment.supplier)
    return compute_sample_plan(
        lot_size=int(shipment.quantity or 0),
        aql=float(rs.aql) if rs and rs.aql is not None else 1.0,
        inspection_level=(rs.inspection_level if rs and rs.inspection_level else "II"),
        severity=(rs.severity if rs and rs.severity else "NORMAL"),
        strategy=(rs.strategy if rs and rs.strategy else "C0"),
    )


def sample_plan_for_shipment(shipment):
    """Resolve + compute the return-inspection sample plan (read-only; endpoint use)."""
    if shipment.step_id is None:
        raise ValueError("Shipment has no step.")
    return _plan_for(shipment)


# ── Shipper board: what's ready to dispatch ──────────────────────────────────

# A part is "ready to ship" only while it's actively AT the OSP step and hasn't
# gone out yet — it arrived from the upstream step (IN_PROGRESS) and needs the
# outside op. Every other status at an OSP step means it's NOT awaiting dispatch:
#   AT_OUTSIDE_PROCESS  → already out at the vendor
#   AWAITING_QA         → already came BACK; awaiting the *return* inspection
#                         (set by receive_parts_back) — the opposite of pre-send
#   READY_FOR_NEXT_STEP → accepted on return and staged for its batch to advance
#   QUARANTINED/REWORK  → needs disposition, not shipping
#   (terminals)         → done
_READY_TO_SHIP_STATUSES = {"IN_PROGRESS"}


def build_ready_to_ship_groups():
    """Parts staged at an outside-process step and not yet sent, grouped by step
    (the dispatch unit — the step carries the default vendor). Cross-work-order:
    a shipper batches a vendor's worth onto one pallet regardless of WO. Read-only.
    """
    from collections import defaultdict
    from Tracker.models import Parts, Steps

    osp_step_ids = list(  # tenant-safe: .objects auto-scopes (request context)
        Steps.objects.filter(is_outside_process=True).values_list("id", flat=True))
    if not osp_step_ids:
        return []

    by_step = defaultdict(list)
    # Not one whose open visit here already went out on a shipment: accepted back and
    # held for QA it's IN_PROGRESS again, but it has been; sending it again would take
    # its execution off the closed shipment.
    from django.db.models import Exists, OuterRef
    from Tracker.models import StepExecution
    been_out = StepExecution.objects.filter(  # tenant-safe: correlated to the scoped outer part
        archived=False, part=OuterRef("pk"), step=OuterRef("step"),
        status__in=["PENDING", "CLAIMED", "IN_PROGRESS"], outside_process_shipment__isnull=False)
    parts = (Parts.objects  # tenant-safe: .objects auto-scopes (request context)
             .filter(archived=False, step_id__in=osp_step_ids, part_status__in=_READY_TO_SHIP_STATUSES)
             .exclude(Exists(been_out))
             # Not ready while its work order can't take work: sending out is refused.
             .filter(work_order__workorder_status__in=order_status_meaning.WO_WORKING)
             .select_related("step", "step__outside_supplier", "work_order"))
    for p in parts:
        by_step[p.step_id].append(p)

    rows = []
    for step_id, plist in by_step.items():
        step = plist[0].step
        rows.append({
            "step_id": str(step_id),
            "step_name": step.name,
            "supplier_id": str(step.outside_supplier_id) if step.outside_supplier_id else None,
            "supplier_name": step.outside_supplier.name if step.outside_supplier_id else None,
            "ready_count": len(plist),
            "parts": [
                {"id": str(p.id), "erp_id": p.ERP_id,
                 "work_order": str(p.work_order_id) if p.work_order_id else None,
                 "status": p.part_status}
                for p in plist
            ],
        })
    rows.sort(key=lambda r: r["step_name"])
    return rows


# ── Outbound leg ─────────────────────────────────────────────────────────────

def _active_execution_for(part, step):
    """The part's current (active) StepExecution at the OSP step, creating one if
    the part is at the step but has no open execution row yet."""
    from Tracker.models import StepExecution

    ex = (StepExecution.objects
          .filter(archived=False, part=part, step=step,
                  status__in=["PENDING", "CLAIMED", "IN_PROGRESS"])
          .order_by("-entered_at").first())
    if ex is None:
        from Tracker.services.mes.parts import open_visit
        ex = open_visit(
            tenant=part.tenant, part=part, step=step, status="IN_PROGRESS",
        )
    return ex


def _refuse_unworkable(step, parts, user) -> None:
    """Sending a part out starts its outside-process step, so it meets the start's
    floor as any start does (user ruling 2026-11-11): a held, cancelled or completed
    work order, or a quarantined part, refuses it — honouring the step's gate rows.
    Raises `StartRefused` naming every part refused."""
    from Tracker.models import StepExecution
    from Tracker.services.mes.gates import Blocker, StartContext, StartRefused, floor_blockers
    # One refusal per reason, naming the parts it holds back (a held order's reason
    # repeated once per part said nothing more).
    by_reason: dict = {}
    for part in parts:
        ex = (StepExecution.objects  # tenant-safe: .objects auto-scopes
              .filter(archived=False, part=part, step=step,
                      status__in=["PENDING", "CLAIMED", "IN_PROGRESS"])
              .order_by("-entered_at").first())
        for b in floor_blockers(StartContext(part=part, step=step, work_order=part.work_order,
                                             operator=user, execution=ex)):
            by_reason.setdefault((b.code, b.message), []).append(part.ERP_id)
    if by_reason:
        raise StartRefused([
            Blocker(code, f"Can't send out {', '.join(names)}: "
                          f"{message.replace('before starting work', 'before sending parts out')}")
            for (code, message), names in by_reason.items()])


def send_parts_out(*, step, parts, supplier=None, reference="", user=None):
    """Send ``parts`` out to a subcontract vendor for the outside-process ``step``.

    Creates one ``OutsideProcessShipment``, links each part's active
    ``StepExecution`` to it, and moves the parts to ``AT_OUTSIDE_PROCESS``.
    ``supplier`` defaults to the step's ``outside_supplier``.
    """
    from Tracker.models import OutsideProcessShipment, PartsStatus

    if not getattr(step, "is_outside_process", False):
        raise ValueError(f"Step {step} is not an outside-process step.")
    parts = list(parts)
    if not parts:
        raise ValueError("No parts to send out.")

    supplier = supplier or step.outside_supplier
    if supplier is None:
        raise ValueError("No subcontract supplier given and the step has no default vendor.")

    # A special process (heat treat, plating) is only done by a vendor qualified for
    # it. Refused here rather than held on return as receiving does: once the parts
    # have gone, the unqualified work is already done to them.
    special_process = (step.outside_special_process or "").strip()
    if special_process:
        from Tracker.services.qms.supplier_qualification import is_supplier_qualified
        if not is_supplier_qualified(supplier=supplier, special_process=special_process):
            raise ValueError(
                f"{supplier.name} has no active qualification for {special_process}. "
                f"Qualify them for it, or send the parts to a vendor who is.")

    _refuse_unworkable(step, parts, user)

    work_order = next((p.work_order for p in parts if p.work_order_id), None)

    with transaction.atomic():
        shipment = OutsideProcessShipment.objects.create(
            tenant=step.tenant,
            supplier=supplier,
            step=step,
            work_order=work_order,
            reference=reference,
            shipped_by=user if (user and user.is_authenticated) else None,
            status="SENT",
        )
        for part in parts:
            ex = _active_execution_for(part, step)
            if ex.outside_process_shipment_id is not None:
                # It went out on that shipment and came back; reusing the visit moved it
                # off the closed shipment (S18).
                raise ValueError(
                    f"{part.ERP_id} has already been out and back for this step "
                    f"({ex.outside_process_shipment.shipment_number}).")
            ex.outside_process_shipment = shipment
            ex.save(update_fields=["outside_process_shipment", "updated_at"])
            part.part_status = PartsStatus.AT_OUTSIDE_PROCESS
            part.save(update_fields=["part_status"])

    return shipment


# ── Inbound leg + return inspection ──────────────────────────────────────────

def return_inspection_refusal(shipment) -> str | None:
    """Why `shipment`'s return can't be acted on — recorded, accepted, rejected or
    accepted unfinished — or None: only while it is back and under inspection
    (RETURNED). Read fresh, so a decision made meanwhile is seen. The one guard."""
    shipment.refresh_from_db(fields=["status"])
    if shipment.status != "RETURNED":
        return (f"{shipment.shipment_number or 'The shipment'} is "
                f"{shipment.get_status_display().lower()}; its return is not under inspection.")
    return None


def delete_refusal(shipment) -> str | None:
    """Why `shipment` can't be deleted, or None. Only a CLOSED shipment (its return
    decided) or one that never sent anything may go: while parts are at the vendor it's
    the only record of where they are, and while its return is under inspection the
    accept, reject and accept-unfinished act through it."""
    name = shipment.shipment_number or "this shipment"
    if shipment.status == "CLOSED" or not shipment.step_executions.exists():
        return None
    if shipment.status == "RETURNED":
        return (f"{name}'s return is under inspection; accept or reject it first — its "
                "parts are waiting on that decision.")
    return f"The parts on {name} are still at the vendor; receive them back first."


def _shipped_parts(shipment, expected):
    """The shipment's parts split into those still in the outside-process flow (status
    `expected`: AT_OUTSIDE_PROCESS on the way back, AWAITING_QA at the return inspection)
    and the rest — scrapped, quarantined or otherwise decided while at the vendor, which
    the return leaves as they are: a unit scrapped at the vendor stays scrapped, a held
    one stays held. Returns (parts, skipped notes)."""
    parts, skipped = [], []
    for ex in shipment.step_executions.select_related("part"):
        part = ex.part
        if part is None:
            continue
        if part.part_status == expected:
            parts.append((ex, part))
        else:
            skipped.append(f"{part.ERP_id}: {part.get_part_status_display()} — left as it is")
    return parts, skipped


def receive_parts_back(shipment, user=None):
    """Receive a subcontract shipment back and open its return inspection.

    Stamps the return, moves the shipped parts to ``AWAITING_QA``, and opens a
    ``QualityReports(osp_shipment=…, step=…)`` (carried by a shipment-subject
    ``StepExecution``) snapshotting the acceptance sample plan. Returns the report.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import PartsStatus, QualityReports, StepExecution

    if shipment.status == "RETURNED" and shipment.returned_at is not None:
        raise ValueError(f"Shipment {shipment.shipment_number} is already returned.")

    step = shipment.step
    sp = _plan_for(shipment)
    rs = resolve_sampling_ruleset(step, shipment.supplier) if sp.method else None
    variables_char = rs.variables_characteristic if rs else None

    with transaction.atomic():
        shipment.returned_at = timezone.now()
        shipment.status = "RETURNED"
        if user is not None and user.is_authenticated:
            shipment.returned_by = user
        shipment.save(update_fields=["returned_at", "status", "returned_by", "updated_at"])

        # Parts are back, pending the return inspection — those still out with the
        # vendor; one decided while there is left as it is, and reported.
        back, skipped = _shipped_parts(shipment, PartsStatus.AT_OUTSIDE_PROCESS)
        for _ex, part in back:
            part.part_status = PartsStatus.AWAITING_QA
            part.save(update_fields=["part_status"])
        if skipped:
            logger.warning("OSP return %s: not returned to inspection: %s",
                           shipment.pk, "; ".join(skipped))

        # Shipment-subject execution: the DWI carrier for the batch return inspection.
        from Tracker.services.mes.parts import open_visit
        open_visit(
            tenant=shipment.tenant,
            step=step,
            subject_content_type=ContentType.objects.get_for_model(shipment.__class__),
            subject_id=shipment.id,
            status="IN_PROGRESS",
            # Nobody holds it yet: whoever received the shipment back isn't its inspector.
            assigned_to=None,
        )
        # Unattributed, like a receiving inspection routed at receipt: the first person
        # to record on it or accept / reject it is its inspector and detector
        # (quality_report.claim_inspection).
        report = QualityReports.objects.create(
            tenant=shipment.tenant,
            osp_shipment=shipment,
            step=step,
            status="PENDING",
            sampling_method="receiving_aql",
            sample_size=sp.sample_size,
            accept_number=sp.accept_number,
            reject_number=sp.reject_number,
            acceptability_constant_k=sp.k,
            variables_characteristic=variables_char,
            sampling_plan=plan_snapshot(step, shipment.supplier, sp,
                                        lot_size=int(shipment.quantity or 0)),
        )

    report.not_returned = skipped   # the caller may say which were left as they were
    return report


def evaluate_return_acceptance(report):
    """Set report.status from the sampled defectives vs snapshot Ac/Re — the same
    subject-agnostic AQL verdict used for incoming lots."""
    if report.osp_shipment_id is None:
        raise ValueError("Report is not an outside-process return inspection.")
    return evaluate_lot_acceptance(report)


def _return_execution(shipment):
    """The open shipment-subject StepExecution carrying the return inspection, if any."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import StepExecution
    ct = ContentType.objects.get_for_model(shipment.__class__)
    return (StepExecution.objects
            .filter(archived=False, subject_content_type=ct, subject_id=shipment.id,
                    status__in=["PENDING", "CLAIMED", "IN_PROGRESS"])
            .order_by("-entered_at").first())


def _finalize_return_execution(shipment, user):
    ex = _return_execution(shipment)
    if ex is not None:
        ex.status = "COMPLETED"
        ex.exited_at = timezone.now()
        # Completed by who inspected the return (the traveler prints it as "inspected
        # by") — its holder, else the report's inspector — not who pressed Accept/Reject.
        report = shipment.quality_reports.all().live().order_by("-created_at").first()
        who = ex.assigned_to or (report.primary_detector if report else None)
        if who is None and user is not None and user.is_authenticated:
            who = user
        if who is not None:
            ex.completed_by = who
        ex.save(update_fields=["status", "exited_at", "completed_by", "updated_at"])


def accept_return(report, user=None, *, incomplete_approved=False):
    """Accept a return inspection: advance the shipped parts past the OSP step and
    finalize the batch inspection execution.

    A sample not finished is refused, as a purchased lot's is (ruling 2026-11-10, N14;
    for OSP 2026-12-17): it goes the accept-incomplete approval route
    (receiving_inspection.request_accept_incomplete), and when that is approved this
    runs with ``incomplete_approved`` and the report keeps no verdict — never PASS.

    Each part goes through the advancement engine like any other completion, so its
    route, batch completion and gates all apply; a part with no open execution can't
    be advanced by anything, so the engine, not this, closes it. READY_FOR_NEXT_STEP
    stays what the batch path means by it (staged for the cohort), set by the engine.

    A part the engine refuses (a gate on the OSP step itself) is left IN_PROGRESS with
    its execution open, so the step's normal Complete step can finish it. Returns the
    report; the refusals are logged.
    """
    from django.core.exceptions import ValidationError as DjangoValidationError
    from Tracker.models import PartsStatus
    from Tracker.services.mes.parts import advance_part_step

    shipment = report.osp_shipment
    if shipment is None:
        raise ValueError("Report is not an outside-process return inspection.")
    refusal = return_inspection_refusal(shipment)
    if refusal:
        raise ValueError(refusal)

    # The plan's verdict on what was recorded, then: a return that failed its plan is
    # rejected, not accepted — accepting would advance the parts past a FAIL with its
    # NCR open. Its disposition can still decide use-as-is.
    evaluate_return_acceptance(report)
    if report.status == "FAIL":
        raise ValueError(
            f"{report.report_number or 'This return inspection'} failed its sampling plan; "
            "reject the return. Its disposition can still decide to use the parts as they are.")

    if report.status == "PENDING" and not incomplete_approved:
        raise ValueError(
            f"{report.report_number or 'This return inspection'}'s sample isn't complete. "
            "Finish it, or give the reason to accept it as it stands — that needs approving.")

    held = []
    from Tracker.services.qms.quality_report import claim_inspection
    from Tracker.services.qms.receiving_inspection import _cancel_accept_incomplete_requests
    with transaction.atomic():
        claim_inspection(report, user)
        _finalize_return_execution(shipment, user)
        if not incomplete_approved:
            _cancel_accept_incomplete_requests(report)
        # Only the parts at the return inspection; one decided meanwhile is left as it is.
        back, skipped = _shipped_parts(shipment, PartsStatus.AWAITING_QA)
        held.extend(skipped)
        for ex, part in back:
            if ex.exited_at is not None:
                continue
            from Tracker.services.mes.parts import is_held_by_hand, on_hold_refusal
            if is_held_by_hand(part):
                # Accepting the return doesn't clear a person's hold; it waits at the
                # step for Release (ruling 2026-11-30).
                held.append(f"{part.ERP_id}: {on_hold_refusal(part)}")
                continue
            # Back from the vendor and accepted: at work on the step again, which is
            # what the engine advances from.
            part.part_status = PartsStatus.IN_PROGRESS
            part.save(update_fields=["part_status"])
            try:
                with transaction.atomic():
                    advance_part_step(part, operator=user)
            except (ValueError, DjangoValidationError) as e:
                held.append(f"{part.ERP_id}: {e}")
        shipment.status = "CLOSED"
        shipment.save(update_fields=["status", "updated_at"])

    if held:
        logger.warning("OSP return %s accepted; parts held at the step: %s",
                       shipment.pk, "; ".join(held))
    return report


def reject_return(report, user=None):
    """Reject a return inspection: quarantine the shipped parts for disposition
    (rework / scrap) and finalize the batch inspection execution."""
    from Tracker.models import PartsStatus

    shipment = report.osp_shipment
    if shipment is None:
        raise ValueError("Report is not an outside-process return inspection.")
    refusal = return_inspection_refusal(shipment)
    if refusal:
        raise ValueError(refusal)

    from Tracker.services.qms.quality_report import claim_inspection
    from Tracker.services.qms.receiving_inspection import _cancel_accept_incomplete_requests
    with transaction.atomic():
        claim_inspection(report, user)
        # Decided another way: a request to accept it unfinished has nothing left to
        # decide (as receiving_inspection.reject does).
        _cancel_accept_incomplete_requests(report)
        # Only the parts at the return inspection: a unit scrapped or held while away
        # stays as it is.
        back, skipped = _shipped_parts(shipment, PartsStatus.AWAITING_QA)
        from Tracker.services.mes.part_status import quarantine
        for _ex, part in back:
            quarantine(part)
        if skipped:
            logger.warning("OSP return %s rejected; left as they were: %s",
                           shipment.pk, "; ".join(skipped))
        _finalize_return_execution(shipment, user)
        # The reject is the inspector's explicit FAIL, and the worst verdict wins
        # (resolve_report_status): set whatever the status, since the DWI rollup may
        # already have PASSed it on flush.
        if report.explicit_status != "FAIL":
            report.explicit_status = "FAIL"
            report.save(update_fields=["explicit_status"])
        report.refresh_from_db(fields=["status"])
        if report.status != "FAIL":
            report.status = "FAIL"
            report.save(update_fields=["status"])
        shipment.status = "CLOSED"
        shipment.save(update_fields=["status", "updated_at"])

    return report
