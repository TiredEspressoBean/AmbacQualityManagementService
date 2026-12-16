"""
QuarantineDisposition aggregate services.

Holds the disposition aggregate's business logic: applying a disposition's
decision to its part's status (`apply_disposition_to_part`) and the top-level
close flow (`complete_disposition_resolution`). `QuarantineDisposition.save()`
delegates the part cascade here rather than carrying it inline.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from Tracker.services.core.clock import tenant_today
from Tracker.models import part_status_meaning as status_meaning

from Tracker.models import QuarantineDisposition

logger = logging.getLogger(__name__)


def open_disposition_for_failed_report(report) -> QuarantineDisposition:
    """The decision a failed in-process report needs, under its NCR (report.ncr, set by
    ncr.ncr_for_failed_report first): the one still undecided for this part at this step
    on this visit, or a new one.

    One finding is one decision. A step can file several reports for a single finding — a
    visual with a defect and a measurement that's out — and each opened its own
    disposition, so QA owed two decisions and had to close both before the part could
    move (walk 2026-10-20). A later visit, or another step, needs its own decision. Auto-
    opened dispositions are unassigned: the QA queue takes them (user decision 2026-10-20).
    """
    from Tracker.models import StepExecution
    from Tracker.services.qms.ncr import ncr_for_failed_report, refresh_description

    ncr, _ = ncr_for_failed_report(report)
    part, step = report.part, report.step
    if part is not None and step is not None:
        visit = (StepExecution.objects  # tenant-safe: scoped by the part FK
                 .filter(archived=False, part=part, step=step)
                 .order_by('-entered_at').first())
        if visit is not None:
            # Only one still to be decided: a decided one (IN_PROGRESS, a type chosen)
            # already settled its finding, and a new failure joined to it never got a
            # decision — the part stayed quarantined (round-3 #7).
            from django.db.models import Q
            same_finding = (QuarantineDisposition.objects  # tenant-safe: scoped by the part FK
                            .filter(archived=False, part=part, step=step, ncr=ncr,
                                    current_state='OPEN',
                                    created_at__gte=visit.entered_at)
                            .filter(Q(disposition_type='') | Q(disposition_type__isnull=True))
                            .order_by('created_at').first())
            if same_finding is not None:
                same_finding.quality_reports.add(report)
                refresh_description(ncr)
                return same_finding

    existing_rework_count = 0
    if part is not None and step is not None:
        existing_rework_count = QuarantineDisposition.objects.filter(  # tenant-safe: part FK
            part=part, step=step, disposition_type='REWORK').count()
    from Tracker.services.qms.quality_report import _NOT_QUARANTINED_ON_FAIL
    disposition = QuarantineDisposition.objects.create(
        assigned_to=None,
        ncr=ncr,
        part=part,
        step=step,
        rework_attempt_at_step=existing_rework_count + 1,
        # A part already gone (shipped, completed) isn't held: its decision is a record.
        held=part is None or part.part_status not in _NOT_QUARANTINED_ON_FAIL,
    )
    disposition.quality_reports.add(report)
    return disposition


def record_operator_rework(part, user, reason: str):
    """An operator sends a part to rework directly (WO control, not from a disposition):
    say why, and it becomes a nonconformance QA sees (user decision 2026-10-21).

    Writes a FAIL report carrying the reason — who, when, at which step — and puts it on
    a disposition: the one already open on the part if QA got there first (their record
    stands; the operator's report joins it), else a new UNASSIGNED one of type Rework
    for the QA queue, under the part's open NCR or a new one. The part is not held: it
    goes straight to rework (the caller splits it). Nothing here stops QA deciding the
    disposition differently, taking it, or raising their own report. Returns the
    disposition.
    """
    from Tracker.models import QualityReports
    from Tracker.services.qms.ncr import open_ncr_for_part, raise_ncr

    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Say why the part is going to rework.")
    where = part.step.name if part.step_id else 'its step'
    with transaction.atomic():
        existing = (QuarantineDisposition.objects  # tenant-safe: scoped by the part FK
                    .filter(part=part, archived=False, current_state__in=["OPEN", "IN_PROGRESS"])
                    .order_by("created_at").first())
        ncr = (existing.ncr if existing is not None and existing.ncr_id else None) or open_ncr_for_part(part)
        if ncr is None:
            ncr = raise_ncr(tenant=part.tenant, description=f"Sent to rework at {where}: {reason}",
                            step=part.step, work_order=part.work_order, raised_by=user)
        # PENDING first, linked, then FAIL: the post_save disposition signal sees it
        # already on its NCR and a disposition, and opens no second one. A plain save,
        # not on_report_resolved — the part isn't quarantined; it's going to rework now.
        report = QualityReports.objects.create(
            tenant=part.tenant, part=part, step=part.step, status="PENDING", ncr=ncr,
            description=f"Sent to rework: {reason}", detected_by=user)
        from Tracker.services.qms.quality_report import sync_personnel
        sync_personnel(report)
        if existing is not None:
            existing.quality_reports.add(report)
            disposition = existing
        else:
            # The operator's own rework call is the decision (10/21), so the record
            # carries them as who authorized it, as decide_disposition does (ISO 9001
            # 8.7.2) — user decision 2026-11-04. Joining an open disposition above
            # leaves that one's decision to QA.
            disposition = QuarantineDisposition.objects.create(
                tenant=part.tenant, assigned_to=None, part=part, step=part.step, ncr=ncr,
                resolution_notes=f"Sent to rework at {where}: {reason}",
                disposition_type="REWORK",
                decision_authorized_by=user if getattr(user, "is_authenticated", False) else None,
                decision_authorized_at=timezone.now() if getattr(user, "is_authenticated", False) else None)
            disposition.quality_reports.add(report)
        report.status = "FAIL"
        report.save(update_fields=["status"])
    return disposition


# Decisions that let a part carry on as it is.
RELEASE_TYPES = ('USE_AS_IS', 'NOT_NONCONFORMANCE')


def undecided_elsewhere(part, *, exclude=None) -> bool:
    """Another open disposition on `part` still has no decision: it keeps the part held.
    The one rule for a decision that would put the part back to work — applying it to
    the part's status, and routing it out of MRB (quality round 3, 8)."""
    qs = (QuarantineDisposition.objects  # tenant-safe: part FK
          .filter(part_id=part.pk, archived=False, current_state__in=['OPEN', 'IN_PROGRESS'])
          .filter(Q(disposition_type__isnull=True) | Q(disposition_type='')))
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    return qs.exists()


def decided_escalation(part, *, exclude=None):
    """The latest escalation (a part sent to MRB) on `part` decided to leave MRB —
    rework, repair or use as is — or None."""
    qs = (QuarantineDisposition.objects  # tenant-safe: part FK
          .filter(part_id=part.pk, archived=False, escalated_from_step__isnull=False,
                  disposition_type__in=('REWORK', 'REPAIR', 'USE_AS_IS')))
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    return qs.order_by('-created_at').first()


def pending_rework_decision(part, *, exclude=None):
    """A rework or repair decided on `part` and not yet done, other than `exclude` — or
    None. Not yet done: its disposition is open and the part hasn't moved since it was
    decided (one already carried round its rework loop and waiting on re-inspection
    has). Rework blocks release (user ruling 2026-12-09): the one rule for the part's
    status and for its routing."""
    from Tracker.models import StepTransitionLog
    qs = (QuarantineDisposition.objects  # tenant-safe: part FK
          .filter(part_id=part.pk, archived=False, disposition_type__in=('REWORK', 'REPAIR'))
          .exclude(current_state='CLOSED'))
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    for d in qs.order_by('created_at'):
        since = d.decision_authorized_at or d.updated_at
        if not StepTransitionLog.objects.filter(  # tenant-safe: part FK
                part_id=part.pk, timestamp__gt=since).exists():
            return d
    return None


def apply_disposition_to_part(disposition: QuarantineDisposition, *, user=None) -> None:
    """Apply a disposition's decision to its part's status.

    Maps `disposition_type` to a part status and, for REWORK/REPAIR, bumps the
    rework counter. Idempotent: if the part is already at the mapped status it is
    a no-op, so it never double-applies or double-increments.

    Intended to fire when the `disposition_type` is *set or changed* (the
    OPEN->IN_PROGRESS decision), NOT on close — `QuarantineDisposition.save()`
    only calls this on a type change, so a later close can't re-apply/re-increment.

    `user` is accepted for symmetry with non-request callers; in the request path
    auditlog attributes the `part.save()` to `request.user` via middleware.
    """
    from Tracker.models import PartsStatus, Parts

    if disposition.part_id is None or not disposition.disposition_type:
        return

    # Only act once the decision is being implemented (or closed).
    if disposition.current_state not in ('IN_PROGRESS', 'CLOSED'):
        return

    # Keys MUST match the uppercase DISPOSITION_TYPES values.
    status_mapping = {
        'REWORK': PartsStatus.REWORK_NEEDED,
        'REPAIR': PartsStatus.REWORK_NEEDED,  # AS9100: may not fully conform
        'SCRAP': PartsStatus.SCRAPPED,
        # Accepted as it is: back at work on its step. Not READY_FOR_NEXT_STEP —
        # that is the batch-staging status (advance_part_step sets it while a unit
        # waits for its batch), so a use-as-is part read as batch-staged on every
        # queue and dispatch list until someone completed the step. The disposition
        # is a decision, not routing; the operator completes the step as usual.
        'USE_AS_IS': PartsStatus.IN_PROGRESS,
        'RETURN_TO_SUPPLIER': PartsStatus.CANCELLED,
        # A withdrawn finding: the part was never nonconforming and carries on.
        'NOT_NONCONFORMANCE': PartsStatus.IN_PROGRESS,
    }

    # QMS design intent: a disposition is a *documented decision*, not a
    # routing action. Loop-back decisions (REWORK / REPAIR) only translate
    # into a part-status change while the part is still held awaiting a
    # decision — QUARANTINED, or the initial PENDING before it entered
    # production. Once the part has moved past that point (IN_PROGRESS at
    # a step, AWAITING_QA at visit N, REWORK_IN_PROGRESS, terminal, etc.)
    # the disposition is a paper record of what was authorized; the
    # operator has already routed the part, and cascading REWORK_NEEDED
    # would drag it backwards.
    #
    # Terminal decisions (SCRAP / USE_AS_IS / RETURN_TO_SUPPLIER) keep the
    # cascade at any state — closing an NCR with SCRAP IS the terminal
    # decision, and the terminal-precedence guard below still protects
    # against downgrades.
    LOOPBACK_TYPES = ('REWORK', 'REPAIR')
    ROUTABLE_STATUSES = (PartsStatus.QUARANTINED, PartsStatus.PENDING)
    new_status = status_mapping.get(disposition.disposition_type)
    if not new_status:
        return  # unknown type

    # Terminal-dominant precedence (2a): a less-severe disposition must not pull a
    # part out of — or downgrade — a terminal status. SCRAP dominates everything;
    # a REWORK/REPAIR/USE_AS_IS decision can't reactivate a SCRAPPED/CANCELLED part.
    # (Reversing a terminal status is the deliberate, permission-gated bulk path
    # from 0d, never an incidental side-effect of another disposition.)
    # Read off the status table (part_status_meaning): scrapped, then cancelled, then any
    # other status at which the unit's work has ended.
    def terminal_rank_of(status):
        if status == PartsStatus.SCRAPPED:
            return 3
        if status == PartsStatus.CANCELLED:
            return 2
        return 1 if status in status_meaning.ENDED else 0

    # Lock the part so the read-check-write below is atomic. Dispositions are
    # per-QR (several can target one part), and the advancement engine writes
    # part_status too; without the lock two concurrent appliers each read a
    # stale status and the precedence guard can be defeated — e.g. a REWORK
    # decision reviving a part another disposition just SCRAPPED, or the rework
    # counter double-incrementing. The second applier blocks here, then re-reads
    # the committed status and the guard holds.
    with transaction.atomic():
        part = Parts.objects.select_for_update().get(pk=disposition.part_id)
        if part.part_status == new_status:
            return  # idempotent no-op
        if part.part_status in status_meaning.AT_THE_CUSTOMER:
            # Gone to the customer (shipped, or a return sent back unrepaired): nothing
            # here can scrap or cancel it, and a
            # disposition on it is a record (decide_disposition refuses the decision;
            # this is the backstop for the model-save cascade).
            return
        if part.part_status == PartsStatus.INSTALLED and new_status in status_meaning.DISCARDED:
            # A fitted component scrapped or sent back follows the 12/15 scrap ruling, the
            # one removal: out of its unit on the as-built record if the unit is still
            # here (refused, pointing to an RMA, if it has gone), and only then ended. It
            # was ended behind the as-built, still listed as fitted (shop-floor round 3, b).
            from Tracker.models import AssemblyUsage
            from Tracker.services.mes.assembly_usage import remove_assembly_usage
            usage = AssemblyUsage.objects.installed().filter(component=part).first()  # tenant-safe: .objects auto-scopes
            if usage is not None:
                remove_assembly_usage(usage, user, reason=f"disposition {disposition.disposition_number}")
            part.refresh_from_db()
        if terminal_rank_of(part.part_status) > terminal_rank_of(new_status):
            return  # current terminal status outranks this decision — don't regress it
        # A decision that puts the part back to work (use as is, rework) releases it
        # only when nothing else on it is still undecided: another open nonconformance
        # keeps it held (walk 2026-10-20 — a use-as-is on one disposition put the part
        # back in production while its twin was OPEN). The last decision releases it.
        # Terminal decisions (scrap, return) don't wait.
        if disposition.disposition_type in ('USE_AS_IS', 'REWORK', 'REPAIR', 'NOT_NONCONFORMANCE'):
            if undecided_elsewhere(part, exclude=disposition):
                return
        # The combined outcome, decided once every decision is in. Rework blocks release
        # (user ruling 2026-12-09, P4): a rework decided on one disposition while its
        # twin was undecided waited — then a use as is on the twin released the part
        # with the rework never done. Letting it carry on otherwise gives back the
        # status it had before quarantine (A): a stocked unit goes back to stock.
        if disposition.disposition_type in RELEASE_TYPES:
            if pending_rework_decision(part, exclude=disposition) is not None:
                new_status = PartsStatus.REWORK_NEEDED
            elif part.part_status == PartsStatus.QUARANTINED:
                from Tracker.services.mes.part_status import released_status
                new_status = released_status(part)
            if part.part_status == new_status:
                return
        # Loop-back-only guard: REWORK/REPAIR only routes parts that are still
        # held awaiting a decision. If the part has already moved on
        # (AWAITING_QA, IN_PROGRESS, REWORK_IN_PROGRESS, READY, etc.), the
        # disposition is a paper record — someone has already routed the part.
        # Still waiting on this decision: held (quarantined / pending), or still at the
        # step that raised it — a nonconformance holds the part there until it is
        # decided (services/qms/nonconformance.py), whatever its status reads.
        still_there = disposition.step_id is not None and part.step_id == disposition.step_id
        if (disposition.disposition_type in LOOPBACK_TYPES
                and part.part_status not in ROUTABLE_STATUSES and not still_there):
            return

        # A core's part takes its status from the core's reman stage
        # (Documents/CORE_AS_PART_DESIGN.md), so scrapping one is a stage change:
        # written straight to the part, the core would still read as in teardown or
        # rebuild and the next stage write would revive the part.
        if new_status == PartsStatus.SCRAPPED:
            from Tracker.services.reman.core_part import scrap_if_core

            if scrap_if_core(part, reason=f"disposition {disposition.disposition_number}",
                             disposition=disposition, user=user):
                return  # scrap_core ends the open visit too

        # Scrap and return take the unit out of the work: the one way every path does it
        # (its visit ends, its lot is offered the move, its order completes if it was the
        # last), as the decision that ends it — so its own openness isn't a refusal.
        from Tracker.services.mes.part_status import UNIT_ENDS, end_unit
        if new_status in UNIT_ENDS:
            end_unit(part, new_status, user=user, by_disposition=disposition, record=False)
            return
        part.part_status = new_status
        if new_status == PartsStatus.REWORK_NEEDED:
            part.total_rework_count += 1
        part.save(update_fields=['part_status', 'total_rework_count'])
        # A customer return follows its unit — a scrap re-decided as rework opens it
        # again (services/qms/customer_return.follow).
        from Tracker.services.qms.customer_return import follow
        follow(part)


# USE_AS_IS and REPAIR accept known-nonconforming product, so the standard treats
# them as the highest-authority decisions — requiring recorded customer / design
# approval (a concession or deviation) before the disposition is authorized.
_APPROVAL_REQUIRED_TYPES = {'USE_AS_IS', 'REPAIR'}

# Decisions that act on a unit we hold — refused once it has shipped.
_OFF_SITE_REFUSED_TYPES = {'SCRAP', 'RETURN_TO_SUPPLIER'}


# All or nothing: a decision whose consequences fail (a NOT_NONCONFORMANCE close that
# can't close) must not stay half-applied — decided, part released, record still open.
@transaction.atomic
def _record_core_destruction(disposition, destruction, user) -> None:
    """Before a SCRAP decision's cascade scraps a core on a destroy order: its
    destruction record, so the scrap the cascade makes meets the one rule
    (reman.core.record_destruction). Not a core, or no destruction required: nothing."""
    from Tracker.models import Parts
    from Tracker.services.reman.core import must_destroy, record_destruction
    from Tracker.services.reman.core_steps import core_of
    core = core_of(Parts.objects.get(pk=disposition.part_id))  # tenant-safe: by the disposition's FK
    if core is not None and core.status != 'SCRAPPED' and must_destroy(core):
        record_destruction(core, destruction, user)


# Atomic: a refusal after the destruction record was written (or the cascade's own)
# leaves nothing behind, and decide_ncr's per-part refusals each roll back alone.
@transaction.atomic
def decide_disposition(
    disposition: QuarantineDisposition,
    *,
    disposition_type: str,
    authorized_by,
    notes: str = '',
    customer_approval: dict | None = None,
    destruction: dict | None = None,
    _correcting: bool = False,
) -> QuarantineDisposition:
    """Authorize and record a disposition decision (its ``disposition_type``).

    ``_correcting``: correct_lot_decision's call, the one way a lot's carried-out
    decision changes.

    ``destruction`` ({method, on, witness}): scrapping a core whose order requires units
    not returned to be destroyed records how it was destroyed — every scrap of such a
    unit does, the disposition's too (user ruling 2026-12-15; reman.core.record_destruction).

    Choosing rework / repair / scrap / use-as-is / return-to-supplier is the
    authorized act under AS9100 & ISO 9001 8.7 and 21 CFR 820.90: the record must
    carry who authorized it, captured here as ``decision_authorized_by`` /
    ``_at``. Setting the type drives the existing cascade in
    ``QuarantineDisposition.save()`` — OPEN -> IN_PROGRESS and the part-status
    update via ``apply_disposition_to_part``.

    ``authorized_by`` is whoever the viewset resolved as the authority: the
    caller when they hold ``approve_disposition``, or an inline co-signer.

    Raises:
        ValueError: unknown type; a decision on a closed record; or a
            USE_AS_IS / REPAIR decision without a customer/design-approval
            reference (these accept nonconforming product and need a concession).
    """
    valid = dict(QuarantineDisposition.DISPOSITION_TYPES)
    if disposition_type not in valid:
        raise ValueError(f"Unknown disposition type: {disposition_type!r}.")

    if disposition.current_state == 'CLOSED':
        raise ValueError("This disposition is closed; its decision can no longer be changed.")

    # A lot's decision is final once carried out (user ruling 2026-12-15): a re-decide
    # silently skipped its new effect on a lot already scrapped or accepted. A wrong entry
    # is corrected by a QA manager (correct_lot_decision), on an untouched lot.
    if (not _correcting and disposition.material_lot_id and disposition.is_decided
            and disposition_type != disposition.disposition_type):
        raise ValueError(
            f"This decision has been carried out on lot {disposition.material_lot.lot_number}. "
            "To change it, hold what's left and raise a new disposition; a wrong entry can be "
            "corrected by a QA manager.")

    # Rework and repair act on a part, which a bought lot isn't: the decision was
    # recorded and the lot sat REJECTED with nothing to do. Its outcomes are back to the
    # supplier, scrap, or use as-is on a concession.
    if disposition.material_lot_id and disposition_type in ('REWORK', 'REPAIR'):
        raise ValueError(
            "A material lot can't be reworked or repaired here — return it to the supplier "
            "(who can sort or rework it), scrap it, or use it as-is on a concession.")

    # Returning a unit to the customer unrepaired is a decision on a customer's return
    # only (user ruling 2026-11-30): the unit has to be the one they sent back.
    if disposition_type == 'RETURN_TO_CUSTOMER':
        from Tracker.models import CustomerReturn
        if not (disposition.part_id and CustomerReturn.objects.filter(  # tenant-safe: keyed to an in-tenant part
                returned_part_id=disposition.part_id).exists()):
            raise ValueError("Return to customer unrepaired is a decision on a customer's "
                             "returned unit only.")

    # A shipped unit is at the customer: we can't scrap it or send it back to a
    # supplier, and writing either would make the record say it never left.
    if disposition_type in _OFF_SITE_REFUSED_TYPES and disposition.part_id:
        from Tracker.models import Parts
        # Read fresh: the cached `disposition.part` can predate the shipment.
        part = Parts.objects.select_related('customer_shipment__customer').get(  # tenant-safe: by the disposition's FK
            pk=disposition.part_id)
        if part.part_status in status_meaning.AT_THE_CUSTOMER:
            shipment = part.customer_shipment
            where = f" on {shipment.shipment_number} to {shipment.customer.name}" if shipment else ""
            raise ValueError(
                f"{part.ERP_id} has already shipped{where}. It isn't here to "
                f"{'scrap' if disposition_type == 'SCRAP' else 'return to a supplier'} "
                "— handle it as a customer return.")

    # Changing a Scrap decision while the disposition is open un-scraps the part, with
    # a reason; both decisions stay on the record (user decision 2026-10-22). It used to
    # half-apply: the part moved to Rework but stayed SCRAPPED.
    # Return to Supplier is undone the same way: it leaves the part CANCELLED, which
    # outranks every other decision's status, so re-deciding it used to leave the part
    # cancelled (hunt 2026-11-05).
    if disposition_type == 'SCRAP' and disposition.part_id:
        _record_core_destruction(disposition, destruction, authorized_by)

    unscrap = reopen_order = None
    from Tracker.models import PartsStatus
    # type: (status it left the part in, label, verb, past, a core in that state)
    _terminal = {'SCRAP': (PartsStatus.SCRAPPED, 'Scrap', 'un-scraps', 'un-scrapped', 'scrapped'),
                 'RETURN_TO_SUPPLIER': (PartsStatus.CANCELLED, 'Return to Supplier',
                                        'reinstates', 'reinstated', 'returned')}
    was = _terminal.get(disposition.disposition_type)
    if was and disposition_type != disposition.disposition_type and disposition.part_id:
        from Tracker.models import Parts
        status, label, verb, done, core_state = was
        part = Parts.objects.get(pk=disposition.part_id)  # tenant-safe: by the disposition's FK
        if part.part_status == status:
            if not (notes or '').strip():
                raise ValueError(f"Changing a {label} decision {verb} the part: say why.")
            from Tracker.services.reman.core_steps import core_of
            if core_of(part) is not None:
                # A core's end is undone on the core itself (services/reman/core.reopen_core),
                # which puts it back at its earlier stage — not by re-deciding.
                raise ValueError(
                    "This unit is a core: changing the disposition won't bring it back. "
                    "Use Reopen core… on its core page (QA Manager).")
            # The order its ending closed comes back with it (quality round 3, 1): left
            # closed, the revived unit had nothing to pick it up. Closed for another
            # reason, it is refused here, before anything is written.
            from Tracker.services.mes.parts import order_its_ending_closed
            reopen_order = order_its_ending_closed(part)
            unscrap = part
            who = (authorized_by.get_full_name() or authorized_by.get_username()) if authorized_by else 'someone'
            notes = (f"Decision changed from {label} to {valid[disposition_type]} by {who}; "
                     f"the part was {done}. Reason: {notes.strip()}")

    if disposition_type == 'NOT_NONCONFORMANCE':
        # Only for a finding that was withdrawn: its capture voided, its report
        # superseded. And not by whoever recorded or voided it — the inspector
        # doesn't clear their own NCR (user decision 2026-10-22).
        reports = list(disposition.quality_reports.all())
        if not reports or any(r.superseded_at is None for r in reports):
            raise ValueError(
                "The finding still stands: its inspection report hasn't been superseded. "
                "If the result was wrong, void the capture first; the re-capture records "
                "a new report.")
        # Who recorded it: the column and every detector / inspector role (a signed
        # detection, a receiving inspector), not only the first.
        from Tracker.models.qms import PersonnelRole
        recorders = (PersonnelRole.DETECTED_BY, PersonnelRole.INSPECTOR)
        involved = ({r.superseded_by_id for r in reports}
                    | {r.detected_by_id for r in reports}
                    | {l.user_id for r in reports for l in r.personnel_links.all() if l.role in recorders}) - {None}
        if authorized_by is not None and authorized_by.pk in involved:
            raise ValueError(
                "You recorded or voided this finding, so someone else must close it as "
                "not a nonconformance.")
        # Re-inspect first, then close (user decision 2026-10-22): the good result is on
        # record before the finding is written off.
        # The report that stands now, down the whole chain: a re-capture voided in turn
        # (or replaced by a FAIL) isn't a PASS on record.
        from Tracker.services.qms.report_supersede import standing_report
        if any(getattr(standing_report(r), 'status', None) != 'PASS' for r in reports):
            raise ValueError(
                "Re-inspect first: the voided result hasn't been captured again with a PASS. "
                "Close this once the re-inspection is on record.")
        reasons = "; ".join(sorted({r.superseded_reason.strip().rstrip(".!?")
                                    for r in reports if r.superseded_reason}))
        notes = f"Not a nonconformance — the result was voided: {reasons}." + (
            f" {notes.strip()}" if (notes or '').strip() else "")

    if disposition_type in _APPROVAL_REQUIRED_TYPES:
        reference = str((customer_approval or {}).get('reference') or '').strip()
        if not reference:
            raise ValueError(
                f"A '{valid[disposition_type]}' decision accepts nonconforming product and "
                "requires recorded customer/design approval — provide an approval reference."
            )
        disposition.requires_customer_approval = True
        disposition.customer_approval_received = True
        disposition.customer_approval_reference = reference
        disposition.customer_approval_date = (
            (customer_approval or {}).get('date') or tenant_today(disposition.tenant)
        )

    if unscrap is not None:
        # Back to held so the new decision applies from where a fresh one would; its
        # visit was ended by the scrap, so it gets an open one at its step again.
        from Tracker.models import StepExecution
        from Tracker.services.mes.part_status import quarantine
        if reopen_order is not None:
            from Tracker.services.mes.parts import reopen_order_closed_by
            reopen_order_closed_by(unscrap, reopen_order, authorized_by,
                                   f"{disposition.disposition_number} re-decided")
        quarantine(unscrap)   # the status it had before the first quarantine stands
        if unscrap.step_id and StepExecution.get_current_execution(unscrap) is None:
            from Tracker.services.mes.parts import open_visit
            open_visit(
                part=unscrap, step=unscrap.step, status='PENDING',
                visit_number=StepExecution.get_visit_count(unscrap, unscrap.step) + 1)

    disposition.disposition_type = disposition_type
    disposition.decision_authorized_by = authorized_by
    disposition.decision_authorized_at = timezone.now()
    if notes:
        existing = disposition.resolution_notes or ''
        disposition.resolution_notes = f"{existing}\n{notes}".strip() if existing else notes

    disposition.save()
    disposition.refresh_from_db()
    if disposition_type == 'NOT_NONCONFORMANCE':
        # Nothing to carry out: the decision is the resolution.
        disposition.resolution_completed = True
        disposition.resolution_completed_by = authorized_by
        disposition.resolution_completed_at = timezone.now()
        disposition.current_state = 'CLOSED'
        disposition.save(update_fields=['resolution_completed', 'resolution_completed_by',
                                        'resolution_completed_at', 'current_state', 'updated_at'])
    # A material lot's disposition moves the lot (accepted on concession / scrapped);
    # a part's is applied by the model's own cascade.
    if disposition.material_lot_id:
        from Tracker.services.qms.lot_reject import apply_disposition_to_lot
        apply_disposition_to_lot(disposition)
    return disposition


# What a lot decision leaves the lot as, when nothing has happened to it since.
_LOT_EFFECT = {'USE_AS_IS': 'ACCEPTED', 'SCRAP': 'SCRAPPED', 'RETURN_TO_SUPPLIER': 'REJECTED'}


def lot_correction_refusal(disposition) -> str | None:
    """Why a lot decision can't be corrected now, or None: something has happened to the
    lot since — drawn from, shipped, returned, split, or its quantity changed. The
    correction is for a wrong entry on an untouched lot (user ruling 2026-12-15)."""
    from Tracker.models import MaterialLot, MaterialUsage
    lot = disposition.material_lot
    if lot is None or not disposition.is_decided:
        return "Only a decided lot disposition is corrected."
    if disposition.current_state == 'CLOSED':
        return f"{disposition.disposition_number} is closed; reopen it first."
    lot.refresh_from_db()
    expected = _LOT_EFFECT.get(disposition.disposition_type)
    if lot.status != expected:
        return (f"Lot {lot.lot_number} is {lot.get_status_display().lower()} since the decision; "
                "it can't be corrected. Hold what's left and raise a new disposition.")
    if MaterialUsage.objects.filter(lot=lot).exists():  # tenant-safe: keyed to a scoped lot
        return (f"Lot {lot.lot_number} has been drawn from since the decision; it can't be "
                "corrected. Hold what's left and raise a new disposition.")
    if MaterialLot.objects.filter(parent_lot=lot, dispositions__isnull=True).exists():  # tenant-safe: keyed to a scoped lot
        return f"Lot {lot.lot_number} has been split since the decision; it can't be corrected."
    # What the decision covered (its own quantity, not the delivery's: pieces a partial
    # reject split off have decisions of their own). A scrap emptied it; anything else
    # left it as decided.
    decided_qty = _decided_quantity(disposition)
    if lot.quantity_remaining != (0 if lot.status == 'SCRAPPED' else decided_qty):
        return f"Lot {lot.lot_number}'s quantity has changed since the decision; it can't be corrected."
    return None


def _decided_quantity(disposition):
    """The quantity a lot decision covered: its own, else the lot's."""
    return disposition.quantity if disposition.quantity is not None else disposition.material_lot.quantity


@transaction.atomic
def correct_lot_decision(disposition, *, disposition_type: str, user, reason: str,
                         customer_approval: dict | None = None) -> QuarantineDisposition:
    """A QA manager corrects a wrong lot decision (user ruling 2026-12-15): the first
    effect is undone (the lot back to REJECTED, its quantity restored), the new decision
    is applied through decide_disposition, and the change is kept as a correction — an
    edit of `disposition_type` with who and why, and a line in the notes. Only while
    nothing has happened to the lot (lot_correction_refusal). The part path differs: a
    part's scrap or return is re-decided in place, with a reason (decision 2026-10-22).

    Raises:
        ValueError: no permission or reason; the same decision; not allowed now."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit
    from Tracker.services.mes import inventory

    if not (user and user.has_tenant_perm('approve_disposition', disposition.tenant)):
        raise ValueError("Correcting a lot decision is a QA manager's (approve disposition).")
    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the decision is being corrected.")
    old = disposition.disposition_type
    if disposition_type == old:
        raise ValueError("That is the decision already recorded.")
    refusal = lot_correction_refusal(disposition)
    if refusal:
        raise ValueError(refusal)
    lot = disposition.material_lot
    inventory.reopen_decision(lot)
    lot.refresh_from_db()
    # A scrap emptied it: back to what THIS decision scrapped — not the delivery's quantity,
    # which counted a partial reject's split-off pieces back as stock (round 4 hunt).
    decided_qty = _decided_quantity(disposition)
    if lot.quantity_remaining != decided_qty:
        lot.quantity_remaining = decided_qty
        lot.save(update_fields=['quantity_remaining', 'updated_at'])
    valid = dict(QuarantineDisposition.DISPOSITION_TYPES)
    who = user.get_full_name() or user.get_username()
    RecordEdit.objects.create(
        tenant=disposition.tenant, content_type=ContentType.objects.get_for_model(QuarantineDisposition),
        object_id=disposition.id, field_name='disposition_type', old_value=old,
        new_value=disposition_type, reason=reason, edited_by=user)
    return decide_disposition(
        disposition, disposition_type=disposition_type, authorized_by=user,
        notes=f"Corrected from {valid.get(old, old)} to {valid.get(disposition_type, disposition_type)} "
              f"by {who}: {reason}",
        customer_approval=customer_approval, _correcting=True)


def complete_disposition_resolution(
    disposition: QuarantineDisposition,
    user,
) -> QuarantineDisposition:
    """Mark resolution as completed and close the disposition if in progress.

    The blocker check + state mutation + save run inside a transaction
    with SELECT FOR UPDATE so a concurrent writer can't add a new blocker
    (e.g., a fresh quality report) between the check and the save.
    Without this, the disposition could close while a blocker is in flight,
    leaving the parts cascade in `QuarantineDisposition.save()` to act on
    a stale state.

    Raises:
        ValueError: blockers exist (pending annotations, etc.).
    """
    with transaction.atomic():
        # Lock the row so the blocker check below sees a consistent view.
        # Tenant-scoped (`.objects`): every caller runs under request or
        # tenant_context (serializer decision path, advance-off-rework close,
        # the async advance task), so this stays within the active tenant
        # rather than reaching across tenants via `.unscoped`.
        locked = (
            QuarantineDisposition.objects
            .select_for_update()
            .get(pk=disposition.pk)
        )

        blockers = locked.get_completion_blockers()
        if blockers:
            raise ValueError(
                f"Cannot complete disposition: {'; '.join(blockers)}"
            )

        # Completing a return-to-supplier on a lot means it went back: ship it, which
        # closes this record too. Closed here instead, the lot stayed REJECTED and
        # shipping it was then refused for want of an open disposition.
        if (locked.material_lot_id and locked.disposition_type == 'RETURN_TO_SUPPLIER'
                and locked.material_lot.status == 'REJECTED'):
            from Tracker.services.qms.lot_reject import ship_back
            ship_back(locked.material_lot, user)
            disposition.refresh_from_db()
            return disposition

        locked.resolution_completed = True
        locked.resolution_completed_by = user
        locked.resolution_completed_at = timezone.now()

        if locked.current_state == 'IN_PROGRESS':
            locked.current_state = 'CLOSED'

        locked.save()

    disposition.refresh_from_db()
    return disposition


def reopen_disposition(disposition: QuarantineDisposition, user, reason: str) -> QuarantineDisposition:
    """A disposition closed by mistake: the QA manager reopens it (user decision
    2026-10-26, Corrections #41). It is In progress again and its resolution is no
    longer complete, so it can be re-decided or completed again; the decision stands
    until then. What the decision did to its part stays done — a scrapped part stays
    scrapped unless the reopened disposition is re-decided (which un-scraps it, with a
    reason). The reopen is kept as an edit of `current_state` and in the notes.

    Raises:
        ValueError: no reason, or the disposition isn't closed.
    """
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import RecordEdit

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the disposition is being reopened.")
    with transaction.atomic():
        locked = QuarantineDisposition.objects.select_for_update().get(pk=disposition.pk)  # tenant-safe: .objects auto-scopes
        if locked.current_state != 'CLOSED':
            raise ValueError(f"{locked.disposition_number} isn't closed — there's nothing to reopen.")
        from Tracker.services.qms.lot_reject import DECLINED_NOTE
        if (locked.material_lot_id and not locked.disposition_type
                and DECLINED_NOTE in (locked.resolution_notes or '')):
            # A declined whole-lot request: its lot went back to inspection or stock, so a
            # decision recorded on it would do nothing to the lot (round 4 hunt). Decisions
            # are final; a new reject is a new request.
            raise ValueError(f"{locked.disposition_number} was a declined whole-lot reject "
                             "request; raise a new reject request.")
        RecordEdit.objects.create(
            tenant=locked.tenant, content_type=ContentType.objects.get_for_model(QuarantineDisposition),
            object_id=locked.id, field_name='current_state', old_value='CLOSED', new_value='IN_PROGRESS',
            reason=reason, edited_by=user)
        who = (user.get_full_name() or user.get_username()) if user else 'system'
        line = f"{tenant_today(locked.tenant):%Y-%m-%d} {who}: reopened — {reason}"
        locked.resolution_notes = f"{locked.resolution_notes}\n{line}".strip() if locked.resolution_notes else line
        locked.current_state = 'IN_PROGRESS'
        locked.resolution_completed = False
        locked.resolution_completed_by = None
        locked.resolution_completed_at = None
        locked.save(update_fields=['current_state', 'resolution_completed', 'resolution_completed_by',
                                   'resolution_completed_at', 'resolution_notes', 'updated_at'])
    disposition.refresh_from_db()
    return disposition


def route_part_to_rework_if_needed(disposition: QuarantineDisposition, user) -> None:
    """Route a REWORK/REPAIR disposition's part to the process's in-process rework
    step at *decision* time (when the type is set) — split off the lot and moved
    there, while the disposition stays IN_PROGRESS until the rework is re-inspected
    (2e closes it then). Per AS9100, a rework/repair isn't resolved until
    re-inspection passes, so the NCR-decision record stays open until verified.

    A part already split off (its first rework did that, for good) is moved straight
    to the rework step — no split needed. It used to be skipped, so a SECOND failure
    stranded at the check and the visit cap could never send it to MRB (walk
    2026-10-22). The move honours the rework step's own visit cap: past it, the part
    escalates instead.

    The destination is nonconformance.fail_destination: the step's one Fail branch,
    else the process's one Rework step. No-op unless the type is REWORK/REPAIR, the
    part exists, and there is a destination (none → left REWORK_NEEDED for manual
    routing via the control page, 2c). Idempotent: a part already there stays put."""
    if disposition.disposition_type not in ('REWORK', 'REPAIR'):
        return
    part = disposition.part
    if part is None:
        return
    from Tracker.models import PartsStatus
    part.refresh_from_db()
    # Only a part still awaiting the rework the decision set (apply_disposition_to_part
    # makes it REWORK_NEEDED from held). Any later save of the disposition — QA taking
    # it, the edit form — used to route again: a part already reworked, even
    # COMPLETED or SHIPPED, had its visit rolled back and was split back into rework
    # (capture-recapture hunt 2026-11-05).
    if part.part_status != PartsStatus.REWORK_NEEDED:
        return
    process = part.work_order.process if part.work_order_id else None
    if process is None:
        return

    from Tracker.models import PartSplitReason
    from Tracker.services.qms.nonconformance import fail_destination

    # The step's Fail branch, else the process's Rework step (user ruling 2026-11-17:
    # "follow the step's Fail branch"); neither → routed by hand (2c).
    target = fail_destination(part, process)
    if target is None:
        return

    from Tracker.services.mes.splits import split_part_from_lot
    if part.step_id == target.id:
        return  # already there
    if part.split_from_lot:
        _move_split_part_to_rework(part, target, user, disposition)
        return
    split_part_from_lot(
        part=part,
        reason=PartSplitReason.REWORK,
        user=user,
        rework_target_step=target,
        notes=f"Routed from disposition {disposition.disposition_number}",
    )
    logger.info(
        "Routed part %s to rework step %s from disposition %s",
        part.id, target.id, disposition.pk,
    )


def _move_split_part_to_rework(part, target, user, disposition) -> None:
    """Move a part already off its lot to the rework step (services.mes.splits.
    move_split_part_to_rework — the manual split path uses the same move)."""
    from Tracker.services.mes.splits import move_split_part_to_rework
    move_split_part_to_rework(part, target, user,
                              why=f"rework from disposition {disposition.disposition_number}")


def record_scrap_verification(disposition, user, *, verified: bool) -> None:
    """Scrap verified (or un-verified): the verifier is whoever records it — this is
    their own attestation that the product was rendered unusable, so there is no
    separate "performed by"."""
    if verified and not disposition.scrap_verified_at:
        disposition.scrap_verified = True
        disposition.scrap_verified_by = user if getattr(user, "is_authenticated", False) else None
        disposition.scrap_verified_at = timezone.now()
    elif not verified:
        disposition.scrap_verified = False
        disposition.scrap_verified_by = None
        disposition.scrap_verified_at = None
    else:
        return
    disposition.save(update_fields=["scrap_verified", "scrap_verified_by", "scrap_verified_at", "updated_at"])


def route_after_decision(disposition: QuarantineDisposition, user) -> None:
    """Carry a decision out on the floor: a part at MRB Review leaves it per the decision
    (rework or use as is); a rework / repair decision moves the part to its rework step
    now — split off the lot — and the disposition stays IN_PROGRESS until the rework is
    re-inspected (2e closes it then). Idempotent and best-effort: a routing failure (the
    rework step lacks an inspection substep, per 2d) must not undo the decision — the part
    stays REWORK_NEEDED for manual routing via the control page."""
    if user is None:
        return
    if not disposition.escalated_from_step_id and disposition.part_id is not None:
        # A part at MRB waits there for every decision on it (mrb.route_after_decision):
        # the last one in carries the MRB decision out (quality round 3, 8).
        waiting = decided_escalation(disposition.part, exclude=disposition)
        if waiting is not None and not undecided_elsewhere(disposition.part):
            disposition = waiting
    if disposition.escalated_from_step_id:
        from Tracker.services.qms.mrb import route_after_decision as route_out_of_mrb
        try:
            route_out_of_mrb(disposition, user)
        except Exception:
            logger.exception("MRB routing failed for disposition %s", disposition.pk)
        return
    if disposition.disposition_type in RELEASE_TYPES and disposition.part_id is not None:
        # Rework blocks release: a release that found a rework waiting carries that
        # rework out (apply_disposition_to_part made the part REWORK_NEEDED).
        disposition = pending_rework_decision(disposition.part, exclude=disposition) or disposition
    if disposition.disposition_type not in ('REWORK', 'REPAIR'):
        return
    try:
        route_part_to_rework_if_needed(disposition, user)
    except Exception:
        logger.exception("Rework routing failed for disposition %s", disposition.pk)
