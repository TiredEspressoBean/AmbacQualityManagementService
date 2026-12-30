"""
CP-SAT machine scheduler (Phase 2, Layer 1).

Consumes the Phase-1 data-layer DTOs and produces a machine schedule
(`ScheduleResult` + `ScheduledTask`).

Layers built so far:
- Lot-based route-aware tasks: a WO's parts at the SAME current step form one lot that
  moves through the remaining nominal route together (DEFAULT edges; rework/scrap
  excluded), scheduled as one machine occupancy per operation sized by the lot's piece
  count (cycle × count). Parts stranded at different steps form separate lots. Written
  back per part (each shares the lot's window) so tracking/pins stay part-grained.
  Merge-capable DAG precedence (see `routing.resolve_route`). A reman core is a part
  (Documents/CORE_AS_PART_DESIGN.md): teardown cores batch like any part, and a core
  under rebuild schedules on its own (`PartData.individual`) since its scope is its own.
- Lock-step batches: a WO's parts at one step schedule as one cohesive lot (one
  occupancy, one synchronized start). A part split off to rework (`split_from_lot`) is
  carved into its OWN lot so the cohort keeps progressing — the batch is NOT held for a
  straggler; the split part schedules its own rework path and re-converges later via
  `rejoin_part_to_lot` (`Parts.rejoined_at`), else at finished goods.
- Machine choice: one of the step's eligible schedulable machines (optional intervals
  + exactly-one), honoring per-machine `cycle_time_override`; one task per machine.
- Cost objective (integer cents): Σ (lot lateness × the WO's priority penalty) +
  makespan tiebreaker + a small preferred/dialed-in machine nudge.
- Durations carry a PFD (personal/fatigue/delay) allowance on attended run time.
- Calendars: machines run lights-out (24/7, blocked only by downtime) by default, so a
  lot-operation may span nights/weekends; machines flagged `runs_unattended=False` are
  confined to the shift calendar instead.
- Labor capacity: concurrent attended operations are capped at the crew on shift (one
  operator per lot-op) AND, for training-gated steps, at the qualified crew on shift —
  so a scarce skill (e.g. one assembler) serializes and pushes work late instead of
  piling up uncoverable, and attended work is kept to staffed hours while machines run
  unattended. A step no rostered operator is trained for — or whose every machine is
  down for the whole horizon — is planned up to, not past: that lot's route stops
  there and Not scheduled says why. Breaks are not modelled here; dispatch honours
  actual break clock-outs.
- Secondary resources: a step's schedulable gauges (Keyence/CMM) are reserved
  one-at-a-time while the task runs.
- Fixtures: shared tooling as a cumulative resource (≤ quantity concurrent users).
- Setup/changeover: sequence-dependent transition gaps between machine neighbours.
- Continuous machines: throughput-based duration + recurring bar-change downtime.
- Time fences + warm-start: frozen-zone and planner-pinned operations are HELD (hard,
  decided 2026-10-21) — same machine, same operator where possible, same order on the
  machine, start only sliding later. One that can't happen there any more is freed
  and reported with its reason; held ops that collide slide in order. The solver
  never loosens the fence: a solve that still finds no plan fails, and the live plan
  stays on the board with the reason.
  Slushy operations carry a stickiness cost on the lateness scale; liquid ones are
  only warm-start hints.
- Cross-WO pegs: a component WO must finish (+ staging buffer) before its parent
  assembly WO starts (WorkOrder.pegged_to_workorder; multi-level chains transitively).

Follow-ons: changeover-as-circuit (scalability), transfer-batching. Time is
discretized to integer minutes from `horizon.start`; results are written back as
absolute datetimes.

Shape: `shop.Shop` loads the inputs once; `_Phase` builds and solves one CP-SAT model
over them; `_solve_with_fence` runs the phases;
`write_back.persist` writes the result back. The pure terms (durations, penalties,
minute arithmetic) are in `solver_terms`.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import timedelta

from Tracker.services.scheduling import calendars
from Tracker.services.scheduling.routing import resolve_route
from Tracker.services.scheduling.running import held_operator
from Tracker.services.scheduling.shop import Shop
from Tracker.services.scheduling.solver_terms import (
    _AFFINITY_PENALTY_DEFAULT, _CURE_WINDOW_WEIGHT, _SLIDE_WEIGHT_FACTOR,
    _affinity_penalty, _batch_cycle_dur, _chosen_machine, _due_minutes, _dur,
    _dur_on_machine, _minute, _overlaps, _penalty_cents_per_min, _release_minutes,
    _cp_solve, _staffing_segments, _transition,
)
from Tracker.services.scheduling.write_back import persist
from Tracker.utils.tenant_context import tenant_context

logger = logging.getLogger(__name__)


def solve_schedule(tenant, time_limit_seconds: int | None = None, draft: bool = False):
    """Solve the Layer-1 machine schedule for a tenant and persist it as the new
    active `ScheduleResult`. Returns the ScheduleResult (empty + OPTIMAL when there
    is no work).

    `time_limit_seconds` None = the planner's Solve time limit from Scheduling
    settings — how long a run takes is theirs to choose."""
    with tenant_context(str(tenant.id)):
        shop = Shop(tenant)
        if time_limit_seconds is None:
            time_limit_seconds = int(
                getattr(shop.config, 'solver_time_limit_seconds', None) or 180)
        final, machine_solve_ms, operator_solve_ms = _solve_with_fence(shop, time_limit_seconds)
        return persist(shop, final, machine_solve_ms, operator_solve_ms, draft)


def _lots(wo, prev_map) -> list[dict]:
    """A work order's parts grouped into lots, each moving its remaining route together.

    Lot-based scheduling: a WO's parts sitting at the SAME current step form one
    cohesive lot that moves the remaining route together — one machine occupancy per
    operation, sized by the lot's piece count (cycle × count; setup is the changeover
    gap). Lock-step lives HERE: co-located cohort parts schedule as one lot with a
    single start.
    Carve-out: a part split off to rework (`split_from_lot`) is grouped into its OWN lot
    (keyed by split-state) so it never drags the cohort — the cohort keeps progressing,
    and the split part schedules its own rework path and re-converges later via
    rejoin_part_to_lot. Cores schedule individually.
    The solver only ever *batches* — it groups the UNPINNED cohort into one lot
    (lock-step, within this WO) and never breaks a lot on its own. A planner PIN is what
    fixes a part in place, so each distinct pinned (start, machine) becomes its own fixed
    lot — that's how a manual "break apart" (pin the parts to separate slots) holds, and
    how a manual "merge" (pin them onto one slot) locks a batch. Quality stragglers
    (`split_from_lot`) keep their own lot as before. Unpinned → the cohort lot the
    solver places freely and batches.

    A pin at ANY step still ahead counts, not only the current one: one part pinned or
    moved at a later step makes its own lot (with any parts pinned to the same slots).
    Keyed by the current step's pin alone, the carried lot was held at that step at the
    earliest of its parts' starts and the whole lot pinned — the planner's move of one
    part undone."""
    pins_by_part: dict = defaultdict(list)
    for (pid, sid), pt in prev_map.items():
        if pt.is_pinned:
            pins_by_part[pid].append((str(sid), pt.start_time, pt.machine_id))

    ahead_cache: dict = {}

    def _ahead(step_id) -> set:
        """The steps still ahead of a unit at `step_id` (its own included): a pin on a
        step it already passed held it apart for one more solve."""
        if step_id not in ahead_cache:
            steps = getattr(wo, 'steps', None)   # a bare order with no route given: no filter
            ahead_cache[step_id] = (None if steps is None else
                                    {str(s) for s in resolve_route(step_id, steps, wo.edges)[0]})
        return ahead_cache[step_id]

    def _group_key(p):
        if p.in_progress:
            # Parts running at a step on one machine are one load now, whatever their
            # later pins (split by them, each piece was held on that machine from minute 0
            # and the solve went infeasible) — one lot per machine they actually run on.
            # A core under rebuild runs on its own, but on its recorded machine all the same.
            machine = getattr(p, 'running_machine_id', None)
            return ('r', machine, p.part_id) if p.individual else ('r', machine)
        if p.individual:
            # A core under rebuild: its scope is its own, so it never moves in
            # lock-step with another unit. (Teardown cores batch like parts.)
            return ('u', p.part_id)
        if p.split_from_lot:
            return ('q',)  # quality carve-out → its own lot
        ahead = _ahead(p.current_step_id)
        pins = [pin for pin in pins_by_part.get(p.part_id, ()) if ahead is None or pin[0] in ahead]
        if pins:
            return ('p', tuple(sorted(pins, key=lambda x: (x[0], x[1]))))  # planner-fixed slots
        return ('c',)  # unpinned cohort → one solver-batched lot

    pdata = {p.part_id: p for p in wo.parts}
    part_batches: dict = defaultdict(list)
    for p in wo.parts:
        # Started parts and waiting parts at the same step are separate lots: the
        # started ones are running (only their remaining time is left); the rest
        # haven't begun. One lot holding both shrank by the started part's elapsed
        # time on every re-solve — with one first piece running and the rest waiting
        # for its buy-off, down to a minute (scheduling review 2026-11-13, item 8).
        part_batches[(p.current_step_id, _group_key(p), p.in_progress)].append(p.part_id)
    lots = []
    for (step, gk, started), pids in part_batches.items():
        # elapsed = the longest-running started part (earliest start → most elapsed),
        # so the solver schedules only the remaining duration of the running lot.
        ip_parts = [pdata[pid] for pid in pids] if started else []
        began = min((p.started_at for p in ip_parts if getattr(p, 'started_at', None)), default=None)
        starter = next((getattr(p, 'running_operator_id', None) for p in sorted(
            (p for p in ip_parts if getattr(p, 'started_at', None)), key=lambda p: p.started_at)), None)
        run_m = gk[1] if gk[0] == 'r' else None
        lots.append({'label': f"b{wo.wo_id}:{step}:{gk[0]}{':run' if started else ''}{f':{run_m}' if run_m else ''}{f':{gk[2]}' if gk[0] == 'r' and len(gk) > 2 else ''}",
                     'step': step, 'part_ids': tuple(pids), 'count': len(pids),
                     'in_progress': started, 'running_machine': run_m,
                     'started_at': began, 'running_operator': starter,
                     'elapsed': max((p.elapsed_minutes for p in ip_parts), default=0.0)})
    return lots


class _Phase:
    """One solve phase: a CP-SAT model over the shop, built then solved.

    `labor_override`: None keeps each step's own labor_model; 'pool' forces non-off
    steps to the cheap cumulative (the fast MACHINE phase); 'named' forces exact
    per-operator assignment (the OPERATOR phase).

    Scheduled breaks (`Shift.break_windows`) come off the operators' windows
    (calendars.get_operator_shift_windows), so attended work and named assignment stay
    out of them; machines keep running through them (the lights-out model). Actual
    clock-out breaks (TimeEntry) are Dispatch's."""

    def __init__(self, shop: Shop, labor_override=None):
        from ortools.sat.python import cp_model

        self.shop = shop
        self.labor_override = labor_override
        self.model = cp_model.CpModel()
        self.tasks: list[dict] = []
        self.machine_intervals: dict = defaultdict(list)
        self.machine_tasks: dict = defaultdict(list)   # equip_id -> [(present, start, end, step_id, setup, wo_id)]
        self.gauge_intervals: dict = defaultdict(list)
        self.fixture_intervals: dict = defaultdict(list)
        self.running_held: set = set()   # ('g'|'f', id) a running op already holds
        self.lateness_cost = []
        self.lateness_terms = []   # (lateness_var, penalty) — for the isolated lateness total
        self.affinity_cost = []    # small penalties nudging toward preferred/dialed-in machines
        self.labor_intervals = []  # (attended_interval, step_id, model) per attended lot-op
        self.named_op_intervals: dict = defaultdict(list)  # user_id -> [optional intervals]
        self.named_uncovered = []  # soft penalty terms for unassignable NAMED lots
        self.warm_hints = []   # (start_var, minute) warm-start hints from the previous schedule
        self.max_time_penalty = []  # soft penalty terms for blown max-time-between-ops windows
        self.max_time_viols = []    # (viol_bool, task_dict) — flag the op post-solve if relaxed
        self.stick_terms = []   # ('dev', var, weight) | ('mach', lit, weight) — the slushy term
        self.freed = []         # frozen/pinned operations sent back to planning, with why
        self.kept = 0           # frozen/pinned operations held exactly
        self.fixed_by_operator: dict = defaultdict(list)  # user_id -> [(s, e)] attended, fixed
        self.fixed_attended: list = []   # [(s, e)] attended spans of held work (crew cap)
        self.slide_terms: list = []   # minutes each held operation slid past its planned start
        self.held_on_machine: dict = defaultdict(list)  # equip -> [(planned_raw, start, end, step, setup, wo)]
        self.wo_starts: dict = defaultdict(list)   # wo_id -> [start vars] (for peg gating)
        self.wo_ends: dict = defaultdict(list)     # wo_id -> [end vars]   (for peg completion)
        self.wo_step_starts: dict = defaultdict(list)  # (wo_id, step_id) -> [start vars]
        # First pieces (item 7): a running lot holding a pending first piece -> its end;
        # the waiting lots at that step -> (their start, buy-off minutes).
        self.fp_running: dict = {}
        self.running_on: dict = defaultdict(int)     # running holds per machine
        self.running_spans: dict = defaultdict(list)  # machine -> [(0, held)] of its running holds
        self.fixed_starts: set = set()                # id() of start vars fixed in time: running, or at a vendor
        self.fp_waiters: dict = defaultdict(list)

    def labor_model(self, step_id) -> str:
        base = self.shop.labor_models.get(step_id, 'pool')
        return 'off' if base == 'off' else (self.labor_override or base)

    # --- building --------------------------------------------------------------

    def build(self, machine_hints=None):
        for wo in self.shop.wos:
            self._add_work_order(wo)
        self._add_first_piece_waits()
        self._add_pegs()
        self._add_held_order()
        self._add_machine_capacity()
        self._add_changeovers()
        self._add_gauges_and_fixtures()
        self._add_labor_capacity()
        self._set_objective()
        self._add_hints(machine_hints)

    def _add_work_order(self, wo):
        shop = self.shop
        due_minutes = _due_minutes(wo.expected_completion, shop.horizon.start, shop.H, shop.tz)
        release_min = _release_minutes(wo.expected_start, shop.horizon.start, shop.H, shop.tz)
        penalty = _penalty_cents_per_min(shop.config, wo.priority)
        for lot in _lots(wo, shop.prev_map):
            self._add_lot(wo, lot, due_minutes, release_min, penalty)

    def _add_lot(self, wo, lot, due_minutes, release_min, penalty):
        shop, model, H = self.shop, self.model, self.shop.H
        # The lot's remaining NOMINAL route from its current step (DEFAULT
        # edges; rework/scrap branches excluded), with merge-capable DAG
        # precedence so convergence/divergence nodes schedule correctly.
        # A core under rebuild books the main line like any part: nothing on
        # it is skipped (services/reman/repair_routing).
        route_ids, prec = resolve_route(lot['step'], wo.steps, wo.edges)
        # Plan up to a step nobody rostered can run, not past it: that step
        # and everything after it on this lot wait, and Not scheduled says why
        # (diagnostics). A running op is already staffed, so it stays.
        # Same for a step whose every machine is down for the whole horizon.
        # A deviation that has already ended: no step may start (change_control.
        # temporary), so nothing is planned beyond a step already running.
        deviation_end = shop.deviation_end.get(wo.wo_id)
        ended = deviation_end is not None and deviation_end <= 0
        cut = {sid for sid in route_ids
               if ((sid, wo.process_id) in shop.unstaffable or sid in shop.unrunnable or ended)
               and not (lot.get('in_progress') and sid == lot['step'])}
        if cut:
            frontier = list(cut)
            while frontier:
                here = frontier.pop()
                for a, b in prec:
                    if a == here and b not in cut:
                        cut.add(b)
                        frontier.append(b)
            route_ids = [sid for sid in route_ids if sid not in cut]
            prec = [(a, b) for a, b in prec if a not in cut and b not in cut]
        node_start: dict = {}
        node_end: dict = {}
        node_task: dict = {}   # step_id -> task dict (to flag cure-window violations)
        node_task_out: dict = {}   # step_id -> the task its successors wait for (a tail)
        lot_ends = []
        for step_id in route_ids:
            timing = shop.timings.get(step_id)
            eligible = [a for a in shop.affinities.get(step_id, []) if a.is_schedulable]
            key = f"{lot['label']}_{step_id}"
            # Up to H_ext, not H: work that doesn't fit the horizon overflows past it
            # (reported, not written) instead of making the whole solve infeasible.
            start = model.NewIntVar(0, shop.H_ext, f"s_{key}")
            end = model.NewIntVar(0, shop.H_ext, f"e_{key}")
            op = dict(wo=wo, lot=lot, step_id=step_id, timing=timing, eligible=eligible,
                      key=key, start=start, end=end, release_min=release_min,
                      due_minutes=due_minutes, penalty=penalty)
            # Outside processing first, so a sent-out part isn't treated as a machine op;
            # only the first route step (== lot['step']) can be in progress.
            done = end
            if step_id in shop.osp_minutes:
                task = out_task = self._outside_op(**op)
                created = [(task, start)]
            elif lot.get('in_progress') and step_id == lot['step']:
                task = out_task = self._running_op(**op)
                created = []
                self._note_running_first_piece(wo, step_id, timing, end)
            else:
                task, out_task, done, created = self._planned_with_first_piece(op)
            node_start[step_id] = start
            node_end[step_id] = done
            node_task[step_id] = task
            node_task_out[step_id] = out_task
            lot_ends.append(done)
            # A deviation ending inside the plan: no start from its end on. Soft (like a
            # cure window) so a crowded shop can't make the whole solve infeasible; work
            # still landing past it isn't written, and Not scheduled says why.
            if deviation_end is not None and 0 < deviation_end < shop.H_ext:
                for i, (t, t_start) in enumerate(created):
                    viol = model.NewBoolVar(f"dev_{key}_{i}")
                    model.Add(t_start < deviation_end).OnlyEnforceIf(viol.Not())
                    self.max_time_penalty.append(viol * _CURE_WINDOW_WEIGHT)
                    t['deadline'] = deviation_end

        # Merge-capable precedence: for each DEFAULT edge
        # start[to] >= end[from] + move_min (inter-op transport/queue gap);
        # a node with several predecessors waits for the latest (max) of them.
        # Max-time-between-ops (cure/coat/pot-life): a SOFT upper bound
        # start[to] <= end[from] + max_minutes — met unless capacity can't, then
        # the op is flagged (cure_violation) and penalized, never hard-INFEASIBLE.
        max_by_edge = {(e.from_step_id, e.to_step_id): e.max_minutes
                       for e in wo.edges if e.max_minutes}
        for from_id, to_id in prec:
            if from_id in node_task and to_id in node_task:
                node_task[to_id]['preds'].append(node_task_out[from_id])
            if from_id in node_end and to_id in node_start:
                model.Add(node_start[to_id] >= node_end[from_id] + shop.move_min)
                max_m = max_by_edge.get((from_id, to_id))
                if max_m is not None:
                    viol = model.NewBoolVar(f"cure_{lot['label']}_{from_id}_{to_id}")
                    model.Add(
                        node_start[to_id] <= node_end[from_id] + max_m
                    ).OnlyEnforceIf(viol.Not())
                    self.max_time_penalty.append(viol * _CURE_WINDOW_WEIGHT)
                    if to_id in node_task:
                        self.max_time_viols.append((viol, node_task[to_id]))

        self.wo_starts[wo.wo_id].extend(node_start.values())
        self.wo_ends[wo.wo_id].extend(node_end.values())
        for sid, s in node_start.items():
            self.wo_step_starts[(wo.wo_id, sid)].append(s)

        # Lateness is per-LOT (the lot is late or not) — not per piece, so a big
        # WO no longer swamps the objective with count-many identical late terms.
        if due_minutes is not None and penalty > 0 and lot_ends:
            lot_done = model.NewIntVar(0, shop.H_ext, f"done_{lot['label']}")
            model.AddMaxEquality(lot_done, lot_ends)   # DAG completion = last sink
            # Due can be up to H in the past (`_due_minutes`).
            lateness = model.NewIntVar(0, shop.H_ext + H, f"late_{lot['label']}")
            model.Add(lateness >= lot_done - due_minutes)
            self.lateness_cost.append(lateness * penalty)
            self.lateness_terms.append((lateness, penalty))  # for the isolated total

    # --- first pieces (scheduling review item 7) ---------------------------------

    def _first_piece(self, wo, step_id, timing):
        """The step's first piece as the plan sees it — `(n, buy-off minutes, scope)` —
        or None when there's none, or no buy-off time is set (the wait isn't planned)."""
        node = next((n for n in wo.steps if n.step_id == step_id), None)
        buyoff = getattr(timing, 'first_piece_buyoff', None) if timing is not None else None
        if node is None or not node.first_piece_n or buyoff is None:
            return None
        return node.first_piece_n, int(buyoff), node.fpi_scope

    def _note_running_first_piece(self, wo, step_id, timing, end) -> None:
        """A running lot at a step whose first piece is still waiting for buy-off: the
        parts waiting there wait for it (`_add_first_piece_waits`)."""
        fp = self._first_piece(wo, step_id, timing)
        if fp and self.shop.fp_state.get((wo.wo_id, step_id), {}).get('pending'):
            self.fp_running[(wo.wo_id, step_id)] = end

    def _add_first_piece_waits(self) -> None:
        for key, waiters in self.fp_waiters.items():
            # The first piece still running: its end plus the buy-off. Already made and
            # waiting for QA: the buy-off counted from now (how long it has waited
            # isn't known), never sooner.
            running_end = self.fp_running.get(key)
            for start, buyoff in waiters:
                self.model.Add(start >= (running_end + buyoff if running_end is not None
                                         else buyoff))

    def _planned_with_first_piece(self, op):
        """A planned operation, with its first piece when the step has one (user ruling
        2026-11-16). Returns `(first_task, last_task, done, created)`: `done` is when
        its successors may start; `created` is each task with its start var.

        - No first piece standing in its context: the first N pieces run (the head),
          the rest wait the buy-off, then run (the tail). Per Equipment, on the head's
          machine; Per Work Order, on any eligible one. A pending first piece already
          running is the head: the waiting parts are the tail.
        - Per Shift: each shift change the run crosses makes a new first piece, so it
          adds one buy-off wait before its successors (the work runs through the
          change; the incoming shift's first piece is among its pieces)."""
        shop, model = self.shop, self.model
        wo, lot, step_id, key = op['wo'], op['lot'], op['step_id'], op['key']
        fp = self._first_piece(wo, step_id, op['timing'])
        if fp is None:
            task = self._planned_op(**op)
            return task, task, op['end'], [(task, op['start'])]
        n, buyoff, scope = fp
        state = shop.fp_state.get((wo.wo_id, step_id), {})
        eligible_ids = {a.equipment_id for a in op['eligible']}
        # Standing only where it's valid wherever the run could land (user ruling
        # 2026-12-07: at worst an unneeded buy-off wait, never a start the gate refuses).
        # Per Equipment: on EVERY eligible machine — one on CNC-1 let a run the solver
        # put on CNC-2 skip its first piece. Per Shift: this shift's first piece holds
        # only for a run starting in this shift (`shift_cut` below); a later one makes
        # its own.
        if scope == 'PER_EQUIPMENT':
            standing = bool(eligible_ids) and eligible_ids <= state.get('standing_machines', set())
        else:
            standing = bool(state.get('standing'))
        shift_cut = None
        if scope == 'PER_SHIFT' and standing:
            shift_cut = next((b for b in shop.shift_changes if b > 0), None)
            if shift_cut is not None:
                standing = False   # split below; the wait applies unless it starts now
        if state.get('pending'):
            # Its first piece is made and waiting: these parts wait for its buy-off.
            task = self._planned_op(**op)
            self.fp_waiters[(wo.wo_id, step_id)].append((op['start'], buyoff))
            first = last = task
            last_start, last_end = op['start'], op['end']
            created = [(task, op['start'])]
        elif not standing and lot['count'] > n:
            ids = lot['part_ids']
            head_lot = {**lot, 'part_ids': ids[:n], 'count': n, 'label': f"{lot['label']}:fp"}
            tail_lot = {**lot, 'part_ids': ids[n:], 'count': lot['count'] - n,
                        'label': f"{lot['label']}:rest"}
            e_h = model.NewIntVar(0, shop.H_ext, f"e_{key}_fp")
            s_t = model.NewIntVar(0, shop.H_ext, f"s_{key}_rest")
            e_t = model.NewIntVar(0, shop.H_ext, f"e_{key}_rest")
            first = self._planned_op(**{**op, 'lot': head_lot, 'key': f"{key}_fp", 'end': e_h})
            last = self._planned_op(**{**op, 'lot': tail_lot, 'key': f"{key}_rest",
                                       'start': s_t, 'end': e_t})
            if shift_cut is None:
                model.Add(s_t >= e_h + buyoff)
            else:
                # This shift's first piece stands: no wait if the whole run starts before
                # the shift changes; otherwise the next shift's first piece and its wait.
                this_shift = model.NewBoolVar(f"fpcur_{key}")
                model.Add(op['start'] < shift_cut).OnlyEnforceIf(this_shift)
                model.Add(s_t < shift_cut).OnlyEnforceIf(this_shift)
                model.Add(s_t >= e_h + buyoff).OnlyEnforceIf(this_shift.Not())
            last['preds'].append(first)
            if scope == 'PER_EQUIPMENT':
                tail_lits = {eid: lit for lit, eid in last['choices']}
                for lit, eid in first['choices']:
                    if eid in tail_lits:
                        model.Add(lit == tail_lits[eid])
            last_start, last_end = s_t, e_t
            created = [(first, op['start']), (last, s_t)]
        else:
            first = last = self._planned_op(**op)
            last_start, last_end = op['start'], op['end']
            created = [(first, op['start'])]
        done = last_end
        if scope == 'PER_SHIFT':
            crossings = []
            for b in shop.shift_changes:
                if b <= op['release_min'] or b >= shop.H:
                    continue
                c = model.NewBoolVar(f"fpx_{key}_{b}")
                model.Add(last_start < b).OnlyEnforceIf(c)
                model.Add(last_end > b).OnlyEnforceIf(c)
                after = model.NewBoolVar(f"fpa_{key}_{b}")
                model.Add(last_start >= b).OnlyEnforceIf([c.Not(), after])
                model.Add(last_end <= b).OnlyEnforceIf([c.Not(), after.Not()])
                crossings.append(c)
            if crossings:
                done = model.NewIntVar(0, shop.H_ext + buyoff * len(crossings), f"fpd_{key}")
                model.Add(done == last_end + buyoff * sum(crossings))
        return first, last, done, created

    def _outside_op(self, *, wo, lot, step_id, timing, eligible, key, start, end,
                    release_min, due_minutes, penalty) -> dict:
        """Outside processing: a subcontract op runs OFF-SITE — no machine, no crew, on
        calendar (24/7) time, for the vendor turnaround. Precedence alone gates
        downstream on its return. Parts already at the vendor pin to their expected
        return (shipped_at + turnaround)."""
        shop, model, H = self.shop, self.model, self.shop.H
        dur = shop.osp_minutes[step_id]
        ret = min((shop.osp_return[(pid, step_id)] for pid in lot['part_ids']
                   if (pid, step_id) in shop.osp_return), default=None)
        if ret is not None:
            # At the vendor: fixed in time, like running work — no release gate (an order
            # dated later contradicted its fixed start: INFEASIBLE) and no peg moves it.
            ret = max(1, min(H, ret))
            model.Add(end == ret)
            model.Add(start == max(0, ret - dur))
            self.fixed_starts.add(id(start))
        else:
            if release_min:
                model.Add(start >= release_min)
            model.Add(end == start + dur)
            # Frozen and not yet sent: like any held op it may slide
            # later but never earlier — shipping out sooner is a shop
            # act (packing, a truck) the fence promised not to move.
            osp_prev = [shop.prev_map[(pid, step_id)] for pid in lot['part_ids']
                        if (pid, step_id) in shop.prev_map]
            if osp_prev:
                first = min(pt.start_time for pt in osp_prev)
                raw = -int(-(first - shop.horizon.start).total_seconds() // 60)
                if 0 <= raw < shop.frozen_min:
                    model.Add(start >= min(raw, max(0, H - dur)))
        self.tasks.append({'part_ids': lot['part_ids'], 'wo_id': wo.wo_id,
                           'step_id': step_id, 'start': start, 'end': end,
                           'choices': [], 'pinned': ret is not None,
                           'planner_pinned': False, 'named_assign': [],
                           'requires_operator': False, 'in_progress': False,
                           'durs': {}, 'dur_free': dur, 'est': release_min,
                           'due': due_minutes, 'prio': penalty, 'preds': [],
                           'fixed_pos': ((max(0, ret - dur), ret, None)
                                         if ret is not None else None)})
        return self.tasks[-1]

    def _running_op(self, *, wo, lot, step_id, timing, eligible, key, start, end,
                    release_min, due_minutes, penalty) -> dict:
        """In-progress: the lot's CURRENT step is physically running. Pin it to start
        "now" (0) with only its REMAINING duration, on the machine it's on, so a re-solve
        can't shove a running op later or re-charge time already spent. Setup is done
        (charge none); no soft pin needed (it's hard-fixed); labor for the remainder
        isn't re-demanded."""
        shop, model, H = self.shop, self.model, self.shop.H
        prev_here = [shop.prev_map[(pid, step_id)] for pid in lot['part_ids']
                     if (pid, step_id) in shop.prev_map]
        # Where it actually runs: the machine recorded at Start Work — a fact, eligible or
        # not. Only with none recorded, the live plan's (when still eligible).
        fixed_m = lot.get('running_machine')
        if fixed_m is None and prev_here:
            repm = min(prev_here, key=lambda pt: pt.start_time).machine_id
            if repm and any(a.equipment_id == repm for a in eligible):
                fixed_m = repm
        # Timed as the machine it's on runs it, as a planned op is (_machine_choice):
        # a furnace load is one fixed cycle, not per-piece × count, and an override or
        # continuous throughput applies. Setup is done, so none is counted.
        aff = next((a for a in eligible if a.equipment_id == fixed_m), None)
        if fixed_m in shop.cycle_cap:
            setup = timing.setup_minutes if timing is not None else 0.0
            full_dur = (_batch_cycle_dur(timing, shop.cycle_cap[fixed_m], lot['count'])
                        - int(round(setup)))
        elif aff is not None:
            full_dur = _dur_on_machine(timing, aff, shop.continuous, shop.pfd_factor, lot['count'])
        else:
            full_dur = _dur(timing, None, shop.pfd_factor, lot['count'])
        remaining = max(1, min(H, full_dur - int(round(lot['elapsed']))))
        model.Add(start == 0)
        self.fixed_starts.add(id(start))
        model.Add(end == remaining)
        # Held on its machine until the machine actually goes down or its calibration
        # actually lapses (user ruling 12/30): held through it, the whole model was
        # infeasible (walk 2026-10-22); freed from minute 0, the machine was double-booked
        # now. Down already: not running there, so not held.
        held_len = remaining
        if fixed_m is not None:
            stops = [_minute(s, shop.horizon.start) for s, e in shop.machine_downtime.get(fixed_m, ())
                     if e > shop.horizon.start]
            lapse = shop.calibration_lapse.get(fixed_m)
            if lapse is not None:
                stops.append(_minute(lapse, shop.horizon.start))
            held_len = min([remaining] + [max(0, m) for m in stops if m < remaining])
            if held_len <= 0:
                fixed_m = None
        # No more running holds on a machine than it runs at once — one, or a concurrent
        # station's capacity: more, all mandatory from minute 0, can't fit, and that made
        # the whole solve infeasible. One past it keeps its time, held on no machine.
        if fixed_m is not None and self.running_on[fixed_m] >= shop.concurrent_cap.get(fixed_m, 1):
            fixed_m = None
        choices = []
        if fixed_m is not None:
            self.running_on[fixed_m] += 1
            # Its span, which the machine's gaps (off-shift, closures, bar changes) give
            # way to: it's running through them, and a gap under it was infeasible.
            self.running_spans[fixed_m].append((0, held_len))
            lit = model.NewBoolVar(f"ip_{key}_{fixed_m}")
            model.Add(lit == 1)
            iv = model.NewOptionalFixedSizeIntervalVar(start, held_len, lit, f"ipi_{key}")
            self.machine_intervals[fixed_m].append(iv)
            self.machine_tasks[fixed_m].append((lit, start, end, step_id, 0, wo.wo_id))
            choices.append((lit, fixed_m))
        else:
            model.NewIntervalVar(start, remaining, end, f"ipi_{key}")
        self._running_occupancy(step_id, key, start, end)
        self.tasks.append({'part_ids': lot['part_ids'], 'wo_id': wo.wo_id,
                           'step_id': step_id, 'start': start, 'end': end,
                           'choices': choices, 'pinned': True,
                           'planner_pinned': False, 'named_assign': [],
                           'requires_operator': False, 'in_progress': True,
                           'durs': {}, 'dur_free': remaining, 'est': 0,
                           'due': due_minutes, 'prio': penalty, 'preds': [],
                           'fixed_pos': (0, remaining, fixed_m),
                           # Written back as it is on the floor: its actual start and
                           # whoever started it (running.running_now).
                           'actual_start_dt': lot.get('started_at'),
                           'running_operator': lot.get('running_operator')})
        return self.tasks[-1]

    def _planned_op(self, *, wo, lot, step_id, timing, eligible, key, start, end,
                    release_min, due_minutes, penalty) -> dict:
        """An operation still to plan: its gates, its machine, the gauges/fixtures and
        crew it ties up, and the time fence from the live plan."""
        shop, model = self.shop, self.model
        if release_min:
            model.Add(start >= release_min)   # earliest-release gate
        # Buy-side material availability: gate the consuming op on the
        # earliest incoming receipt when purchased material is short; flag
        # the op when it's short with no known receipt date.
        mat_lb = max(shop.material_release.get((wo.wo_id, step_id), 0),
                     shop.material_release.get((wo.wo_id, None), 0))
        if mat_lb:
            model.Add(start >= mat_lb)
        mat_short = ((wo.wo_id, step_id) in shop.material_short
                     or (wo.wo_id, None) in shop.material_short)
        mat_detail = (shop.material_detail.get((wo.wo_id, step_id))
                      or shop.material_detail.get((wo.wo_id, None)) or "")

        choices, durs, dur_free = self._machine_choice(
            wo, step_id, timing, eligible, key, start, end, lot['count'])
        self._occupancy(step_id, key, start, end)
        lm, named_assign, front_len = self._labor(step_id, timing, key, start, end, lot['count'],
                                                  choices)
        fence = self._fence(wo, lot, step_id, timing, key, start, end, release_min, mat_lb,
                            choices, durs, dur_free, lm, named_assign, front_len)

        self.tasks.append({'part_ids': lot['part_ids'], 'wo_id': wo.wo_id,
                           'step_id': step_id,
                           'start': start, 'end': end, 'choices': choices,
                           'pinned': fence['pinned'], 'planner_pinned': fence['planner_pinned'],
                           'fixed_start_dt': fence['fixed_start_dt'],
                           'held_minute': fence['held_minute'],
                           'op_unfixed': fence['op_unfixed'],
                           'named_assign': named_assign,
                           'requires_operator': lm != 'off', 'front_len': front_len,
                           'material_short': mat_short,
                           'material_detail': mat_detail,
                           'durs': durs, 'dur_free': dur_free,
                           'est': max(release_min, mat_lb), 'due': due_minutes,
                           'prio': penalty, 'preds': [], 'fixed_pos': fence['held_pos'],
                           'warm': fence['warm_start']})
        return self.tasks[-1]

    def _machine_choice(self, wo, step_id, timing, eligible, key, start, end, count):
        """One of the step's eligible machines (optional intervals + exactly-one), or a
        machine-free interval. Returns `(choices, durs, dur_free)`."""
        shop, model = self.shop, self.model
        setup_int = int(round(timing.setup_minutes)) if timing else 0
        choices = []
        durs: dict = {}     # equip_id -> lot minutes on that machine
        dur_free = None     # lot minutes when the step uses no machine
        if eligible:
            for a in eligible:
                if a.equipment_id in shop.cycle_cap:
                    # Furnace/oven: fixed cycle time per load, ceil(count/cap)
                    # loads back-to-back (not per-part time).
                    dur = _batch_cycle_dur(timing, shop.cycle_cap[a.equipment_id], count)
                else:
                    dur = _dur_on_machine(timing, a, shop.continuous, shop.pfd_factor, count)
                durs[a.equipment_id] = dur
                lit = model.NewBoolVar(f"m_{key}_{a.equipment_id}")
                opt = model.NewOptionalFixedSizeIntervalVar(start, dur, lit, f"i_{key}_{a.equipment_id}")
                self.machine_intervals[a.equipment_id].append(opt)
                self.machine_tasks[a.equipment_id].append(
                    (lit, start, end, step_id, setup_int, wo.wo_id))
                model.Add(end == start + dur).OnlyEnforceIf(lit)
                choices.append((lit, a.equipment_id))
                penalty_lvl = _affinity_penalty(a.affinity)
                if penalty_lvl:
                    self.affinity_cost.append(lit * penalty_lvl)  # pay iff this machine is chosen
            model.AddExactlyOne([lit for lit, _ in choices])
        else:
            dur = _dur(timing, None, shop.pfd_factor, count)
            dur_free = dur
            model.NewIntervalVar(start, dur, end, f"i_{key}")
        return choices, durs, dur_free

    def _occupancy(self, step_id, key, start, end):
        """Occupancy interval for the finite secondary resources the lot ties up while
        it runs — measurement gauges and shared fixtures."""
        shop, model = self.shop, self.model
        if step_id in shop.occupancy_steps:
            size = model.NewIntVar(1, shop.H, f"sz_{key}")
            occ = model.NewIntervalVar(start, size, end, f"occ_{key}")
            for gauge_id in shop.secondary.get(step_id, ()):
                self.gauge_intervals[gauge_id].append(occ)
            for fixture_id in shop.fixture_by_step.get(step_id, ()):
                self.fixture_intervals[fixture_id].append(occ)

    def _running_occupancy(self, step_id, key, start, end):
        """A running op holds its gauges and fixtures until it ends, as a planned op does
        (`_occupancy`): without it, an op waiting for the same gauge was planned on top
        of the running one. Each resource is reserved by the first running op only —
        two already running on one gauge is the floor's fact, and pinning both at "now"
        on a no-overlap would make the whole solve infeasible."""
        shop, model = self.shop, self.model
        held = self.running_held
        gauges = [g for g in shop.secondary.get(step_id, ()) if ('g', g) not in held]
        fixtures = [f for f in shop.fixture_by_step.get(step_id, ()) if ('f', f) not in held]
        if not (gauges or fixtures):
            return
        occ = model.NewIntervalVar(start, model.NewIntVar(1, shop.H, f"sz_{key}"), end,
                                   f"occ_{key}")
        for g in gauges:
            held.add(('g', g))
            self.gauge_intervals[g].append(occ)
        for f in fixtures:
            held.add(('f', f))
            self.fixture_intervals[f].append(occ)

    def _labor(self, step_id, timing, key, start, end, count, choices=()):
        """Labor demand: ONE operator tends the lot at this operation (not one per
        piece). Full-attention → tied to the whole run; otherwise only the front touch,
        the machine then running on its own: setup + a load/unload per piece, or setup
        alone when a robot does the handling (`TimingData.operator_attended_time` — the
        same rule dispatch and capacity planning use). Feeds the crew-capacity
        cumulative. Returns `(lm, named_assign, front_len)`."""
        shop, model = self.shop, self.model
        lm = self.labor_model(step_id)
        named_assign: list = []  # (op_id, assign_lit) chosen in the NAMED phase
        front_len = None         # attended minutes for a load/unload step
        if lm != 'off':
            full = timing is None or timing.attention_type == 'full'
            if full:
                asz = model.NewIntVar(0, shop.H, f"asz_{key}")
                att_iv = model.NewIntervalVar(start, asz, end, f"att_{key}")
            else:
                front = int(round(timing.operator_attended_time(count)))
                front_len = front
                att_iv = (model.NewFixedSizeIntervalVar(start, front, f"att_{key}")
                          if front > 0 else None)
            if att_iv is not None:
                self.labor_intervals.append((att_iv, step_id, lm))
                if lm == 'named':
                    # Assign a SPECIFIC qualified operator to this lot (exact
                    # dual-resource): optional per-operator intervals a
                    # per-operator NoOverlap serialises, so a scarce specialist
                    # pushes the work late rather than leaving it uncovered.
                    # Coverage is HARD (exactly one operator) whenever someone
                    # qualified is on shift in the horizon with a cert that lasts it
                    # (user decision 2026-10-27): the old soft fallback needed a
                    # weight above everything else in the objective, which wrecked
                    # CP-SAT's bound. Only an op whose qualified people all lapse or
                    # are never on shift keeps the soft `uncov` escape.
                    pool = shop.skill_pools.get(step_id)
                    qualified = (pool if pool is not None else shop.all_op_ids) & shop.all_op_ids
                    assign_lits = []
                    lapses = shop.qual_lapse.get(step_id, {})
                    for op in qualified:
                        lit = model.NewBoolVar(f"na_{key}_{op}")
                        if op in lapses:
                            # Their cert runs out mid-horizon: only work
                            # finished by then is theirs to take.
                            model.Add(end <= lapses[op]).OnlyEnforceIf(lit)
                        if full:
                            oiv = model.NewOptionalIntervalVar(start, asz, end, lit, f"noi_{key}_{op}")
                        else:
                            oiv = model.NewOptionalFixedSizeIntervalVar(start, front, lit, f"noi_{key}_{op}")
                        self.named_op_intervals[op].append(oiv)
                        assign_lits.append(lit)
                        named_assign.append((op, lit))
                    # 9B: a machine whose type has its own training goes only to someone
                    # who holds it — the start gate would refuse anyone else.
                    can_run = self._machine_type_exclusions(step_id, choices, named_assign)
                    if assign_lits and any(op not in lapses and shop.op_minutes.get(op)
                                           and can_run(op) for op in qualified):
                        model.AddExactlyOne(assign_lits)
                    elif assign_lits:
                        uncov = model.NewBoolVar(f"nunc_{key}")
                        model.Add(sum(assign_lits) + uncov == 1)
                        self.named_uncovered.append(uncov)   # weighted coverage-first below
        return lm, named_assign, front_len

    def _machine_type_exclusions(self, step_id, choices, named_assign):
        """Forbid each (operator, machine) pair where the machine's type carries training
        the operator lacks (9B). Returns `can_run(op)`: whether the operator may run at
        least one of the step's machines — coverage is only made hard when someone can."""
        shop, model = self.shop, self.model
        if not shop.machine_type_pools:
            return lambda op: True
        if not choices:
            # Placed on no machine (its machines aren't scheduled): Start Work still
            # puts it on an authored one, and the gate checks that machine's type.
            barred = {op for op, _ in named_assign if not shop.may_run_unplaced(step_id, op)}
            for op, lit in named_assign:
                if op in barred:
                    model.Add(lit == 0)
            return lambda op: op not in barred
        allowed: dict = {}   # op -> may run some machine
        for mlit, eq_id in choices:
            pool = shop.machine_type_pool(step_id, eq_id)
            for op, lit in named_assign:
                if pool is None or op in pool:
                    allowed[op] = True
                else:
                    model.AddBoolOr([lit.Not(), mlit.Not()])
                    allowed.setdefault(op, False)
        return lambda op: allowed.get(op, True)

    def _fence(self, wo, lot, step_id, timing, key, start, end, release_min, mat_lb,
               choices, durs, dur_free, lm, named_assign, front_len) -> dict:
        """Time fence from the live plan. A lot inherits the state of its parts:
        planner-pinned if ANY part was, else frozen if its earliest part started inside
        the frozen zone. Frozen/pinned -> held EXACTLY (start, machine, operator) unless
        it can't happen there any more; slushy -> a stickiness cost on the lateness
        scale; liquid -> only a warm-start hint."""
        shop, model, H = self.shop, self.model, self.shop.H
        out = {'pinned': False,          # held fixed this solve
               'planner_pinned': False,  # the DB is_pinned flag — planner lock ONLY
               'fixed_start_dt': None,   # the live plan's exact start, for write-back
               'held_minute': None,      # the held minute, for exact write-back
               'held_pos': None,         # (start, end, machine) when held, for the greedy hint
               'op_unfixed': None,       # held op whose operator couldn't be kept
               'warm_start': None}       # the live plan's start when only hinted
        prevts = [shop.prev_map[(pid, step_id)] for pid in lot['part_ids']
                  if (pid, step_id) in shop.prev_map]
        if not prevts:
            return out
        rep = min(prevts, key=lambda pt: pt.start_time)
        any_pinned = any(pt.is_pinned for pt in prevts)
        # Ceiling, not floor: the horizon starts at "now", so an
        # operation the last plan put at "now" is a few seconds in the
        # past on the next solve. Flooring read that as minute -1 — a
        # passed slot — and freed it and everything after it.
        prev_raw = -int(-(rep.start_time - shop.horizon.start).total_seconds() // 60)
        prev_start = max(0, min(H, prev_raw))
        fence_held = any_pinned or prev_raw < shop.frozen_min
        why = None
        if fence_held:
            why = shop.frozen_refusal(
                prev_raw=prev_raw, rep=rep, release_min=release_min,
                mat_lb=mat_lb, choices=choices, durs=durs,
                dur_free=dur_free, step_id=step_id, lm=lm, front_len=front_len, named=bool(named_assign),
                process_id=wo.process_id, held_op=held_operator(prevts)[0],
                fixed_attended=self.fixed_attended)
        if fence_held and why is None:
            # Held: same machine, start no earlier than its slot. Held work on a
            # machine keeps its order and slides back together (`_add_held_order`),
            # so held work colliding with held work is never infeasible — it slides.
            fixed_m = rep.machine_id if choices else None
            op_dur = durs.get(fixed_m) if fixed_m else dur_free
            model.Add(start >= prev_start)
            slide = model.NewIntVar(0, shop.H_ext, f"slide_{key}")
            model.Add(slide >= start - prev_start)
            self.slide_terms.append(slide)
            if fixed_m is not None:
                # Ordered by the planned minute itself — negative for a slot gone
                # by. Clamped to "now", every passed slot tied at 0 and could be
                # put in any order, e.g. a part's second op ahead of its first:
                # a cycle with the route, so no plan at all.
                self.held_on_machine[fixed_m].append(
                    (prev_raw, start, end, step_id,
                     int(round(timing.setup_minutes)) if timing else 0,
                     wo.wo_id))
            for lit, eqid in choices:
                model.Add(lit == (1 if eqid == fixed_m else 0))
            # Keep its operator too — unless that person is already held
            # on other fixed work then. Operators on the live plan may
            # come from Dispatch, which models attention differently
            # from this solve; fixing every one exactly double-booked
            # people and made the whole fixed set infeasible (walk
            # 2026-10-21). Nor someone whose cert for the step lapses in
            # the horizon: held work may slide, and sliding past the lapse
            # would leave no way to finish it. Time and machine still hold;
            # the solve picks the operator.
            op_id = held_operator(prevts)[0]   # the hand-chosen row's person first (running.held_operator)
            if op_id is not None and named_assign:
                att = front_len if front_len is not None else op_dur
                span = (prev_start, prev_start + (att or 0))
                if (att and op_id not in shop.qual_lapse.get(step_id, {})
                        and not _overlaps(span[0], span[1],
                                          list(self.fixed_by_operator.get(op_id, ())) + shop.running_spans_by_op.get(op_id, []))):
                    for op, lit in named_assign:
                        model.Add(lit == (1 if op == op_id else 0))
                    self.fixed_by_operator[op_id].append(span)
                else:
                    # Reported if the plan does give it to someone else.
                    out['op_unfixed'] = op_id
            held_att = front_len if front_len is not None else op_dur
            if lm != 'off' and held_att:
                self.fixed_attended.append((prev_start, prev_start + held_att))
            if op_dur is not None:
                out['held_pos'] = (prev_start, prev_start + op_dur, fixed_m)
            out['pinned'] = True
            out['planner_pinned'] = any_pinned
            out['fixed_start_dt'] = rep.start_time
            # Exact write-back only for a slot still ahead: one already
            # passed was held at "now", and writing its old time back
            # would put the plan in the past.
            out['held_minute'] = prev_start if prev_raw >= 0 else None
            self.kept += 1
        else:
            if fence_held:
                self.freed.append({'part_ids': lot['part_ids'], 'step_id': step_id,
                                   'reason_code': why[0], 'reason': why[1],
                                   'was_pinned': any_pinned})
            if 0 <= prev_raw < shop.slushy_min:
                # Slushy (or a freed frozen op): prefer staying put,
                # priced against lateness so moving saves real time.
                dev = model.NewIntVar(0, shop.H_ext, f"stick_{key}")
                model.AddAbsEquality(dev, start - prev_start)
                self.stick_terms.append(('dev', dev, shop.slushy_per_min))
                if rep.machine_id:
                    for lit, eqid in choices:
                        if eqid == rep.machine_id:
                            self.stick_terms.append(('mach', lit, shop.slushy_machine_cost))
            self.warm_hints.append((start, prev_start))
            out['warm_start'] = prev_start
        return out

    def _add_pegs(self):
        """Cross-WO assembly-convergence pegs (plan #9): a component WO must finish
        (+ staging buffer) before its parent assembly WO may start. Both WOs are in
        this solve; multi-level BOMs chain transitively (A waits on B waits on C).
        When the BOM line names the consuming step, only that assembly step waits —
        pre-assembly parent work can overlap the component build; otherwise (no
        consumed_at_step authored) the whole parent waits, conservatively."""
        model = self.model
        for wo in self.shop.wos:
            parent_id = wo.pegged_to_wo_id
            if not parent_id or parent_id == wo.wo_id:
                continue
            child_ends = self.wo_ends.get(wo.wo_id)
            if not child_ends:
                continue
            if wo.pegged_consumes_step_id is not None:
                gated = self.wo_step_starts.get((parent_id, wo.pegged_consumes_step_id))
            else:
                gated = self.wo_starts.get(parent_id)
            if not gated:
                continue   # parent produced no (matching) tasks — e.g. already past it
            child_done = model.NewIntVar(0, self.shop.H_ext, f"child_done_{wo.wo_id}")
            model.AddMaxEquality(child_done, child_ends)
            for ps in gated:
                # A running op's start is a fact (fixed at 0): pegged after a component
                # still being made, the whole solve was infeasible.
                if id(ps) in self.fixed_starts:
                    continue
                model.Add(ps >= child_done + self.shop.staging_buffer)

    def _add_held_order(self):
        """Held work keeps its order on its machine: each held operation starts after
        the one planned before it (plus the changeover between them), so a slide
        carries the queue along instead of reshuffling it."""
        shop = self.shop
        for equipment_id, held in self.held_on_machine.items():
            held.sort(key=lambda h: h[0])
            for a, b in zip(held, held[1:]):
                gap = _transition(shop.changeover, equipment_id, a[3], b[3], b[4],
                                  a[5], b[5], shop.job_change_min)
                self.model.Add(b[1] >= a[2] + gap)

    def _add_machine_capacity(self):
        """Machine capacity. Lights-out machines (the default) run 24/7 and are blocked
        only by their downtime — a lot-operation may span nights/weekends. Machines
        flagged attended-only (`runs_unattended=False`) are instead confined to the
        shift calendar plus company overtime (operator must be present), so their
        unavailable gaps are the complement of the shift windows. Plant closures block
        every machine (`machine_gaps`). Continuous-feed machines also periodically stop
        for a bar change; those are recurring fixed downtime over the horizon."""
        shop, model, H = self.shop, self.model, self.shop.H
        for equipment_id, intervals in self.machine_intervals.items():
            # Running work is a fact: the gaps (off-shift, closures) give way under it.
            # A running op left past shift end sat in its machine's gap from minute 0
            # and made the whole tenant's solve infeasible. A hold ends where downtime or a
            # calibration lapse begins (_running_op), so neither is ever under one.
            spans = self.running_spans.get(equipment_id, [])
            machine_gaps = shop.machine_gaps(equipment_id)
            running = calendars._merge_intervals(spans)
            cap = shop.concurrent_cap.get(equipment_id)
            blocked, demands = [], []
            if cap:
                # A concurrent station keeps its gaps, each demanding the capacity less the
                # running holds under it: subtracted whole, a gap opened cap-1 slots inside
                # a closure or off-shift time.
                for i, (gs, ge) in enumerate(machine_gaps):
                    cuts = sorted({gs, ge, *(x for s, e in spans for x in (s, e) if gs < x < ge)})
                    for a, b in zip(cuts, cuts[1:]):
                        demand = cap - sum(1 for s, e in spans if s < b and a < e)
                        if demand > 0 and b > a:
                            blocked.append(model.NewFixedSizeIntervalVar(a, b - a, f"gap_{equipment_id}_{i}_{a}"))
                            demands.append(demand)
            else:
                for i, (gs, ge) in enumerate(calendars._subtract_intervals(machine_gaps, running)):
                    if ge > gs:
                        blocked.append(model.NewFixedSizeIntervalVar(gs, ge - gs, f"gap_{equipment_id}_{i}"))
                        demands.append(1)
            cm = shop.continuous.get(equipment_id)
            if cm is not None and cm.bar_change_interval_hours and cm.bar_change_duration_minutes:
                step = int(cm.bar_change_interval_hours * 60)
                dur_bc = max(1, int(round(cm.bar_change_duration_minutes)))
                t = step
                while t < H:
                    bc_end = t + min(dur_bc, H - t)
                    # Not under running work, nor inside a gap (downtime, closure, off-shift):
                    # a bar change overlapping one doubled the block and could fail a solve.
                    if not any(rs < bc_end and t < re for rs, re in running + machine_gaps):
                        blocked.append(model.NewFixedSizeIntervalVar(
                            t, bc_end - t, f"bar_{equipment_id}_{t}"))
                        demands.append(cap or 1)
                    t += step + dur_bc
            if cap:
                # CONCURRENT batch resource: up to `cap` jobs run at once. Downtime/closure
                # gaps demand the capacity (less running holds, above) so they still block
                # it. (CYCLE furnaces stay no-overlap — one load at a time — with a per-load
                # duration.)
                model.AddCumulative(intervals + blocked, [1] * len(intervals) + demands, cap)
            else:
                model.AddNoOverlap(intervals + blocked)

    def _add_changeovers(self):
        """Sequence-dependent setup / changeover: for each pair of tasks that could
        share a machine, insert the changeover gap in whichever order they run (gated on
        both being assigned to that machine). Same-step neighbours cost 0 (piece after
        piece); different-step neighbours pay the WorkCenterChangeover (or the incoming
        step's setup as a fallback). NoOverlap already prevents time overlap; this adds
        the transition gap on top."""
        shop, model = self.shop, self.model
        for equipment_id, mtasks in self.machine_tasks.items():
            # Batch/process resources (either mode) don't do pairwise "consecutive"
            # changeover — concurrent jobs overlap; a furnace cycle bakes setup into its
            # per-load duration.
            if equipment_id in shop.concurrent_cap or equipment_id in shop.cycle_cap:
                continue
            for i in range(len(mtasks)):
                pi, si, ei, stepi, setupi, woi = mtasks[i]
                for j in range(i + 1, len(mtasks)):
                    pj, sj, ej, stepj, setupj, woj = mtasks[j]
                    t_ij = _transition(shop.changeover, equipment_id, stepi, stepj, setupj,
                                       woi, woj, shop.job_change_min)
                    t_ji = _transition(shop.changeover, equipment_id, stepj, stepi, setupi,
                                       woj, woi, shop.job_change_min)
                    if not t_ij and not t_ji:
                        continue
                    i_before_j = model.NewBoolVar(f"seq_{equipment_id}_{i}_{j}")
                    model.Add(sj >= ei + t_ij).OnlyEnforceIf([pi, pj, i_before_j])
                    model.Add(si >= ej + t_ji).OnlyEnforceIf([pi, pj, i_before_j.Not()])

    def _add_gauges_and_fixtures(self):
        # Secondary gauges: one task at a time per gauge.
        for intervals in self.gauge_intervals.values():
            self.model.AddNoOverlap(intervals)
        # Fixtures: cumulative — at most `quantity` concurrent users.
        for fixture_id, intervals in self.fixture_intervals.items():
            capacity = self.shop.fixtures[fixture_id].quantity
            # None available: its steps are cut (data.get_unrunnable_steps), so what's
            # left here is work already running, which holds its tool. A cap of 0
            # against it made the whole plan infeasible.
            if capacity <= 0:
                continue
            self.model.AddCumulative(intervals, [1] * len(intervals), capacity)

    def _add_capacity(self, intervals, windows, tag):
        """Cumulative capping `intervals` at the headcount on shift in `windows`,
        with deficit blockers so low-staff (and zero-staff) stretches are respected."""
        model = self.model
        cap, segs = _staffing_segments(windows, self.shop.horizon.start, self.shop.H)
        if not intervals or cap <= 0:
            return
        ivs = list(intervals)
        dems = [1] * len(intervals)
        for a, b, count in segs:
            deficit = cap - count
            if deficit > 0 and b > a:
                ivs.append(model.NewFixedSizeIntervalVar(a, b - a, f"{tag}_{a}_{b}"))
                dems.append(deficit)
        model.AddCumulative(ivs, dems, cap)

    def _add_labor_capacity(self):
        """Labor capacity (Layer-1 crew constraint): the attended operations may not
        demand more operators at once than the crew on shift — a cumulative resource
        whose capacity varies by shift. Deficit "blocker" intervals consume the gap
        between each segment's headcount and the peak, so an off-shift stretch (count
        0) is fully blocked — attended work is pushed into staffed hours while machines
        keep running lights-out. Skipped entirely when no crew is rostered (cap 0), so
        a tenant without shift/roster data schedules unconstrained as before."""
        shop = self.shop
        # Total crew: no more concurrent attended work than operators on shift (applies
        # to POOL and NAMED lots alike — every attended op needs one of the crew).
        self._add_capacity([iv for iv, _, _ in self.labor_intervals], shop.op_windows, "crew")

        # Per-skill (POOL model only): each training-gated step's attended work is capped
        # at ITS qualified crew on shift, so a scarce skill runs limited-at-a-time and the
        # excess pushes later. NAMED steps are handled exactly below instead.
        pool_intervals: dict = defaultdict(list)
        for iv, sid, m in self.labor_intervals:
            if m == 'pool':
                pool = shop.skill_pools.get(sid)
                if pool:
                    pool_intervals[pool].append(iv)
        for i, (pool, intervals) in enumerate(pool_intervals.items()):
            pool_windows = {u: w for u, w in shop.op_windows.items() if u in pool}
            self._add_capacity(intervals, pool_windows, f"skill{i}")

        # NAMED model: a specific operator runs each lot and can't be in two places — a
        # per-operator NoOverlap over their assigned intervals, blocked outside their
        # shift. This is the exact dual-resource assignment for specialist steps.
        for op, intervals in self.named_op_intervals.items():
            _, off_segs = _staffing_segments({op: shop.op_windows.get(op, [])},
                                             shop.horizon.start, shop.H)
            # Off shift, and on running work they started (merged: two jobs started
            # together overlap, and that's what happened, not a booking).
            # Running work they started books them (shop.running_spans_by_op — the one
            # reading: every running visit, a held order's too, attended part only).
            spans = [(a, b) for a, b, c in off_segs if c == 0 and b > a] + shop.running_spans_by_op.get(op, [])
            blockers = [self.model.NewFixedSizeIntervalVar(a, b - a, f"noff_{op}_{a}")
                        for a, b in calendars._merge_intervals(spans) if b > a]
            self.model.AddNoOverlap(intervals + blockers)

    def _set_objective(self):
        if not self.tasks:
            return
        shop, model = self.shop, self.model
        H = shop.H_ext   # every bound below reaches past the horizon too
        stick_terms = self.stick_terms
        makespan = model.NewIntVar(0, H, "makespan")
        model.AddMaxEquality(makespan, [t['end'] for t in self.tasks])
        stickiness = (sum(w * v for kind, v, w in stick_terms if kind == 'dev')
                      + sum(w * (1 - v) for kind, v, w in stick_terms if kind == 'mach'))
        urgent_per_min = max(1, _penalty_cents_per_min(shop.config, 1))
        slide_cost = _SLIDE_WEIGHT_FACTOR * urgent_per_min * sum(self.slide_terms)
        obj = (sum(self.lateness_cost) + makespan + stickiness + slide_cost
               + sum(self.affinity_cost) + sum(self.max_time_penalty))
        if self.named_uncovered:
            # Coverage-first (lexicographic-by-weight): one uncovered attended op is
            # priced ABOVE the largest the rest of the objective could ever reach, so
            # the solver NEVER trades coverage for less lateness/makespan — pushing
            # work late is always preferred to leaving it unstaffed.
            max_pen = max((_penalty_cents_per_min(shop.config, w.priority) for w in shop.wos),
                          default=0)
            stick_max = (sum(w * (H if kind == 'dev' else 1) for kind, _v, w in stick_terms)
                         + _SLIDE_WEIGHT_FACTOR * max(1, _penalty_cents_per_min(shop.config, 1))
                         * H * len(self.slide_terms))
            w_unc = (len(self.tasks) * (H + shop.H) * max_pen + H + stick_max
                     + len(self.affinity_cost) * _AFFINITY_PENALTY_DEFAULT
                     + len(self.max_time_penalty) * _CURE_WINDOW_WEIGHT + 1)
            obj = obj + w_unc * sum(self.named_uncovered)
        model.Minimize(obj)

    def _add_hints(self, machine_hints):
        model = self.model
        for var, minute in self.warm_hints:            # warm-start from the previous schedule
            model.AddHint(var, minute)

        if machine_hints is None and self.tasks:
            # A dispatch-rule starting plan for every operation the live plan doesn't
            # already hint (`greedy_plan`) — CP-SAT then improves on it rather than
            # searching from nothing, which is where run-to-run swings came from.
            for t, (gs, ge, geq) in self.shop.greedy_plan(self.tasks):
                if t['fixed_pos'] is not None or t.get('warm') is not None:
                    continue
                model.AddHint(t['start'], gs)
                model.AddHint(t['end'], ge)
                for lit, eqid in t['choices']:
                    model.AddHint(lit, 1 if eqid == geq else 0)

        if machine_hints:
            # Hint the MACHINE choice from the machine phase (that layout is good),
            # but NOT the start time — leaving times free lets the operator phase push
            # attended work out into idle capacity to cover it, instead of clinging to
            # the machine phase's compact makespan and parking lots as uncovered.
            for _i, _t in enumerate(self.tasks):
                _h = machine_hints.get(_i)
                if not _h:
                    continue
                for _lit, _eqid in _t['choices']:
                    if _eqid == _h[1]:
                        model.AddHint(_lit, 1)

    # --- solving ---------------------------------------------------------------

    def solve(self, tlimit) -> dict:
        from ortools.sat.python import cp_model

        solver = cp_model.CpSolver()
        # The planner's stopping rules, both from Scheduling settings: the time limit
        # (split across phases by the caller) and the relative gap at which a plan
        # is proven good enough. Nothing else stops the search.
        from Tracker.services.scheduling.limits import solver_seconds
        solver.parameters.max_time_in_seconds = solver_seconds(tlimit)
        gap = getattr(self.shop.config, 'relative_gap_limit', None)
        if gap is not None:
            solver.parameters.relative_gap_limit = float(gap)
        cp_status = _cp_solve(solver, self.model) if self.tasks else cp_model.OPTIMAL
        solved = cp_status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
        return {'cp_status': cp_status, 'solver': solver, 'tasks': self.tasks,
                'lateness_terms': self.lateness_terms, 'solved': solved,
                'max_time_viols': self.max_time_viols, 'stick_terms': self.stick_terms,
                'freed': self.freed, 'kept': self.kept}


def _solve_phase(shop, labor_override, machine_hints, tlimit) -> dict:
    phase = _Phase(shop, labor_override)
    phase.build(machine_hints)
    return phase.solve(tlimit)


def _wall_ms(phase_result) -> int:
    return int(phase_result['solver'].WallTime() * 1000) if phase_result['tasks'] else 0


def _solve_with_fence(shop, time_limit_seconds):
    """The phases, with the frozen fence held. Returns
    `(final_phase_result, machine_solve_ms, operator_solve_ms)`.

    Two-phase when operator matching is on AND a crew is rostered: solve machines
    (pooled labor, ~40% of the budget), then re-solve assigning specific operators
    warm-started from that layout (~60%). Else a single fast machine solve. The
    per-phase wall-clock is surfaced to the planner: how long the machine (Layer-1)
    vs named-operator (Layer-2 in-solve) side each took.

    The fence is never loosened by the solver (user decision 2026-10-27, standard
    time-fence practice: only a person moves frozen work). Held work that can't happen
    where it is isn't held (`Shop.frozen_refusal`, with its reason), and held work
    colliding with held work slides in order. If a solve still finds no plan, it
    fails: the live plan stays on the board, stale, with the reason
    (`write_back.persist`)."""
    if bool(getattr(shop.config, 'match_operators', False)) and bool(shop.all_op_ids):
        _ta = max(1, int(time_limit_seconds * 0.4))
        _pa = _solve_phase(shop, 'pool', None, _ta)
        if not _pa['solved']:
            return _pa, _wall_ms(_pa), 0
        _sa = _pa['solver']
        _hints = {i: (_sa.Value(t['start']), _chosen_machine(t, _sa))
                  for i, t in enumerate(_pa['tasks'])}
        _pb = _solve_phase(shop, 'named', _hints, max(1, time_limit_seconds - _ta))
        return (_pb if _pb['solved'] else _pa), _wall_ms(_pa), _wall_ms(_pb)
    out = _solve_phase(shop, None, None, time_limit_seconds)
    return out, _wall_ms(out), 0
