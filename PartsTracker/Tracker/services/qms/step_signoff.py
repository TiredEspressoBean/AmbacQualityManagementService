"""QA sign-off of a step for a work order — the step-level gate `requires_qa_signoff`.

`Steps.can_advance_from_step` blocks a QA-gated step until a `QaApproval` exists for
(step, work order). Until 2026-10-07 the only runtime path that created one was FPI
pass/waive (`services.qms.fpi._ensure_qa_approval`, whose docstring said as much:
"no other runtime path creates QaApproval records"). Any QA-gated step without first
piece inspection — reman Core Receiving, say — told the operator "awaiting QA
sign-off" while no inspector had anything to sign: the unit parked, invisibly.

- ``pending_signoffs`` — (work order, step) pairs waiting: units at a QA-gated step
  whose work has been submitted (a substep completion, or the step has no substeps),
  with no QaApproval yet. FPI-gated steps are left to their first-piece buy-off. Read by the inspector inbox and the work order page.
- ``sign_off_step`` — the inspector's act. Same authority as FPI buy-off
  (`sign_off_fpi`), refused to whoever signed the step's own substeps, then the lot
  is re-evaluated for advancement at once.

**How sure we are of who signed is the author's choice.** `Steps.qa_signoff_assurance`
says whether the inspector signs under their session alone or re-enters their own
password, the same two levels a substep's sign-off block offers. It is their own
password rather than a second person's, because the inspector is the one signed in:
independence here is not assurance's job but segregation's, and that is enforced
separately — whoever did the work cannot sign it off.
"""
from __future__ import annotations

from django.db.models import Count, Exists, Min, OuterRef


def pending_signoffs(work_order=None, user=None) -> list[dict]:
    """[{work_order_id, work_order, step_id, step, units, oldest_entered_at}] —
    QA-gated steps whose submitted work is waiting for a sign-off, among the step
    executions `user` may see (all of the tenant's when no user is given)."""
    from django.db.models import Subquery
    from Tracker.models import QaApproval, StepExecution, StepRequirement, Substep, SubstepCompletion
    submitted = SubstepCompletion.objects.filter(  # tenant-safe: correlated to a scoped execution
        step_execution=OuterRef("pk"), is_voided=False)
    # Live substeps only: a step whose substeps were all deleted has none to submit, as
    # the gates and advancement read it — it parked invisibly (quality hunt 2 round 2, Q5).
    has_substeps = Substep.objects.filter(step=OuterRef("step"), archived=False)  # tenant-safe: correlated to a scoped step
    signed = QaApproval.objects.filter(  # tenant-safe: correlated to a scoped execution
        step=OuterRef("step"), work_order=OuterRef("part__work_order"), archived=False)
    # The step's gates are its StepRequirement rows.
    qa_gate = StepRequirement.objects.filter(  # tenant-safe: correlated to a scoped step
        step=OuterRef("step"), gate="qa_signoff", archived=False)
    fpi_gate = StepRequirement.objects.filter(  # tenant-safe: correlated to a scoped step
        step=OuterRef("step"), gate="first_piece", archived=False)
    from Tracker.services.qms.incoming_inspection import visible
    qs = (visible(StepExecution, user).open()
          .filter(part__isnull=False, part__archived=False, part__work_order__isnull=False)
          .annotate(_qa=Exists(qa_gate), _fpi=Exists(fpi_gate),
                    _assurance=Subquery(qa_gate.values("qa_assurance")[:1]))
          .filter(_qa=True)
          # An FPI-gated step is signed off by its first-piece buy-off (fpi.pass_fpi
          # writes the QaApproval) and already has its own inbox row.
          .exclude(_fpi=True)
          .annotate(_submitted=Exists(submitted), _has_substeps=Exists(has_substeps), _signed=Exists(signed))
          .filter(_signed=False)
          .exclude(_has_substeps=True, _submitted=False))
    if work_order is not None:
        qs = qs.filter(part__work_order=work_order)
    groups = (qs.values("part__work_order", "part__work_order__ERP_id", "step", "step__name",
                        "_assurance")
              .annotate(units=Count("id"), oldest=Min("entered_at"))
              .order_by("oldest"))
    return [{"work_order_id": str(g["part__work_order"]), "work_order": g["part__work_order__ERP_id"],
             "step_id": str(g["step"]), "step": g["step__name"], "units": g["units"],
             # So the sign-off surface can ask for a password where the author asked
             # for one, rather than discovering the requirement by being refused.
             "assurance": g["_assurance"] or "NONE",
             "oldest_entered_at": g["oldest"]} for g in groups]


def signoff_meaning(work_order, step) -> str:
    """What a sign-off of this step means, in words. Server-derived on every path, so
    no client can describe a signature as something other than what it released."""
    return f"QA release of {step.name} for {work_order.ERP_id}"


def sign_off_step(work_order, step, user, *, password: str = '', ip_address=None):
    """Record the QA sign-off of ``step`` for ``work_order`` and re-run advancement.
    Returns the advancement result. Raises ValueError when there is nothing to sign,
    the signer did the work, or the step asks for a password and it isn't theirs."""
    from django.db import transaction
    from django.utils import timezone
    from django.db.models import Q
    from Tracker.models import QaApproval, StepExecution, SubstepCompletion
    from Tracker.services.core.second_person import verify_own_password
    from Tracker.services.mes.advancement import try_advance_lot

    if not step.requires_qa_signoff:
        raise ValueError(f"{step.name} doesn't require a QA sign-off.")
    if step.requires_first_piece_inspection:
        raise ValueError(f"{step.name} is signed off through its first piece inspection.")
    if QaApproval.objects.filter(step=step, work_order=work_order, archived=False).exists():  # tenant-safe: scoped FKs
        raise ValueError(f"{step.name} is already signed off for {work_order.ERP_id}.")
    # Nothing waiting, nothing to sign: a sign-off recorded then (the API, a stale inbox
    # row) let later arrivals pass with no QA review (quality hunt 2026-12-09, Q8).
    if not any(row["step_id"] == str(step.pk) for row in pending_signoffs(work_order=work_order)):
        raise ValueError(f"Nothing at {step.name} on {work_order.ERP_id} is waiting for a sign-off.")
    # Segregation of duties, as for FPI buy-off: whoever signed this step's
    # substeps on this work order can't also sign it off — nor whoever ran the step
    # (an open visit assigned to or completed by them), substeps or not (user
    # decision 2026-10-29).
    ran_it = StepExecution.objects.open().filter(  # tenant-safe: scoped FKs
        part__work_order=work_order, step=step,
    ).filter(Q(assigned_to=user) | Q(completed_by=user)).exists()
    # Through the relation: open-visit-ok — the visit's open rule (StepExecution.open),
    # read across the FK.
    if ran_it or SubstepCompletion.objects.filter(  # tenant-safe: scoped FKs
            step_execution__part__work_order=work_order, step_execution__step=step,
            step_execution__exited_at__isnull=True, step_execution__archived=False,
            completed_by=user, is_voided=False).exists():
        raise ValueError("Segregation of duties: you completed work on this step — a different "
                         "qualified inspector has to sign it off.")
    # The author's choice, read from the step rather than from the request: a client
    # cannot decline the password by omitting it, only fail to supply one.
    verified_at = None
    if step.qa_signoff_assurance == 'PASSWORD':
        refusal = verify_own_password(tenant=work_order.tenant, user=user, password=password or '',
                                      throttle_prefix='qa_signoff_reauth')
        if refusal:
            raise ValueError(refusal)
        verified_at = timezone.now()
    with transaction.atomic():
        QaApproval.objects.create(
            tenant=work_order.tenant, step=step, work_order=work_order, qa_staff=user,
            # What actually happened, not what was asked for: the field is evidence,
            # so it reads PASSWORD only where a password was really accepted.
            verification_method='PASSWORD' if verified_at else 'NONE',
            signature_meaning=signoff_meaning(work_order, step),
            verified_at=verified_at, ip_address=ip_address or None)
    return try_advance_lot(work_order_id=str(work_order.id), step_id=str(step.id),
                           tenant_id=str(work_order.tenant_id), operator=user)
