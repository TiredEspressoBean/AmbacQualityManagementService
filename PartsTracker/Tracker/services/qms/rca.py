"""
RCA aggregate services.

Business operations for RcaRecord (including its FiveWhys / Fishbone
children). Phase 3b extraction — the model method, the viewset action,
and the serializer create/update paths all funnel through here so the
aggregate write logic lives in one place.

The string→list conversion for fishbone cause fields is a serializer
concern (input shape) and stays in `RcaRecordSerializer`. Services
receive already-normalized lists.
"""
from __future__ import annotations

from django.core.exceptions import ValidationError
from django.utils import timezone

from Tracker.models import (
    Fishbone,
    FiveWhys,
    RcaMethod,
    RcaRecord,
    RcaReviewStatus,
    RootCauseVerificationStatus,
)


def _assert_rca_workable(capa) -> None:
    """Root-cause analysis is plan work: it waits on a Major/Critical CAPA's approval
    (see `capa.capa_plan_refusal`)."""
    from Tracker.services.qms.capa import capa_plan_refusal
    refusal = capa_plan_refusal(capa)
    if refusal:
        raise ValidationError(refusal)


def verify_root_cause(rca: RcaRecord, user, verification_notes: str | None = None) -> RcaRecord:
    """Mark an RCA's root cause as verified.

    Self-verification (user is the conductor) is only allowed when the
    parent CAPA has `allow_self_verification=True` and the caller supplies
    at least 10 characters of justification.

    Raises:
        ValidationError: self-verification rules violated.
    """
    _assert_rca_workable(rca.capa)
    # Nothing to verify without a root cause written down — the rule CAPA.rca_complete
    # (and so rca_verified) reads: a blank one was approved and read as verified
    # (quality hunt 1 round 4, E4).
    if not (rca.root_cause_summary or '').strip():
        raise ValidationError("Write the root cause before it is verified.")
    # If conducted_by is NULL (deleted user), `user == None` is False, which
    # would let the verifier slip past self-verification rules. Require an
    # explicit, non-null match instead.
    is_self_verification = (
        rca.conducted_by_id is not None and user.pk == rca.conducted_by_id
    )
    if is_self_verification:
        if not rca.capa.allow_self_verification:
            raise ValidationError(
                "Self-verification of RCA is not permitted for this CAPA"
            )
        if not verification_notes or len(verification_notes.strip()) < 10:
            raise ValidationError(
                "Justification required for RCA self-verification (minimum 10 characters)"
            )

    rca.root_cause_verification_status = RootCauseVerificationStatus.VERIFIED
    rca.root_cause_verified_by = user
    rca.root_cause_verified_at = timezone.now()
    rca.self_verified = is_self_verification
    rca.verification_notes = (verification_notes or '').strip()
    # Verifying is the review a REQUIRED status asked for (a "not effective" CAPA
    # verification sets REQUIRED, capa.py) — nothing used to complete it, so a
    # re-reviewed RCA read "review required" forever.
    if rca.rca_review_status == RcaReviewStatus.REQUIRED:
        rca.rca_review_status = RcaReviewStatus.COMPLETED
    rca.save()
    return rca


def request_rca_review(rca: RcaRecord) -> RcaRecord:
    """Ask for the RCA to be reviewed — the `submit-for-review` action.

    Sets REQUIRED, which approving (verifying) turns into COMPLETED. It used to write
    'PENDING', which is not a review status at all.
    """
    _assert_rca_workable(rca.capa)
    if rca.rca_review_status != RcaReviewStatus.REQUIRED:
        rca.rca_review_status = RcaReviewStatus.REQUIRED
        rca.save(update_fields=['rca_review_status', 'updated_at'])
    return rca


def approve_rca(rca: RcaRecord, user, verification_notes: str | None = None) -> RcaRecord:
    """Approve an RCA record (reviewer sign-off) — the `approve` viewset action.

    Approving marks the root cause verified, so it is `verify_root_cause`, with the
    same independence rule (ISO 9001 10.2): the RCA's conductor can approve it only
    where the CAPA allows self-verification, with a justification. This used to set
    VERIFIED unconditionally on the assumption that the reviewer is a different
    person; nothing checked that, and `self_verified` was never set (2026-10-06).
    The `review_rca` perm is enforced declaratively at the viewset via
    `RcaRecordViewSet.action_permissions`.
    """
    return verify_root_cause(rca, user, verification_notes=verification_notes)


def create_rca_record(
    data: dict,
    five_whys_data: dict | None = None,
    fishbone_data: dict | None = None,
) -> RcaRecord:
    """Create an RcaRecord plus its method-specific child aggregate.

    `data` is the RcaRecord field dict as already validated by the
    serializer. `five_whys_data` and `fishbone_data` should be normalized
    (fishbone causes as lists) — the serializer handles that shape.
    Only the child aggregate matching the record's `rca_method` is
    created; the other is ignored if supplied.
    """
    _assert_rca_workable(data.get('capa'))
    rca_record = RcaRecord.objects.create(**data)

    if five_whys_data and rca_record.rca_method == 'FIVE_WHYS':
        FiveWhys.objects.create(rca_record=rca_record, **five_whys_data)

    if fishbone_data and rca_record.rca_method == 'FISHBONE':
        Fishbone.objects.create(rca_record=rca_record, **fishbone_data)

    return rca_record


def update_rca_record(
    instance: RcaRecord,
    data: dict,
    five_whys_data: dict | None = None,
    fishbone_data: dict | None = None,
) -> RcaRecord:
    """Update an RcaRecord plus its method-specific child aggregate.

    Wrapped in a transaction so the parent + child writes commit
    atomically. The child aggregate is upserted via `update_or_create`,
    which serializes concurrent calls (the second one sees the row the
    first one created and updates it) instead of leaving the failing
    side's exception silently caught.
    """
    from django.db import transaction

    _assert_rca_workable(instance.capa)
    with transaction.atomic():
        for field, value in data.items():
            setattr(instance, field, value)
        instance.save()

        if five_whys_data and instance.rca_method == 'FIVE_WHYS':
            FiveWhys.objects.update_or_create(
                rca_record=instance,
                defaults=five_whys_data,
            )

        if fishbone_data and instance.rca_method == 'FISHBONE':
            Fishbone.objects.update_or_create(
                rca_record=instance,
                defaults=fishbone_data,
            )

    return instance


def validate_rca_completeness(rca: RcaRecord) -> tuple[bool, list[str]]:
    """Check whether an RCA has enough content to be considered complete.

    Checks the parent record's required fields and the method-specific
    child aggregate (FiveWhys or Fishbone) for minimum coverage.

    Returns (is_complete, issues). `issues` is empty iff is_complete.
    """
    issues: list[str] = []

    if not rca.problem_description:
        issues.append("Problem description is required")
    if not rca.root_cause_summary:
        issues.append("Root cause summary is required")
    if not rca.conducted_by or not rca.conducted_date:
        issues.append("Conductor and date are required")

    if rca.rca_method == RcaMethod.FIVE_WHYS and hasattr(rca, 'five_whys'):
        whys_answered = sum([
            bool(rca.five_whys.why_1_answer),
            bool(rca.five_whys.why_2_answer),
            bool(rca.five_whys.why_3_answer),
        ])
        if whys_answered < 3:
            issues.append("At least 3 'why' levels must be answered")

    if rca.rca_method == RcaMethod.FISHBONE and hasattr(rca, 'fishbone'):
        categories_filled = sum([
            bool(rca.fishbone.man_causes),
            bool(rca.fishbone.machine_causes),
            bool(rca.fishbone.material_causes),
            bool(rca.fishbone.method_causes),
            bool(rca.fishbone.measurement_causes),
            bool(rca.fishbone.environment_causes),
        ])
        if categories_filled < 3:
            issues.append("At least 3 fishbone categories must have causes")

    return (len(issues) == 0, issues)
