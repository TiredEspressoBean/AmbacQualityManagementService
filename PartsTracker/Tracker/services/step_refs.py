"""Naming a step in a spreadsheet: `Process > Step`.

A step's name alone rarely identifies it — "Assembly" and "Final inspection" appear in
most processes — so a file that names steps (a training requirement, a changeover, a
fixture's steps) writes them qualified by a process that contains them:

    Pump Build > Assembly

An import accepts that form, a step's ID, or a bare name when exactly one step has it.
An export writes the qualified form, so what it writes imports back — and a step only a
draft has by its ID, since the qualified form means the version in force.
"""
from __future__ import annotations

from typing import Dict, Iterable, Optional
from uuid import UUID

from rest_framework import serializers

SEPARATOR = ' > '


def step_refs(step_ids: Iterable) -> Dict:
    """`{step_id: "Process > Step"}` for each step, in two queries.

    The process named is one containing the step — the current version by preference,
    then by name — so the reference resolves back to this step. A step in no process
    is written by its name alone.
    """
    from Tracker.models import ProcessStep, Steps

    ids = [i for i in set(step_ids) if i is not None]
    if not ids:
        return {}
    names = dict(Steps.objects.filter(id__in=ids).values_list('id', 'name'))  # tenant-safe: .objects auto-scopes
    chosen: Dict = {}
    in_force: set = set()
    rows = (ProcessStep.objects.filter(step_id__in=ids)  # tenant-safe: narrowed to steps read through the scoped manager above
            .order_by('-process__is_current_version', 'process__name')
            .values_list('step_id', 'process__name', 'process__status'))
    for step_id, process_name, status in rows:
        # Named by a process in force when it has one: a current draft's name resolves
        # to the draft's copy of the step (resolve_step_ref reads the in-force version).
        if status != 'DRAFT':
            if step_id not in in_force:
                chosen[step_id] = process_name
            in_force.add(step_id)
        else:
            chosen.setdefault(step_id, process_name)
    # A step only a draft has (a change request's copy, or one new to the draft) is
    # written by its ID: "Process > Step" means the version in force, so the name would
    # import back as the in-force step (ruling 12/29).
    return {i: (str(i) if i in chosen and i not in in_force
                else f"{chosen[i]}{SEPARATOR}{names[i]}" if i in chosen else names[i])
            for i in ids if i in names}


def step_ref(step) -> Optional[str]:
    """The `Process > Step` reference for one step (None for None)."""
    if step is None:
        return None
    return step_refs([step.pk]).get(step.pk)


def resolve_step_ref(value, what: str = 'step'):
    """The step `value` names, or a ValidationError saying why not.

    Accepts a step ID, `Process > Step`, or a bare step name that exactly one current
    step has. `what` names the column in the error.
    """
    from Tracker.models import Processes, ProcessStep, Steps

    raw = str(value).strip()
    if not raw:
        return None
    steps = Steps.objects.filter(archived=False)  # tenant-safe: .objects auto-scopes
    try:
        # An ID is exact: a process may use a pinned older step version, so it isn't
        # moved to the newest one.
        found = steps.filter(id=UUID(raw)).first()
        if found:
            return found
        raise serializers.ValidationError({what: f"No step has the ID {raw}."})
    except ValueError:
        pass

    if SEPARATOR in raw:
        process_name, step_name = (p.strip() for p in raw.split(SEPARATOR, 1))
        # The process's CURRENT version only — never a non-current one standing in (a
        # deleted process's line is gone). Its steps may be pinned older step versions
        # (steps are shared across process versions), so steps aren't filtered by version.
        processes = Processes.objects.active_current().filter(  # tenant-safe: .objects auto-scopes
            name__iexact=process_name)
        if not processes.exists():
            raise serializers.ValidationError({what: f"No process is called '{process_name}'."})
        # A change request's draft is current beside the version in force, under the same
        # name: the name means the version in force (its steps, not the draft's copies),
        # and a draft alone only when it's all there is.
        in_force = processes.exclude(status='DRAFT')
        if not in_force.exists():
            # A superseding revision draft is the only CURRENT row; the version still in
            # force is its approved predecessor.
            in_force = Processes.objects.filter(  # tenant-safe: .objects auto-scopes
                pk__in=processes.values('previous_version_id'), status='APPROVED', archived=False)
        if in_force.exists():
            processes = in_force
        in_process = steps.filter(
            id__in=ProcessStep.objects.filter(process__in=processes).values('step_id'),  # tenant-safe: scoped by the processes above
            name__iexact=step_name)
        found = list(in_process[:2])
        if not found:
            raise serializers.ValidationError(
                {what: f"'{process_name}' has no step called '{step_name}'."})
        if len(found) > 1:
            raise serializers.ValidationError(
                {what: f"'{process_name}' has more than one step called '{step_name}'. Use its ID."})
        return found[0]

    # A bare name finds a CURRENT step only: an old version keeps the name it had, and a
    # step renamed since must not resolve to its superseded row.
    named = steps.filter(name__iexact=raw, is_current_version=True)
    found = list(named[:2])
    if not found:
        raise serializers.ValidationError({what: f"No step is called '{raw}'."})
    if len(found) > 1:
        raise serializers.ValidationError({what: (
            f"More than one step is called '{raw}'. Name it with its process — "
            f"'<process>{SEPARATOR}{raw}' — or use its ID.")})
    return found[0]
