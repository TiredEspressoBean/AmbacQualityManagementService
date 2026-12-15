"""Findings raised after teardown, and a lead's decision on each.

Teardown grades every component, and the grades resolve the rebuild: A/B go back as
they are, C is reconditioned, SCRAP is replaced — and each resolution raises the repair
codes that make up the rebuild's scope. A component is sometimes found worse later, at
the bench during rebuild: a reused nozzle that fails its spray test, a valve seat that
looked fine until it was cleaned.

That finding changes the scope, and on a repair-and-return unit scope is the customer's
bill. So an operator RECORDS it — from the DWI runtime — and a lead DECIDES it:
applying re-grades the component, and the rebuild plan re-resolves from the new grade
as it would have at teardown; dismissing leaves the grade as it was. Nothing here sends
a unit for authorisation or changes what it will cost; whether the new scope needs the
customer is the lead's call, through `release.request_authorisation`.

Kept deliberately human for now. Once there is data on how findings are decided, parts
of this may be worth automating; until then the system records and a person decides.

State lives on the component (`proposed_*`, one pending finding at a time). What was
proposed and decided is appended to `condition_notes`, and the audit log keeps every
change of grade.
"""
from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

VALID_GRADES = ('A', 'B', 'C', 'SCRAP')


def _stamp(user) -> str:
    who = (user.get_full_name() or user.get_username()) if user else 'system'
    return f"{timezone.now():%Y-%m-%d} {who}"


def _clear(component):
    component.proposed_grade = ''
    component.proposed_finding = ''
    component.proposed_by = None
    component.proposed_at = None


def record_finding(component, *, grade: str, finding: str, user):
    """Propose a new grade for a component, with what was found. Changes nothing else.

    Raises:
        ValidationError: bad grade, no description, a scrapped component, or one that
            already has a finding waiting on a lead.
    """
    grade = (grade or '').upper()
    if grade not in VALID_GRADES:
        raise ValidationError(f"Grade must be one of {', '.join(VALID_GRADES)}.")
    if not (finding or '').strip():
        raise ValidationError("Say what was found — a finding with no description can't be judged.")
    if component.is_scrapped:
        raise ValidationError(f"{component} is already scrapped.")
    if component.proposed_grade:
        raise ValidationError(
            f"{component} already has a finding waiting on a lead's decision "
            f"(grade {component.proposed_grade}). It must be applied or dismissed first."
        )
    if grade == component.condition_grade:
        raise ValidationError(
            f"{component} is already grade {grade}; a finding proposes a different grade."
        )
    component.proposed_grade = grade
    component.proposed_finding = finding.strip()
    component.proposed_by = user
    component.proposed_at = timezone.now()
    component.save(update_fields=[
        'proposed_grade', 'proposed_finding', 'proposed_by', 'proposed_at', 'updated_at'])
    return component


@transaction.atomic
def apply_finding(component, *, user, note: str | None = None):
    """A lead accepts the finding: the component takes the proposed grade.

    The rebuild plan is derived from grades, so it re-resolves on its next read — the
    same path a teardown grade takes. A SCRAP grade scraps the component.

    `note` replaces the "Finding applied" wording when nobody decided — a finding the
    check pre-approves applies itself (`repair_routing.auto_apply_pre_approved`).
    """
    from Tracker.services.reman.harvested_component import scrap_component

    if not component.proposed_grade:
        raise ValidationError(f"{component} has no finding waiting.")
    old, new = component.condition_grade, component.proposed_grade
    note = (f"{note or 'Finding applied'} ({_stamp(user)}): grade {old} → {new}. "
            f"{component.proposed_finding}")
    with transaction.atomic():
        if new == 'SCRAP':
            # Out of any unit first (the as-built shows it came out), and its stock part
            # scrapped with it — refused for a unit that has already gone.
            _scrap_out_of_units(component, user, note)
        component.condition_grade = new
        component.condition_notes = f"{component.condition_notes}\n{note}".strip()
        _clear(component)
        component.save(update_fields=[
            'condition_grade', 'condition_notes',
            'proposed_grade', 'proposed_finding', 'proposed_by', 'proposed_at', 'updated_at'])
        if new == 'SCRAP' and not component.is_scrapped:
            scrap_component(component, user, reason=note)
    return component


def _scrap_out_of_units(component, user, reason: str) -> None:
    """A SCRAP finding on a component that's fitted, or accepted to stock (user ruling
    2026-12-15): in a unit still on the floor it comes out — removed on the as-built
    record with the finding as the reason, its slot open for a replacement — and the
    stock part it became is scrapped, never left in stock with a scrapped source. A unit
    that has gone refuses (remove_assembly_usage's own check: raise an RMA). It stayed
    fitted, and in stock, as though nothing had been found (reman hunt round 2, 7)."""
    from Tracker.models import AssemblyUsage, PartsStatus
    from Tracker.services.mes.assembly_usage import remove_assembly_usage
    from Tracker.services.reman.harvested_component import fitted_usage
    part = component.component_part if component.component_part_id else None
    usages = [u for u in (
        fitted_usage(component),
        AssemblyUsage.objects.installed().filter(component=part).first()  # tenant-safe: .objects auto-scopes
        if part is not None else None) if u is not None]
    for usage in usages:
        remove_assembly_usage(usage, user, reason=reason)   # refuses a unit that has gone
    if part is not None:
        part.refresh_from_db()
        if part.part_status != PartsStatus.SCRAPPED:
            from Tracker.services.mes.part_status import scrap_part
            scrap_part(part, reason=reason, user=user)


def dismiss_finding(component, *, user, reason: str):
    """A lead turns the finding down; the grade stays. The reason is kept."""
    if not component.proposed_grade:
        raise ValidationError(f"{component} has no finding waiting.")
    if not (reason or '').strip():
        raise ValidationError("Give a reason for dismissing the finding.")
    note = (f"Finding dismissed ({_stamp(user)}): proposed grade "
            f"{component.proposed_grade} — {component.proposed_finding}. Reason: {reason.strip()}")
    component.condition_notes = f"{component.condition_notes}\n{note}".strip()
    _clear(component)
    component.save(update_fields=[
        'condition_notes', 'proposed_grade', 'proposed_finding', 'proposed_by',
        'proposed_at', 'updated_at'])
    return component


def record_findings_from_capture(step_execution, rows: list[dict], user) -> dict:
    """The DWI capture: one row per component found worse. All or nothing.

    Each row names one of THIS unit's own harvested components; the core is reached
    through the step execution's part (a core is a part).

    A finding whose repair this check pre-approves applies at once — that is the
    process's standing authorisation. Anything else (not pre-approved, scrap, or no
    repair offered here) waits for a lead, and the unit holds at the check meanwhile.
    """
    from Tracker.models import HarvestedComponent
    from Tracker.services.reman.core_steps import core_of

    core = core_of(step_execution.part) if step_execution.part_id else None
    if core is None:
        raise ValidationError("A rebuild finding is recorded on a core — a part playing a core role.")
    from Tracker.services.reman.repair_routing import auto_apply_pre_approved

    ids, applied, proposed_at = [], [], {}
    with transaction.atomic():
        for idx, row in enumerate(rows):
            component = HarvestedComponent.objects.filter(  # tenant-safe: .objects auto-scopes to the request tenant
                pk=row.get('harvested_id'), core=core, archived=False).first()
            if component is None:
                raise ValidationError(f"row {idx}: not one of this unit's own components.")
            try:
                record_finding(component, grade=row.get('grade'),
                               finding=row.get('finding', ''), user=user)
            except ValidationError as exc:
                raise ValidationError(f"row {idx}: {' '.join(exc.messages)}") from exc
            ids.append(str(component.id))
            # Which proposal is this capture's: a void tells it from a later one by this.
            proposed_at[str(component.id)] = component.proposed_at.isoformat()
            if auto_apply_pre_approved(component, step_execution, user):
                applied.append(str(component.id))
    return {'harvested_component_ids': ids, 'applied_component_ids': applied,
            'proposed_at': proposed_at}


def finding_pending_from(component, capture: dict) -> bool:
    """Whether the finding waiting on `component` is the one `capture` (a rebuild-finding
    capture's recorded result) raised — not a later capture's. A capture recorded before
    `proposed_at` was kept is matched by its row's grade and finding."""
    if not component.proposed_grade or str(component.id) in set(
            capture.get('applied_component_ids') or []):
        return False
    stamped = (capture.get('proposed_at') or {}).get(str(component.id))
    if stamped:
        return component.proposed_at is not None and component.proposed_at.isoformat() == stamped
    row = next((r for r in capture.get('rows') or []
                if str(r.get('harvested_id')) == str(component.id)), None)
    return row is not None and row.get('grade') == component.proposed_grade \
        and (row.get('finding') or '').strip() == component.proposed_finding


def has_moved_on(component) -> bool:
    """A rebuild finding raised on `component` — waiting, or applied (its grade changed
    on the record): it has moved on from its teardown capture."""
    from Tracker.services.reman.rebuild import _APPLIED_FINDING
    if component.proposed_grade:
        return True
    return any(_APPLIED_FINDING.search(line.strip())
               for line in (component.condition_notes or '').splitlines())
