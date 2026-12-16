"""
FPI (First Piece Inspection) aggregate services.

Pass / fail / waive / acknowledge flows for FPIRecord, plus the request/decided
notifications. A pending FPI is an andon call, not a worklist row — a machine
and an operator may be idle behind it — so the record carries a visible
sent → seen (acknowledge) → verdict lifecycle.
"""
from __future__ import annotations

from django.utils import timezone

from Tracker.models import FPIRecord, FPIResult, FPIStatus, QaApproval
from Tracker.services.core.clock import plant_date
from Tracker.models import part_status_meaning as status_meaning


def acknowledge_fpi(fpi: FPIRecord, user) -> FPIRecord:
    """QA acknowledges a pending FPI ("I'm on it"). Idempotent per record —
    the first acknowledgment wins; later calls are no-ops so the operator-facing
    "Seen by X" stays stable.

    Raises:
        ValueError: record is not pending.
    """
    if fpi.status != FPIStatus.PENDING:
        raise ValueError(f"Cannot acknowledge FPI with status '{fpi.status}'")
    if fpi.acknowledged_at is not None:
        return fpi
    fpi.acknowledged_by = user
    fpi.acknowledged_at = timezone.now()
    fpi.save(update_fields=['acknowledged_by', 'acknowledged_at', 'updated_at'])
    return fpi


def _reject_self_signoff(fpi: FPIRecord, user) -> None:
    """Segregation-of-duties: the person who signed the first piece's
    inspection substeps cannot ALSO buy off / waive the FPI. In QMS/AS9100
    practice a second qualified inspector must approve. If the substep
    completions on the designated part's current step-execution include
    any completed_by == user, block.

    Every piece of a multi-piece first piece counts.

    Raises:
        ValueError: user already signed the first piece's substeps.
    """
    if user.id in first_piece_signer_ids(fpi):
        raise ValueError(
            "Segregation of duties: this user signed one or more of the first "
            "piece's inspection substeps. FPI buy-off must be signed by a "
            "different qualified inspector."
        )


def _assure_identity(fpi: FPIRecord, user, password: str, identity_verified: bool) -> bool:
    """Meet the step's authored assurance before the buy-off is recorded.

    A step whose author asked for a signature and a password must not be releasable
    without one just because the release came through first-piece buy-off instead of
    the step sign-off surface — that would make the author's choice a suggestion.

    `identity_verified` is True when the caller already proved identity by another
    password: the co-sign path, where a second person supplied email AND password, is
    strictly stronger than re-entering your own, so it is not asked for twice.

    Returns whether a password actually stands behind this buy-off.
    """
    from Tracker.services.core.second_person import verify_own_password
    if identity_verified:
        return True
    if fpi.step is None or fpi.step.first_piece_assurance != 'PASSWORD':
        return False
    refusal = verify_own_password(tenant=fpi.tenant, user=user, password=password or '',
                                  throttle_prefix='qa_signoff_reauth')
    if refusal:
        raise ValueError(refusal)
    return True


def _ensure_qa_approval(fpi: FPIRecord, user, *, password_proven: bool = False,
                        ip_address=None) -> None:
    """FPI Pass / Waive IS the QA signoff for the first piece. Record it as a
    QaApproval so `Steps.can_advance_from_step` sees the step-level signoff as
    satisfied — otherwise the FPI is passed but the WO stays stuck on the
    "QA signoff required but not received" blocker, since no other runtime
    path creates QaApproval records.

    The evidence fields match what `step_signoff.sign_off_step` records, so the same
    gate reads the same way whichever path signed it: a buy-off and a direct sign-off
    are not different kinds of release.
    """
    if fpi.step_id is None or fpi.work_order_id is None or user is None:
        return
    from Tracker.services.qms.step_signoff import signoff_meaning
    # One release per first-piece context: keyed to the FPI record, so a second shift's
    # or machine's pass no longer overwrote the first's (round-1 #7).
    QaApproval.objects.update_or_create(
        tenant=fpi.tenant,
        step=fpi.step,
        work_order=fpi.work_order,
        fpi_record=fpi,
        # A withdrawn approval (a voided pass) stays as it was recorded; a new pass
        # gets a new row rather than rewriting it.
        archived=False,
        defaults={
            'qa_staff': user,
            'verification_method': 'PASSWORD' if password_proven else 'NONE',
            'signature_meaning': signoff_meaning(fpi.work_order, fpi.step),
            'verified_at': timezone.now() if password_proven else None,
            'ip_address': ip_address or None,
        },
    )


def pass_fpi(fpi: FPIRecord, user, notes: str = '', performed_by=None, *,
             password: str = '', ip_address=None, identity_verified: bool = False,
             signature_data: str | None = None) -> FPIRecord:
    """Mark FPI as passed.

    Also creates the step-level QaApproval that `can_advance_from_step`
    checks — the FPI Pass IS the QA signoff for the first piece run. Blocks
    self-signoff: whoever signed the first-piece substeps cannot also sign
    off the FPI.

    `user` is the attester (recorded as `inspected_by` and on the QaApproval).
    `performed_by` is the operator at whose station a co-signature happened;
    pass it only on the co-sign path, leave None for a direct QA sign-off.
    `signature_data` is the co-signer's drawing, likewise co-sign only; the caller
    passes it after the co-signer's identity has been verified.

    Raises:
        ValueError: user already signed the first piece's substeps.
    """
    _reject_self_signoff(fpi, user)
    proven = _assure_identity(fpi, user, password, identity_verified)
    fpi.status = FPIStatus.PASSED
    fpi.result = FPIResult.PASS
    fpi.inspected_by = user
    fpi.inspected_at = timezone.now()
    fpi.performed_by = performed_by
    fpi.signature_data = signature_data or None
    if notes:
        fpi.notes = notes
    fpi.save()
    _ensure_qa_approval(fpi, user, password_proven=proven, ip_address=ip_address)
    notify_fpi_decided(fpi)
    return fpi


def fail_fpi(fpi: FPIRecord, user, notes: str = '', performed_by=None, *,
             signature_data: str | None = None, bad_part_ids=None) -> FPIRecord:
    """Mark FPI as failed.

    Blocks self-signoff (same SOD principle as `pass_fpi`). Does NOT create
    a QaApproval — a failed FPI leaves the batch blocked, and the step-level
    signoff should not be considered satisfied by a fail. See `pass_fpi` for
    the `user` / `performed_by` distinction.

    A multi-piece first piece names its bad parts (`bad_part_ids`); FAIL reports land
    on those only, and the good ones release when the re-run passes (user decision
    2026-11-11). A one-piece first piece's bad part is that piece.

    Raises:
        ValueError: user already signed the first piece's substeps, or a multi-piece
            first piece names no bad part or one that isn't among its pieces.
    """
    from Tracker.services.qms.first_piece import first_piece_part_ids
    pieces = [str(p) for p in first_piece_part_ids(fpi)]
    if not pieces:
        raise ValueError("No first piece has been made yet — there is nothing to fail.")
    bad = [str(p) for p in (bad_part_ids or [])]
    if not bad and len(pieces) == 1:
        bad = pieces
    if len(pieces) > 1 and not bad:
        raise ValueError("Name the pieces that failed.")
    if any(b not in pieces for b in bad):
        raise ValueError("A failed piece must be one of this first piece's parts.")
    _reject_self_signoff(fpi, user)
    fpi.status = FPIStatus.FAILED
    fpi.result = FPIResult.FAIL
    fpi.inspected_by = user
    fpi.inspected_at = timezone.now()
    fpi.performed_by = performed_by
    fpi.signature_data = signature_data or None
    if notes:
        fpi.notes = notes
    fpi.save()
    if bad:
        fpi.failed_parts.set(bad)
    _record_first_piece_failure(fpi, user)
    notify_fpi_decided(fpi)
    return fpi


def _record_first_piece_failure(fpi: FPIRecord, user) -> None:
    """The failed first piece is nonconforming product (user decision 2026-10-20): a
    FAIL quality report on it at the FPI's step, through the same path as any failed
    inspection — the disposition (unassigned, the QA queue) from the report's save, and
    quarantine, the step-failure notice and ncr.opened from on_report_resolved. The run
    stays held by the FPI itself. The FPI's own reason is the report's description, so
    the disposition doesn't read "No description".

    One report per failed piece (`failed_parts`); the record's own report link is the
    designated piece's, kept for the buy-off history."""
    from Tracker.models import QualityReports
    from Tracker.services.qms.quality_report import on_report_resolved, sync_personnel
    bad = list(fpi.failed_parts.all())
    if not bad and fpi.designated_part_id is not None:
        bad = [fpi.designated_part]
    if not bad:
        return  # no first piece to hold
    step_name = fpi.step.name if fpi.step_id else "the step"
    description = (fpi.notes or "").strip() or f"First piece failed at {step_name}"
    # Several bad pieces from one run are one nonconformance: one NCR over them (user
    # ruling 2026-11-17). One bad piece takes the usual path — its part's open NCR or a
    # new one.
    ncr = None
    if len(bad) > 1:
        from Tracker.services.qms.ncr import raise_ncr
        ncr = raise_ncr(tenant=fpi.tenant, description=description, step=fpi.step,
                        work_order=fpi.work_order, raised_by=user)
    for piece in bad:
        report = fpi.quality_report if (fpi.quality_report_id
                                        and fpi.quality_report.part_id == piece.id) else None
        if report is None:
            report = QualityReports.objects.create(  # tenant-safe: tenant set explicitly
                tenant=fpi.tenant, part=piece, step=fpi.step, ncr=ncr,
                status="FAIL", detected_by=user, description=description,
                sampling_method="fpi_fail")
            sync_personnel(report)
            prior = None
            if fpi.quality_report_id is None or piece.id == fpi.designated_part_id:
                fpi.quality_report = report
                fpi.save(update_fields=["quality_report", "updated_at"])
        else:
            prior = report.status
            if prior == "FAIL":
                continue
            report.status = "FAIL"
            if not (report.description or "").strip():
                report.description = description
            if ncr is not None and report.ncr_id is None:
                report.ncr = ncr
            report.save(update_fields=["status", "description", "ncr"])
        on_report_resolved(report, prior)


def waive_fpi(fpi: FPIRecord, user, reason: str, performed_by=None, *,
              password: str = '', ip_address=None, identity_verified: bool = False,
              signature_data: str | None = None) -> FPIRecord:
    """Waive the FPI requirement.

    Creates the step-level QaApproval — a documented waive with reason IS
    the QA signoff for the first piece run. Blocks self-signoff (same SOD
    principle as `pass_fpi`). See `pass_fpi` for the `user` / `performed_by`
    distinction (`waived_by` is the attester here).

    Raises:
        ValueError: reason shorter than 10 characters, or user already
            signed the first piece's substeps.
    """
    if not reason or len(reason.strip()) < 10:
        raise ValueError("Waive reason must be at least 10 characters")
    _reject_self_signoff(fpi, user)
    # A waive releases the step as surely as a pass does, so it meets the same
    # authored assurance — a gate you can walk around is not a gate.
    proven = _assure_identity(fpi, user, password, identity_verified)
    fpi.status = FPIStatus.WAIVED
    fpi.waived = True
    fpi.waived_by = user
    fpi.waive_reason = reason
    fpi.performed_by = performed_by
    fpi.signature_data = signature_data or None
    # When it was decided: the operator's home strip and the decision times read it,
    # as for a pass or fail.
    fpi.inspected_at = fpi.inspected_at or timezone.now()
    fpi.save()
    _ensure_qa_approval(fpi, user, password_proven=proven, ip_address=ip_address)
    notify_fpi_decided(fpi)
    return fpi


def void_fpi_pass(fpi: FPIRecord, user, reason: str) -> FPIRecord:
    """A first piece passed in error: void the pass (user decision 2026-10-26,
    Corrections #9). The passed record is kept as recorded and marked VOIDED, with the
    reason; the step sign-off it gave is withdrawn (archived, kept); a fresh PENDING
    FPI takes its place, so the run holds behind it until the piece is re-inspected.
    Parts already past the step are not pulled back. Returns the new PENDING record.

    Raises:
        ValueError: no reason, or the record isn't a pass.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction
    from Tracker.models import RecordEdit

    reason = (reason or '').strip()
    if not reason:
        raise ValueError("Say why the pass is being voided")
    with transaction.atomic():
        fpi = FPIRecord.objects.select_for_update().get(pk=fpi.pk)  # tenant-safe: .objects auto-scopes
        if fpi.status != FPIStatus.PASSED:
            raise ValueError(f"Only a passed first piece can be voided; this one is {fpi.get_status_display().lower()}")
        RecordEdit.objects.create(
            tenant=fpi.tenant, content_type=ContentType.objects.get_for_model(FPIRecord),
            object_id=fpi.id, field_name='status', old_value=FPIStatus.PASSED,
            new_value=FPIStatus.VOIDED, reason=reason, edited_by=user)
        fpi.status = FPIStatus.VOIDED
        fpi.save(update_fields=['status', 'updated_at'])
        # The pass was this context's QA release; it no longer stands. Only its own:
        # another shift's or machine's release was earned by its own first piece
        # (round-1 #7). A release recorded before releases were per-context has no
        # FPI record; for those the old rule stands (the work order's, withdrawn).
        mine = QaApproval.objects.filter(fpi_record=fpi, archived=False)  # tenant-safe: scoped FK
        if not mine.exists():
            mine = QaApproval.objects.filter(  # tenant-safe: scoped FKs
                step_id=fpi.step_id, work_order_id=fpi.work_order_id, archived=False,
                fpi_record__isnull=True)
        mine.update(archived=True, updated_at=timezone.now())
        # The re-inspection is made on a part at the step: the voided pass's first piece
        # has often moved on, and Pass needs the designated part at the FPI step — a
        # copy of it left an FPI nobody could pass, only waive (hunt 2026-11-10, N16).
        from Tracker.services.qms.fpi_scope import context_of_record
        designated = _first_piece_in(fpi.work_order, fpi.step, context_of_record(fpi),
                                     prefer=fpi.designated_part)
        fresh = FPIRecord.objects.create(
            tenant=fpi.tenant, work_order=fpi.work_order, step=fpi.step, part_type=fpi.part_type,
            # Only a part at the step: with none, the old piece (often gone on, even to
            # stock) was named, and failing the re-inspection held it (quality hunt
            # 2026-12-09, P1). The next start fills it (first_piece.join_on_start).
            designated_part=designated, equipment=fpi.equipment,
            shift_date=fpi.shift_date, shift=fpi.shift, status=FPIStatus.PENDING,
            notes=f"Re-inspection: the pass on {plant_date(fpi.inspected_at, fpi.tenant_id):%Y-%m-%d} was voided — {reason}"
                  if fpi.inspected_at else f"Re-inspection: an earlier pass was voided — {reason}")
        # Only a part that can be the piece takes a place in the set: the old designated
        # part may have moved on or be held, and a place it holds is one no part fills.
        # With none, the next start at the step joins the set (first_piece.join_on_start).
        if designated is not None:
            fresh.first_piece_parts.add(designated)
        transaction.on_commit(lambda: notify_fpi_requested(fresh))
    return fresh


def _first_piece_in(work_order, step, ctx, prefer=None):
    """The part a first piece for `ctx` is made against: `prefer` when it is at the step
    and in the context, else the first part to enter the step in the context (earliest
    open visit), else the lowest-numbered such part. None if there is none.

    A held part (quarantined — a failed first piece, say — or on hold) is never the
    first piece: it can't start, so a set holding it would stop the run for good (gate
    review 2026-11-11)."""
    from Tracker.models import Parts, StepExecution
    from Tracker.services.qms.fpi_scope import PER_EQUIPMENT, machine_of

    def fits(part):
        if part is None or part.work_order_id != work_order.id or part.step_id != step.id:
            return False
        # Neither held nor ended: a scrapped part left at the step isn't a first piece
        # (quality hunt 1 round 6, E2).
        if part.part_status in status_meaning.UNDER_A_HOLD | status_meaning.ENDED:
            return False
        if ctx.scope == PER_EQUIPMENT:
            m = machine_of(part, step)
            return m is not None and m.id == ctx.equipment_id
        return True

    if fits(prefer):
        return prefer
    visits = (StepExecution.objects.filter(  # tenant-safe: .objects auto-scopes
        step=step, exited_at__isnull=True, part__work_order=work_order, part__step=step)
        .select_related('part').order_by('entered_at'))
    for se in visits:
        if fits(se.part):
            return se.part
    for part in Parts.objects.live().filter(work_order=work_order, step=step).order_by('ERP_id'):
        if fits(part):
            return part
    return None


def start_fpi(work_order, step, user, *, part=None, equipment=None, shift=None, shift_date=None,
              for_waiver=False):
    """Start a first piece for the context `part` (or the given machine / shift) needs
    under the step's scope. Returns ``(record, created)``.

    - An open (PENDING) first piece in the context is returned, not duplicated.
    - After a pass nothing is started: a pass given in error is voided (Void pass).
    - After a waiver, a new first piece corrects it (B2): only a buy-off authority may
      start one, and the waiver is marked SUPERSEDED, with the person and reason kept.
    - After a fail, the new first piece is the recovery, as before.
    - `for_waiver`: a first piece may be waived before any part is made (qualified
      fixtures, user decision 2026-11-11), so the record opens with no part.

    Raises:
        ValueError: the context can't be told (a Per Equipment step with no machine),
            no part of the context is at the step, it already passed, or a waiver is
            being superseded by someone without `sign_off_fpi`.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction
    from Tracker.models import RecordEdit
    from Tracker.services.qms.fpi_scope import context_for, records_for

    ctx = context_for(step, work_order, part=part, equipment=equipment, shift=shift,
                      shift_date=shift_date)
    if not ctx.known:
        raise ValueError("This step needs a first piece per machine, and the machine this "
                         "part runs on isn't recorded. Set the machine, then start the FPI.")
    with transaction.atomic():
        from Tracker.services.qms.first_piece import lock_first_piece
        lock_first_piece(work_order)  # two openers can't both find no record
        records = records_for(step, work_order, ctx).select_for_update()
        latest = records.first()
        if latest is not None and latest.status == FPIStatus.PENDING:
            return latest, False
        if latest is not None and latest.status == FPIStatus.PASSED:
            raise ValueError("The first piece has passed. If the pass was given in error, "
                             "void it; that opens the re-inspection.")
        if latest is not None and latest.status == FPIStatus.WAIVED:
            if not user.has_tenant_perm('sign_off_fpi', work_order.tenant):
                raise ValueError("Only someone who can sign off a first piece can replace a waiver "
                                 "with a new one.")
        # A record opened to be waived holds no piece: nothing has been made for QA to
        # buy off, whatever is waiting at the step.
        designated = None if for_waiver else _first_piece_in(work_order, step, ctx, prefer=part)
        if designated is None and not for_waiver:
            raise ValueError("No part has reached this step yet — start the FPI from a part "
                             "at the step.")
        if latest is not None and latest.status == FPIStatus.WAIVED:
            RecordEdit.objects.create(
                tenant=latest.tenant, content_type=ContentType.objects.get_for_model(FPIRecord),
                object_id=latest.id, field_name='status', old_value=FPIStatus.WAIVED,
                new_value=FPIStatus.SUPERSEDED,
                reason="Corrected by a new first piece", edited_by=user)
            latest.status = FPIStatus.SUPERSEDED
            latest.save(update_fields=['status', 'updated_at'])
            # Its release goes with it, as on a void: the new first piece decides.
            from Tracker.models import QaApproval
            QaApproval.objects.filter(fpi_record=latest, archived=False).update(  # tenant-safe: scoped FK
                archived=True, updated_at=timezone.now())
        fpi = FPIRecord.objects.create(
            tenant=work_order.tenant, work_order=work_order, step=step,
            # Steps.part_type is non-null (PROTECT); WorkOrder has none of its own.
            part_type=step.part_type, designated_part=designated, status=FPIStatus.PENDING,
            shift_date=ctx.shift_date, shift_id=ctx.shift_id, equipment_id=ctx.equipment_id)
        if designated is not None:
            fpi.first_piece_parts.add(designated)
    # The andon call: a machine and operator may be idle from this moment. A record
    # opened only to be waived calls nobody.
    if designated is not None:
        notify_fpi_requested(fpi)
    return fpi, True


# ── notifications ─────────────────────────────────────────────────────────────

def _fpi_payload_kwargs(fpi: FPIRecord) -> dict:
    return dict(
        id=str(fpi.id),
        tenant_id=str(fpi.tenant_id) if fpi.tenant_id else "",
        fpi_record_id=str(fpi.id),
        work_order_id=str(fpi.work_order_id) if fpi.work_order_id else None,
        work_order_number=fpi.work_order.ERP_id if fpi.work_order_id else "",
        step_id=str(fpi.step_id) if fpi.step_id else None,
        step_name=fpi.step.name if fpi.step_id else "",
        equipment_name=fpi.equipment.name if fpi.equipment_id else "",
        # The pieces of the set, by serial — QA's call names what to inspect.
        pieces=', '.join(fpi.first_piece_parts.order_by('ERP_id').values_list('ERP_id', flat=True))
        or (fpi.designated_part.ERP_id if fpi.designated_part_id else ""),
    )


def notify_fpi_requested(fpi: FPIRecord) -> None:
    """Emit `fpi.requested` — the andon call to QA. Fired by the creation
    site (the ensure action); a machine may be idle from this moment."""
    from Tracker.services.core.notifications import emit
    from Tracker.services.qms.events import FpiRequestedPayload

    emit(
        "fpi.requested",
        tenant=fpi.tenant,
        payload=FpiRequestedPayload(**_fpi_payload_kwargs(fpi)),
        correlation_id=f"fpi:{fpi.id}",
        idempotency_key=f"fpi.requested:{fpi.id}",
    )


def notify_fpi_decided(fpi: FPIRecord) -> None:
    """Emit `fpi.decided` — the verdict back to the floor (pass/fail/waive). The
    decision also changes what may start (the run is released, or stays held), so the
    plan is marked stale (scheduling review 2026-11-13)."""
    from Tracker.services.core.notifications import emit
    from Tracker.services.qms.events import FpiDecidedPayload
    from Tracker.services.scheduling.staleness import mark_active_schedule_stale

    mark_active_schedule_stale(fpi.tenant_id)

    emit(
        "fpi.decided",
        tenant=fpi.tenant,
        payload=FpiDecidedPayload(**_fpi_payload_kwargs(fpi), status=fpi.status),
        correlation_id=f"fpi:{fpi.id}",
        idempotency_key=f"fpi.decided:{fpi.id}:{fpi.status}",
    )


def first_piece_readings(fpi: FPIRecord) -> list[dict]:
    """The readings captured on the first piece at the FPI's step — what the buy-off
    attests to. The designated part's latest visit to that step, one row per
    measurement as recorded (value, limits, in spec, who, when). Empty when no first
    piece is designated or nothing was measured; the buy-off dialog says so rather
    than inviting an attestation made blind. Every piece of a multi-piece first piece,
    each row naming its part."""
    from Tracker.models import StepExecutionMeasurement
    visits = {se.id: se for se in _piece_visits(fpi)}
    if not visits:
        return []
    rows = []
    # The readings that stand (counting()): a voided one isn't evidence to attest (S2).
    for m in (StepExecutionMeasurement.objects.counting()  # tenant-safe: FK-correlated to scoped executions
              .filter(step_execution_id__in=list(visits))
              .select_related('measurement_definition', 'recorded_by')
              .order_by('step_execution__part__ERP_id', 'recorded_at')):
        d = m.measurement_definition
        nominal = d.nominal if d else None
        lower, upper = d.limits if d else (None, None)
        part = visits[m.step_execution_id].part
        rows.append({
            'id': str(m.id),
            'part_id': str(part.id) if part else None,
            'part_label': part.ERP_id if part else '',
            'label': d.label if d else '',
            'value': (str(m.value) if m.value is not None else (m.string_value or None)),
            'unit': (d.unit if d else '') or '',
            'nominal': str(nominal) if nominal is not None else None,
            'lower_limit': str(lower) if lower is not None else None,
            'upper_limit': str(upper) if upper is not None else None,
            'within_spec': m.is_within_spec,
            'recorded_by_name': (m.recorded_by.get_full_name() or m.recorded_by.username) if m.recorded_by_id else '',
            'recorded_at': m.recorded_at,
        })
    return rows


def _piece_visits(fpi: FPIRecord) -> list:
    """Each first piece's latest visit to the record's step, with its part."""
    from Tracker.models import StepExecution
    from Tracker.services.qms.first_piece import first_piece_part_ids
    if fpi.step_id is None:
        return []
    visits = []
    for part_id in first_piece_part_ids(fpi):
        se = (StepExecution.objects  # tenant-safe: .objects auto-scopes; FK-correlated to the record
              .filter(part_id=part_id, step_id=fpi.step_id).select_related('part')
              .order_by('-visit_number').first())
        if se is not None:
            visits.append(se)
    return visits


def first_piece_signer_ids(fpi: FPIRecord) -> list[int]:
    """Users who signed any first piece's substeps at the step — the people
    `_reject_self_signoff` refuses as buy-off signers. Lets the dialog say so before
    the click instead of refusing after it."""
    from Tracker.models import SubstepCompletion
    visits = _piece_visits(fpi)
    if not visits:
        return []
    return sorted(set(
        SubstepCompletion.objects  # tenant-safe: FK-correlated to scoped executions
        .filter(step_execution__in=visits, completed_by__isnull=False)
        .values_list('completed_by_id', flat=True)))
