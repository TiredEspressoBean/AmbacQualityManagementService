"""Part step-remapping for process-change migration.

When a WorkOrder migrates to a new process version, each in-flight part must be
re-pointed from its current (old-version) step to the corresponding step in the
new version. Steps carry a stable ``identity_id`` copied across versions, so the
correspondence is simply the new-version step that shares the part's step's
``identity_id``:

- **Match found** (same row = unchanged, or a newer row = modified) → port the
  part over (a no-op when the row is unchanged).
- **No match** → the step was removed in the new version; the part is *stranded*
  and the caller must supply a resolution (RELOCATE / HOLD / SCRAP) or the whole
  migration is rejected (``StrandedPartsNeedResolution``).
"""
from __future__ import annotations

from typing import Any

from Tracker.models import Parts, PartsStatus

# Parts in these statuses are settled and not remapped: every end status. A shipped or
# stocked unit left at a removed step counted as stranded, so its SCRAP aborted the
# migration and its HOLD raised an NCR on a unit at the customer (review 2026-11-30).
from Tracker.services.mes.parts import TERMINAL_PART_STATUSES as _SETTLED  # noqa: E402

# Resolution actions for a part stranded at a removed step.
RELOCATE = "RELOCATE"  # move the part to a chosen surviving step in the new version
HOLD = "HOLD"          # quarantine the part for manual routing; clear its step
SCRAP = "SCRAP"        # scrap the part (terminal); clear its step


class StrandedPartsNeedResolution(ValueError):
    """A migration would strand parts at removed steps with no resolution.

    ``.stranded`` is a list of ``{part_id, wo_id, step_id, step_name}`` — the
    parts the user must resolve before the migration can complete.
    """

    def __init__(self, stranded: list[dict[str, Any]]):
        self.stranded = stranded
        super().__init__(
            f"{len(stranded)} part(s) sit at a step removed in the new process "
            f"version and need a resolution (RELOCATE / HOLD / SCRAP)."
        )


def _new_steps_by_identity(new_process) -> dict:
    return {ps.step.identity_id: ps.step for ps in new_process.process_steps.all()}


def _in_flight_parts(wo):
    return (
        Parts.objects.live().filter(work_order=wo)
        .exclude(part_status__in=_SETTLED)
        .select_related("step")
    )


def _stranded_info(part, wo) -> dict[str, Any]:
    return {
        "part_id": str(part.id),
        "wo_id": str(wo.id),
        "step_id": str(part.step_id),
        "step_name": part.step.name,
        # A core scrapped here says why, and on a destroy order how it was destroyed —
        # set for every stranded part at once (_mark_cores).
        "is_core": False,
        "core_destroy_required": False,
    }


def _mark_cores(stranded: list) -> list:
    """`is_core` / `core_destroy_required` on stranded rows, in two queries for them all
    rather than two a row (sweep 2026-12-15, a sibling of the disposition list)."""
    from Tracker.models import Core
    from Tracker.services.reman.core import parts_needing_destruction
    ids = {row["part_id"] for row in stranded}
    if not ids:
        return stranded
    cores = {str(p) for p in Core.objects.filter(part_id__in=ids).values_list('part_id', flat=True)}  # tenant-safe: .objects auto-scopes
    destroy = {str(p) for p in parts_needing_destruction(ids)}
    for row in stranded:
        row["is_core"] = row["part_id"] in cores
        row["core_destroy_required"] = row["part_id"] in destroy
    return stranded


def classify_parts_for_migration(wo, new_process) -> dict:
    """Split a WO's in-flight parts into portable vs stranded for a migration to
    ``new_process``. Read-only — drives the migration-picker UI so it can prompt
    for resolutions on the stranded parts."""
    by_identity = _new_steps_by_identity(new_process)
    portable, stranded = 0, []
    for part in _in_flight_parts(wo):
        if part.step_id is None:
            continue  # not started at a step yet — nothing to remap
        if part.step.identity_id in by_identity:
            portable += 1
        else:
            stranded.append(_stranded_info(part, wo))
    return {"portable_count": portable, "stranded": _mark_cores(stranded)}


def remap_workorder_parts(wo, new_process, resolutions: dict | None, *, user=None,
                          why: str = "a process change") -> list[dict]:
    """Re-point a migrating WO's in-flight parts to ``new_process``.

    Ports every part whose step survives (matched by ``identity_id``; unchanged
    steps are a no-op), and applies the supplied resolution to each part stranded
    at a removed step. Returns the list of stranded parts that had **no**
    resolution — the caller aborts the migration if it is non-empty.

    ``resolutions`` maps ``str(part_id)`` → ``{"action": RELOCATE|HOLD|SCRAP,
    "target_step_id": <id>}`` (``target_step_id`` required for RELOCATE).
    """
    by_identity = _new_steps_by_identity(new_process)
    resolutions = resolutions or {}
    unresolved: list[dict] = []

    for part in _in_flight_parts(wo):
        if part.step_id is None:
            continue
        target = by_identity.get(part.step.identity_id)
        if target is not None:
            if part.step_id != target.id:  # modified step → real move
                # Onto the step's new version: judged for sampling there (round 4, 6).
                from Tracker.services.mes.parts import arrive_at_step
                arrive_at_step(part, target)
            continue
        # Stranded at a step removed in the new version.
        res = resolutions.get(str(part.id))
        if not res:
            unresolved.append(_stranded_info(part, wo))
            continue
        _apply_resolution(part, res, by_identity, user=user, why=why)

    return _mark_cores(unresolved)


def _held_by_an_ncr(part) -> bool:
    """Quarantined under an open NCR whose decision for it isn't made yet (or that has
    its failed record and no decision at all)."""
    from Tracker.models import QuarantineDisposition
    from Tracker.services.qms.ncr import open_ncr_for_part
    if part.part_status != PartsStatus.QUARANTINED:
        return False
    ncr = open_ncr_for_part(part)
    if ncr is None:
        return False
    return not (QuarantineDisposition.objects  # tenant-safe: keyed to an in-tenant part
                .filter(part=part, ncr=ncr, archived=False).exclude(current_state='CLOSED')
                .exclude(disposition_type='').exists())


def _apply_resolution(part, res: dict, by_identity: dict, *, user=None,
                      why: str = "a process change") -> None:
    """A stranded unit goes through the paths any unit does (user ruling 2026-11-30):
    HOLD raises (or joins) an NCR that holds it and says why; SCRAP is a scrap with its
    reason. Both end the visit it was on. Set directly, they left no NCR, no reason, the
    old visit open and the work order uncompleted."""
    action = (res.get("action") or "").upper()
    if action == RELOCATE:
        target_id = str(res.get("target_step_id") or "")
        target = next(
            (s for s in by_identity.values() if str(s.id) == target_id), None
        )
        if target is None:
            raise ValueError(
                f"RELOCATE target_step_id {target_id!r} is not a step in the new "
                f"process version."
            )
        # The one movement rule: the visit at the removed step closes and the move is
        # logged — a bare write left it open (sibling of reman hunt 2026-12-09, H2).
        from Tracker.services.mes.parts import place_part_at_step
        place_part_at_step(part, target, user=user, reason=f"Relocated by {why}")
    elif action == HOLD:
        from Tracker.services.mes.parts import end_open_executions
        from Tracker.services.qms.ncr import raise_ncr_for_parts
        # Raised while it still sits at the removed step, so the record says where. It
        # joins the NCR already holding it only when one is: a decided disposition (a
        # unit in rework, say) holds nothing, and joining it left the unit unheld with
        # the change unnamed (review 2026-11-30).
        if not _held_by_an_ncr(part):
            raise_ncr_for_parts(
                [part], user=user,
                description=f"Held by {why}: the step it was at ({part.step.name}) was "
                            f"removed from the new version.")
        part.refresh_from_db()
        end_open_executions(part)
        part.step = None
        part.save(update_fields=["step", "updated_at"])
    elif action == SCRAP:
        from Tracker.services.mes.part_status import scrap_part
        # The scrap action: its reason recorded, the visit ended, the work order
        # cascaded; a core scraps through its stage.
        scrap_part(part, user=user,
                   reason=f"Scrapped by {why}: the step it was at ({part.step.name}) was "
                          f"removed from the new version.",
                   # A core says why (and, on a destroy order, how it was destroyed).
                   core_scrap={'category': res.get('category'),
                               'destruction': res.get('destruction')})
        part.refresh_from_db()
        part.step = None
        part.save(update_fields=["step", "updated_at"])
    else:
        raise ValueError(
            f"Unknown stranded-part resolution action: {res.get('action')!r} "
            f"(expected {RELOCATE} / {HOLD} / {SCRAP})."
        )
