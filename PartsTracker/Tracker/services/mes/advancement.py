"""
Lot-cohesion advancement engine.

`try_advance_lot(work_order_id, step_id)` is the new public surface for
moving parts forward. It's idempotent and fired reactively from every
state-changing event (substep completion, batch seal, part split,
override approval). The legacy `advance_part_step(part)` stays as the
private helper that actually performs per-part advancement; this engine
sequences cohort-vs-split decisions on top of it.

Lot-cohesion rule: non-split parts at the same (WorkOrder, Step) advance
together or not at all. Split parts at the same (WO, Step) each advance
solo when their own gate clears. The two paths are evaluated
independently in one engine call.

Design reference: `scratch_advancement_gate.py` (all 28 cases) and
`Documents/DIGITAL_WORK_INSTRUCTIONS_DESIGN.md`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone

from Tracker.utils.tenant_context import tenant_context
from Tracker.services.qms.first_piece import note_ready_for_buyoff

if TYPE_CHECKING:
    from Tracker.models import Parts, Steps, WorkOrder

logger = logging.getLogger(__name__)


@dataclass
class LotAdvanceResult:
    status: str  # 'advanced' | 'blocked' | 'noop' | 'halted'
    reason: str = ''
    parts_advanced: list[str] = field(default_factory=list)
    blockers_by_part: dict[str, list[str]] = field(default_factory=dict)
    split_parts_advanced: list[str] = field(default_factory=list)
    split_parts_blocked: dict[str, list[str]] = field(default_factory=dict)


_MAX_CASCADE_DEPTH = 10

# acting_part_id for a lead's push of the whole lot (/advance_lot): it acts for every unit
# at the step it names.
LOT = '*'


def try_advance_lot(
    *,
    work_order_id: str,
    step_id: str,
    tenant_id: str,
    operator=None,
    _depth: int = 0,
    acting_part_id: str | None = None,
    reason: str = '',
) -> LotAdvanceResult:
    """Idempotent advancement attempt for the lot at (work_order, step).

    Synchronous. Handles both the cohort (non-split parts at this WO+step,
    advanced all-or-none) and split parts at the same (WO, step) (each
    evaluated individually).

    `acting_part_id`: the unit an operator is completing now (complete_step), or LOT for
    a lead's push of the whole lot (/advance_lot). Its work here is recorded by that act;
    every other unit must have had its work recorded (gates.release_blockers, N9). The
    cascade never acts. `reason`: why a lead pushed it, recorded with them on each move
    from this step.

    Bounded synchronous cascade: after a successful cohort advance, recurse into
    each next step in the same request; a step with work content holds the units
    that arrive there until their work is recorded, so only a pass-through moves
    them on. Cap at `_MAX_CASCADE_DEPTH` to prevent
    runaway in a misconfigured process flow. This lets pass-through
    steps (release-to-next-station, in-transit, etc.) advance without
    requiring a separate operator action.

    Safe to call multiple times; no-op when the lot has already moved
    or no parts are present.
    """
    from Tracker.models import Steps, WorkOrder, WorkOrderStatus

    with tenant_context(tenant_id):
        try:
            wo = WorkOrder.objects.get(id=work_order_id)
        except WorkOrder.DoesNotExist:
            return LotAdvanceResult(status='noop', reason='work_order_not_found')

        if movement_frozen(wo):
            return LotAdvanceResult(
                status='halted',
                reason=f"workorder_status={wo.workorder_status}",
            )

        try:
            step = Steps.objects.get(id=step_id)  # tenant-safe: scoped by the enclosing tenant_context(tenant_id)
        except Steps.DoesNotExist:
            return LotAdvanceResult(status='noop', reason='step_not_found')

        # Serialize concurrent advancement of the same (WO, step). The cohort
        # read inside _evaluate_and_advance takes SELECT ... FOR UPDATE on the
        # part rows; this transaction holds those locks across gate-check AND
        # advance, so two simultaneous movers (operator complete_step, batch
        # seal, the async advance_lot_task, reactive events) can't both act on
        # the same stale snapshot and double-advance / duplicate StepExecution
        # + traveler rows. The second mover blocks here, then re-reads the
        # post-move state and correctly no-ops. The cascade below recurses
        # OUTSIDE this block, so each step locks → commits → releases in turn
        # (no lock held across steps, no deadlock).
        with transaction.atomic():
            pushed_at = timezone.now()
            result = _evaluate_and_advance(wo=wo, step=step, operator=operator,
                                           acting=str(acting_part_id) if acting_part_id else None)
            moved = list(result.parts_advanced) + list(result.split_parts_advanced)
            if reason and moved:
                from Tracker.models import StepTransitionLog
                StepTransitionLog.objects.filter(  # tenant-safe: within tenant_context
                    part_id__in=moved, timestamp__gte=pushed_at).update(
                    reason=reason, authorized_by=operator)

        # Bounded synchronous cascade: if anything advanced, walk forward
        # through any pass-through steps until one needs operator work. Each
        # iteration runs the full gate; the cascade halts naturally on blockers.
        advanced_ids = list(result.parts_advanced) + list(result.split_parts_advanced)
        if result.status == 'advanced' and advanced_ids and _depth < _MAX_CASCADE_DEPTH:
            from Tracker.models import Parts
            # Advanced parts may have routed to DIFFERENT next steps (a decision
            # step branches per part), so cascade EACH distinct next step — not
            # just the first part's — or parts on the other branches stall until
            # the next event.
            next_step_ids = {
                str(p.step_id)
                for p in Parts.objects.filter(id__in=advanced_ids)
                if p.step_id
            }
            for next_step_id in next_step_ids:
                next_result = try_advance_lot(
                    work_order_id=work_order_id,
                    step_id=next_step_id,
                    tenant_id=tenant_id,
                    operator=operator,
                    _depth=_depth + 1,
                )
                # Merge ALL four collections from every cascade level — advances
                # and blockers — so the caller sees the full walk. Previously we
                # only merged `parts_advanced`, silently dropping split-part
                # advances and any blockers a cascade step reported (e.g. parts
                # that reached the next step but were then blocked on FPI /
                # sampling / measurement). That left the caller unable to
                # explain why a part didn't move further than it did.
                if next_result.parts_advanced:
                    result.parts_advanced = list(
                        set(result.parts_advanced) | set(next_result.parts_advanced)
                    )
                if next_result.split_parts_advanced:
                    result.split_parts_advanced = list(
                        set(result.split_parts_advanced) | set(next_result.split_parts_advanced)
                    )
                if next_result.blockers_by_part:
                    # Merge dicts; if the same part appears at multiple levels
                    # (shouldn't happen in practice — a part is at exactly one
                    # step), the latest cascade level wins.
                    result.blockers_by_part = {
                        **result.blockers_by_part, **next_result.blockers_by_part,
                    }
                if next_result.split_parts_blocked:
                    result.split_parts_blocked = {
                        **result.split_parts_blocked, **next_result.split_parts_blocked,
                    }
            # Recompute the top-level status from the merged collections. A
            # cascade level that only added blockers (no advances) must not
            # flip the top-level from 'advanced' to 'blocked' — the earlier
            # levels DID advance parts, so 'advanced' remains correct. But if
            # nothing advanced at any level (shouldn't happen given the entry
            # condition, but defensively) and blockers exist, keep 'blocked'.
            if result.parts_advanced or result.split_parts_advanced:
                result.status = 'advanced'
            elif result.blockers_by_part or result.split_parts_blocked:
                result.status = 'blocked'
        elif result.status == 'advanced' and advanced_ids and _depth >= _MAX_CASCADE_DEPTH:
            # Don't truncate silently: a >cap chain of pass-through steps leaves
            # parts mid-walk until the next event re-fires advancement.
            logger.warning(
                "Advancement cascade hit the depth cap (%d) at wo=%s step=%s; "
                "remaining pass-through steps will advance on the next event.",
                _MAX_CASCADE_DEPTH, work_order_id, step_id,
            )

        return result


def movement_frozen(wo) -> str | None:
    """Why nothing on work order `wo` may move on now (on hold, ended), or None. The one
    rule for every mover — the lot engine, Release, a staged lot's sweep: Release moved a
    unit on while its order was on hold (shop-floor hunt 2026-12-08, O)."""
    from Tracker.models import WorkOrderStatus
    if wo is None or wo.is_working:
        return None
    return f"{wo.ERP_id} is {wo.get_workorder_status_display().lower()}"


def lot_moves_per_part(step) -> bool:
    """Whether the lot engine moves `step`'s lot unit by unit rather than all-or-none:
    a batch-scope substep (each load on its own), a PER_PART step, or a lot step with a
    pass threshold below 1 (each cleared unit staged on its own; user ruling 2026-12-08).
    The one answer to "which branch" — Release asked a copy that didn't know the
    threshold, and stranded a held unit (shop-floor close-out 2026-12-09)."""
    from Tracker.models import Substep, SubstepScope
    if getattr(step, 'part_advancement_mode', 'COHORT') == 'PER_PART':
        return True
    if (getattr(step, 'requires_batch_completion', False)
            and step.pass_threshold is not None and step.pass_threshold < 1):
        return True
    return Substep.objects.filter(step=step, scope=SubstepScope.BATCH, archived=False).exists()


def moves_with_its_lot(part) -> bool:
    """Lock-step: the part's step moves its lot all-or-none and the part hasn't been
    split off it."""
    step = part.step
    if step is None or part.work_order_id is None or part.split_from_lot:
        return False
    return not lot_moves_per_part(step)


def _not_started_note(part) -> str:
    return f"{part.ERP_id} hasn't been started at this step."


def _with_hold(part, blockers: list) -> list:
    """A held unit's blockers say it's held too: when another gate refuses it first, the
    hold was missing from the list and reappeared only once that gate cleared (walk
    2026-11-30)."""
    from Tracker.services.mes.parts import is_held_by_hand
    if is_held_by_hand(part):
        return list(blockers) + [_held_note(part)]
    return blockers


def _held_note(part) -> str:
    return (f"{part.ERP_id} is on hold. Its work here is recorded; it moves on when the "
            f"hold is released.")


def _evaluate_and_advance(
    *,
    wo: "WorkOrder",
    step: "Steps",
    operator,
    acting: str | None = None,
) -> LotAdvanceResult:
    from Tracker.models import Parts, PartsStatus
    from Tracker.services.mes.parts import (
        advance_part_step, TERMINAL_PART_STATUSES, is_held_by_hand,
    )

    # Terminal parts (scrapped/cancelled/shipped/…) are not live cohort
    # members — they must never block or be re-advanced. Exclude them so a
    # scrapped part left sitting at the step doesn't stall the lot (3c).
    #
    # select_for_update(of=('self',)) locks ONLY the matched Parts rows (not the
    # joined step/work_order/part_type), serializing concurrent advancement of
    # this (WO, step) — the caller wraps this in a transaction so the lock is
    # held across gate-check + advance. A second concurrent mover blocks on
    # these row locks, then re-reads the post-move state and no-ops.
    parts_at_step = list(
        Parts.objects.live().select_for_update(of=('self',))
        .filter(work_order=wo, step=step)
        .exclude(part_status__in=TERMINAL_PART_STATUSES)
        .select_related('step', 'work_order', 'part_type')
    )
    if not parts_at_step:
        return LotAdvanceResult(status='noop', reason='no_parts_at_step')

    # 4a — a MANUAL decision-point step doesn't auto-advance: a manager/lead
    # picks the routing branch via resolve_decision. The normal complete-step
    # flow (no decision_result) would raise inside get_next_step, so report it
    # as a blocker rather than letting it 500.
    if getattr(step, 'is_decision_point', False) and getattr(step, 'decision_type', '') == 'MANUAL':
        return LotAdvanceResult(
            status='blocked',
            reason='manual_decision_required',
            blockers_by_part={
                str(p.id): ['Manual decision required - a manager/lead must choose the routing branch']
                for p in parts_at_step
            },
        )

    # First Piece Inspection is enforced per-part by Steps.can_advance_from_step
    # (via get_fpi_status) in the cohort / batch / split paths below — that is
    # the single source of truth, so no separate FPI gate is needed here.

    cohort = [p for p in parts_at_step if not p.split_from_lot]
    split_parts = [p for p in parts_at_step if p.split_from_lot]

    result = LotAdvanceResult(status='noop')

    from Tracker.models import StepExecution

    # On a batch step the cohesion unit is the *batch* (a furnace/wash/
    # autoclave load), not the whole (WO, step) lot. Each load is captured and
    # sealed separately, and the per-part gate (substep_completion_blockers)
    # already clears a part only when ITS OWN sealed batch carries the batch
    # substep completion. So a batch step must advance per-part — one sealed
    # load moves on without waiting for the others — rather than all-or-none.
    # ----- Cohort path -----
    # The per-part branch (a batch step, a PER_PART step, a lot step with a pass
    # threshold below 1 — lot_moves_per_part) or the all-or-none one below.
    if cohort and lot_moves_per_part(step):
        # Per-part / per-load: advance every cohort part whose gate clears,
        # independently. A failed part doesn't hold up passing parts — the
        # failed one is dispositioned (routed to Rework) or held in
        # quarantine; the rest of the cohort moves on.
        from Tracker.services.mes.part_status import released_finished_visit
        staged = []
        for p in cohort:
            se = StepExecution.get_current_execution(p)
            finished = None
            if se is None:
                # No open visit, as on the all-or-none branch below: held, staged READY
                # (waiting for its lot — it read "hasn't been started"), released after
                # finishing (carried on from that visit — it was stranded), or not
                # started (shop-floor close-out 2026-12-09).
                if is_held_by_hand(p):
                    result.blockers_by_part[str(p.id)] = [_held_note(p)]
                    continue
                if p.part_status == PartsStatus.READY_FOR_NEXT_STEP:
                    staged.append(p)
                    continue
                finished = released_finished_visit(p)
                if finished is None:
                    result.blockers_by_part[str(p.id)] = [_not_started_note(p)]
                    continue
            else:
                can_advance, blockers = step.can_advance_from_step(se, wo, acted=acting in (LOT, str(p.id)))
                note_ready_for_buyoff(se, blockers)   # only the buy-off holds it: the hand-off to QA
                if not can_advance:
                    result.blockers_by_part[str(p.id)] = _with_hold(p, blockers)
                    continue
            try:
                with transaction.atomic():
                    if finished is not None:
                        # On from the visit it finished while held: no second draw.
                        outcome = advance_part_step(
                            p, operator=operator, skip_gate_check=True,
                            decision_result=finished.decision_result or None,
                            _resume_after_hold=True)
                    else:
                        outcome = advance_part_step(p, operator=operator, skip_gate_check=True,
                                                    finish_held=True)
                if outcome == "held":
                    result.blockers_by_part[str(p.id)] = [_held_note(p)]
                elif outcome == "marked_ready":
                    staged.append(p)   # done here; moves with its lot (decided below)
                else:
                    result.parts_advanced.append(str(p.id))
            except Exception as exc:  # noqa: BLE001
                logger.exception("Per-part advance failed for %s: %s", p.id, exc)
                result.blockers_by_part[str(p.id)] = [str(exc)]
        # Nobody left pending: the staged lot moves now, by its own engine (round 3, 2).
        swept = move_staged_lot(wo, step, operator)
        staged_ids = {str(p.id) for p in staged}
        result.parts_advanced.extend(pid for pid in swept if pid not in staged_ids)
        _report_staged(result, staged, step, wo)
        if result.parts_advanced:
            result.status = 'advanced'
        elif result.blockers_by_part:
            result.status = 'blocked'

    elif cohort:
        # Non-batch, COHORT step: classic lot cohesion — all-or-none. Use
        # for shared-context steps where the batch legitimately moves
        # together (a chemical bath cycle, a shared fixture setup). For
        # individually-inspected QA steps, set part_advancement_mode to
        # PER_PART on the Step definition instead.
        per_part_blockers: dict[str, list[str]] = {}
        from Tracker.services.mes.part_status import released_finished_visit
        held = []   # on a person's hold: done here or not, the lot waits for its release
        ready = []  # staged READY, its visit closed: the last one's lot sweep moves it
        done = {}   # released after finishing while held: moved on from that visit
        for p in cohort:
            se = StepExecution.get_current_execution(p)
            if se is None:
                finished = None if is_held_by_hand(p) else released_finished_visit(p)
                if is_held_by_hand(p):
                    held.append(p)   # its visit finished while held
                elif p.part_status == PartsStatus.READY_FOR_NEXT_STEP:
                    ready.append(p)
                elif finished is not None:
                    done[p.pk] = finished
                else:
                    per_part_blockers[str(p.id)] = [_not_started_note(p)]
                continue
            can_advance, blockers = step.can_advance_from_step(se, wo, acted=acting in (LOT, str(p.id)))
            note_ready_for_buyoff(se, blockers)   # only the buy-off holds it: the hand-off to QA
            if not can_advance:
                per_part_blockers[str(p.id)] = _with_hold(p, blockers)
            elif is_held_by_hand(p):
                # Its work is done: the visit finishes and the part stays held (user
                # ruling 2026-11-30). The lot moves with it once it's released. A
                # routing refusal is that part's blocker, not an error on someone
                # else's Complete.
                try:
                    with transaction.atomic():
                        advance_part_step(p, operator=operator, skip_gate_check=True,
                                          finish_held=True)
                except (ValueError, DjangoValidationError) as exc:   # round 4, 8's sibling
                    per_part_blockers[str(p.id)] = (list(exc.messages)
                                                    if isinstance(exc, DjangoValidationError)
                                                    else [str(exc)])
                    continue
                held.append(p)

        if held:
            # A held unit holds its lot, as any unfinished one does (lock-step; a manual
            # split is the way out — ruling 2026-10-21).
            names = ", ".join(sorted(p.ERP_id for p in held))
            for p in held:
                per_part_blockers[str(p.id)] = [_held_note(p)]
            for p in cohort:
                per_part_blockers.setdefault(str(p.id), [f"Lot held by {names} (on hold)"])

        if per_part_blockers:
            # A lock-step lot waits for its slowest part. When that is another context's
            # first piece (Day's pending first piece holding Night's passed parts), the
            # passed parts say so — never auto-split (user decision 2026-11-11, E).
            held_by = _first_piece_holding(cohort, per_part_blockers, step, wo)
            if held_by:
                for p in cohort:
                    per_part_blockers.setdefault(str(p.id), [f"Lot held by {held_by}"])
            result.status = 'blocked'
            result.blockers_by_part = per_part_blockers
        else:
            # A routing refusal (a decision with no data, a repair waiting on approval)
            # rolls the whole cohort back and is reported as the lot's blocker, as the
            # per-part paths do — not raised as a server error.
            advanced = []
            try:
                with transaction.atomic():
                    for p in cohort:
                        if p in ready:
                            continue   # moved by the lot sweep of the last one to finish
                        # 3d: the engine just gated every cohort part above, so
                        # skip the redundant per-part gate inside advance_part_step
                        # (it re-runs can_advance_from_step — the dominant cost).
                        current = p
                        if p.pk in done:
                            # On from the visit it finished while held: no second draw.
                            advance_part_step(
                                p, operator=operator, skip_gate_check=True,
                                decision_result=done[p.pk].decision_result or None,
                                _resume_after_hold=True)
                        else:
                            advance_part_step(p, operator=operator, skip_gate_check=True)
                        advanced.append(str(p.id))
            except (ValueError, DjangoValidationError) as exc:
                # A core parked awaiting authorisation refuses with a ValidationError
                # (reman.assert_workable): caught as the per-part and split branches catch
                # it, or every lot trigger raised and rolled back unrelated actions (shop
                # floor round 4, 8).
                result.status = 'blocked'
                result.blockers_by_part = {str(current.id): (
                    list(exc.messages) if isinstance(exc, DjangoValidationError) else [str(exc)])}
            else:
                # Every member staged READY and none pending (the one it waited for left
                # another way): nobody finished last, so the lot moves now (round 3, 2).
                for pid in move_staged_lot(wo, step, operator):
                    if pid not in advanced:
                        advanced.append(pid)
                result.parts_advanced.extend(advanced)
                result.status = 'advanced' if advanced else 'noop'

    # ----- Split path: each part evaluated solo -----
    for p in split_parts:
        se = StepExecution.get_current_execution(p)
        if se is None:
            # Released after finishing its visit here while held: on from that visit, as
            # the cohort path does (part_status.finished_visit_here, the one rule; shop
            # floor round 4, 7). The split path never asked, and read it as not started.
            from Tracker.services.mes.part_status import released_finished_visit
            finished = None if is_held_by_hand(p) else released_finished_visit(p)
            if finished is not None:
                try:
                    with transaction.atomic():
                        advance_part_step(p, operator=operator, skip_gate_check=True,
                                          decision_result=finished.decision_result or None,
                                          _resume_after_hold=True)
                    result.split_parts_advanced.append(str(p.id))
                except (ValueError, DjangoValidationError) as exc:
                    result.split_parts_blocked[str(p.id)] = (
                        list(exc.messages) if isinstance(exc, DjangoValidationError) else [str(exc)])
                continue
            result.split_parts_blocked[str(p.id)] = (
                [_held_note(p)] if is_held_by_hand(p) else [_not_started_note(p)])
            continue
        can_advance, blockers = step.can_advance_from_step(se, wo, acted=acting in (LOT, str(p.id)))
        note_ready_for_buyoff(se, blockers)   # only the buy-off holds it: the hand-off to QA
        if not can_advance:
            result.split_parts_blocked[str(p.id)] = _with_hold(p, blockers)
            continue
        try:
            with transaction.atomic():
                # Already gated immediately above — skip the redundant re-gate.
                outcome = advance_part_step(p, operator=operator, skip_gate_check=True,
                                            finish_held=True)
            if outcome == "held":
                result.split_parts_blocked[str(p.id)] = [_held_note(p)]
            elif outcome == "marked_ready":
                # Staged, not moved: said as it is (it read "advanced"; shop-floor hunt
                # 2026-12-08, L).
                result.split_parts_blocked[str(p.id)] = [f"{p.ERP_id} is waiting for its lot."]
            else:
                result.split_parts_advanced.append(str(p.id))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Split-part advance failed for %s: %s", p.id, exc)
            result.split_parts_blocked[str(p.id)] = [str(exc)]

    # Authoritative final status (supersedes the per-path assignments above):
    # 'advanced' if ANY part moved — cohort or split — since partial progress is
    # real progress, with the held parts surfaced in blockers_by_part /
    # split_parts_blocked. Without this, a partial batch advance that also had a
    # blocked sibling would mislabel itself 'blocked' even though parts moved.
    if result.parts_advanced or result.split_parts_advanced:
        result.status = 'advanced'
    elif result.blockers_by_part or result.split_parts_blocked:
        result.status = 'blocked'
    else:
        result.status = 'noop'

    return result


def move_staged_lot(wo, step, operator) -> list:
    """Move on the lot staged at `step` when none of its live lot-mates is still pending —
    every remaining member READY_FOR_NEXT_STEP with its visit closed. Returns the ids of
    the parts moved.

    The one home for "a staged lot moves": its own engine runs it on every pass
    (_evaluate_and_advance), and move_staged_lots_on loops it. A staged lot waited for
    "the last one to finish" — and when the member it waited for left another way (split
    off for rework, scrapped, released back to ready), nobody finished last and the lot
    stayed put for good (shop-floor round 3, 2). Each group of a part type moves from one
    member's finished visit — advance_part_step's own lot move, which takes every member
    where its own visit routed it; nothing is drawn a second time."""
    from Tracker.models import Parts, PartsStatus, StepExecution
    from Tracker.services.mes.parts import TERMINAL_PART_STATUSES, advance_part_step
    if not getattr(step, 'requires_batch_completion', False) or movement_frozen(wo):
        return []
    live = (Parts.objects.live()  # tenant-safe: .objects auto-scopes; scoped by the WO FK
            .filter(work_order=wo, step=step, split_from_lot=False)
            .exclude(part_status__in=TERMINAL_PART_STATUSES))
    moved = []
    for part_type_id in set(live.filter(part_status=PartsStatus.READY_FOR_NEXT_STEP)
                            .values_list('part_type_id', flat=True)):
        group = live.filter(part_type_id=part_type_id)
        if group.exclude(part_status=PartsStatus.READY_FOR_NEXT_STEP).exists():
            continue   # a lot-mate still pending: it moves the lot when it finishes
        ready = list(group.order_by('ERP_id'))
        carrier = ready[0]
        finished = (StepExecution.objects  # tenant-safe: keyed to an in-tenant part
                    .completed().filter(part=carrier, step=step)
                    .order_by('-visit_number').first())
        with transaction.atomic():
            advance_part_step(carrier, operator=operator, skip_gate_check=True,
                              decision_result=(finished.decision_result or None) if finished else None,
                              _resume_after_hold=True)
        still = set(Parts.objects.filter(pk__in=[p.pk for p in ready], step=step)  # tenant-safe: pks from this WO
                    .values_list('pk', flat=True))
        moved += [str(p.pk) for p in ready if p.pk not in still]
    return moved


def _first_piece_holding(cohort, blockers_by_part, step, wo) -> str:
    """'<context>'s first piece' when a part of the lot is held only by its context's
    pending first piece, for the parts it holds with it; '' otherwise."""
    if not step.has_gate('first_piece'):
        return ''
    for p in cohort:
        msgs = blockers_by_part.get(str(p.id)) or []
        if msgs and all(m.startswith("First Piece Inspection required") for m in msgs):
            label = step.get_fpi_status(wo, part=p).get('context_label') or ''
            return f"{label}'s first piece" if label else "the first piece"
    return ''


def _report_staged(result, staged, step, wo) -> None:
    """A part `advance_part_step` only staged (READY_FOR_NEXT_STEP on a step whose lot
    moves together) isn't "advanced": the toast said it moved when it hadn't (Operator
    walk 2026-10-21). One that a later lot-mate carried along did move. One still here
    is reported as waiting — naming who for, and the way out when that's a held part:
    the lot waits for its held member by design; splitting it off is the deliberate
    lever (PartSplitReason)."""
    from Tracker.models import Parts, PartsStatus
    from Tracker.services.mes.locations import HELD_PART_STATUSES

    if not staged:
        return
    still_here = set(Parts.objects.filter(  # tenant-safe: .objects auto-scopes; pks from the cohort
        pk__in=[p.pk for p in staged], step=step).values_list("pk", flat=True))
    for p in staged:
        if p.pk not in still_here:
            result.parts_advanced.append(str(p.id))
    waiting = [p for p in staged if p.pk in still_here]
    if not waiting:
        return
    from Tracker.services.mes.parts import TERMINAL_PART_STATUSES
    # The live cohort only, as advance_part_step counts it: never a scrapped part or one
    # already split off.
    pending = list(Parts.objects.live().filter(  # tenant-safe: .objects auto-scopes
        work_order=wo, step=step, part_type=waiting[0].part_type,
        split_from_lot=False,
    ).exclude(part_status=PartsStatus.READY_FOR_NEXT_STEP)
     .exclude(part_status__in=TERMINAL_PART_STATUSES).order_by("ERP_id"))
    held = [q for q in pending if q.part_status in HELD_PART_STATUSES]
    names = ", ".join(
        f"{q.ERP_id} ({q.get_part_status_display().lower()})" if q in held else q.ERP_id
        for q in pending[:4]) + (f" and {len(pending) - 4} more" if len(pending) > 4 else "")
    message = f"Done at {step.name} — the lot waits for {names or 'the rest of its parts'}."
    if held:
        message += f" Split {'it' if len(held) == 1 else 'them'} from the lot to let the rest move."
    for p in waiting:
        result.blockers_by_part[str(p.id)] = [message]

