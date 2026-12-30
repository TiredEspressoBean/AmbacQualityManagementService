"""
Operator dispatch (Layer 2).

Takes the Layer-1 machine schedule (`ScheduleResult` + `ScheduledTask`) as GIVEN
and assigns an operator to each attended LOT-operation. The solver writes one row per
part, but a WO's parts at one step ran as a single machine occupancy (one lot) and need
ONE operator, so dispatch groups those rows and assigns per lot — not per piece. This is
a fixed-time assignment problem, not a re-solve — start/end come straight from Layer 1.

Constraints:
- Capability: an operator may only take a step they are qualified for
  (`training.get_qualified_users_for_step` — TrainingRequirement at min level).
- One operator per task; one task per operator at a time. For full-attention steps
  the operator is tied to the whole machine interval; for load/unload steps only to
  the attended sub-interval at the front (front-loaded approximation), which lets one
  operator tend several machines whose load phases don't collide.
- Availability: an operator may only be assigned work during their rostered shift
  (`User.default_shift`) and never during their actual clock-out breaks (`TimeEntry`
  BREAK / LUNCH). An operator with no rostered shift is not dispatchable.

Objective: maximize priority-weighted coverage, then softly prefer an operator whose
primary work-center matches the step. Attended tasks that can't be covered (no
qualified operator free) are left unassigned and flagged, not dropped. A
coverage-preserving continuity polish then regroups assignments so an operator does
consecutive same-WO lots where possible.

The assignment is solved exactly with CP-SAT (per-operator no-overlap is a hard
constraint, so an operator is never double-booked). An earlier min-cost-flow
implementation was removed: a single-commodity flow cannot enforce per-operator
no-overlap with skill eligibility (the gadget could credit a lot to one operator while
advancing another), so it could double-book. CP-SAT models it correctly.

Follow-ons: per-operator load balancing, work-center eligibility as a hard gate,
multi-shift/rotation rostering (one shift per operator today), and consuming actual
setup/production TimeEntry for a live mid-shift re-dispatch.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta

from Tracker.services.scheduling import calendars, data
from Tracker.utils.tenant_context import tenant_context

_PRIORITY_WEIGHT = {1: 1000, 2: 500, 3: 100, 4: 25}   # URGENT, HIGH, NORMAL, LOW
_WC_MATCH_BONUS = 1                                    # << smallest coverage weight


def _off_shift_gaps(windows, H0, H) -> list[tuple]:
    """Minute intervals within [0, H] that fall OUTSIDE an operator's shift windows.
    Unlike machines, an operator with no windows is never available — empty windows
    yield the whole horizon as a gap."""
    mins = []
    for s, e in windows:
        ms = max(0, int((s - H0).total_seconds() // 60))
        me = min(H, int((e - H0).total_seconds() // 60))
        if ms < me:
            mins.append((ms, me))
    mins.sort()
    gaps, cursor = [], 0
    for s, e in mins:
        if s > cursor:
            gaps.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < H:
        gaps.append((cursor, H))
    return gaps


def _merge(intervals) -> list[tuple]:
    """Minute intervals merged where they overlap or touch: an operator's breaks and
    off-shift gaps are blocked time, and two overlapping blockers in one no-overlap
    constraint made the whole model INFEASIBLE (a break crossing the shift's end, a
    lunch during a calendar block)."""
    out: list[tuple] = []
    for s, e in sorted(i for i in intervals if i[0] < i[1]):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


@dataclass(frozen=True)
class DispatchSummary:
    schedule_id: object
    attended: int      # lot-operations needing an operator
    covered: int       # of those, assigned one (kept + filled)
    uncovered: int     # attended but nobody qualified was free
    kept: int = 0      # operators kept: running, frozen, pinned or chosen by hand
    filled: int = 0    # operators Dispatch assigned this run
    # 'ok', or why nothing was written: the solver found no assignment ('infeasible',
    # 'no_solution') — the board is left as it was rather than cleared.
    status: str = 'ok'


# Continuity reward tiers for the operator-sequence polish (dispatch).
_CONT_SAME_WO = 3     # strong: an operator's consecutive lots on the same work order
_CONT_SAME_STEP = 1   # weak: consecutive lots on the same step but a different WO


def _improve_continuity(covered: dict, lots: list, busy: dict | None = None) -> dict:
    """Coverage-preserving local search over the assignment: swap operators between
    two already-covered lots when it (a) stays feasible — the receiving operator is
    eligible and doesn't double-book — and (b) raises continuity (an operator doing
    back-to-back same-WO lots scores strongly, same-step lots weakly). Every swap keeps
    both lots covered, so coverage never drops. State is read from `covered` each time
    (the single source of truth), so it can't desync. `lots[i]['elig']` must contain
    only operators eligible AND available for lot i, so a swap can't place an operator
    off-shift or on a step they aren't qualified for."""

    by_op: dict = defaultdict(set)   # operator -> set of lot indices (kept in sync)
    for li, o in covered.items():
        by_op[o].add(li)

    def op_seq(o):
        return sorted(by_op[o], key=lambda li: lots[li]['s'])

    def op_score(o):
        seq, sc = op_seq(o), 0
        for a, b in zip(seq, seq[1:]):
            la, lb = lots[a], lots[b]
            if la['wo'] is not None and la['wo'] == lb['wo']:
                sc += _CONT_SAME_WO
            elif la['step'] == lb['step']:
                sc += _CONT_SAME_STEP
        return sc

    busy = busy or {}

    def feasible(o):
        # No overlap between its own lots, nor with the time it's already held on (kept
        # ops: running, pinned, chosen by hand) — a swap double-booked a kept operator.
        seq = op_seq(o)
        if not all(lots[a]['e'] <= lots[b]['s'] for a, b in zip(seq, seq[1:])):
            return False
        return not any(lots[li]['s'] < e and s < lots[li]['e'] for li in seq for s, e in busy.get(o, ()))

    def assign(li, o):
        by_op[covered[li]].discard(li)
        covered[li] = o
        by_op[o].add(li)

    keys = list(covered.keys())
    for _sweep in range(3):
        improved = False
        for a_pos in range(len(keys)):
            i = keys[a_pos]
            for b_pos in range(a_pos + 1, len(keys)):
                j = keys[b_pos]
                A, B = covered[i], covered[j]
                if A == B:
                    continue
                if B not in lots[i]['elig'] or A not in lots[j]['elig']:
                    continue
                before = op_score(A) + op_score(B)
                assign(i, B); assign(j, A)
                if feasible(A) and feasible(B) and op_score(A) + op_score(B) > before:
                    improved = True
                else:
                    assign(i, A); assign(j, B)   # revert
        if not improved:
            break
    return covered


def dispatch_operators(tenant, schedule=None, time_limit_seconds: int = 60) -> DispatchSummary | None:
    """Assign operators to a schedule's attended lot-operations (default: the active
    schedule); writes `assigned_operator` + `requires_operator` back.

    CP-SAT max-coverage matching: each attended lot needs one qualified operator, no
    operator is double-booked or scheduled off-shift / through a break; the objective
    maximizes priority-weighted coverage, then softly prefers a work-center match. A
    coverage-preserving continuity pass then regroups assignments toward same-WO
    operator continuity."""
    from ortools.sat.python import cp_model
    from Tracker.models import ScheduledTask, ScheduleResult
    from Tracker.services.training import get_qualified_users_for_step

    with tenant_context(str(tenant.id)):
        if schedule is None:
            schedule = ScheduleResult.objects.in_force().filter(tenant=tenant).first()
        if schedule is None:
            return None

        H0 = schedule.horizon_start
        H = max(1, int((schedule.horizon_end - H0).total_seconds() // 60))
        # A horizon anchored on the schedule (not "now") so re-dispatch of an older
        # schedule still lines its break windows up with the task minute axis.
        sched_horizon = data.HorizonData(
            start=H0, end=schedule.horizon_end, frozen_end=H0, slushy_end=H0)
        timings = data.get_step_timings(tenant)
        # Whether a step needs a person at all. Without this, dispatch decides from
        # TIMING alone: a step with no StepTiming row defaults to full attention, so an
        # outside-process operation — off at a vendor for a fortnight, `labor_model='off'`
        # — is judged to need an operator for its whole elapsed duration, then counted as
        # uncovered because nobody was assigned to stand at the plating shop. The solver
        # already gets this right (`requires_operator: lm != 'off'`); dispatch was
        # overwriting its answer.
        labor_models = data.get_step_labor_models(tenant)
        operators = data.get_dispatchable_operators(tenant)
        op_ids = {o.user_id for o in operators}
        op_primary = {o.user_id: o.primary_work_center_ids for o in operators}
        unavail = calendars.get_operator_unavailability(tenant, sched_horizon)
        op_windows = calendars.get_operator_shift_windows(tenant, sched_horizon)

        def _mins(dt):
            return max(0, min(H, int((dt - H0).total_seconds() // 60)))

        # Per-operator shift windows + breaks in minutes — used to filter continuity
        # eligibility to operators actually available for a lot's interval (CP-SAT
        # enforces the same via off-shift/break blockers on the assignment itself).
        win_min = {o: [(_mins(s), _mins(e)) for s, e in op_windows.get(o, [])] for o in op_ids}
        brk_min = {o: [(_mins(s), _mins(e)) for s, e in unavail.get(o, [])] for o in op_ids}

        def _available(o, s, e):
            # The one "on shift for the slot" test (running.available), with this
            # operator's clock-outs and breaks on top.
            from Tracker.services.scheduling.running import available
            return available(win_min.get(o, []), s, e, brk_min.get(o, []))

        tasks = list(
            schedule.tasks.select_related('step', 'part__work_order', 'machine__equipment_type').all()
        )

        # Group the part-rows into LOT-operations. The Layer-1 solver ran a WO's parts at
        # one step as a single machine occupancy, writing one row per part sharing
        # step/start/end/machine — so they need ONE operator, not one per piece. (A core
        # under rebuild is its own single-unit lot.) Assigning per lot (not per part) is what makes
        # coverage honest: a 15-part lot demands one operator, not fifteen.
        lot_map: dict = defaultdict(list)
        for t in tasks:
            wo_id = t.part.work_order_id if t.part_id else None
            key = ('p', t.step_id, t.start_time, t.end_time, t.machine_id, wo_id)
            lot_map[key].append(t)

        # Cache qualified operators per (step, process, machine type) — reused across lots.
        qual_cache: dict = {}
        from Tracker.services.mes.parts import authored_machine
        authored_cache: dict = {}

        def _qualified(step, process, machine=None):
            # The machine's type has its own training (scheduling review item 9): an
            # operator without it would be refused at the start, so isn't offered.
            eq_type = getattr(machine, 'equipment_type', None)
            ck = (step.id, getattr(process, 'id', None), getattr(eq_type, 'id', None))
            if ck not in qual_cache:
                users = get_qualified_users_for_step(step, process=process,
                                                     equipment_type=eq_type, tenant=tenant)
                qual_cache[ck] = {u.id for u in users} & op_ids
            return qual_cache[ck]

        def _machine_for(rep):
            # The machine the start would run on: the task's, else the step's authored
            # one (parts.authored_machine) — the one the start gate judges.
            if rep.machine_id:
                return rep.machine
            if rep.step_id not in authored_cache:
                authored_cache[rep.step_id] = authored_machine(rep.step_id)
            return authored_cache[rep.step_id]

        model = cp_model.CpModel()
        per_op_intervals: dict = defaultdict(list)   # user_id -> [interval, ...]
        covered_terms = []                           # (covered_bool, weight)
        bonus_terms = []                             # assign lits that hit primary WC
        lot_meta = []                                # dict per lot (see below)

        # What's true NOW, not at solve time. Who is running each op: the operator on its
        # open visit (started since the solve, or running then). The units' state now: a
        # held order, or a part scrapped, quarantined or moved on, isn't filled.
        from django.utils import timezone as _tz
        from Tracker.models import Parts, StepExecution, WorkOrder
        now = _tz.now()
        now_min = int((now - H0).total_seconds() // 60)
        part_ids = {t.part_id for t in tasks if t.part_id}
        from Tracker.services.scheduling.running import expected_end, held_operator, running_now
        # All running work, not just this plan's units: new work started since the solve
        # occupies its starter too (below).
        running_by = running_now(tenant)   # the one reading: who, and since when
        part_now = {p['id']: p for p in Parts.objects.filter(  # tenant-safe: keyed to in-tenant parts
            id__in=part_ids).values('id', 'step_id', 'part_status', 'archived', 'work_order_id')}
        held_wos = set(WorkOrder.objects.filter(  # tenant-safe: keyed to in-tenant parts' orders
            id__in={p['work_order_id'] for p in part_now.values()}, workorder_status='ON_HOLD')
            .values_list('id', flat=True))
        # What can't run: the solver's own set (rework is schedulable, and filled).
        gone = data._UNSCHEDULABLE_PART_STATUSES
        # Moved on: the part already finished that step (a completion that stands). A plan
        # holds each part's later steps too, so "not at it now" isn't "moved on".
        done_here = set(StepExecution.objects.completed().filter(  # tenant-safe: keyed to in-tenant parts
            part_id__in=part_ids, exited_at__gte=H0).values_list('part_id', 'step_id'))
        # ...unless it's back and running again (a rework revisit): the newer open visit wins.
        done_here -= set(running_by)

        def _fillable(t) -> bool:
            p = part_now.get(t.part_id)
            return bool(p and not p['archived'] and p['part_status'] not in gone
                        and p['work_order_id'] not in held_wos and (t.part_id, t.step_id) not in done_here)

        # Kept assignments are FACTS (user ruling 12/29): each kept op's attended span goes
        # into its operator's blocked time (merged with breaks and off-shift below), never
        # a hard interval of its own — kept-vs-kept and kept-vs-break overlaps are what
        # happened, and as hard intervals they made the whole model INFEASIBLE.
        kept_spans: dict = defaultdict(list)
        seen_running: set = set()   # running work met on a plan row

        def _attended(rows, rep, dur_total):
            timing = timings.get(rep.step_id)
            if timing is not None and timing.attention_type != 'full':
                return min(dur_total, max(0, int(round(timing.operator_attended_time(len(rows))))))
            return dur_total

        for key, rows in lot_map.items():
            rep = rows[0]
            count = len(rows)
            start_min = max(0, min(H, int((rep.start_time - H0).total_seconds() // 60)))
            end_min = min(H, max(start_min, int((rep.end_time - H0).total_seconds() // 60)))
            # Running now — started since the solve (a rework revisit on a finished row
            # too), or running then and not finished — keeps whoever runs it, and
            # occupies them from now.
            running = [t for t in rows if (t.part_id, t.step_id) in running_by
                       or (t.actual_start is not None and t.actual_end is None) or t.in_progress]
            seen_running.update((t.part_id, t.step_id) for t in running)
            # Finished since the solve: books nobody, and isn't Dispatch's to touch.
            if not running and all(t.actual_end is not None for t in rows):
                continue
            # Held: ANY row of the lot pinned, chosen by hand or frozen with an operator —
            # judged from the first row alone, another row's pin was overwritten. Kept
            # means an operator to keep: one nobody holds is still Dispatch's to fill. The
            # hand-chosen row's person first (running.held_operator, as write-back carries).
            held_rows = [t for t in rows if (t.is_pinned or t.operator_pinned or t.fence_zone == 'frozen')
                         and t.assigned_operator_id is not None]
            held_row = held_rows[0] if held_rows else None
            # Work that can no longer run (its order held, its units scrapped, quarantined
            # or moved on) releases whoever was kept on it.
            if (running or held_row is not None) and not any(_fillable(t) for t in rows):
                lot_meta.append({'rows': rows, 'lits': {}, 'requires_op': False})
                continue
            off = labor_models.get(rep.step_id, 'pool') == 'off'
            if running:
                # Running (running.running_now, the one rule): whoever started it, busy from
                # now until it's expected to end — from its ACTUAL start, not the planned
                # one — for its attended part only; a step that needs nobody blocks nobody.
                r0 = running[0]
                live = running_by.get((r0.part_id, r0.step_id))
                op = live.operator_id if live and live.operator_id else r0.assigned_operator_id
                began = live.started_at if live else (r0.actual_start or rep.start_time)
                began_min = int((began - H0).total_seconds() // 60)
                # Its own length from its actual start: a late start ends late. (A row the
                # solver re-placed already starts at the actual start, so this is its end.)
                end_min_run = _mins(expected_end(began + (rep.end_time - rep.start_time), now))
                timing = timings.get(rep.step_id)
                if timing is not None and timing.attention_type != 'full':
                    e = min(end_min_run, began_min + max(0, int(round(timing.operator_attended_time(count)))))
                else:
                    e = end_min_run
                s = max(0, now_min)
                if not off and op is not None and op in op_ids and e > s:
                    kept_spans[op].append((s, min(H, e)))
                lot_meta.append({'rows': rows, 'lits': {}, 'kept': op,
                                 'requires_op': not off and rep.requires_operator})
                continue
            if held_row is not None:
                op, _chosen = held_operator(held_rows)
                dur_total = max(1, int((rep.end_time - rep.start_time).total_seconds() // 60))
                s = max(start_min, now_min)   # a slot partly past is held from now
                e = min(H, start_min + _attended(rows, rep, dur_total))
                wo = rep.part.work_order if rep.part_id else None
                # Kept only while fit to keep it (user ruling 12/30, write-back's test): on
                # the crew, qualified, and on shift for the slot — on leave or off sick,
                # the work read covered and nobody was sent. Otherwise it's filled below.
                fit = off or (op in op_ids and op in _qualified(rep.step, getattr(wo, 'process', None),
                                                                _machine_for(rep))
                              and (e <= s or _available(op, s, e)))
                if fit:
                    if not off and e > s:
                        kept_spans[op].append((s, e))
                    lot_meta.append({'rows': rows, 'lits': {}, 'kept': op, 'requires_op': not off})
                    continue
            # Not filled: a slot already past, or units no longer there to work.
            if end_min <= now_min or not any(_fillable(t) for t in rows):
                continue
            timing = timings.get(rep.step_id)
            attention = timing.attention_type if timing else 'full'
            dur_total = max(1, int((rep.end_time - rep.start_time).total_seconds() // 60))
            # `off` means no crew constraint at all — vendor time, or a cell that runs
            # with nobody. Such a lot is not "uncovered"; there is nothing to cover.
            if labor_models.get(rep.step_id, 'pool') == 'off':
                lot_meta.append({'rows': rows, 'lits': {}, 'requires_op': False})
                continue
            if timing is not None and attention != 'full':
                # Load/unload: one operator handles the whole lot's front touch.
                attended = max(0, int(round(timing.operator_attended_time(count))))
            else:
                attended = dur_total
            attended = min(attended, dur_total)
            requires_op = attended > 0

            if not requires_op:
                lot_meta.append({'rows': rows, 'lits': {}, 'requires_op': False})
                continue

            # A slot partly past is filled from now: the part already gone by can't be
            # staffed, and booked from its planned start it clashed with what the
            # operator did then.
            end_min = min(H, start_min + attended)
            start_min = max(start_min, now_min)
            attended = end_min - start_min
            if attended <= 0:
                continue
            wo = rep.part.work_order if rep.part_id else None
            process = wo.process if wo else None
            weight = _PRIORITY_WEIGHT.get(getattr(wo, 'priority', 3), 100)
            step_wc = getattr(rep.step, 'work_center_id', None)

            candidates = _qualified(rep.step, process, _machine_for(rep))
            lits = {}
            for op_id in candidates:
                lit = model.NewBoolVar(f"a_{rep.id}_{op_id}")
                lits[op_id] = lit
                iv = model.NewOptionalFixedSizeIntervalVar(
                    start_min, attended, lit, f"iv_{rep.id}_{op_id}")
                per_op_intervals[op_id].append(iv)
                if step_wc is not None and step_wc in op_primary.get(op_id, ()):
                    bonus_terms.append(lit)

            if lits:
                covered = model.NewBoolVar(f"cov_{rep.id}")
                model.Add(sum(lits.values()) == covered)   # at-most-one + covered flag
                covered_terms.append((covered, weight))
            # Continuity eligibility: qualified AND available for the lot's interval.
            elig = {op_id for op_id in candidates if _available(op_id, start_min, end_min)}
            lot_meta.append({
                'rows': rows, 'lits': lits, 'requires_op': True,
                's': start_min, 'e': end_min, 'elig': elig,
                'wo': getattr(wo, 'id', None), 'step': rep.step_id,
            })

        # Running work occupies its starter whether or not this plan has a row for it — a
        # rework revisit or new work started since the solve (running.running_now itself):
        # busy from now until its expected end, for its attended part.
        for (part_id, step_id), live in running_by.items():
            if (part_id, step_id) in seen_running or live.operator_id not in op_ids:
                continue
            if labor_models.get(step_id, 'pool') == 'off':
                continue
            timing = timings.get(step_id)
            full = timing.machine_wall_time(1) if timing is not None else 0
            if timing is not None and timing.attention_type != 'full':
                full = min(full, timing.operator_attended_time(1))
            e = _mins(expected_end(live.started_at + timedelta(minutes=full), now))
            if e > now_min:
                kept_spans[live.operator_id].append((max(0, now_min), e))

        # Operator capacity: no two assigned lots overlap, and none overlap a break
        # or fall outside the operator's rostered shift.
        for op_id, intervals in per_op_intervals.items():
            spans = []
            for bs, be in unavail.get(op_id, []):
                spans.append((max(0, int((bs - H0).total_seconds() // 60)),
                              min(H, int((be - H0).total_seconds() // 60))))
            spans += _off_shift_gaps(op_windows.get(op_id, []), H0, H)
            spans += kept_spans.get(op_id, [])   # kept ops: facts, merged in as blocked time
            # Merged first: overlapping blockers (and kept spans) can't share a no-overlap (_merge).
            blocked = [model.NewFixedSizeIntervalVar(s, e - s, f"blk_{op_id}_{s}")
                       for s, e in _merge(spans)]
            model.AddNoOverlap(intervals + blocked)

        if covered_terms:
            model.Maximize(
                sum(c * w for c, w in covered_terms)
                + _WC_MATCH_BONUS * sum(bonus_terms)
            )

        solver = cp_model.CpSolver()
        from Tracker.services.scheduling.limits import solver_seconds
        solver.parameters.max_time_in_seconds = solver_seconds(time_limit_seconds)
        status = solver.Solve(model) if covered_terms else cp_model.OPTIMAL
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            # No assignment found: every Value() would read 0 and the write-back cleared
            # every operator on the board. Report it; leave the board as it was.
            attended_n = sum(1 for m in lot_meta if m['requires_op'])
            return DispatchSummary(
                schedule_id=schedule.id, attended=attended_n, covered=0, uncovered=attended_n,
                status='infeasible' if status == cp_model.INFEASIBLE else 'no_solution')

        # Read the assignment, then run the coverage-preserving continuity polish (over
        # the dispatched lots only — a kept lot isn't Dispatch's to swap).
        covered_map: dict = {}   # lot_index -> operator_id
        for idx, meta in enumerate(lot_meta):
            if not meta['requires_op'] or 'kept' in meta:
                continue
            for op_id, lit in meta['lits'].items():
                if solver.Value(lit) == 1:
                    covered_map[idx] = op_id
                    break
        covered_map = _improve_continuity(covered_map, lot_meta, busy=kept_spans)

        attended_n = kept_n = filled_n = 0
        changed = []
        for idx, meta in enumerate(lot_meta):
            requires_op = meta['requires_op']
            kept = 'kept' in meta
            chosen = meta['kept'] if kept else covered_map.get(idx)
            if requires_op:
                attended_n += 1
                if chosen is not None:
                    if kept:
                        kept_n += 1
                    else:
                        filled_n += 1
            # Every part-row of the lot carries the same operator + attention flag. Only
            # rows that change are written.
            for t in meta['rows']:
                # A hand choice that couldn't be kept (its person away or unqualified)
                # stops reading as one once someone else, or nobody, is on it.
                stale_choice = t.operator_pinned and not kept
                if (t.requires_operator, t.assigned_operator_id) != (requires_op, chosen) or stale_choice:
                    t.requires_operator = requires_op
                    t.assigned_operator_id = chosen
                    t.operator_pinned = t.operator_pinned and kept
                    changed.append(t)

        if changed:
            # Recorded as an edit: Undo reverses a Dispatch like any board edit, and an
            # edit made before it can't restore its old operator over a dispatched one
            # (undo is most recent first).
            from django.db import transaction
            from Tracker.services.scheduling.edits import record_edit
            with transaction.atomic():
                record_edit(schedule, changed, kind='dispatch')
                ScheduledTask.objects.bulk_update(changed, ['requires_operator', 'assigned_operator', 'operator_pinned'])

        return DispatchSummary(
            schedule_id=schedule.id, attended=attended_n,
            covered=kept_n + filled_n, uncovered=attended_n - kept_n - filled_n,
            kept=kept_n, filled=filled_n,
        )
