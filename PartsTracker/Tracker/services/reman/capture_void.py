"""Voiding a reman capture takes back what the capture made (DWI hunt round 2, D2).

A teardown's harvested-component capture creates HarvestedComponent rows (and scraps
the SCRAP-graded ones); a rebuild check's finding capture proposes grades on them; a
rebuild's install capture fits components into the unit. Voided and left in place, the
re-capture made them all again — duplicate components on the core, SCRAP scrapped twice
— or was refused outright ("already installed in this unit").

Archiving a record handles what points at it: so a void retires the rows its capture
made, and the re-capture starts clean. A row that has moved on since — accepted into
stock, fitted into a unit, a finding a lead (or the check's pre-approval) already
decided — can't be taken back without leaving the record wrong, so the void is refused
with what to do instead.

The capture's response row (SubstepResponse) is the link: each one keeps the ids its
capture created.
"""
from __future__ import annotations

from django.core.exceptions import ValidationError

REMAN_KINDS = ("harvested_components", "rebuild_finding", "component_install")


def retract_capture(completion, user, reason: str) -> None:
    """Take back what `completion`'s reman captures made, or refuse the void. Checks
    every row before changing any, so a refusal leaves everything as it was. Called by
    report_supersede.void_completion, inside its transaction."""
    from Tracker.models import AssemblyUsage, HarvestedComponent, SubstepResponse

    if not completion.step_execution_id or not completion.substep_id:
        return
    responses = list(SubstepResponse.objects.filter(  # tenant-safe: keyed to a scoped execution
        step_execution_id=completion.step_execution_id, substep_id=completion.substep_id,
        kind__in=REMAN_KINDS))
    if not responses:
        return

    harvested, findings, installs = [], [], []
    for sr in responses:
        data = sr.value_json or {}
        if sr.kind == "harvested_components":
            for c in HarvestedComponent.objects.filter(  # tenant-safe: .objects auto-scopes
                    pk__in=data.get("harvested_component_ids") or [], archived=False):
                if c.component_part_id:
                    raise ValidationError(
                        f"{c} was accepted into stock as {c.component_part}; the teardown "
                        "can't be voided under it. Correct the component's record instead.")
                fitted = (AssemblyUsage.objects.installed()  # tenant-safe: .objects auto-scopes
                          .filter(component_harvested=c)
                          .select_related("assembly").first())
                if fitted is not None:
                    raise ValidationError(
                        f"{c} is fitted in {fitted.assembly}; remove it there before voiding "
                        "the teardown that recorded it.")
                # A rebuild finding raised on it since — waiting or applied: it has moved
                # on from the teardown that recorded it (reman hunt round 2, 11).
                from Tracker.services.reman.findings import has_moved_on
                if has_moved_on(c):
                    raise ValidationError(
                        f"{c} has a rebuild finding on record since; the teardown that "
                        "recorded it can't be voided under it.")
                harvested.append(c)
        elif sr.kind == "rebuild_finding":
            from Tracker.services.reman.findings import finding_pending_from
            for c in HarvestedComponent.objects.filter(  # tenant-safe: .objects auto-scopes
                    pk__in=data.get("harvested_component_ids") or [], archived=False):
                # THIS capture's finding still waiting — not whatever is waiting on the
                # component now: voiding an old capture wiped a newer capture's pending
                # finding and lifted its repair hold (reman hunt round 2, 11).
                if not finding_pending_from(c, data):
                    raise ValidationError(
                        f"The finding on {c} has been decided (applied, dismissed or "
                        "replaced by a later one); the capture that raised it can't be "
                        "voided under the decision.")
                findings.append(c)
        elif sr.kind == "component_install":
            installs.extend(AssemblyUsage.objects.installed().filter(  # tenant-safe: .objects auto-scopes
                pk__in=data.get("assembly_usage_ids") or []))

    why = f"Capture voided: {reason}".strip()
    from Tracker.services.mes.assembly_usage import remove_assembly_usage
    for usage in installs:
        remove_assembly_usage(usage, user, reason=why)   # refuses a unit that has left
    from Tracker.services.reman.findings import _clear
    for c in findings:
        _clear(c)
        c.save(update_fields=["proposed_grade", "proposed_finding", "proposed_by",
                              "proposed_at", "updated_at"])
    for c in harvested:
        c.archived = True
        c.save(update_fields=["archived", "updated_at"])
