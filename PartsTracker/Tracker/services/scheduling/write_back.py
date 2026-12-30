"""Writing a solve back: the `ScheduleResult` with its fence report and figures, and —
when the solve found a plan — one `ScheduledTask` per part."""
from __future__ import annotations

import logging
from datetime import timedelta

from Tracker.services.scheduling.solver_terms import _chosen_machine, _fence_zone, _map_status

logger = logging.getLogger(__name__)


def _freed_report(freed: list) -> list[dict]:
    """Freed fence operations named for the planner: part serial(s), step, and why."""
    if not freed:
        return []
    from Tracker.models import Parts, Steps
    part_ids = {pid for f in freed for pid in f['part_ids']}
    erp = dict(Parts.objects.filter(id__in=part_ids).values_list('id', 'ERP_id'))  # tenant-safe: ids from this tenant's solve
    steps = dict(Steps.objects.filter(id__in={f['step_id'] for f in freed})  # tenant-safe: ids from this tenant's solve
                 .values_list('id', 'name'))
    out = []
    for f in freed:
        names = sorted(erp.get(pid, str(pid)) for pid in f['part_ids'])
        part = names[0] + (f" (+{len(names) - 1})" if len(names) > 1 else "")
        out.append({'part': part, 'step': steps.get(f['step_id'], ''),
                    'reason_code': f['reason_code'], 'reason': f['reason'],
                    'was_pinned': f['was_pinned']})
    return out


def persist(shop, final, machine_solve_ms, operator_solve_ms, draft):
    """Write the solve back and return the new `ScheduleResult`."""
    from ortools.sat.python import cp_model
    from Tracker.models.scheduling import ScheduledTask, ScheduleResult, SolverStatus

    tenant, horizon = shop.tenant, shop.horizon
    solver = final['solver']
    tasks = final['tasks']
    lateness_terms = final['lateness_terms']
    cp_status = final['cp_status']
    solved = final['solved']

    # Out of time before finding any plan (UNKNOWN — not INFEASIBLE): the dispatch-rule
    # plan stands in, flagged QUICK (machine times; crew limits and changeovers not
    # checked) — but only when there's no live plan to keep, or for a draft. A proper
    # earlier plan beats a crude new one (user decision 2026-10-27; standard APS: a
    # timeout still yields a plan).
    quick = None
    if (tasks and not solved and cp_status == cp_model.UNKNOWN
            and (draft or not ScheduleResult.objects.in_force().filter(tenant=tenant).exists())):
        quick = {id(t): pos for t, pos in shop.greedy_plan(tasks)}
    placed = solved or quick is not None

    def start_of(t):
        return quick[id(t)][0] if quick else solver.Value(t['start'])

    def end_of(t):
        return quick[id(t)][1] if quick else solver.Value(t['end'])

    def machine_of(t):
        return quick[id(t)][2] if quick else _chosen_machine(t, solver)

    # The fence report: what was held, and what had to be re-planned and why.
    frozen_kept = final['kept']
    # A held op keeps its time and machine, and its operator unless that person is
    # already held on other fixed work then. When the plan does hand it to someone
    # else, say so — a held op quietly changing hands read as the fence leaking.
    reassigned = []
    if tasks and solved:
        for t in tasks:
            was = t.get('op_unfixed')
            if was is None or not t['pinned']:
                continue
            now = next((op for op, lit in t['named_assign'] if solver.Value(lit)), None)
            if now != was:
                reassigned.append({
                    'part_ids': t['part_ids'], 'step_id': t['step_id'],
                    'reason_code': 'operator_changed',
                    'reason': "kept its time and machine, but its operator is already "
                              "held on other fixed work then, so someone else takes it",
                    'was_pinned': t['planner_pinned']})
    frozen_freed = _freed_report(final['freed'] + reassigned)
    stickiness_cost = 0
    if tasks and solved:
        for kind, v, w in final['stick_terms']:
            stickiness_cost += w * (solver.Value(v) if kind == 'dev' else 1 - solver.Value(v))

    # Flag ops whose max-time-between-ops (cure) window the solver had to relax.
    if tasks and solved:
        for viol, task in final.get('max_time_viols', []):
            if solver.Value(viol):
                task['cure_violation'] = True

    # The lateness term on its own — priority-weighted late-minutes, isolated from
    # the makespan + pin-stickiness terms that dominate the raw objective.
    weighted_lateness = 0
    if tasks and solved:
        weighted_lateness = sum(solver.Value(var) * penalty for var, penalty in lateness_terms)
    elif quick:
        # Same measure from the quick plan: each lot's last end against its due date.
        lot_end: dict = {}
        for t in tasks:
            if t['due'] is not None and t['prio']:
                key = (t['part_ids'], t['due'], t['prio'])
                lot_end[key] = max(lot_end.get(key, 0), end_of(t))
        weighted_lateness = sum(max(0, end - due) * prio
                                for (_p, due, prio), end in lot_end.items())

    # Overload: work that didn't fit the horizon overflowed past its end. It isn't
    # written to the board; its work orders are recorded so Not scheduled can say so.
    past_horizon: list = []
    if tasks and placed:
        # A start at or past its deviation's end is left out the same way (solver).
        past_horizon = sorted({str(t['wo_id']) for t in tasks
                               if start_of(t) >= min(shop.H, t.get('deadline', shop.H))})

    # Proven optimality gap: how far the found objective is from the solver's best
    # bound. 0.0 when OPTIMAL; small positive on a time-limited FEASIBLE result.
    relative_gap = None
    if tasks and solved:
        obj_v = solver.ObjectiveValue()
        bound = solver.BestObjectiveBound()
        relative_gap = abs(obj_v - bound) / max(1.0, abs(obj_v))

    # An INFEASIBLE solve returns no plan and no reason. Say why in the planner's
    # terms before writing the (empty) result — an unexplained blank board is the
    # worst thing this can produce. Diagnosis must never itself break the solve.
    infeasible_reason = ''
    if not (tasks and placed):
        try:
            from Tracker.services.scheduling.infeasibility import diagnose_infeasible
            infeasible_reason = diagnose_infeasible(tenant, horizon)['summary']
        except Exception:  # noqa: BLE001 - advisory only
            logger.exception("Infeasibility diagnosis failed; reporting without it.")

    # A solve that found no plan never replaces the live one: the floor keeps the
    # last good plan (marked stale), and the failed result is kept beside it with
    # its reason (walk 2026-10-22 — one downtime emptied the board).
    failed = bool(tasks) and not placed
    if draft:
        # A draft is a reviewable what-if; it never supersedes the live schedule.
        # Replace only the prior draft (scratch — cascade-deletes its tasks).
        ScheduleResult.objects.filter(tenant=tenant, is_draft=True).delete()
    elif failed:
        ScheduleResult.objects.filter(tenant=tenant, is_active=True).update(is_stale=True)

    # Created not yet live; `go_live` then swaps it in under the tenant's lock. Retiring
    # the old one first and creating this one after left a gap another solve could
    # finish in, and both went live.
    result = ScheduleResult.objects.create(
        tenant=tenant,
        horizon_start=horizon.start, horizon_end=horizon.end,
        data_read_at=getattr(horizon, 'read_at', None),
        solver_status=SolverStatus.QUICK if quick else _map_status(cp_status),
        solve_time_ms=(machine_solve_ms + operator_solve_ms) if tasks else 0,
        machine_solve_ms=machine_solve_ms,
        operator_solve_ms=operator_solve_ms,
        objective_value_cents=int(solver.ObjectiveValue()) if (tasks and solved) else 0,
        weighted_lateness=weighted_lateness,
        relaxed_pin_count=len(final['freed']),
        frozen_kept=frozen_kept,
        frozen_freed=frozen_freed,
        stickiness_cost=stickiness_cost,
        relative_gap=relative_gap,
        infeasible_reason=infeasible_reason,
        past_horizon=past_horizon,
        is_active=False,
        is_draft=draft,
    )
    # The plan's rows are written, then it goes live, in one transaction: going live
    # first left the board empty while the rows were written, and an exception between
    # the two left it blank.
    from django.db import transaction
    with transaction.atomic():
        _write_tasks(tasks, placed, result, horizon, shop, quick, solver, draft,
                     start_of, end_of, machine_of)
        if not draft and not failed:
            from Tracker.services.scheduling.scenario import go_live
            go_live(tenant, result)   # stale if the shop changed after the solve read it (out_of_date)
    if tasks and placed:
        # Attribute a binding-constraint reason to any late task (heuristic, E7).
        from Tracker.services.scheduling.late_cause import attribute_late_causes
        attribute_late_causes(result)

    return result


def _decide_carries(tasks, shop, solver, quick, start_of, end_of, machine_of, wo_process) -> dict:
    """{id(task): (operator, chosen_by_hand)} — the held ops that keep their previous
    plan's operator (user ruling 12/29): frozen or planner-pinned work held this solve, or
    a hand choice, where the solve named nobody, while that person is fit to keep it
    (shop.operator_unfit: on the crew, qualified, on shift for its attended part). A
    re-solve every 15 minutes wiped them, and Dispatch had nothing to keep.

    And clear of everything already booked for them (running.plan_fits): their running
    remainder, what the solve named them to, and the plans kept before it — earliest
    start first, then priority. Two held ops that slid onto one slot kept the same person
    on both; the later one is now left for Dispatch."""
    from collections import defaultdict
    from Tracker.services.scheduling.running import held_operator, plan_fits
    if quick:
        return {}
    booked: dict = defaultdict(list)
    for op, spans in shop.running_spans_by_op.items():
        booked[op] += list(spans)
    candidates = []
    for t in tasks:
        if t.get('in_progress') or not t.get('requires_operator', True):
            continue
        s0 = start_of(t)
        # Its attended part: 0 for a step a robot loads is 0, not "the whole run".
        att = t['front_len'] if t.get('front_len') is not None else end_of(t) - s0
        span = (s0, s0 + att)
        named = next((op for op, lit in t.get('named_assign', ()) if solver.Value(lit) == 1), None)
        if named is not None:
            booked[named].append(span)
            continue
        prevs = [p for pid in t['part_ids'] if (p := shop.prev_map.get((pid, t['step_id'])))]
        prev_op, chosen = held_operator(prevs)
        if prev_op is None or not (t['pinned'] or chosen) or t.get('op_unfixed') == prev_op:
            continue
        if shop.operator_unfit(prev_op, t['step_id'], machine_of(t), span=span,
                               process_id=wo_process.get(t['wo_id'])) is not None:
            continue
        candidates.append((s0, -(t.get('prio') or 0), id(t), prev_op, chosen, span))
    out = {}
    for _s0, _prio, tid, op, chosen, span in sorted(candidates, key=lambda c: c[:2]):
        if plan_fits(booked[op], span):
            booked[op].append(span)
            out[tid] = (op, chosen)
    return out


def _write_tasks(tasks, placed, result, horizon, shop, quick, solver, draft,
                 start_of, end_of, machine_of) -> None:
    """The plan's rows: one ScheduledTask per part per operation."""
    from Tracker.models.scheduling import ScheduledTask
    tenant = result.tenant
    if tasks and placed:
        # Write back per PART (and per core) so tracking, pins, and pegging stay
        # part-grained: every part in a lot gets its own ScheduledTask sharing the
        # lot-operation's machine/time window. The Gantt merges contiguous same-WO
        # bars, so a lot renders as one bar.
        rows = []
        wo_process = {wo.wo_id: wo.process_id for wo in shop.wos}
        carried = _decide_carries(tasks, shop, solver, quick, start_of, end_of, machine_of, wo_process)
        for t in tasks:
            start_min = start_of(t)
            if start_min >= min(shop.H, t.get('deadline', shop.H)):
                continue   # past the horizon or its deviation's end: reported, not drawn
            machine_id = machine_of(t)
            start_dt = horizon.start + timedelta(minutes=start_min)
            end_dt = horizon.start + timedelta(minutes=end_of(t))
            if (t.get('fixed_start_dt') is not None
                    and t.get('held_minute') == start_min):
                # Held operations keep their exact time. Minutes are counted from a
                # horizon that starts "now", so writing the minute back would creep
                # each held task up to a minute earlier on every re-solve.
                span = end_dt - start_dt
                start_dt = t['fixed_start_dt']
                end_dt = start_dt + span
            fence = _fence_zone(start_min, shop.frozen_min, shop.slushy_min)
            # Persist the NAMED phase's operator choice (the one assign lit set to 1),
            # so a match_operators solve produces a covered schedule directly instead of
            # leaving assigned_operator for a separate Dispatch pass. A quick plan picks
            # no operators; Dispatch does.
            assigned_op_id = None if quick else next(
                (op for op, lit in t.get('named_assign', ()) if solver.Value(lit) == 1),
                None)
            op_pinned = False
            if t.get('in_progress'):
                # Running: as it is on the floor — from its actual start, by whoever
                # started it (running.running_now). Its end is the plan's: now plus what's
                # left. Work needing nobody ('off') has nobody on it, as Dispatch reads it.
                if t.get('actual_start_dt') is not None:
                    start_dt = t['actual_start_dt']
                if shop.labor_models.get(t['step_id'], 'pool') != 'off':
                    assigned_op_id = t.get('running_operator') or assigned_op_id
            elif t.get('requires_operator', True) and id(t) in carried:
                # Held work keeps its operator (user ruling 12/29), decided earliest-first
                # in _decide_carries.
                prev_op, chosen = carried[id(t)]
                if assigned_op_id is None:
                    assigned_op_id = prev_op
                op_pinned = chosen and assigned_op_id == prev_op
            common = dict(
                tenant=tenant, schedule=result, step_id=t['step_id'],
                machine_id=machine_id, start_time=start_dt, end_time=end_dt,
                is_pinned=t['planner_pinned'], fence_zone=fence,
                requires_operator=t.get('requires_operator', True),
                assigned_operator_id=assigned_op_id, operator_pinned=op_pinned,
                material_shortage=t.get('material_short', False),
                material_detail=t.get('material_detail', ''),
                cure_window_violation=t.get('cure_violation', False),
                in_progress=t.get('in_progress', False),
            )
            for part_id in t['part_ids']:
                rows.append(ScheduledTask(part_id=part_id, **common))
        # tenant-safe: every row is constructed with tenant=tenant via `common` above.
        ScheduledTask.objects.bulk_create(rows)
        # Running ops' actuals are carried as the plan goes live (scenario.go_live).
