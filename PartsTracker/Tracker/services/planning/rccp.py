"""Rough-Cut Capacity Planning (RCCP) + Capable-to-Promise (CTP).

Aggregate capacity-vs-load over monthly buckets — no sequencing, no solver, so it
scales to years. Two resources per bucket:
  - LABOR: dispatchable crew × working hours (operators are usually the binding
    constraint — see the scheduling work; ignoring labor would give falsely
    optimistic promises).
  - MACHINE, per work center: schedulable equipment × operating hours (calendar
    hours when lights-out, shift hours when attended — reuses the runs_unattended
    resolution).

Load is the work still to do: each active work order's units from their current step
onward (operations done, and units finished or shipped, add nothing), plus units the
order is for that aren't parts yet over the whole route, times cycle time. Open order
lines add their unplanned remainder over the whole route.

CTP explodes a candidate order's routing the same way, adds it to the load, and
checks whether any resource in the affected bucket crosses capacity — answering
"can we take 500 injectors in six months?" with yes/no + the binding resource +
the earliest bucket it fits.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from django.utils import timezone

from Tracker.services.core.clock import plant_midnight

from Tracker.services.scheduling import calendars
from Tracker.models import order_status_meaning
from Tracker.services.scheduling import data as sched_data
from Tracker.services.planning.material_load import material_series


# --- buckets ---------------------------------------------------------------

@dataclass(frozen=True)
class Bucket:
    label: str          # "2026-09"
    start: datetime
    end: datetime       # exclusive
    working_hours: float   # per-person shift hours in the bucket (labor basis)
    calendar_hours: float  # wall-clock hours less plant closures (lights-out basis)


def _hours(a: datetime, b: datetime) -> float:
    """Elapsed hours from `a` to `b`. Two datetimes in the same zone subtract as wall
    clock, so a month with a daylight-saving change read an hour long (March) or short
    (November) and a night shift across the change an hour off; through UTC it's the
    time that actually passes."""
    from datetime import timezone as dt_timezone
    return (b.astimezone(dt_timezone.utc) - a.astimezone(dt_timezone.utc)).total_seconds() / 3600


def _open_hours(tenant, start: datetime, end: datetime) -> float:
    """Wall-clock hours in [start, end) less plant closures — what a lights-out machine
    offers. A closure stops EVERY machine, lights-out included, matching the solver
    (`calendars.get_calendar_closures`), with yearly closures in every year (user
    decision 2026-11-02). If a closure ever needs to leave lights-out running, that is a
    flag on the closure, read here and in the solver — not a planning-only exception.
    Machine downtime is not subtracted."""
    from Tracker.services.scheduling.data import HorizonData
    if end <= start:
        return 0.0
    horizon = HorizonData(start=start, end=end, frozen_end=start, slushy_end=start)
    closed = sum(max(0.0, _hours(max(a, start), min(b, end)))
                 for a, b in calendars.get_calendar_closures(tenant, horizon))
    return max(0.0, _hours(start, end) - closed)


def _month_buckets(tenant, start: datetime, months: int) -> list[Bucket]:
    """`months` monthly buckets from the start of `start`'s month.

    The current month offers only what is LEFT of it: capacity is measured from
    `start`, not the 1st. Load is future work, so counting the month's elapsed days as
    capacity read late in a month as an idle crew — on 21 October, 792 h available
    against work that only the remaining third of the month could carry."""
    from Tracker.services.core.clock import plant_tz
    out: list[Bucket] = []
    # Months are the PLANT's months. Cut at UTC midnight, the buckets and the demand
    # time fence (which uses the plant's day) disagreed about the month near its end.
    start = start.astimezone(plant_tz(tenant))
    y, m = start.year, start.month
    cur = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for _ in range(months):
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        nxt = cur.replace(year=ny, month=nm)
        avail_from = max(cur, start)
        windows = calendars.get_working_windows(tenant, avail_from, nxt)
        working = sum(_hours(a, b) for a, b in windows)
        calendar = _open_hours(tenant, avail_from, nxt)
        out.append(Bucket(f"{y:04d}-{m:02d}", cur, nxt, working, calendar))
        y, m, cur = ny, nm, nxt
    return out


def _plant_date(buckets, when) -> date:
    """`when`'s date on the plant's clock — the buckets are cut in plant time, so their
    timezone is the plant's. `now.date()` on a UTC datetime is tomorrow's date for the
    plant's evening, flipping overdue flags a day early."""
    if not isinstance(when, datetime):
        return when
    return when.astimezone(buckets[0].start.tzinfo).date() if buckets else when.date()


def window_bucket(tenant, start: datetime, end: datetime, label: str = "window") -> Bucket:
    """One arbitrary [start, end) bucket — the same capacity basis as a month bucket,
    for callers that need a single span (e.g. the solver's horizon) rather than a
    monthly series."""
    windows = calendars.get_working_windows(tenant, start, end)
    working = sum(_hours(a, b) for a, b in windows)
    calendar = _open_hours(tenant, start, end)
    return Bucket(label, start, end, working, calendar)


def load_and_capacity(tenant, bucket: Bucket) -> dict:
    """Remaining work content vs available hours over one span, per resource.

    Shares `_load_reference` / `_route_hours` with the monthly view, so the coarse
    plan and any window-level check can never disagree about how much work an order
    represents. Returns `{'labor': {...}, 'work_centers': [...]}`, each entry
    `{name, required_hours, available_hours, overload_hours}`.
    """
    import collections

    ref = _with_crew_windows(_load_reference(tenant), tenant, bucket.start, bucket.end)
    labor_req = 0.0
    wc_req: dict = collections.defaultdict(float)
    # The work the solver was given (the window and, under manual release, the release
    # gate) — this explains why a solve failed, so it counts what that solve placed.
    # Every active order overstated the need with work starting after the window.
    for wo in sched_data.get_active_workorders(tenant, within_horizon=True):
        labor_h, _pools, wc_h = _route_hours(ref, _route_counts(wo, include_unstarted=False))
        labor_req += labor_h
        for wc_id, h in wc_h.items():
            wc_req[wc_id] += h

    def _entry(name, required, available):
        return {'name': name,
                'required_hours': round(required, 1),
                'available_hours': round(available, 1),
                'overload_hours': round(max(0.0, required - available), 1)}

    work_centers = []
    for wc_id, required in wc_req.items():
        if wc_id not in ref.wc_with_machines:
            continue   # a bench: no machine hours to overload — labour, above, governs it
        lights_out, attended = ref.wc_machine_hours.get(wc_id, (0, 0))
        available = lights_out * bucket.calendar_hours + attended * bucket.working_hours
        work_centers.append(_entry(ref.wc_names.get(wc_id, str(wc_id)), required, available))
    work_centers.sort(key=lambda e: -e['overload_hours'])

    return {
        'labor': _entry(f"Labor ({ref.crew_size} crew)", labor_req,
                        _people_hours(ref, bucket.start, bucket.end)),
        'work_centers': work_centers,
    }


def _window_hours(tenant, bucket: Bucket, win_start: datetime,
                  win_end: datetime) -> tuple[float, float]:
    """`(working, calendar)` hours of `bucket` intersected with [win_start, win_end).

    The whole point of the sliding window: a bucket is a calendar month, but the
    span a promise is measured over is not. The month containing today is only
    available from today, and the month containing a due date is only available
    up to that date.

    Fast-paths the fully-covered case so the interior months cost no query -- only
    the two partial ends hit the shift calendar.
    """
    a = max(bucket.start, win_start)
    b = min(bucket.end, win_end)
    if b <= a:
        return 0.0, 0.0
    if a == bucket.start and b == bucket.end:
        return bucket.working_hours, bucket.calendar_hours
    windows = calendars.get_working_windows(tenant, a, b)
    working = sum(_hours(x, y) for x, y in windows)
    return working, _open_hours(tenant, a, b)


def _bucket_index(buckets: list[Bucket], when: date | datetime) -> int | None:
    """Index of the bucket containing `when`, or None if outside the horizon. A date is
    the plant's day: the buckets' own zone, not the server's — in UTC a New York date on
    the 1st landed in the previous month."""
    tz = buckets[0].start.tzinfo
    if not isinstance(when, datetime):
        dt = plant_midnight(when, tz=tz)
    else:
        dt = timezone.make_aware(when, tz) if timezone.is_naive(when) else when
    for i, b in enumerate(buckets):
        if b.start <= dt < b.end:
            return i
    return None


# --- shared reference data -------------------------------------------------

@dataclass
class _RefData:
    timings: dict            # step_id -> TimingData
    labor_models: dict       # step_id -> 'off'|'pool'|'named'
    step_wc: dict            # step_id -> (wc_id, wc_name)
    osp_steps: set           # outside-process steps: vendor time, not our capacity
    osp_days: dict           # step_id -> planned vendor turnaround, CALENDAR days
    flow: dict               # wc_id -> {queue_hours, move_hours, samples}; absent = unmeasured
    wc_machine_hours: dict   # wc_id -> (lights_out_count, attended_count)
    crew_size: int
    wc_names: dict           # wc_id -> name
    wc_critical: set         # wc_ids a planner flagged worth watching (presentation only)
    step_pools: dict         # step_id -> frozenset(user_id) qualified AND dispatchable
    step_training: dict      # step_id -> tuple(training names), for labelling a pool
    # Each crew member's own availability (shift + overtime − closures − company and
    # personal labor blocks), over the span asked about — see `_with_crew_windows`.
    crew_windows: dict = field(default_factory=dict)   # user_id -> [(start, end)]
    crew_ids: frozenset = frozenset()
    now: datetime | None = None
    # Work centres with a schedulable, non-deleted machine. One without (a bench, hand
    # tools only) has no machine capacity to check: labour governs it — in release,
    # capable-to-promise, lead time and the infeasibility figures alike.
    wc_with_machines: frozenset = frozenset()
    # As wc_machine_hours, but also off for open downtime: the near-term release window.
    wc_machine_hours_now: dict = field(default_factory=dict)


def _load_reference(tenant) -> _RefData:
    from Tracker.models import Steps, WorkCenter
    from Tracker.services.mes.gates import machine_refusal

    timings = sched_data.get_step_timings(tenant)
    labor_models = sched_data.get_step_labor_models(tenant)
    crew_ids = frozenset(o.user_id for o in sched_data.get_dispatchable_operators(tenant))
    crew_size = len(crew_ids)
    attended_only = sched_data.get_attended_only_machines(tenant)

    step_wc: dict = {}
    osp_steps: set = set()
    # Live steps, older versions too (a route pinned to one read no work centre); a
    # deleted work centre isn't capacity anyone has (the archived-link rule) — its load
    # showed as a UUID-named row with no capacity.
    for s in Steps.objects.filter(tenant=tenant, archived=False).values(  # tenant-safe: explicit tenant filter
            'id', 'work_center_id', 'work_center__name', 'work_center__archived', 'is_outside_process'):
        if s['work_center_id'] and not s['work_center__archived']:
            step_wc[s['id']] = (s['work_center_id'], s['work_center__name'])
        if s['is_outside_process']:
            osp_steps.add(s['id'])

    # Per work center: split its schedulable equipment into lights-out vs attended
    # so machine capacity uses calendar vs shift hours correctly.
    wc_machine_hours: dict = {}
    wc_machine_hours_now: dict = {}
    wc_with_machines: set = set()
    wc_names: dict = {}
    wc_critical: set = set()
    for wc in WorkCenter.objects.active_current().filter(tenant=tenant).prefetch_related('equipment'):
        wc_names[wc.id] = wc.name
        if wc.is_critical:
            wc_critical.add(wc.id)
        counts = {'view': [0, 0], 'now': [0, 0]}
        for eq in wc.equipment.all():
            # A deleted machine keeps its work-centre link; it is no capacity. A hand tool
            # (not schedulable) is no machine: a centre holding only those is a bench.
            if eq.archived or not getattr(eq, 'is_schedulable', False):
                continue
            wc_with_machines.add(wc.id)
            kind = 1 if eq.id in attended_only else 0
            # Out of service or past its calibration: no capacity over the view (the
            # start gate refuses it — scheduling review 2026-11-13). Open downtime is
            # not: it ends, and a machine down today was taken out of a 24–60-month
            # view (downtime isn't subtracted here at all, as `_open_hours` says). The
            # near-term release window does count it (`wc_machine_hours_now`).
            if not _out_of_service(eq):
                counts['view'][kind] += 1
                if machine_refusal(eq) is None:
                    counts['now'][kind] += 1
        wc_machine_hours[wc.id] = tuple(counts['view'])
        wc_machine_hours_now[wc.id] = tuple(counts['now'])
    # Vendor turnaround, resolved by the same four-tier chain the solver uses. It costs
    # no capacity but consumes calendar time, which is exactly what a back-scheduled
    # start date has to account for.
    from Tracker.models import OptimizationConfig
    # tenant-safe: explicit tenant filter
    cfg = OptimizationConfig.objects.filter(tenant=tenant).first()
    osp_days = sched_data.get_outside_process_step_days(tenant, cfg)

    # Measured queue/move per work centre. Absent for a resource with too little
    # history — an unmeasured centre contributes nothing rather than a guessed constant,
    # so the estimate is short but never invented.
    from Tracker.services.planning.flow_times import measure_flow_times
    flow = measure_flow_times(tenant)

    # Certification-limited labour. The solver already caps a scarce skill at its
    # trained crew (`get_step_operator_pools`); rough-cut counted one undifferentiated
    # pool, so it credited every operator's hours against work only a few can do.
    step_pools = sched_data.get_step_operator_pools(tenant)
    step_training: dict = {}
    if step_pools:
        # A pool's label: the step's training under its processes, as the pool was
        # built (data.required_across).
        processes_of = sched_data.processes_by_step(tenant)
        for step in Steps.objects.filter(tenant=tenant, archived=False,   # older live versions too
                                         id__in=list(step_pools)):
            req = sched_data.required_across(step, processes_of.get(step.id)) or {}
            names = tuple(sorted(getattr(t, 'name', str(t)) for t in req))
            step_training[step.id] = names

    return _RefData(timings, labor_models, step_wc, osp_steps, osp_days, flow,
                    wc_machine_hours, crew_size, wc_names, wc_critical,
                    step_pools, step_training, crew_ids=crew_ids,
                    wc_with_machines=frozenset(wc_with_machines),
                    wc_machine_hours_now=wc_machine_hours_now)


def _out_of_service(eq) -> bool:
    """Not in service, or past its calibration: off for planning as well as for a start.
    Open downtime is the start gate's alone (`machine_refusal`) — it ends."""
    return (eq.status != 'IN_SERVICE'
            or getattr(eq, 'calibration_status', None) in ('OVERDUE', 'FAILED'))


def _with_crew_windows(ref: _RefData, tenant, start: datetime, end: datetime) -> _RefData:
    """Fetch each crew member's availability over [start, end) onto `ref`, once.

    Labour capacity is what the crew can actually work: each person's own shift and
    overtime, less plant closures and the labor calendar's company-wide and personal
    blocks (PTO, sick, training) — the windows the scheduler dispatches against. It used
    to be headcount × the plant's working hours, so a week of booked holiday showed as
    full capacity until the schedule could not be staffed."""
    horizon = sched_data.HorizonData(start=start, end=end, frozen_end=start, slushy_end=start)
    windows = calendars.get_operator_shift_windows(tenant, horizon)
    ref.crew_windows = {uid: w for uid, w in windows.items() if uid in ref.crew_ids}
    ref.now = start
    return ref


def _people_hours(ref: _RefData, a: datetime, b: datetime, users=None) -> float:
    """Working hours `users` (default: the whole crew) are available in [a, b)."""
    if b <= a:
        return 0.0
    total = 0.0
    for uid in (ref.crew_ids if users is None else users):
        for x, y in ref.crew_windows.get(uid, ()):
            lo, hi = max(x, a), min(y, b)
            if hi > lo:
                total += _hours(lo, hi)
    return total


def _bucket_people_hours(ref: _RefData, bucket: Bucket, users=None) -> float:
    """A bucket's labour capacity from now: the current month only offers what is left."""
    a = max(bucket.start, ref.now) if ref.now else bucket.start
    return _people_hours(ref, a, bucket.end, users)


def _step_hours(ref: _RefData, step_id, quantity: int) -> tuple[float, float]:
    """`(machine_hours, labor_hours)` for one step at `quantity` pieces.

    These are NOT the same number and used to be treated as one. A machine-tended step
    occupies the machine for setup + cycle × qty, but the operator only for setup + a
    touch per piece — they load it, press start and walk away. Charging the full machine
    run to the labor pool overstates the resource the module docstring calls the usual
    binding constraint, which is the one most likely to turn a CTP answer into a "no".

    The split is not a new policy: `TimingData.operator_attended_time` already implements
    it for the solver, keyed on `attention_type` (full / load_unload / unattended). RCCP
    simply hand-rolled `machine_wall_time` inline and reused it for both lanes.

    Rough-cut still ignores machine overrides / batching / PFD — the detailed scheduler
    owns that fidelity. Outside-process steps are vendor time, not our capacity → (0, 0);
    their ELAPSED calendar time is a lead-time concern, not a capacity one.
    """
    if step_id in ref.osp_steps:
        return 0.0, 0.0
    t = ref.timings.get(step_id)
    if t is None:
        return 0.0, 0.0
    return (t.machine_wall_time(quantity) / 60.0,
            t.operator_attended_time(quantity) / 60.0)


# --- load accumulation -----------------------------------------------------

def _route_counts(wo, *, include_unstarted: bool = True) -> dict:
    """step_id -> number of units whose REMAINING nominal route passes through it.
    Uses the same `resolve_route` as the solver: from each unit's current step,
    following default edges only (no conditional rework branch), stopping before
    terminal states — so a finished-state dwell time can't masquerade as work, and
    completed operations are netted out."""
    from Tracker.services.scheduling.routing import resolve_route

    counts: dict = {}
    # A unit with no step yet starts at the head of the route (resolve_route), and so
    # do the units the order is for that aren't parts yet: both are all their work
    # still to do. Skipping them left a released order with no parts at zero hours.
    for unit in wo.parts:  # a reman core is a part, so it is counted here
        route_ids, _ = resolve_route(unit.current_step_id, wo.steps, wo.edges)
        for sid in route_ids:
            counts[sid] = counts.get(sid, 0) + 1
    # include_unstarted=False: the solver's own set — it plans the units that exist, not those
    # still to be created (an infeasible solve is explained by what it was given).
    unstarted = getattr(wo, 'unstarted', 0) if include_unstarted else 0
    if unstarted:
        route_ids, _ = resolve_route(None, wo.steps, wo.edges)
        for sid in route_ids:
            counts[sid] = counts.get(sid, 0) + unstarted
    return counts


def _route_hours(ref, counts: dict) -> tuple[float, dict, dict]:
    """A route's work content: `(labor_hours, {pool: labor_hours}, {wc_id: machine_hours})`.

    Labour is reported twice on purpose. `labor_hours` is every attended hour against
    the whole crew — the aggregate question, unchanged. `by_pool` breaks out only the
    hours on CERTIFICATION-GATED steps, keyed by the frozenset of operators actually
    qualified for them, which is the question the aggregate hides: a step one person is
    certified for does not get five people's capacity just because five are rostered.

    The key is the qualified set itself rather than the training names, because two
    requirements held by exactly the same people are the same pool for capacity
    purposes, whatever they are called.
    """
    labor = 0.0
    by_pool: dict = {}
    by_wc: dict = {}
    for step_id, qty in counts.items():
        machine_h, labor_h = _step_hours(ref, step_id, qty)
        if machine_h <= 0 and labor_h <= 0:
            continue
        wc = ref.step_wc.get(step_id)
        if wc and machine_h > 0:
            by_wc[wc[0]] = by_wc.get(wc[0], 0.0) + machine_h
        # `labor_model=off` drops the crew constraint entirely; attention_type then
        # governs how much of the run occupies an operator when it doesn't.
        if ref.labor_models.get(step_id, 'pool') != 'off':
            labor += labor_h
            pool = ref.step_pools.get(step_id)
            if pool is not None and labor_h > 0:
                by_pool[pool] = by_pool.get(pool, 0.0) + labor_h
    return labor, by_pool, by_wc


def _add_spread_load(labor_hrs, wc_hrs: dict, lo, hi, n_buckets, wc_load, labor_load,
                     pool_hrs: dict | None = None, pool_load: dict | None = None):
    """Spread hours evenly over buckets lo..hi inclusive (clipped to the horizon).
    An order's work doesn't all land in its due month — it accrues over the run-up.
    Point-loading into the due bucket asked 'can it ALL happen in one month?', which
    made any sizeable order read as impossible."""
    if lo is None and hi is None:
        return
    lo = 0 if lo is None else max(0, lo)
    hi = (n_buckets - 1) if hi is None else hi
    if hi < lo:
        lo, hi = hi, lo
    # `hi` may lie past the view (work due after it, `_due_month`): the span
    # counts those months, and only the ones in view are loaded.
    span = hi - lo + 1
    for i in range(lo, min(n_buckets - 1, hi) + 1):
        labor_load[i] += labor_hrs / span
        for wc_id, h in wc_hrs.items():
            wc_load[wc_id][i] += h / span
        for pool, h in (pool_hrs or {}).items():
            pool_load[pool][i] += h / span


def _bucket_capacity(ref, bucket: Bucket, wc_id=None) -> float:
    """Hours a resource offers in one bucket. `wc_id=None` means the labor pool."""
    if wc_id is None:
        return _bucket_people_hours(ref, bucket)
    lights_out, attended = ref.wc_machine_hours.get(wc_id, (0, 0))
    return lights_out * bucket.calendar_hours + attended * bucket.working_hours


def _lead_days(due: Bucket, ref, labor_hrs: float, wc_hrs: dict, counts: dict) -> float:
    """Elapsed days an order needs between release and its due date.

        work content / daily rate      the hours, at the resource that takes longest
      + vendor turnaround              calendar days, zero capacity
      + measured queue and move        per operation on the route

    Only the first term is work; the other two are waiting, and in a job shop the
    waiting is most of it. Sizing a release date on work content alone is the mistake
    this replaces — it says "start later" than is safe, which is the wrong direction to
    be wrong in for a surface whose job is preventing surprises.

    Every quantity-dependent term is computed (`_step_hours` already scales setup once
    plus cycle per piece); everything stored is quantity-independent. That is what makes
    the answer differ correctly between one unit and ten thousand — the reason a
    lead-time constant per part or per process cannot work.
    """
    import math

    # The days the bucket's capacity was measured over: the current month offers only
    # what is left of it, so its rate is the remaining hours over the remaining days.
    days_in = max(1, (due.end - max(due.start, ref.now or due.start)).days)

    # Work content -> elapsed days at each resource's average daily rate. Worst resource
    # sets the pace; a zero-capacity resource can only mean "not inside this bucket".
    work_days = 0.0
    if labor_hrs > 0:
        rate = _bucket_capacity(ref, due) / days_in
        work_days = max(work_days, labor_hrs / rate if rate > 0 else days_in)
    for wc_id, hrs in wc_hrs.items():
        # A bench (no machines) has no machine rate: its zero charged a month of lead.
        if hrs <= 0 or wc_id not in ref.wc_with_machines:
            continue
        rate = _bucket_capacity(ref, due, wc_id) / days_in
        work_days = max(work_days, hrs / rate if rate > 0 else days_in)

    # Vendor trips: `_step_hours` returns (0, 0) for an outside-process step, so this is
    # the only place the plating trip exists at all.
    osp_days = sum(ref.osp_days.get(sid, 0) for sid in (counts or {}))

    # Measured waiting. An unmeasured work centre contributes 0 — the estimate stays
    # short rather than becoming invented.
    wait_hours = 0.0
    for sid in (counts or {}):
        wc = ref.step_wc.get(sid)
        f = ref.flow.get(wc[0]) if wc else None
        if f:
            wait_hours += f['queue_hours'] + f['move_hours']

    return work_days + osp_days + wait_hours / 24.0


def _load_span(buckets, wo, ref, labor_hrs: float, wc_hrs: dict, now,
               counts: dict | None = None) -> tuple:
    """`(lo, hi, planned_start)` — the buckets an order occupies, and the DATE it must
    release to hit its due date.

    Placement matters as much as the hours. Spreading every undated order from TODAY to
    its due date puts a slice of a job due next year into next month, so near buckets
    read busy with work nobody will touch and the far view flattens into "uniformly
    loaded forever" — worst exactly when start dates are sparse, which is when this layer
    is most relied on.

    In order of what is actually known:

      1. `expected_start` set  — authoritative; a planner said when it releases.
      2. Work already started  — an OPEN StepExecution means hours are burning now,
                                 whatever the due date says.
      3. Otherwise             — back-schedule from the due date by `_lead_days`.

    `planned_start` is a date rather than a bucket label because a bucket is not
    actionable: "2027-03" cannot be put on a release list, and bucket placement falls out
    of the date for free. One derivation, two uses.

    Too little runway (needs three months, due in three weeks) clamps at today and the
    buckets read over capacity, which is the honest answer rather than a rounding of it.
    """
    import math

    today = _plant_date(buckets, now)
    now_idx = _bucket_index(buckets, now) or 0
    hi = _due_month(buckets, wo.expected_completion, now_idx)
    last = len(buckets) - 1

    if wo.expected_start is not None:
        # A start already gone by is a start now. As None it took the order's whole
        # load (and, with an overdue date, all of it) and its material out of the view.
        lo = max(now_idx, _month_index(buckets, wo.expected_start))
        # A start past the view: none of it is this view's load — even with a due date
        # inside the view, which contradicts it; the planner's start says when work
        # begins (rule 1). It used to land whole in the current month.
        if lo > last:
            return None, None, wo.expected_start
        # Never before the planner's start: with no due date (or an overdue one) hi is
        # now, and the spread swapped the two and loaded the months before it.
        return lo, max(lo, hi), wo.expected_start

    # Any part at a step, running or queued there: the work is in hand now.
    started = any(getattr(p, 'at_step', False) for p in wo.parts)
    if started:
        return now_idx, hi, today

    # The due month's rate; past the view, the last month in view stands in for it.
    lead = _lead_days(buckets[min(hi, last)], ref, labor_hrs, wc_hrs, counts or {})
    due_date = wo.expected_completion or today
    planned_start = due_date - timedelta(days=int(math.ceil(lead)))
    lo = _month_index(buckets, planned_start)
    if lo > last:
        return None, None, planned_start   # it starts after the view: none of it here
    # Before the view opens (or this month already): it should already be running.
    lo = max(now_idx, lo)
    return lo, max(lo, hi), planned_start


def _month_index(buckets, day) -> int:
    """`day`'s month counted from the view's first, whether or not it is in the view:
    negative before it, past the last index after it."""
    first = buckets[0].start.date()
    return (day.year - first.year) * 12 + (day.month - first.month)


def _due_month(buckets, due, now_idx) -> int:
    """The month work due on `due` spreads to, counted past the view's end when due after
    it — `_add_spread_load` counts those months in the span and loads only the ones in
    view, so a 12- and a 24-month view agree on the months they share. Squeezed into
    the view's remaining months instead, an order due next year read as more load now.
    No due date, or one already passed: the work is owed now."""
    if due is None or due < buckets[0].start.date():
        return now_idx
    return _month_index(buckets, due)


def _reman_route(part_type_id) -> tuple[list, str]:
    """The steps a remanufacture of this part type runs, or `([], why)`: its reman route
    — one approved disassembly process holding teardown and rebuild — resolved the way
    the reman side picks it for a teardown (the core type's default, else the single
    approved one). Never the new-build routing: costing a repair as a new build charged
    the build's hours and a full kit per unit."""
    from Tracker.models import PartTypes
    from Tracker.services.reman.teardown import (
        _resolve_teardown_process, eligible_disassembly_processes_for,
    )
    pt = PartTypes.objects.filter(pk=part_type_id).first()  # tenant-safe: .objects auto-scopes
    if pt is None or not eligible_disassembly_processes_for(pt).exists():
        return [], 'No approved reman process for this part type'
    try:
        proc = _resolve_teardown_process(pt, None)
    except ValueError:
        return [], 'Several approved reman processes and none set as the default'
    return _route_of(proc)


def _route_of(proc) -> tuple[list, str]:
    """A process's schedulable route from its head, along DEFAULT edges."""
    from Tracker.services.scheduling.data import process_graph
    from Tracker.services.scheduling.routing import resolve_route
    nodes, edges = process_graph(proc.id)
    if not nodes:
        return [], 'The part type has a process but no routing steps.'
    head = min(nodes, key=lambda nd: nd.order).step_id
    steps, _ = resolve_route(head, nodes, edges)
    if not steps:
        return [], 'The routing has no schedulable (non-terminal) steps.'
    return steps, ''


def _candidate_route(part_type_id) -> tuple[list, str]:
    """The steps a NEW work order for this part type would run, or `([], why)`.

    The single APPROVED, non-disassembly process (the version in force, even while a
    revision is open), resolved exactly as BOM explosion resolves it for the component
    work orders the solver then schedules. Not "the newest process": that picked up an
    unapproved draft revision and quoted against a routing nobody can release work on.
    Walked from its head along DEFAULT edges (same route resolver as the solver — no
    rework branch, no terminal state)."""
    from Tracker.services.mes.bom_explosion import _build_process
    proc, why_not = _build_process(part_type_id)
    if proc is None:
        return [], f'No approved process/routing defined for that part type ({why_not}).'
    return _route_of(proc)


def _order_line_demand(tenant, ref: _RefData, buckets, now) -> dict:
    """Open order lines' demand not yet turned into work orders, PLACED like an undated
    work order (user decision 2026-11-02): its work starts `_lead_days` before the line's
    due date on the part type's approved routing, and its hours spread from there to the
    due month — so a line due next year loads next year, not today.

    A line that can't be placed — no due date, or no approved routing to cost it by — is
    FLAGGED in `unplaceable`, never dumped into the current month: a guess there would
    read as real load. One due date per line (there are no delivery schedules).

    Returns `{'placed': [...], 'unplaceable': [...], 'lines', 'units', 'labor_hours'}`;
    each placed entry carries its hours, its buckets and its part type and quantity for
    the material lane.
    """
    from Tracker.models import OrderLine

    placed, unplaceable = [], []
    units = 0
    labor_total = 0.0
    routes: dict = {}
    for ln in (OrderLine.objects  # tenant-safe: explicit tenant filter
               # A deleted line is archived (API DELETE soft-deletes): no demand.
               .filter(tenant=tenant, archived=False, status='OPEN', order__archived=False)
               .filter(order__order_status__in=order_status_meaning.ORDER_OPEN)
               .select_related('order', 'part_type')):
        qty = ln.remaining_quantity
        if qty <= 0:
            continue
        row = {'order': ln.order.name, 'order_id': str(ln.order_id), 'line_number': ln.line_number,
               'part_type': ln.part_type.name if ln.part_type else '', 'quantity': qty,
               # An RFI is a deal not yet won: planned for, shaded apart (2026-11-02).
               'band': 'tentative' if ln.order.order_status == 'RFI' else 'firm'}
        # Repair & return or exchange: a remanufacture of the customer's core, costed on
        # the reman route. Its material comes per core once the cores are in (reman.demand),
        # so it carries no BOM kit here — `reman` keeps it out of the material lane.
        reman = ln.fulfilment != 'NEW_BUILD'
        entry, why = _place_demand(ref, buckets, now, ln.part_type_id, qty, ln.due_date, routes,
                                   reman=reman)
        if entry is not None:
            entry['reman'] = reman
        if entry is None and why is None:
            continue  # due beyond the horizon: not this view's load
        units += qty
        if entry is None:
            unplaceable.append({**row, 'reason': why})
            continue
        labor_total += entry['labor']
        placed.append({**row, **entry})
    return {'placed': placed, 'unplaceable': unplaceable, 'lines': len(placed) + len(unplaceable),
            'units': units, 'labor_hours': round(labor_total, 1)}


def _place_demand(ref: _RefData, buckets, now, part_type_id, qty, due, routes: dict,
                  reman: bool = False):
    """Place `qty` of a part type due on `due` like an undated work order: its work
    starts `_lead_days` before the due date on the approved routing and spreads from
    there to the due month. Returns `(entry, None)`, `(None, reason)` when it can't be
    placed, or `(None, None)` when it is due beyond the horizon."""
    import math

    # A reman line runs the reman route (`_reman_route`), never the build routing.
    route_key = (part_type_id, reman)
    if route_key not in routes:
        routes[route_key] = _reman_route(part_type_id) if reman else _candidate_route(part_type_id)
    steps, why = routes[route_key]
    if due is None:
        return None, 'No due date'
    if not steps:
        return None, why or 'No approved routing'
    counts = {sid: qty for sid in steps}
    labor_h, pool_h, wc_h = _route_hours(ref, counts)
    now_idx = _bucket_index(buckets, now) or 0
    last = len(buckets) - 1
    # Placed like a work order (`_load_span`): due past the view, its run-up can still
    # fall inside it — a line was dropped whole there. Only a start past the view too
    # leaves none of it in this view.
    hi = _due_month(buckets, due, now_idx)
    lead = _lead_days(buckets[min(hi, last)], ref, labor_h, wc_h, counts)
    planned_start = due - timedelta(days=int(math.ceil(lead)))
    lo = _month_index(buckets, planned_start)
    if lo > last:
        return None, None
    lo = max(now_idx, lo)
    hi = max(lo, hi)
    return {'part_type_id': part_type_id, 'labor': labor_h, 'pool': pool_h, 'wc': wc_h,
            'lo': lo, 'hi': hi, 'planned_start': planned_start, 'due_date': due,
            'overdue_start': planned_start < _plant_date(buckets, now)}, None


def _forecast_demand(tenant, ref: _RefData, buckets, now) -> dict:
    """The volume forecast's UNCLAIMED remainder — forecast less what firm and tentative
    orders already take (within the consumption window) — placed as if due at the
    month's end. Months inside the demand time fence carry none.

    Returns `{'placed', 'unplaceable', 'units', 'labor_hours'}`, shaped like
    `_order_line_demand`'s, with band `forecast`."""
    from Tracker.models import PartTypes
    from Tracker.services.planning.forecast import add_months, unclaimed_forecast

    first = buckets[0].start.date()
    # A year past the view too: forecast due then can have its run-up inside the view
    # (`_place_demand` keeps only what lands in it).
    cells = unclaimed_forecast(tenant, first, add_months(buckets[-1].start.date(), 12))
    names = dict(PartTypes.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, id__in={pt for pt, _m in cells}).values_list('id', 'name'))
    placed, unplaceable = [], []
    units, labor_total = 0, 0.0
    routes: dict = {}
    for (pt_id, month), c in sorted(cells.items(), key=lambda kv: (kv[0][1], str(kv[0][0]))):
        # Inside the demand time fence only orders count: the forecast is shown, not
        # planned. A month straddling the fence plans its days past it (`planned`).
        qty = c['planned']
        if not qty:
            continue
        due = max(add_months(month, 1) - timedelta(days=1), _plant_date(buckets, now))
        row = {'part_type': names.get(pt_id, ''), 'month': f"{month:%Y-%m}", 'quantity': qty,
               'band': 'forecast'}
        entry, why = _place_demand(ref, buckets, now, pt_id, qty, due, routes)
        if entry is None and why is None:
            continue
        if entry is None:
            unplaceable.append({**row, 'reason': why})
            continue
        # Only units that are IN the load, so the count and the hours describe the same
        # thing; the unplaceable ones are reported apart (they aren't in the load).
        units += qty
        labor_total += entry['labor']
        placed.append({**row, **entry})
    return {'placed': placed, 'unplaceable': unplaceable, 'units': units,
            'unplaceable_units': sum(u['quantity'] for u in unplaceable),
            'labor_hours': round(labor_total, 1)}


def build_capacity_load(tenant, months: int = 24, critical_only: bool = False, *,
                        now: datetime | None = None) -> dict:
    """Capacity vs load per (resource, monthly bucket) over `months`.

    Returns a JSON-friendly dict: buckets[], labor[], and work_centers[] each with
    per-bucket capacity/load/util.

    `critical_only` narrows the work-centre lane to the centres a planner flagged
    `is_critical`. Textbook RCCP is *defined* over critical resources only, and a shop
    with forty centres has a handful whose load anyone can act on — the rest are
    scenery a planner scrolls past. It filters the OUTPUT and nothing else: every
    centre still accrues load, the labor and material lanes are untouched, and the
    numbers on a filtered row are identical to the numbers on the same row unfiltered.
    Making it change the arithmetic would mean two views that disagree.

    `now` is the one clock the whole answer is measured from (default: now). The
    current month offers only what is left of it, so two answers computed a moment
    apart differ at the end of a month, when that remainder is a sliver; callers that
    compare two views pass the same `now`."""

    import collections

    ref = _load_reference(tenant)
    start = now or timezone.now()
    buckets = _month_buckets(tenant, start, months)
    n = len(buckets)
    _with_crew_windows(ref, tenant, start, buckets[-1].end)

    labor_load = [0.0] * n
    wc_load: dict = collections.defaultdict(lambda: [0.0] * n)
    releases: list = []
    untimed_orders: list = []
    pool_load: dict = collections.defaultdict(lambda: [0.0] * n)
    wo_starts: dict = {}   # wo_id -> bucket its work begins in (for the material lane)

    # `WorkOrderData` carries only what the solver needs and `released_at` isn't on it,
    # so read it once here rather than widening the DTO for one consumer.
    from Tracker.models import WorkOrder
    # tenant-safe: explicit tenant filter
    released_ids = set(
        WorkOrder.objects.filter(archived=False, tenant=tenant, released_at__isnull=False)
        .values_list('id', flat=True))

    today = _plant_date(buckets, start)
    for wo in sched_data.get_active_workorders(tenant, within_horizon=False, include_held=True):
        counts = _route_counts(wo)
        labor_h, pool_h, wc_h = _route_hours(ref, counts)
        lo, hi, planned_start = _load_span(buckets, wo, ref, labor_h, wc_h, start, counts)
        _add_spread_load(labor_h, wc_h, lo, hi, n, wc_load, labor_load,
                         pool_h, pool_load)
        wo_starts[wo.wo_id] = lo

        # An operation nobody has timed contributes zero hours and zero lead days, so it
        # reads as FREE rather than as unknown — the order shows a confident utilisation
        # and a release date that assumes the work takes no time. `cycle_source` already
        # distinguishes "measured as zero" from "never measured"; without surfacing it
        # the page reports both identically.
        untimed = [sid for sid in counts
                   if getattr(ref.timings.get(sid), 'cycle_source', 'none') == 'none']
        if untimed:
            untimed_orders.append({'erp_id': wo.erp_id, 'step_count': len(untimed)})

        # The actionable half. A heatmap says WHERE it is tight; this says what to do
        # about it. Only work whose release is genuinely still ahead of us or already
        # overdue — an order that started is not a release decision any more.
        # A held order is load, not a release to make: nothing goes until its hold clears.
        if planned_start and not wo.held and not any(getattr(p, 'at_step', False) for p in wo.parts):
            # No dates at all means "as soon as possible": its due date fell back to
            # today and its release to today less the lead time, so it always read as
            # already late. It goes now, not late.
            asap = wo.expected_start is None and wo.expected_completion is None
            releases.append({
                'work_order_id': str(wo.wo_id),
                'erp_id': wo.erp_id,
                'planned_start': today if asap else planned_start,
                'due_date': wo.expected_completion,
                # Its release date has passed and nothing has started: it is late before
                # it begins, which is the one thing on this page worth acting on today.
                'overdue': not asap and planned_start < today,
                'asap': asap,
                'is_estimate': wo.expected_start is None,
                # Already authorised: the row is then informational, not a decision.
                'released': wo.wo_id in released_ids,
            })
    releases.sort(key=lambda r: (r['planned_start'], r['erp_id']))

    # Open order lines no work order carries yet, placed by due date and spread like an
    # undated work order (`_order_line_demand`). Their hours join the load; the share
    # they make up is kept apart so the page can say how much is not yet planned.
    # Unclaimed volume forecast joins the same way, as its own band. RFI lines are
    # 'tentative' and forecast 'forecast': planned for, but shaded apart from firm.
    line_demand = _order_line_demand(tenant, ref, buckets, start)
    forecast_demand = _forecast_demand(tenant, ref, buckets, start)
    band_labor: dict = collections.defaultdict(lambda: [0.0] * n)          # band -> hours
    band_wc: dict = collections.defaultdict(                               # band -> wc -> hours
        lambda: collections.defaultdict(lambda: [0.0] * n))
    band_pool: dict = collections.defaultdict(                             # band -> pool -> hours
        lambda: collections.defaultdict(lambda: [0.0] * n))
    extra_material: list = []
    for p in line_demand['placed'] + forecast_demand['placed']:
        _add_spread_load(p['labor'], p['wc'], p['lo'], p['hi'], n, wc_load, labor_load,
                         p['pool'], pool_load)
        _add_spread_load(p['labor'], p['wc'], p['lo'], p['hi'], n,
                         band_wc[p['band']], band_labor[p['band']],
                         p['pool'], band_pool[p['band']])
        if p.get('reman'):
            continue   # no BOM kit for a remanufacture: its material comes per core
        extra_material.append({'part_type_id': p['part_type_id'], 'quantity': p['quantity'],
                               'idx': p['lo'], 'band': p['band']})

    def _pool_label(pool) -> str:
        """Name a pool by the certifications that define it, falling back to its size.
        Several steps can share one pool; their requirement names are unioned."""
        names = sorted({n for sid, p in ref.step_pools.items() if p == pool
                        for n in ref.step_training.get(sid, ())})
        return " + ".join(names) if names else f"Certified crew ({len(pool)})"

    def _labor_cap(b: Bucket) -> float:
        return _bucket_people_hours(ref, b)

    def _wc_cap(wc_id, b: Bucket) -> float:
        lights_out, attended = ref.wc_machine_hours.get(wc_id, (0, 0))
        return lights_out * b.calendar_hours + attended * b.working_hours

    def _series(cap_fn, load, by_band=None):
        by_band = by_band or {}
        zero = [0.0] * n
        rows = []
        for i, b in enumerate(buckets):
            cap = cap_fn(b)
            ld = load[i]
            rows.append({'bucket': b.label, 'capacity_hours': round(cap, 1),
                         'load_hours': round(ld, 1),
                         # Of the load: hours from firm order lines not yet planned into
                         # work orders, from RFI lines, and from unclaimed forecast.
                         'order_line_hours': round(by_band.get('firm', zero)[i], 1),
                         'tentative_hours': round(by_band.get('tentative', zero)[i], 1),
                         'forecast_hours': round(by_band.get('forecast', zero)[i], 1),
                         'utilization': round(ld / cap, 3) if cap > 0 else None})
        return rows

    return {
        'buckets': [b.label for b in buckets],
        'labor': {'name': 'Labor (dispatchable crew)', 'crew_size': ref.crew_size,
                  'series': _series(_labor_cap, labor_load, band_labor)},
        # Open order lines not yet planned into work orders. Their hours are IN the
        # series above, placed by due date; `unplaceable` lists the lines that couldn't
        # be placed (no due date, no approved routing) and so aren't.
        'unplanned_demand': {
            'lines': line_demand['lines'], 'units': line_demand['units'],
            'labor_hours': line_demand['labor_hours'],
            'placed_lines': len(line_demand['placed']),
            'tentative_lines': sum(1 for p in line_demand['placed'] if p['band'] == 'tentative'),
            'unplaceable': line_demand['unplaceable'],
        },
        # The volume forecast's unclaimed remainder (forecast less firm and tentative
        # orders that month), placed as due at each month's end. Its hours are IN the
        # series above as forecast_hours; `unplaceable` lists part types with forecast
        # but no approved routing.
        'forecast_demand': {
            'units': forecast_demand['units'], 'labor_hours': forecast_demand['labor_hours'],
            'unplaceable': forecast_demand['unplaceable'],
            'unplaceable_units': forecast_demand['unplaceable_units'],
        },
        # Certification-limited labour, one row per distinct qualified crew that
        # actually carries gated work. The aggregate row above answers "have we enough
        # people"; these answer "have we enough of the RIGHT people", which is the
        # question a single crew count hides — and the one the solver will refuse a
        # plan over (`preflight.find_unstaffable_steps`) after rough-cut said fine.
        #
        # Pools can overlap: an operator certified for two gated steps counts in both,
        # and in the aggregate crew as well. So a pool row reads "is the certified
        # subset the binding constraint for THIS work", not "can every pool be
        # satisfied at once". Rough-cut, deliberately — the solver owns that fidelity.
        'labor_pools': [
            {'name': _pool_label(pool), 'qualified': len(pool),
             'series': _series(lambda b, p=pool: _bucket_people_hours(ref, b, p),
                               pool_load[pool],
                               {band: pools[pool] for band, pools in band_pool.items() if pool in pools})}
            for pool in sorted(pool_load, key=lambda p: _pool_label(p))
        ],
        # Every work center with capacity OR load — an IDLE center must still appear,
        # since "where do we have room?" is half the question this view answers.
        'work_centers': [
            {'id': str(wc_id), 'name': ref.wc_names.get(wc_id, str(wc_id)),
             'is_critical': wc_id in ref.wc_critical,
             'series': _series(lambda b, w=wc_id: _wc_cap(w, b),
                               wc_load.get(wc_id) or [0.0] * n,
                               {band: wcs[wc_id] for band, wcs in band_wc.items() if wc_id in wcs})}
            for wc_id in sorted(set(ref.wc_names) | set(wc_load),
                                key=lambda k: ref.wc_names.get(k, str(k)))
            if not critical_only or wc_id in ref.wc_critical
        ],
        # How many centres exist at all, so a filtered view can say what it is hiding
        # instead of looking like a shop with two work centres.
        'work_center_total': len(set(ref.wc_names) | set(wc_load)),
        'critical_only': critical_only,
        # Back-scheduled release dates: what has to START, and what is already late to.
        # `is_estimate` distinguishes a derived date from one a planner actually set —
        # RCCP suggests, it never writes `expected_start` (that would make the next run
        # read back its own guess as authoritative and stop re-evaluating).
        'planned_releases': releases,
        # Orders whose routing contains an operation with no timing at all (no authored
        # cycle, no usable history, no expected_duration). Their hours and their release
        # dates are understated, so the numbers above are a floor, not an estimate.
        'untimed_orders': sorted(untimed_orders, key=lambda u: u['erp_id']),
        # The third lane. Placed at each order's planned START — material is consumed
        # while the job runs, so a January release for an April ship needs its parts in
        # January. Reuses `wo_starts` from the capacity pass so the two lanes cannot
        # disagree about when a job runs.
        'materials': material_series(tenant, buckets, wo_starts, extra_material, today=today),
    }


# --- capable-to-promise ----------------------------------------------------

def _forecast_for_candidate(tenant, part_type_id, quantity: int, target_date: date):
    """How much of a candidate order the unclaimed forecast already expects:
    `(absorbed, [{'month', 'quantity'}])`.

    The due month, then EARLIER months nearest first, within the consumption window —
    never later months (user decision 2026-11-02): a promise for January can't lean on
    February's forecast, whose hours fall after the due date. Months inside the demand
    time fence are skipped: forecast isn't planned there, so it carries no load to stand
    in for."""
    from Tracker.services.planning.forecast import (
        add_months, consumption_settings, month_start, unclaimed_forecast,
    )
    _fence, window = consumption_settings(tenant)
    due = month_start(target_date)
    reach = [due] + [add_months(due, -k) for k in range(1, window + 1)]
    cells = {m: c for (pt, m), c in unclaimed_forecast(
        tenant, add_months(due, -window), due).items()
        if str(pt) == str(part_type_id)}
    absorbed, used = 0, []
    for m in reach:
        c = cells.get(m)
        # Only the planned part: forecast held back by the fence carries no load.
        if absorbed >= quantity or c is None or c['planned'] <= 0:
            continue
        take = min(c['planned'], quantity - absorbed)
        absorbed += take
        used.append({'month': f"{m:%Y-%m}", 'quantity': take, 'rebooked': False})
    return absorbed, used


def capable_to_promise(tenant, part_type_id, quantity: int, target_date: date,
                       months: int = 24, *, now: datetime | None = None) -> dict:
    """Can we take `quantity` of `part_type_id` due `target_date`? Explode its routing,
    add to everything already planned — work orders, open order lines (firm and RFI)
    and unclaimed forecast — and check whether any resource runs out by the due date.
    The part of the order the unclaimed forecast already expected consumes that
    forecast instead of adding load; only the rest needs free capacity. Returns
    feasibility + the binding resources (with what fills them) + earliest-fit bucket."""
    import collections

    ref = _load_reference(tenant)
    start = now or timezone.now()   # one clock for the whole answer (see build_capacity_load)
    buckets = _month_buckets(tenant, start, months)
    _with_crew_windows(ref, tenant, start, buckets[-1].end)
    n = len(buckets)

    # Everything already planned, exactly as the capacity page places it (2026-11-02):
    # work orders, open order lines (firm AND tentative), and the unclaimed forecast
    # outside the demand time fence. Unclaimed forecast is capacity already spoken for.
    # Same placement helpers, so the page and the promise can never disagree.
    labor_load = [0.0] * n
    wc_load: dict = collections.defaultdict(lambda: [0.0] * n)
    pool_load: dict = collections.defaultdict(lambda: [0.0] * n)
    # The same load by band, so a refusal can say whether real orders or forecast fill
    # the months: work_orders / firm (order lines) / tentative (RFI) / forecast.
    band_labor: dict = collections.defaultdict(lambda: [0.0] * n)
    band_wc: dict = collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0] * n))
    band_pool: dict = collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0] * n))

    # Of that load, what is OWED BY THE PROMISE DATE: overdue, due on or before the
    # target date, or undated (owed now). It counts in full before the new order, never
    # prorated with the month (user ruling 12/29); only load due after the target is.
    od_labor = [0.0] * n
    od_wc: dict = collections.defaultdict(lambda: [0.0] * n)
    od_pool: dict = collections.defaultdict(lambda: [0.0] * n)

    def _commit(labor_h, wc_h, pool_h, lo, hi, band, due):
        _add_spread_load(labor_h, wc_h, lo, hi, n, wc_load, labor_load, pool_h, pool_load)
        _add_spread_load(labor_h, wc_h, lo, hi, n, band_wc[band], band_labor[band],
                         pool_h, band_pool[band])
        if due is None or due <= target_date:
            _add_spread_load(labor_h, wc_h, lo, hi, n, od_wc, od_labor, pool_h, od_pool)

    wo_starts: dict = {}        # for the material check: when committed work draws stock
    committed_material: list = []   # firm order lines not yet on a work order
    for wo in sched_data.get_active_workorders(tenant, within_horizon=False, include_held=True):
        counts = _route_counts(wo)
        labor_h, pool_h, wc_h = _route_hours(ref, counts)
        lo, hi, _ = _load_span(buckets, wo, ref, labor_h, wc_h, start, counts)
        _commit(labor_h, wc_h, pool_h, lo, hi, 'work_orders', due=wo.expected_completion)
        wo_starts[wo.wo_id] = lo
    forecast_placed = _forecast_demand(tenant, ref, buckets, start)['placed']
    for p in _order_line_demand(tenant, ref, buckets, start)['placed'] + forecast_placed:
        _commit(p['labor'], p['wc'], p['pool'], p['lo'], p['hi'], p['band'], due=p.get('due_date'))
        if p['band'] == 'firm' and not p.get('reman'):
            committed_material.append({'part_type_id': p['part_type_id'], 'quantity': p['quantity'],
                                       'idx': p['lo'], 'band': 'firm'})

    # The candidate consumes forecast before it needs capacity: an order the forecast
    # already expected isn't extra load — its hours are in the forecast band above.
    # Due month and earlier only (`_forecast_for_candidate`); only the rest needs free
    # hours.
    absorbed, absorbed_from = _forecast_for_candidate(tenant, part_type_id, quantity,
                                                      target_date)
    # A SAME-MONTH absorption can't simply ride on the forecast: forecast is placed as
    # due at month end, so its hours may fall after the due date (a promise for the 5th
    # resting on hours worked on the 28th). Those units' forecast hours are released
    # from the load and the units are re-booked as the candidate's own, so they must fit
    # by the due date like any other work. Earlier months' forecast is placed before
    # the due month and stands as it is.
    due_label = f"{target_date:%Y-%m}"
    rebooked = 0
    for u in absorbed_from:
        if u['month'] != due_label:
            continue
        p = next((p for p in forecast_placed if p.get('month') == due_label
                  and str(p['part_type_id']) == str(part_type_id)), None)
        if p is None or not p['quantity']:
            continue
        f = u['quantity'] / p['quantity']
        _commit(-p['labor'] * f, {k: -v * f for k, v in p['wc'].items()},
                {k: -v * f for k, v in p['pool'].items()}, p['lo'], p['hi'], 'forecast', p.get('due_date'))
        u['rebooked'] = True
        rebooked += u['quantity']
    need_qty = quantity - absorbed + rebooked

    # candidate routing: the process a new work order for this part type would be built
    # on — the single APPROVED, non-disassembly one (the version in force, even while a
    # revision is open), resolved exactly as BOM
    # explosion resolves it for the component work orders the solver then schedules.
    # Not "the newest process": that picked up an unapproved draft revision and quoted
    # against a routing nobody can release work on. Walked from its head along DEFAULT
    # edges (same route resolver as the solver — no rework branch, no terminal state).
    cand_steps, why_not = _candidate_route(part_type_id)
    if not cand_steps:
        return {'feasible': False, 'reason': why_not}

    # Candidate work content, once. Same machine/labor split as committed load — a quote
    # measured differently from the load it is quoted against is not a comparison.
    def _content(qty):
        labor = 0.0
        wcs: dict = collections.defaultdict(float)
        pools: dict = collections.defaultdict(float)
        if qty <= 0:
            return labor, wcs, pools
        for s in cand_steps:
            machine_h, labor_h = _step_hours(ref, s, qty)
            if ref.labor_models.get(s, 'pool') != 'off':
                labor += labor_h
                pool = ref.step_pools.get(s)
                if pool is not None and labor_h > 0:
                    pools[pool] += labor_h
            wc = ref.step_wc.get(s)
            if wc and machine_h > 0:
                wcs[wc[0]] += machine_h
        return labor, wcs, pools

    # The whole order's work content is reported; only the part above the forecast it
    # consumes has to find free capacity.
    full_labor, full_wc, _ = _content(quantity)
    cand_labor, cand_wc, cand_pool = _content(need_qty)

    def _by_band(series_by_band, upto):
        """Committed hours through `upto`, by band — what fills the months."""
        return {band: round(sum(s[:upto + 1]), 1)
                for band, s in series_by_band.items() if sum(s[:upto + 1]) > 0}

    def _fits(upto: int, window_end: datetime) -> tuple[bool, list]:
        """Can the whole order be absorbed by the free capacity in [now, window_end)?

        CUMULATIVE, not per-bucket: an order due in March may use every free hour
        between now and March — asking whether it fits in the due month alone would
        reject any order bigger than one month of capacity.

        A SLIDING WINDOW, not whole months. Capacity is measured from `start` (now)
        to `window_end`, so the two partial end buckets are clipped:

          - hours already elapsed this month are gone. They are not capacity for a
            promise made today, whatever they produced;
          - hours after the due date cannot serve that due date.

        Both used to count. An order due on the 7th was credited the whole of that
        month plus every day already past in this one, which over-reported free
        capacity by ~3x on a mid-month quote and told planners an order fit when it
        could not. Load needs no clip at the near end: `_load_span` already refuses to
        place remaining work earlier than the current bucket, so what has not been done
        pushes forward and competes for the hours that are actually left. At the far
        end it does (`share`): the due month's load is prorated to the due date.
        """
        binding = []
        usable = [_window_hours(tenant, buckets[i], start, window_end)
                  for i in range(upto + 1)]
        def window(i):
            return max(buckets[i].start, start), min(buckets[i].end, window_end)

        def share(i) -> float:
            """How much of bucket i's load competes for the window: all of it before the
            due month, and in the due month only the part falling before the due date.
            The whole month's load against hours clipped at the due date counted work
            due after it against this promise. Load is kept per month, not per order,
            so it's prorated by the clipped share of the month's remaining time."""
            if i < upto:
                return 1.0
            lo, hi = window(i)
            whole = _hours(lo, buckets[i].end)
            return 1.0 if whole <= 0 else max(0.0, _hours(lo, hi)) / whole
        def balance(cap, load, overdue) -> float:
            """Free hours through the window as a running balance, floored only at the
            end: a month's excess load is still owed, and works off in the hours that
            follow (user ruling 2026-12-07). Floored per month, an overloaded month's
            excess vanished and the next months read free. Load owed by the promise date
            (overdue, due by it, or undated) counts in full; only load due after it is
            prorated (300 h due the 5th against 200 h by the 8th read a 100 h quote as
            feasible)."""
            return max(0.0, sum(cap(i) - (load(i) - overdue(i)) * share(i) - overdue(i)
                                for i in range(upto + 1)))

        if cand_labor > 0:
            free = balance(lambda i: _people_hours(ref, *window(i)), lambda i: labor_load[i],
                           lambda i: od_labor[i])
            if cand_labor > free:
                binding.append({'resource': 'Labor', 'need': round(cand_labor, 1),
                                'free_through_target': round(free, 1),
                                'load_by_band': _by_band(band_labor, upto)})
        # Certification-limited labour. Without this a quote could clear on total crew
        # hours and then be refused by the solver, because the gated step has one
        # certified operator rather than the whole roster — a promise made on capacity
        # that does not exist for the work in question.
        for pool, need in cand_pool.items():
            if need <= 0:
                continue
            free = balance(lambda i: _people_hours(ref, *window(i), pool),
                           lambda i: pool_load[pool][i], lambda i: od_pool[pool][i])
            if need > free:
                names = sorted({n for sid, p in ref.step_pools.items() if p == pool
                                for n in ref.step_training.get(sid, ())})
                binding.append({
                    'resource': f"Certified: {' + '.join(names)}" if names
                                else f"Certified crew ({len(pool)})",
                    'need': round(need, 1), 'free_through_target': round(free, 1),
                    'load_by_band': _by_band({b: v[pool] for b, v in band_pool.items()
                                              if pool in v}, upto)})
        for wc_id, need in cand_wc.items():
            # No machine check where there are no machines: labour governs a bench.
            if need <= 0 or wc_id not in ref.wc_with_machines:
                continue
            lights_out, attended = ref.wc_machine_hours.get(wc_id, (0, 0))
            free = balance(lambda i: lights_out * usable[i][1] + attended * usable[i][0],
                           lambda i: wc_load[wc_id][i], lambda i: od_wc[wc_id][i])
            if need > free:
                binding.append({'resource': ref.wc_names.get(wc_id, str(wc_id)),
                                'need': round(need, 1), 'free_through_target': round(free, 1),
                                'load_by_band': _by_band({b: v[wc_id] for b, v in band_wc.items()
                                                          if wc_id in v}, upto)})
        # Worst shortfall first. An order that badly overruns the shop trips EVERY
        # resource, and an unordered list of seven buries the actual constraint — the
        # one a planner would add a shift or subcontract to relieve.
        binding.sort(key=lambda b: -(b['need'] / b['free_through_target']
                                     if b['free_through_target'] > 0 else float('inf')))
        return (not binding, binding)

    tgt = _bucket_index(buckets, target_date)
    if tgt is None:
        return {'feasible': False, 'reason': 'Target date is outside the planning horizon.'}

    # Elapsed lead time: hours that fit are not enough if the order can't get through its
    # route by then — vendor trips, measured queue and move, and the work at the
    # requested quantity's rate (_lead_days, the one home release dates use). A date
    # before now + lead is infeasible, whatever capacity is free (user ruling 12/29).
    import math
    tz = buckets[0].start.tzinfo
    lead_days = _lead_days(buckets[tgt], ref, full_labor, full_wc, {s: quantity for s in cand_steps})
    plant_today = start.astimezone(tz).date()
    earliest_by_lead = plant_today + timedelta(days=math.ceil(lead_days))
    lead_short = target_date < earliest_by_lead

    # Material lead (user ruling 12/29, the job-shop level): the order's bought items
    # (BomExplosion, through the material outlook) netted as the outlook nets them — our
    # usable stock plus incoming lots with a promised date (undated counts as nothing),
    # less the firm demand already committed. An item is SHORT if what's left by the due
    # DATE doesn't cover the order — a lot promised after it, even that month, doesn't
    # (user ruling 12/29). The material-ready date is today plus the longest purchase
    # lead time among the short items; a short item with no lead time set is named and
    # doesn't block, as the outlook treats it.
    from Tracker.services.planning.material_load import material_series
    rows = material_series(tenant, buckets, wo_starts, committed_material + [
        {'part_type_id': part_type_id, 'quantity': quantity, 'idx': tgt, 'band': 'candidate'}],
        today=plant_today, cover_until=target_date)
    short_items, no_lead = [], []
    for r in rows:
        if not any(b['demand_by_band'].get('candidate') for b in r['series'][:tgt + 1]):
            continue   # not one of this order's items
        left = r['series'][tgt]['remaining_cover']
        if left >= 0:
            continue
        item = {'name': r['name'], 'part_number': r['part_number'],
                'short_by': round(-left, 2), 'lead_time_days': r['lead_time_days']}
        (short_items if r['lead_time_days'] else no_lead).append(item)
    short_items.sort(key=lambda i: -i['lead_time_days'])
    material_ready = (plant_today + timedelta(days=short_items[0]['lead_time_days'])
                      if short_items else None)
    material_short = material_ready is not None and target_date < material_ready
    earliest_promise = max(earliest_by_lead, material_ready or earliest_by_lead)
    lead_idx = _bucket_index(buckets, earliest_promise)

    # The promise is measured to the END of the due date, not to month-end.
    target_end = plant_midnight(target_date + timedelta(days=1), tz=tz)
    fits, binding = _fits(tgt, target_end)
    # Earliest fit: cumulative free capacity only grows with time, so scan forward for
    # the first bucket whose running total absorbs the order. Measured to each
    # bucket's end — the question there is "by the end of which month could we?", so
    # a whole final month is the right span, while the near end still starts at now.
    # Never before the lead time allows.
    first = tgt if lead_idx is None else max(tgt, lead_idx)
    early = lead_short or material_short
    earliest = (next((buckets[i].label for i in range(first, n)
                      if _fits(i, buckets[i].end)[0]), None)
                if lead_idx is not None or not early else None)
    reason = None
    if material_short and (material_ready >= earliest_by_lead):
        top = short_items[0]
        reason = (f"Earliest {material_ready:%d %b}: {top['name']} short, "
                  f"{top['lead_time_days']}-day purchase lead time.")
    elif lead_short:
        reason = f"Earliest {earliest_by_lead:%d %b}: the route needs about {math.ceil(lead_days)} days."

    return {
        'feasible': fits and not early,
        # The elapsed time the route needs, and the earliest date it allows. When the
        # due date is earlier, the promise fails on lead time — named, as a capacity
        # shortfall names its resource.
        'lead_time_days': round(lead_days, 1),
        'earliest_by_lead_time': earliest_by_lead.isoformat(),
        'lead_time_short': lead_short,
        # Material: the bought items short by the due date (with their purchase lead
        # times), the date they'd be in, and those short with no lead time set (named,
        # not blocking). The earliest promise is the later of route and material.
        'material_short': material_short,
        'material_ready_date': material_ready.isoformat() if material_ready else None,
        'material_short_items': short_items,
        'material_no_lead_time': no_lead,
        'earliest_promise_date': earliest_promise.isoformat(),
        # The binding reason when the due date is too soon: the longest-lead short item,
        # or the route.
        'lead_reason': reason,
        'target_bucket': buckets[tgt].label,
        # The refusal is measured to the DUE DATE; the earliest-fit scan starts at
        # the same bucket but measures to its END. Reporting only the bucket label
        # collapsed both onto one month string, so a due date early in a month read
        # as "Not by 2026-11 ... Earliest it fits: 2026-11" — a counter-offer that
        # restates the date just refused, which a planner could act on and promise
        # the customer a date the shop had already rejected. Returning the date the
        # question was actually asked about is what makes the two answers
        # distinguishable; neither figure changes.
        'target_date': target_date.isoformat(),
        'binding_resources': binding,
        'earliest_feasible_bucket': earliest,
        # True when the earliest fit is the due date's own bucket — i.e. it fits by
        # month end but not by the date asked for. The caller needs this to say
        # "end of 2026-11" rather than a bare "2026-11" that looks like the refusal.
        'earliest_is_target_bucket': earliest == buckets[tgt].label,
        'quantity': quantity,
        # Of the quantity, how much the forecast already expected (and so carries in its
        # load), from which months — and how much had to find free capacity.
        'forecast_absorbed': absorbed,
        'forecast_absorbed_from': absorbed_from,
        'needs_capacity_quantity': need_qty,
        # Of `forecast_absorbed`, the units from the due month's own forecast: re-booked
        # to fit by the due date, so they are inside `needs_capacity_quantity`.
        'forecast_rebooked_before_due': rebooked,
        # Zero-hour resources (e.g. an outside-process step — vendor time, not ours)
        # are omitted rather than listed as 0. The WHOLE order's content.
        'work_content_hours': {'labor': round(full_labor, 1),
                               **{ref.wc_names.get(k, str(k)): round(v, 1)
                                  for k, v in sorted(full_wc.items()) if v > 0}},
    }
