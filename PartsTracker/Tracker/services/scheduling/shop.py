"""What a solve reads: the shop as the solver sees it, loaded once per solve.

`Shop` gathers the work, machines and their calendars, the crew, the live plan and the
tenant's settings from the data layer — already converted to integer minutes from the
horizon start where the model needs them — and answers the questions the model builder
asks of them (when a machine can't run, who is on shift, whether held work can stay).
"""
from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from Tracker.services.core.clock import plant_tz
from Tracker.services.scheduling import calendars, data
from Tracker.services.scheduling.solver_terms import (
    _SLUSHY_MACHINE_MINUTES, SLUSHY_STICKINESS, _OTWindow, _earliest_slot,
    _job_change_minutes, _minute, _overlaps, _peak_with, _penalty_cents_per_min,
    _pfd_factor, _staffing_segments, _to_minutes, _window_gaps,
)


class Shop:
    """Everything a solve reads, shared by every phase."""

    def __init__(self, tenant):
        from Tracker.models.scheduling import OptimizationConfig

        self.tenant = tenant
        self.tz = plant_tz(tenant)   # the plant's zone: due and release dates are its days
        # A step in the active work that needs a certification no rostered operator
        # holds can't be executed, so nothing is planned from it onward — but the rest
        # of the shop still gets a plan (user decision 2026-10-22: one leaver or one
        # lapsed cert used to refuse every solve). Not scheduled reports the cut work
        # with who holds the cert and why they don't count. (Scarce-but-present skills
        # are handled by the labor capacity: they serialize and push work late.)
        from Tracker.services.scheduling.preflight import find_unstaffable_steps
        self.unstaffable = {(UUID(g['step_id']), g['process_id'])
                            for g in find_unstaffable_steps(tenant)}

        horizon = self.horizon = data.get_schedule_horizon(tenant)
        self.unrunnable = data.get_unrunnable_steps(tenant, horizon)  # every machine down
        H = self.H = max(1, _minute(horizon.end, horizon.start))
        # Room past the horizon end. More work than the horizon holds used to make the
        # whole solve infeasible; now the excess lands out here, isn't written to the
        # board, and is reported in Not scheduled (standard APS overload handling).
        # Calendars, downtime and crew aren't modelled past H — it only has to hold the
        # overflow long enough to say what didn't fit.
        self.H_ext = 3 * H
        self.wos = data.get_active_workorders(tenant)
        # First pieces (item 7): what stands per (wo, step), and the shift changes
        # (minutes) a per-shift first piece is made again at.
        self.fp_state = data.get_first_piece_state(tenant, self.wos)
        self.shift_changes = sorted({_minute(at, horizon.start)
                                     for at in calendars.get_shift_changes(tenant, horizon)})
        # wo -> minute its deviation ends (no start from then on; <= 0: already ended).
        self.deviation_end = {wid: _minute(at, horizon.start)
                              for wid, at in data.get_deviation_ends(tenant, self.wos).items()}
        self.timings = data.get_step_timings(tenant)
        self.affinities = data.get_step_equipment_affinities(tenant)
        self.availability = data.get_machine_availability(tenant, horizon)
        self.calibration_lapse = data.get_calibration_lapses(tenant, horizon)  # eq -> expiry
        self.attended_only = data.get_attended_only_machines(tenant)  # shift-confined machines
        self.overtime_windows = calendars.get_overtime_machine_windows(tenant, horizon)  # extra/weekend shifts (union)
        self.machine_downtime = data.get_machine_downtime(tenant, horizon)  # eq -> [(s,e)]
        closures = calendars.get_calendar_closures(tenant, horizon)  # plant holidays/shutdowns
        (self.material_release, self.material_short,
         self.material_detail) = data.get_material_gates(tenant, horizon)  # buy-side
        self.op_windows = calendars.get_operator_shift_windows(tenant, horizon)  # rostered crew
        self.skill_pools = data.get_step_operator_pools(tenant)  # gated step -> qualified crew
        # 9B: who may run a step on a machine whose type has its own training, and each
        # such machine's type.
        self.machine_type_pools, self.machine_type_of = data.get_machine_type_pools(tenant)
        # step -> {op: minute their cert for it lapses}, for lapses inside the horizon.
        self.qual_lapse = {
            sid: {uid: max(0, _minute(lapse, horizon.start))
                  for uid, (lapse, _name) in by_op.items()}
            for sid, by_op in data.get_operator_qualification_lapses(tenant, horizon).items()}
        self.labor_models = data.get_step_labor_models(tenant)  # step -> off|pool|named
        self.all_op_ids = frozenset(o.user_id for o in data.get_dispatchable_operators(tenant))
        self.secondary = data.get_step_secondary_resources(tenant)   # step_id -> {gauge_id}
        self.fixtures = data.get_fixture_availability(tenant)         # fixture_id -> FixtureData
        self.changeover = data.get_changeover_matrix(tenant)         # (equip, from, to) -> minutes
        self.continuous = {cm.equipment_id: cm for cm in data.get_continuous_machines(tenant)}
        prev = data.get_previous_schedule(tenant)                   # for pins + warm-start
        config = self.config = OptimizationConfig.objects.filter(tenant=tenant).first()
        # Outside processing: subcontract steps schedule as elapsed calendar time (no machine/
        # crew); parts already at the vendor pin to their expected return. {step_id: minutes},
        # {(part_id, step_id): return-minute}.
        osp = data.get_outside_process_data(tenant, config, horizon)
        self.osp_minutes = osp['step_minutes']
        self.osp_return = osp['return_min']
        # Batch/process resources. concurrent_cap → up to N jobs at once (cumulative);
        # cycle_cap → furnace: one load at a time, ceil(count/cap) loads at a fixed cycle time.
        _bc = data.get_machine_batch_capacities(tenant)
        self.concurrent_cap = _bc['concurrent']
        self.cycle_cap = _bc['cycle']

        self.prev_map = {}
        if prev is not None:
            self.prev_map = {(t.part_id, t.step_id): t for t in prev.tasks}
        self.frozen_min = _minute(horizon.frozen_end, horizon.start)
        self.slushy_min = _minute(horizon.slushy_end, horizon.start)
        self.staging_buffer = config.staging_buffer_minutes if config else 0
        self.move_min = config.default_move_minutes if config else 0  # inter-op transfer/queue gap
        # Plant closures (holidays/shutdowns) block EVERY machine, in minute space.
        # Convert conservatively — floor the start, CEIL the end — so a closure is always
        # covered in full (flooring the end would leave its final sub-minute schedulable).
        self.closure_gaps = []
        for _cs, _ce in closures:
            ms = max(0, _minute(_cs, horizon.start))
            me = min(H, -(-int((_ce - horizon.start).total_seconds()) // 60))  # ceil to minute
            if ms < me:
                self.closure_gaps.append((ms, me))
        self.job_change_min = _job_change_minutes(config)   # WO-change setup on the same op
        self.pfd_factor = _pfd_factor(config)               # attended-time allowance multiplier

        self.op_minutes = {u: _to_minutes(w, horizon.start, H) for u, w in self.op_windows.items()}
        # Clock-outs (TimeEntry breaks and lunches; an open one: 30 min) — the same input
        # Dispatch gives running.available, so 'on shift for the slot' is one answer.
        self.op_clocked_out = {u: _to_minutes(iv, horizon.start, H)
                               for u, iv in calendars.get_operator_unavailability(tenant, horizon).items()}
        _crew_cap, self.crew_segs = _staffing_segments(self.op_windows, horizon.start, H)
        normal_per_min = max(1, _penalty_cents_per_min(config, 3))
        self.slushy_per_min = max(1, round(normal_per_min * SLUSHY_STICKINESS))
        self.slushy_machine_cost = normal_per_min * _SLUSHY_MACHINE_MINUTES

        # Which steps need an unconditional occupancy interval (gauge and/or fixture).
        self.fixture_by_step: dict = defaultdict(list)
        for fx in self.fixtures.values():
            for step_id in fx.step_ids:
                self.fixture_by_step[step_id].append(fx.fixture_id)
        self.occupancy_steps = set(self.secondary) | set(self.fixture_by_step)
        self._gap_cache: dict = {}

    def machine_gaps(self, equipment_id) -> list[tuple]:
        """Minutes a machine can't run: downtime (lights-out machines) or outside the
        shift calendar plus overtime (attended-only ones), and plant closures and a
        calibration lapse for every machine. Merged, so a NoOverlap over them is
        well-formed."""
        horizon, H = self.horizon, self.H
        if equipment_id in self.attended_only:
            avail = list(self.availability.get(equipment_id, []))
            avail += [_OTWindow(s, e) for (s, e) in self.overtime_windows]
            gaps = _window_gaps(avail, horizon.start, H)
        else:
            gaps = []
        # Downtime blocks every machine. For an attended one it is also netted out of
        # its shift windows — but with no shift calendar those windows are empty,
        # read as "always available", and a machine down for days stayed bookable.
        gaps += _to_minutes(self.machine_downtime.get(equipment_id, []), horizon.start, H)
        # A calibration lapsing in the horizon blocks the machine from then on, lights-out
        # or attended (truncated windows alone missed both: see get_calibration_lapses).
        lapse = self.calibration_lapse.get(equipment_id)
        if lapse is not None:
            gaps.append((max(0, _minute(lapse, horizon.start)), H))
        # Merged, so the blocked intervals fed to one AddNoOverlap never overlap.
        return calendars._merge_intervals(gaps + self.closure_gaps)

    def crew_on_shift(self, a, b) -> int:
        """The fewest operators on shift at any point in [a, b)."""
        counts = [c for sa, sb, c in self.crew_segs if sa < b and a < sb]
        return min(counts) if counts else 0

    def machine_type_pool(self, step_id, equipment_id):
        """Who may run `step_id` on `equipment_id` when its type carries its own training
        (9B), or None when the type doesn't — no restriction beyond the step's."""
        return self.machine_type_pools.get((step_id, self.machine_type_of.get(equipment_id)))

    def may_run_unplaced(self, step_id, op) -> bool:
        """For an op the solve places on no machine (its machines aren't scheduled):
        whether `op` may run it on one of the step's authored machines — the one Start
        Work picks, whose type's training the start gate checks (9B, Session walk
        2026-11-16). True when the step lists no machine. The step's production
        machines, as the gate reads them — a tool it names isn't a machine it runs on."""
        cache = self.__dict__.setdefault('_production_machines', {})
        if step_id not in cache:
            from Tracker.services.mes.parts import production_machines
            cache[step_id] = [e.id for e in production_machines(step_id)]
        authored = cache[step_id]
        if not authored:
            return True
        return any(pool is None or op in pool
                   for pool in (self.machine_type_pool(step_id, e) for e in authored))

    def frozen_refusal(self, *, prev_raw, **kw):
        """Why a frozen or planner-pinned operation can't be held where the live plan
        put it, as `(code, text)` — or None, when it is held exactly.

        A slot already gone by slides to "now", and everything whose slot went by slides
        there together — so the crew (or its operator) running out at "now" is really
        the slot having passed unstarted, and is reported as that (user decision
        2026-10-27). A machine down or the plant closed still says so."""
        why = self._refusal(prev_raw=prev_raw, **kw)
        if why and prev_raw < 0 and why[0] in ('crew_full', 'operator_unavailable'):
            return ('slot_passed', "its slot passed unstarted")
        return why

    def _refusal(self, *, prev_raw, rep, release_min, mat_lb, choices, durs, dur_free,
                 step_id, lm, front_len, fixed_attended=(), named=True, process_id=None, held_op=None):
        """The reason itself, before `frozen_refusal` names a passed slot as such.

        Only reasons it CAN'T happen there: its order may not start yet or its material
        isn't in; its machine is out of service, no longer eligible or blocked
        (downtime, closure, off-shift), or its type needs training nobody on the crew
        holds; the crew on shift is already taken; or its operator is off the crew, no
        longer qualified (for the step, or for its machine's type) or not on shift then. A slot that
        has passed, or a predecessor running late, is not a reason: held work slides
        later in its order. A part that moved on, was scrapped or shipped, or whose
        order is held or cancelled, simply isn't in this solve, so its old slot isn't
        consulted at all."""
        ps = max(0, prev_raw)   # a slot already passed slides to now
        if release_min and ps < release_min:
            return ('not_released', "its order can't start that early")
        if mat_lb and ps < mat_lb:
            return ('material', "its material doesn't arrive in time for that slot")
        eq = rep.machine_id
        if choices:
            if eq is None or eq not in durs:
                return ('machine_unavailable',
                        "its machine is out of service or no longer eligible for the step")
            op_dur = durs[eq]
            if _overlaps(ps, ps + op_dur, self.machine_gaps(eq)):
                return ('machine_blocked',
                        "its machine is down, closed or off-shift in that slot")
            # 9B: a machine whose type has its own training needs someone who holds it
            # (the start gate checks it); held there with nobody trained, it can't run.
            type_pool = self.machine_type_pool(step_id, eq)
            if lm != 'off' and type_pool is not None and not (type_pool & self.all_op_ids):
                return ('machine_untrained',
                        "nobody on the crew holds the training its machine's type needs")
        else:
            op_dur = dur_free or 1
            if _overlaps(ps, ps + op_dur, self.closure_gaps):
                return ('closure', "the plant is closed in that slot")
            if lm != 'off' and self.machine_type_pools and not any(
                    self.may_run_unplaced(step_id, o) for o in self.all_op_ids):
                return ('machine_untrained',
                        "nobody on the crew holds the training its machine's type needs")
        att_len = front_len if front_len is not None else op_dur
        if lm != 'off' and att_len and self.crew_segs:
            # The crew on shift is a hard cap on attended work at once. Held work
            # that would exceed it (another plan's double-booking, the crew shrinking
            # under it) can't all hold; this one goes back to planning.
            if _peak_with(ps, ps + att_len, fixed_attended) > self.crew_on_shift(ps, ps + att_len):
                return ('crew_full', "the crew on shift then is already taken by other "
                        "fixed work")
        op = held_op if held_op is not None else getattr(rep, 'assigned_operator_id', None)
        # Pool mode (named=False): the operator is Dispatch's to fill, not part of the slot —
        # one absent or no longer qualified goes back to Dispatch; the op stays held
        # (fence ruling 10/21: freed only when it can't happen where it is).
        if op is not None and lm != 'off' and named:
            att = front_len if front_len is not None else op_dur
            if (why := self.operator_unfit(op, step_id, eq if choices else None,
                                           span=(ps, ps + att) if att is not None else None,
                                           process_id=process_id)):
                return why
        return None

    def _step_process(self, step_id, process_id):
        """`(Step, Process or None)` objects for the qualification check, cached."""
        cache = self.__dict__.setdefault('_objs', {})
        if ('s', step_id) not in cache:
            from Tracker.models import Steps
            cache[('s', step_id)] = Steps.objects.get(pk=step_id)   # tenant-safe: an id from this tenant's solve
        if process_id is not None and ('p', process_id) not in cache:
            from Tracker.models import Processes
            cache[('p', process_id)] = Processes.objects.filter(pk=process_id).first()   # tenant-safe: an id from this tenant's solve
        return cache[('s', step_id)], (cache[('p', process_id)] if process_id is not None else None)

    def _machines_for(self, step_id, machine_id) -> list:
        """The machine(s) work would run on: its own, or on none, the step's production
        machines (as may_run_unplaced reads them)."""
        cache = self.__dict__.setdefault('_mach', {})
        key = (step_id, machine_id)
        if key not in cache:
            from Tracker.models import Equipments
            from Tracker.services.mes.parts import production_machines
            cache[key] = (list(Equipments.objects.filter(pk=machine_id).select_related('equipment_type'))  # tenant-safe: an id from this tenant's solve
                          if machine_id is not None else production_machines(step_id))
        return cache[key]

    @property
    def running_spans_by_op(self) -> dict:
        """{operator: [(0, attended remainder)]} of running work they started, in solve
        minutes — "other fixed work" a held operator can't also be fixed onto in a named
        solve (they keep the slot and machine; someone free takes it). Attended part
        only; a step needing nobody books nobody."""
        cache = self.__dict__.get('_running_by_op')
        if cache is not None:
            return cache
        # The one reading (running.running_busy) — every running visit, a held order's too.
        from Tracker.services.scheduling.running import running_busy
        busy = running_busy(self.tenant, self.timings, self.labor_models, self.horizon.read_at or self.horizon.start)
        self.__dict__['_running_by_op'] = {
            op: [(0, max(0, _minute(e, self.horizon.start))) for _s, e in spans] for op, spans in busy.items()}
        return self.__dict__['_running_by_op']

    @property
    def _qual_cache(self) -> dict:
        return self.__dict__.setdefault('_qualified', {})

    def operator_unfit(self, op, step_id, machine_id, span=None, process_id=None) -> tuple | None:
        """Why `op` can no longer run `step_id` (on `machine_id`, None for no machine) in
        `span` (minutes, its attended part), as `(code, text)`, or None: off the crew, not
        qualified for the step or the machine's type (9B), or not on shift for the slot
        (op_minutes nets out leave, sickness and training — user ruling 12/30). The one
        test a held operator meets — to stay on held work in a named solve (_refusal) and
        to be carried onto it otherwise (write_back)."""
        if op not in self.all_op_ids:
            return ('operator_off_crew', "its operator is no longer on the crew")
        # Qualified from the one source Dispatch reads too (running.qualified_operators):
        # the work order's own process, and the machine's type — on no machine, any of
        # the step's production machines.
        from Tracker.services.scheduling.running import qualified_operators
        if op not in qualified_operators(self.tenant, *self._step_process(step_id, process_id),
                                         self._machines_for(step_id, machine_id), self._qual_cache):
            return ('operator_unqualified', "its operator is no longer qualified for it")
        from Tracker.services.scheduling.running import available
        if span is not None and not available(self.op_minutes.get(op, ()), span[0], span[1],
                                              self.op_clocked_out.get(op, ())):
            return ('operator_unavailable', "its operator isn't on shift then (rota, leave or training)")
        return None

    def greedy_plan(self, tasks) -> list:
        """A quick dispatch-rule plan: `[(task, (start, end, machine))]`.

        Operations are placed once their predecessors are, earliest due date first
        (higher late penalty breaking ties), each on the eligible machine where it
        finishes soonest — clear of that machine's downtime, closures and off-shift
        time and of whatever is already on it. Held, running and at-vendor work
        stays where it is. Crew limits, changeovers, gauges and fixtures are left to
        CP-SAT, which repairs the hint where it doesn't fit; the point is a good
        first plan in milliseconds, not a feasible one."""
        plan: dict = {}
        busy: dict = defaultdict(list)
        by_id = {id(t): t for t in tasks}
        for t in tasks:
            if t.get('fixed_pos') is not None:
                plan[id(t)] = t['fixed_pos']
                if t['fixed_pos'][2] is not None:
                    busy[t['fixed_pos'][2]].append(t['fixed_pos'][:2])
        pending = [t for t in tasks if id(t) not in plan]
        while pending:
            ready = [t for t in pending if all(id(p) in plan for p in t['preds'])]
            if not ready:          # a cycle can't happen on a resolved route; be safe
                ready = pending
            t = min(ready, key=lambda x: (x['due'] if x['due'] is not None else 10 * self.H,
                                          -(x['prio'] or 0)))
            pending.remove(t)
            est = max([t['est'] or 0] + [plan[id(p)][1] + self.move_min for p in t['preds']])
            if t['durs']:
                best = None
                for eq, d in t['durs'].items():
                    if eq not in self._gap_cache:
                        self._gap_cache[eq] = self.machine_gaps(eq)
                    st = _earliest_slot(est, d, self._gap_cache[eq] + busy[eq])
                    if best is None or st + d < best[1]:
                        best = (st, st + d, eq)
                plan[id(t)] = best
                busy[best[2]].append(best[:2])
            else:
                d = t['dur_free'] or 1
                plan[id(t)] = (est, est + d, None)
        return [(by_id[k], v) for k, v in plan.items()]
