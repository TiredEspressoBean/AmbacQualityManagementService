"""
Scheduling data layer (Phase 1).

Pure Django ORM → solver-ready **frozen dataclasses**. No OR-Tools imports here;
the solver (Phase 2) consumes these DTOs. Every function takes `tenant` and uses
tenant-scoped `.objects`. Working time — shifts, closures, overtime, people's time
off — is in `calendars`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from django.db.models import Q
from django.utils import timezone

from Tracker.services.core.clock import plant_midnight, plant_tz
from Tracker.models import part_status_meaning as status_meaning
from Tracker.models import core_stage_meaning, order_status_meaning
from Tracker.services.scheduling.calendars import (
    _expand_shifts, _merge_intervals, _subtract_intervals,
)


# Parts in these states can't be worked, so they never enter the schedule
# (finished/shipped/inventory, cancelled/scrapped, or held for QA). Active states
# — PENDING/IN_PROGRESS/AWAITING_QA/READY_FOR_NEXT_STEP/REWORK_* — stay schedulable.
_UNSCHEDULABLE_PART_STATUSES = status_meaning.UNSCHEDULABLE



def _under_rebuild(part) -> bool:
    """A core part being rebuilt — scheduled on its own (see PartData.individual).
    Reads the prefetched `core_role`; an ordinary part has none."""
    from Tracker.models import Core
    try:
        return part.core_role.status in core_stage_meaning.PLANNED
    except Core.DoesNotExist:
        return False


# --- DTOs -------------------------------------------------------------------

@dataclass(frozen=True)
class TimingData:
    """Resolved time elements for a step. `cycle_time_minutes` comes from the
    fallback chain; `cycle_source` records which rung supplied it.

    Carries the timing accessors so the solver (which consumes these DTOs, not the
    `StepTiming` model) can compute wall/attended/transfer-batch times directly.
    """
    step_id: UUID
    cycle_time_minutes: float
    setup_minutes: float
    load_unload_per_piece: float
    attention_type: str  # 'full' | 'load_unload' | 'unattended'
    cycle_source: str  # 'timing' | 'measured' | 'expected' | 'none'
    setup_source: str = 'timing'  # 'timing' | 'measured' | 'none'
    # At a first-piece step: minutes from the first piece done to QA's buy-off, which
    # the rest of the run waits in the plan. None: the wait isn't planned (item 7).
    first_piece_buyoff: int | None = None

    def machine_wall_time(self, quantity: int) -> float:
        """Minutes the machine is occupied for a batch: internal setup + run."""
        return self.setup_minutes + self.cycle_time_minutes * max(0, quantity)

    def operator_attended_time(self, quantity: int) -> float:
        """Operator-attention minutes: full attention = the whole machine run;
        load/unload = setup + a touch per piece (machine runs unattended);
        unattended = setup only, a robot does the handling.

        Unattended deliberately ignores `load_unload_per_piece` rather than relying on
        it being zero — the whole point of the value is to state the fact, so a stale
        touch time left on the row must not quietly re-charge the operator.
        """
        quantity = max(0, quantity)
        if self.attention_type == 'full':
            return self.machine_wall_time(quantity)
        if self.attention_type == 'unattended':
            return self.setup_minutes
        return self.setup_minutes + self.load_unload_per_piece * quantity


@dataclass(frozen=True)
class AffinityData:
    equipment_id: UUID
    affinity: str  # 'eligible' | 'preferred' | 'dialed_in'
    cycle_time_override: float | None
    is_schedulable: bool  # only schedulable machines get a capacity constraint


@dataclass(frozen=True)
class FixtureData:
    fixture_id: UUID
    quantity: int
    step_ids: frozenset


@dataclass(frozen=True)
class HorizonData:
    start: datetime
    end: datetime
    frozen_end: datetime
    slushy_end: datetime
    # The plant's zone. The bounds are aware UTC instants: `.date()` on one is UTC's
    # day, a New York evening already tomorrow. Read the plant's days below instead
    # (batch 61) — None falls back to the current tenant's zone.
    tz: object = None
    # The unfloored instant the horizon was taken, before the shop is read.
    read_at: datetime | None = None

    @property
    def start_day(self):
        """The plant's day the horizon starts on."""
        from Tracker.services.core.clock import plant_date
        return plant_date(self.start, tz=self.tz)

    @property
    def end_day(self):
        """The plant's day the horizon ends on."""
        from Tracker.services.core.clock import plant_date
        return plant_date(self.end, tz=self.tz)

    def releases_within(self, day) -> bool:
        """Whether work released on the plant's `day` can be placed in this window: an
        undated release (as soon as possible), or one on or before the end day — whose
        plant midnight is still inside it. The one rule the solve's work-order set and
        the diagnostics' 'outside the horizon' read (they disagreed on the end day)."""
        return day is None or day <= self.end_day


@dataclass(frozen=True)
class PartData:
    part_id: UUID
    current_step_id: UUID | None
    split_from_lot: bool = False  # True = split off in rework, a lock-step straggler
    in_progress: bool = False     # current step's open StepExecution has STARTED (running)
    elapsed_minutes: float = 0.0  # minutes since that in-progress op actually started
    at_step: bool = False         # current step has an open StepExecution, started or queued
    # Schedule this unit on its own, never in a lot with others: a reman core under
    # rebuild, whose repairs are its own. A core is a part
    # (Documents/CORE_AS_PART_DESIGN.md); this replaces the separate CoreData path.
    # It books the main line like any part — every op runs (services/reman/
    # repair_routing); a repair branch is booked only once the unit takes it.
    individual: bool = False
    # The machine a running op was started on (Start Work's production machine): it is
    # held there, not on the plan's machine (running.running_now).
    running_machine_id: UUID | None = None
    started_at: datetime | None = None      # a running op's actual start
    running_operator_id: int | None = None  # whoever started it


@dataclass(frozen=True)
class StepNode:
    step_id: UUID
    is_terminal: bool
    requires_first_piece_inspection: bool
    order: int  # ProcessStep.order — the linear fallback when a process has no edges
    # The first piece (the step's first_piece gate row): how many pieces make it, and
    # what one releases (services/qms/fpi_scope). 0 = no first piece (item 7).
    first_piece_n: int = 0
    fpi_scope: str = 'PER_WORKORDER'


@dataclass(frozen=True)
class EdgeData:
    from_step_id: UUID
    to_step_id: UUID
    edge_type: str  # 'DEFAULT' (nominal/pass) | 'ALTERNATE' (rework/fail) | 'ESCALATION'
    max_minutes: int | None = None  # max elapsed from_step end → to_step start (cure window)


@dataclass(frozen=True)
class WorkOrderData:
    wo_id: UUID
    erp_id: str
    priority: int
    expected_completion: date | None
    expected_start: date | None  # earliest-release gate (no task starts before this)
    pegged_to_wo_id: UUID | None  # parent assembly WO this component job feeds (#9)
    pegged_consumes_step_id: UUID | None  # the parent step that consumes it (#9); None → whole parent waits
    quantity: int
    process_id: UUID
    parts: tuple  # tuple[PartData, ...] — reman cores included; a core is a part
    steps: tuple   # tuple[StepNode, ...] — the process routing nodes, ordered
    edges: tuple   # tuple[EdgeData, ...] — the routing DAG
    # Units the order is for that don't exist as parts yet (quantity less every part made,
    # finished or not). Capacity planning loads them over the whole route; without this a
    # released order with no parts carried no hours at all (audit C, 2026-11-19).
    unstarted: int = 0
    # On hold: only with include_held (the planning layer, where it is load but no
    # release to make).
    held: bool = False


@dataclass(frozen=True)
class MachineWindow:
    equipment_id: UUID
    start: datetime
    end: datetime


@dataclass(frozen=True)
class ContinuousMachineData:
    equipment_id: UUID
    parts_per_hour: float
    bar_change_interval_hours: float | None
    bar_change_duration_minutes: float


@dataclass(frozen=True)
class PreviousTaskData:
    part_id: UUID
    step_id: UUID
    machine_id: UUID | None
    start_time: datetime
    end_time: datetime
    is_pinned: bool
    # The operator the live plan had on it, so a frozen task keeps its person too.
    assigned_operator_id: int | None = None
    operator_pinned: bool = False   # that operator was chosen by hand (carried, write_back)


@dataclass(frozen=True)
class PreviousScheduleData:
    """The active schedule's tasks, for warm-start hints + honoring pinned tasks."""
    schedule_id: UUID
    tasks: tuple  # tuple[PreviousTaskData, ...]


@dataclass(frozen=True)
class OperatorData:
    """A dispatchable operator (Layer 2). `shift_id` is the shift they are rostered to
    (always set — unrostered operators are not dispatchable). `work_center_ids` is the
    stations they may work; `primary_work_center_ids` their preferred ones (soft)."""
    user_id: int
    name: str
    shift_id: object
    work_center_ids: frozenset
    primary_work_center_ids: frozenset


# --- Timings (with the duration fallback chain) -----------------------------

def get_step_timings(tenant, measured=None) -> dict[UUID, TimingData]:
    """Per current step, each aspect from its own fallback chain:

    - cycle: `StepTiming.cycle_time_minutes` → measured (per load for a batch step,
      else per piece; services/scheduling/measured) → `Steps.expected_duration`.
    - setup: `StepTiming.setup_minutes` → measured setup, where the runs separate it
      from per-piece time → 0.
    - load-unload / external / attention: `StepTiming` only (the records can't
      separate them), else 0 / FULL.

    An authored 0 counts as unset, as it always has for cycle. `measured` takes a
    `measure_step_timings` result already in hand."""
    from Tracker.models import Steps, StepTiming
    from Tracker.models.scheduling import AttentionType
    from Tracker.services.scheduling.measured import measure_step_timings

    # `archived=False`: clearing a step's timing (`timing: null`) soft-deletes the
    # row, because hard delete is disabled repo-wide. Without this filter the solver
    # and RCCP kept reading a timing the planner had explicitly cleared — the clear
    # appeared to save and changed nothing.
    timings = {t.step_id: t
               for t in StepTiming.objects.filter(tenant=tenant, archived=False)}
    if measured is None:
        measured = measure_step_timings(tenant)

    result: dict[UUID, TimingData] = {}
    # Live steps, older versions too (as get_step_labor_models): a route pinned to an
    # older step version read no timing, and planned it at zero hours.
    for step in Steps.objects.filter(tenant=tenant, archived=False):  # tenant-safe: explicit tenant filter
        t = timings.get(step.id)
        m = measured.get(step.id)
        if t and t.cycle_time_minutes:
            cycle, source = t.cycle_time_minutes, 'timing'
        elif m and m.cycle_per_load_minutes is not None:
            cycle, source = m.cycle_per_load_minutes, 'measured'
        elif m and m.per_piece_minutes is not None:
            cycle, source = m.per_piece_minutes, 'measured'
        elif step.expected_duration:
            cycle, source = step.expected_duration.total_seconds() / 60.0, 'expected'
        else:
            cycle, source = 0.0, 'none'
        if t and t.setup_minutes:
            setup, setup_source = t.setup_minutes, 'timing'
        elif m and m.setup_minutes is not None and m.cycle_per_load_minutes is None:
            setup, setup_source = m.setup_minutes, 'measured'
        else:
            setup, setup_source = 0.0, 'none'
        result[step.id] = TimingData(
            step_id=step.id,
            cycle_time_minutes=cycle,
            setup_minutes=setup,
            load_unload_per_piece=t.load_unload_per_piece if t else 0.0,
            attention_type=t.attention_type if t else AttentionType.FULL,
            cycle_source=source,
            setup_source=setup_source,
            first_piece_buyoff=t.first_piece_buyoff_minutes if t else None,
        )
    return result


def get_outside_process_step_days(tenant, config) -> dict:
    """`{step_id: planned vendor turnaround in CALENDAR days}` for outside-process steps.

    Resolution, most specific first: `Steps.outside_process_lead_days` →
    `outside_supplier.default_outside_process_turnaround_days` →
    `OptimizationConfig.default_outside_process_turnaround_days` → 7.

    Split out of `get_outside_process_data` so the rough-cut layer can reuse the chain
    without needing a horizon: RCCP wants only the days, not the minute offsets, and a
    second copy of a four-tier fallback is a second place for it to drift.
    """
    from Tracker.models import Steps

    default_days = int(getattr(config, 'default_outside_process_turnaround_days', 7) or 7)
    step_days: dict = {}
    for s in (Steps.objects.filter(tenant=tenant, archived=False,   # older live versions too
                                   is_outside_process=True)
              .select_related('outside_supplier')):
        days = s.outside_process_lead_days
        if days is None and s.outside_supplier_id:
            days = s.outside_supplier.default_outside_process_turnaround_days
        if days is None:
            days = default_days
        step_days[s.id] = max(1, int(days))
    return step_days


def get_outside_process_data(tenant, config, horizon) -> dict:
    """Outside-processing (subcontract) scheduling inputs.

    Returns `{'step_minutes': {step_id: elapsed_minutes},
              'return_min': {(part_id, step_id): minute}}`:
      - `step_minutes` — the planned vendor turnaround for each outside-process step, as
        ELAPSED calendar minutes. Resolution: `Steps.outside_process_lead_days` →
        `outside_supplier.default_outside_process_turnaround_days` →
        `OptimizationConfig.default_outside_process_turnaround_days` (fallback). The solver
        schedules these as no-machine, no-crew, calendar-time intervals that gate downstream.
      - `return_min` — for parts physically AT the vendor now (an open SENT shipment), the
        expected return as minutes from the horizon start (`shipped_at + turnaround`), so a
        re-solve pins the in-flight op to its expected return instead of re-planning it.
        Keyed by the shipment's step too: a route can send a part out more than once
        (plate → machine → passivate), and only the trip it is on now has a return date.
    """
    from Tracker.models import OutsideProcessShipment, StepExecution

    step_days = get_outside_process_step_days(tenant, config)
    step_minutes = {sid: d * 24 * 60 for sid, d in step_days.items()}  # calendar → minutes

    # Same tenant fallback the per-step resolution ends on. Needed here too: a shipment
    # can reference a step that resolved to nothing (archived, or not a current version),
    # and that must not take the solver down.
    default_days = int(getattr(config, 'default_outside_process_turnaround_days', 7) or 7)

    return_min: dict = {}
    for sh in (OutsideProcessShipment.objects.filter(archived=False, tenant=tenant, status='SENT')
               .select_related('step')):
        days = step_days.get(sh.step_id, default_days)
        expected = sh.shipped_at + timedelta(days=days)
        rmin = max(1, int((expected - horizon.start).total_seconds() // 60))
        # tenant-safe: scoped via outside_process_shipment=sh (a tenant-owned shipment).
        for pid in (StepExecution.objects
                    .filter(archived=False, outside_process_shipment=sh, part__isnull=False)
                    .values_list('part_id', flat=True)):
            key = (pid, sh.step_id)
            if pid is not None and (key not in return_min or rmin < return_min[key]):
                return_min[key] = rmin

    return {'step_minutes': step_minutes, 'return_min': return_min}


def get_machine_batch_capacities(tenant) -> dict:
    """Batch/process resources split by mode:
      `{'concurrent': {equipment_id: capacity}, 'cycle': {equipment_id: capacity}}`.
    - concurrent — up to `capacity` independent jobs at once (cumulative; parallel stations).
    - cycle — a furnace/oven: ONE load at a time of ≤ `capacity` parts, fixed cycle time
      regardless of load (a job of N parts = ceil(N/capacity) loads).
    Machines at the default capacity 1 are omitted (ordinary no-overlap machines)."""
    from Tracker.models import Equipments
    concurrent: dict = {}
    cycle: dict = {}
    for e in Equipments.objects.active_current().filter(tenant=tenant,
                                                        is_schedulable=True, batch_capacity__gt=1):
        (cycle if e.batch_mode == Equipments.BatchMode.CYCLE else concurrent)[e.id] = e.batch_capacity
    return {'concurrent': concurrent, 'cycle': cycle}


# --- Machine eligibility / setup / fixtures ---------------------------------

def get_step_equipment_affinities(tenant) -> dict[UUID, list[AffinityData]]:
    """Which machines can run each step, and how well. `step_id → [AffinityData]`.
    Machines that can't be used right now — not in service, or with lapsed
    calibration (`Equipments.is_operational`) — are dropped so the solver never
    assigns work to them."""
    from Tracker.models import StepEquipmentAffinity

    result: dict[UUID, list[AffinityData]] = {}
    for a in (
        # The machine's own archive flag too: a deleted machine stayed eligible, and —
        # missing from the attended-only list, which skips deleted ones — ran 24/7.
        StepEquipmentAffinity.objects.filter(archived=False, tenant=tenant,
                                             equipment__archived=False)
        .select_related('equipment__equipment_type')
    ):
        if not a.equipment.is_operational:
            continue
        result.setdefault(a.step_id, []).append(AffinityData(
            equipment_id=a.equipment_id,
            affinity=a.affinity,
            cycle_time_override=a.cycle_time_override,
            is_schedulable=a.equipment.is_schedulable,
        ))
    return result


def get_step_secondary_resources(tenant) -> dict[UUID, frozenset]:
    """Schedulable *secondary* equipment a step requires beyond its production
    machine — measurement stations (a Keyence/CMM) that are finite resources.
    `step_id → frozenset(equipment_id)`. Derived from the step's measurement
    definitions whose gauge is flagged `is_schedulable`; plentiful handhelds
    (is_schedulable=False) are excluded so they never constrain the schedule."""
    from Tracker.models import MeasurementDefinition

    result: dict[UUID, set] = {}
    for md in (
        # The current version only: a superseded one still reserved its old gauge.
        MeasurementDefinition.objects.active_current()
        .filter(tenant=tenant, default_equipment__is_schedulable=True)
        .values('step_id', 'default_equipment_id')
    ):
        result.setdefault(md['step_id'], set()).add(md['default_equipment_id'])
    return {step_id: frozenset(eqs) for step_id, eqs in result.items()}


def get_changeover_matrix(tenant) -> dict[tuple, float]:
    """Sequence-dependent setup: `(equipment_id, from_step_id, to_step_id) → minutes`."""
    from Tracker.models import WorkCenterChangeover

    return {
        (c.equipment_id, c.from_step_id, c.to_step_id): c.changeover_minutes
        for c in WorkCenterChangeover.objects.filter(archived=False, tenant=tenant)
    }


def get_fixture_availability(tenant) -> dict[UUID, FixtureData]:
    """Shared tooling with limited quantity: `fixture_id → FixtureData`. A fixture of an
    equipment type has as many as are in service and within life; one without, its
    typed quantity (tool_life.fixture_capacity)."""
    from Tracker.models import Fixture
    from Tracker.services.life_tracking.tool_life import fixture_capacity

    result: dict[UUID, FixtureData] = {}
    for f in Fixture.objects.filter(archived=False, tenant=tenant).prefetch_related('required_by_steps'):
        result[f.id] = FixtureData(
            fixture_id=f.id,
            quantity=fixture_capacity(f),
            step_ids=frozenset(s.id for s in f.required_by_steps.all()),
        )
    return result


# --- Horizon ----------------------------------------------------------------

def get_schedule_horizon(tenant, horizon_days: int | None = None) -> HorizonData:
    """The detailed planning window and its time-fence boundaries.

    Width comes from `OptimizationConfig.horizon_days` (default 30) unless a caller
    overrides it — reports and what-ifs pass their own. Frozen/slushy widths come
    from the same config (defaults 2 / 7 days); the slushy zone follows the frozen
    zone."""
    from Tracker.models import OptimizationConfig

    cfg = OptimizationConfig.objects.filter(tenant=tenant).first()
    frozen_days = cfg.frozen_zone_days if cfg else 2
    slushy_days = cfg.slushy_zone_days if cfg else 7
    if horizon_days is None:
        horizon_days = cfg.horizon_days if cfg else 30

    # On a whole minute. The solver works in integer minutes from here, and held
    # (frozen/pinned) work keeps its exact time across re-solves — so a start with a
    # seconds part put each solve on its own sub-minute grid, held work from different
    # solves rounded differently, and back-to-back held operations collided by a
    # minute: the fixed set went infeasible and the fence fell back to re-planning it
    # all. Aligned, a time converts to the same minute whenever the solve runs.
    now = timezone.now()
    start = now.replace(second=0, microsecond=0)
    return HorizonData(
        start=start,
        end=start + timedelta(days=horizon_days),
        frozen_end=start + timedelta(days=frozen_days),
        slushy_end=start + timedelta(days=frozen_days + slushy_days),
        tz=plant_tz(tenant),
        read_at=now,
    )


# --- Active work orders (the routing graph to schedule) ---------------------

def process_graph(process_id, cache: dict | None = None) -> tuple:
    """`(steps, edges)` for a process — the shape `routing.resolve_route` consumes.
    Pass a dict as `cache` to resolve each process once across many work orders."""
    from Tracker.models import ProcessStep, StepEdge
    from Tracker.services.qms.first_piece import quantity as first_piece_quantity

    if cache is not None and process_id in cache:
        return cache[process_id]
    steps = tuple(
        StepNode(step_id=ps.step_id, is_terminal=ps.step.is_terminal,
                 requires_first_piece_inspection=ps.step.requires_first_piece_inspection,
                 order=ps.order,
                 first_piece_n=(first_piece_quantity(ps.step)
                                if ps.step.requires_first_piece_inspection else 0),
                 fpi_scope=ps.step.fpi_scope or 'PER_WORKORDER')
        for ps in ProcessStep.objects.filter(process_id=process_id)
        # The first-piece gate is a StepRequirement row: prefetched, not one query a step.
        .select_related('step').prefetch_related('step__requirements').order_by('order'))
    edges = tuple(
        EdgeData(from_step_id=e.from_step_id, to_step_id=e.to_step_id,
                 edge_type=e.edge_type, max_minutes=e.max_minutes)
        for e in StepEdge.objects.filter(process_id=process_id))
    if cache is not None:
        cache[process_id] = (steps, edges)
    return steps, edges


def _release_mode(tenant) -> str:
    """The tenant's release mode, defaulting to AUTO when unconfigured — an absent
    config must never hide every work order from the scheduler."""
    from Tracker.models import OptimizationConfig
    from Tracker.models.scheduling import ReleaseMode

    cfg = OptimizationConfig.objects.filter(tenant=tenant).only('release_mode').first()
    return cfg.release_mode if cfg else ReleaseMode.AUTO


def _life_limited_part_ids(tenant) -> set:
    """Parts the start gate would refuse at their life limit (gates._life_limit_refusals,
    read-only here): a tracking on the part — or on the core it is — past its hard
    limit, against the current version of its definition. A reman-cycle count refuses
    only a core not yet started (RECEIVED), never the later steps of the reman that
    reached it. Such a part can't start, so it isn't planned (scheduling review
    2026-11-13)."""
    from django.contrib.contenttypes.models import ContentType
    from Tracker.models import Core, LifeTracking, Parts
    from Tracker.services.life_tracking.reman_cycles import is_reman_cycles

    part_ct = ContentType.objects.get_for_model(Parts)
    core_ct = ContentType.objects.get_for_model(Core)
    blocked = set()
    core_ids = set()
    for lt in (LifeTracking.objects.filter(  # tenant-safe: explicit tenant filter
                   tenant=tenant, content_type__in=[part_ct, core_ct],
                   definition__is_current_version=True, definition__archived=False)
               .select_related('definition')):
        if not lt.is_blocked:
            continue
        if lt.content_type_id == part_ct.id:
            if not is_reman_cycles(lt.definition):
                blocked.add(lt.object_id)
        else:
            core_ids.add((lt.object_id, is_reman_cycles(lt.definition)))
    if core_ids:
        cores = {str(c.pk): c for c in Core.objects.filter(  # tenant-safe: explicit tenant filter
            tenant=tenant, pk__in={cid for cid, _ in core_ids})}
        for cid, reman in core_ids:
            core = cores.get(str(cid))
            if core is None or core.part_id is None:
                continue
            if not reman or core.status == 'RECEIVED':
                blocked.add(core.part_id)
    return {str(b) for b in blocked}


def get_active_workorders(tenant, within_horizon: bool = True, *, include_held: bool = False) -> list[WorkOrderData]:
    """Schedulable work orders with a process, each carrying its schedulable parts
    (current step) and the process routing graph (steps + edges). Excludes finished
    (COMPLETED/CANCELLED) and held (ON_HOLD) WOs, and drops parts in a state that
    can't be worked (finished, shipped, quarantined). Also drops work releasing past
    the detailed horizon, and — under `release_mode=MANUAL` — work a planner hasn't
    released. The process graph is resolved once per distinct process and shared
    across its work orders.

    `within_horizon=False` keeps work releasing beyond the detailed window. The
    rough-cut layer (RCCP/CTP) must pass it: those surfaces exist precisely to see
    past the solver's horizon, and the filter below is a solver-arithmetic guard, not
    a statement that far-dated work is unreal. See the comment on the filter.

    `include_held=True` keeps held (ON_HOLD) work orders: the planning layer (RCCP, CTP,
    the material lane) counts them as load — a hold pauses the work, it doesn't cancel
    the demand, and its order line is already planned so nothing else carries it (user
    ruling 12/29). Only the detailed scheduler leaves them out."""
    from Tracker.models import (
        StepExecution, WorkOrder,
    )
    from Tracker.models.scheduling import ReleaseMode

    excluded = order_status_meaning.WO_ENDED if include_held else order_status_meaning.WO_NOT_WORKING
    wos = (
        WorkOrder.objects.filter(archived=False, tenant=tenant, process__isnull=False)
        .exclude(workorder_status__in=excluded)
        .select_related('pegged_to_bom_line')
        .prefetch_related('parts__core_role')
    )
    # Release gate. Under MANUAL the solver only plans work a planner authorized, so
    # the board shows authorized work and nothing else. Under AUTO (the default)
    # `released_at` is recorded but never filters — the plan stays date-driven.
    #
    # Gated on `within_horizon` for the same reason as the horizon filter below: this
    # is a statement about what the DETAILED solve may place, not about what is real.
    # Release is a short-horizon act — nobody authorizes work a year out — so applying
    # it to the rough-cut layer collapsed a 12-month capacity view down to whatever
    # happened to be released this week, which is the exact inverse of what RCCP is
    # for. Worse, it hit only tenants on MANUAL: the shops running workload control,
    # who need the long view most.
    if within_horizon and _release_mode(tenant) == ReleaseMode.MANUAL:
        wos = wos.filter(released_at__isnull=False)

    # Rolling horizon. Work that cannot start inside the detailed window is out of
    # scope for this solve — the rough-cut (RCCP) layer carries it until the window
    # rolls far enough to reach it.
    #
    # This is not merely an optimisation. `_release_minutes` clamps expected_start
    # into [0, H], so a far-dated order arrived as `release_min == H`; the solver
    # then held `start >= H` on an op whose start/end are bounded by H and whose
    # duration is non-zero — arithmetically impossible. ONE order dated past the
    # window made the whole tenant's schedule INFEASIBLE, emptying the board with no
    # explanation. An undated order means "as soon as possible" and is never dropped.
    # Only the detailed solve needs this. A monthly bucket sum has no such arithmetic,
    # and applying it there hid far-dated work from the one layer meant to carry it —
    # worse for CTP, which then promised capacity it had not counted the load against.
    if within_horizon:
        # HorizonData.releases_within, in SQL: undated, or on/before the plant's end day.
        horizon_end_day = get_schedule_horizon(tenant).end_day
        wos = wos.filter(
            Q(expected_start__isnull=True) | Q(expected_start__lte=horizon_end_day))

    # In-progress signal: a STARTED StepExecution not yet exited means work has physically
    # begun on that part's current step. `started_at` is the actual start; elapsed is
    # measured from "now" so the solver can schedule only the REMAINING duration and pin
    # the running op in place (see solver's in-progress branch). Arrival is not a start:
    # an open PENDING execution is a part waiting in the queue, and pinning every queued
    # part at "now" on one machine made the model infeasible (walk 2026-10-26).
    # tenant-safe: .objects auto-scopes to the request tenant.
    now = timezone.now()
    open_rows = list(StepExecution.objects.open().filter(
        tenant=tenant, part__isnull=False,
    ).values('part_id', 'step_id', 'started_at'))
    at_step = {(se['part_id'], se['step_id']) for se in open_rows}
    from Tracker.services.scheduling.running import running_now
    running = running_now(tenant)   # the one reading of what's running, and where
    open_execs = {k: r.started_at for k, r in running.items()}

    life_limited = _life_limited_part_ids(tenant)

    graph_cache: dict[UUID, tuple] = {}
    result: list[WorkOrderData] = []
    for wo in wos:
        steps, edges = process_graph(wo.process_id, graph_cache)
        parts = tuple(
            PartData(
                part_id=p.id, current_step_id=p.step_id,
                split_from_lot=p.split_from_lot,
                in_progress=(p.id, p.step_id) in open_execs,
                elapsed_minutes=(
                    max(0.0, (now - open_execs[(p.id, p.step_id)]).total_seconds() / 60.0)
                    if (p.id, p.step_id) in open_execs else 0.0
                ),
                at_step=(p.id, p.step_id) in at_step,
                individual=_under_rebuild(p),
                running_machine_id=getattr(running.get((p.id, p.step_id)), 'machine_id', None),
                started_at=getattr(running.get((p.id, p.step_id)), 'started_at', None),
                running_operator_id=getattr(running.get((p.id, p.step_id)), 'operator_id', None),
            )
            for p in wo.parts.all()
            # A deleted part is not work to schedule (read off the prefetch); nor is one
            # at its life limit, which can't start — unless it's already running.
            if not p.archived and p.part_status not in _UNSCHEDULABLE_PART_STATUSES
            and (str(p.id) not in life_limited or (p.id, p.step_id) in open_execs)
        )
        consumes_step_id = (wo.pegged_to_bom_line.consumed_at_step_id
                            if wo.pegged_to_bom_line_id else None)
        result.append(WorkOrderData(
            wo_id=wo.id, erp_id=wo.ERP_id, priority=wo.priority,
            expected_completion=wo.expected_completion, expected_start=wo.expected_start,
            pegged_to_wo_id=wo.pegged_to_workorder_id,
            pegged_consumes_step_id=consumes_step_id,
            quantity=wo.quantity,
            process_id=wo.process_id, parts=parts, steps=steps, edges=edges,
            unstarted=max(0, (wo.quantity or 0)
                          - sum(1 for p in wo.parts.all() if not p.archived)),
            held=wo.workorder_status == 'ON_HOLD',
        ))
    if within_horizon:
        result += _running_facts(tenant, {w.wo_id for w in result}, running, now, graph_cache)
    return result


def _running_facts(tenant, planned_wo_ids, running, now, graph_cache) -> list:
    """Running work on a job the detailed solve leaves out — not released (manual
    release), dated past the horizon, or on hold — as facts only: each such job carries
    just its running units, routed over just the steps they run at, so the plan holds
    the machine and the person where the unit is and plans nothing else of it (N8b,
    rulings 12/29, 12/30: running work is a fact; a hold stops new starts, not work under
    way). An ended job takes no more work and stays out."""
    from collections import defaultdict
    from Tracker.models import Parts
    ids = {pid for pid, _sid in running}
    if not ids:
        return []
    by_wo: dict = defaultdict(list)
    for p in (Parts.objects.filter(  # tenant-safe: explicit tenant filter
                  tenant=tenant, id__in=ids, archived=False, work_order__isnull=False,
                  work_order__process__isnull=False)
              .exclude(work_order_id__in=planned_wo_ids)
              .exclude(work_order__workorder_status__in=order_status_meaning.WO_ENDED)
              .select_related('work_order')):
        r = running.get((p.id, p.step_id))
        if r is not None:
            by_wo[p.work_order_id].append((p, r))
    out = []
    for runs in by_wo.values():
        wo = runs[0][0].work_order
        steps, _edges = process_graph(wo.process_id, graph_cache)
        at = {p.step_id for p, _r in runs}
        out.append(WorkOrderData(
            wo_id=wo.id, erp_id=wo.ERP_id, priority=wo.priority,
            expected_completion=wo.expected_completion, expected_start=None,
            pegged_to_wo_id=None, pegged_consumes_step_id=None, quantity=len(runs),
            process_id=wo.process_id,
            parts=tuple(PartData(
                part_id=p.id, current_step_id=p.step_id, split_from_lot=p.split_from_lot,
                in_progress=True,
                elapsed_minutes=max(0.0, (now - r.started_at).total_seconds() / 60.0),
                at_step=True, individual=_under_rebuild(p),
                running_machine_id=r.machine_id, started_at=r.started_at,
                running_operator_id=r.operator_id,
            ) for p, r in runs),
            steps=tuple(n for n in steps if n.step_id in at),
            edges=(),
        ))
    return out


# --- Machine availability (shift windows minus downtime) --------------------

def get_machine_availability(tenant, horizon: HorizonData) -> dict[UUID, list[MachineWindow]]:
    """Per equipment: concrete available windows over the horizon = the machine's operating
    calendar expanded to datetimes, minus that machine's downtime. The calendar is the
    machine's own `operating_shifts` when set (per-machine calendar — a bottleneck can run
    more shifts than the floor), else the tenant-wide active shift calendar. (Plant closures
    are applied separately by the solver, which blocks every machine.)"""
    from Tracker.models import Equipments, Shift

    tenant_shifts = list(Shift.objects.active_current().filter(tenant=tenant, is_active=True))
    tz = plant_tz(tenant)
    tenant_base = _expand_shifts(tenant_shifts, horizon.start, horizon.end, tz)
    base_cache: dict[tuple, list] = {}

    def _base_for(eq):
        # Not a deleted shift: it still set when the machine could run.
        own = [s for s in eq.operating_shifts.all() if s.is_active and not s.archived]
        if not own:
            return tenant_base
        key = tuple(sorted(str(s.id) for s in own))
        if key not in base_cache:
            base_cache[key] = _expand_shifts(own, horizon.start, horizon.end, tz)
        return base_cache[key]

    downtime = get_machine_downtime(tenant, horizon)
    result: dict[UUID, list[MachineWindow]] = {}
    for eq in (Equipments.objects.active_current().filter(tenant=tenant)
               .select_related('equipment_type').prefetch_related('operating_shifts')):
        free = _subtract_intervals(_base_for(eq), downtime.get(eq.id, []))
        # Calibration-as-time-window: a machine calibrated now but whose calibration
        # lapses within the horizon is available only up to that expiry — not for the
        # whole horizon. Without this, `get_step_equipment_affinities` keeps the
        # (currently-operational) machine eligible and the solver would schedule work
        # onto it past the lapse. A machine that is already non-current is dropped by
        # the affinity filter; truncating to `horizon.start` here keeps availability
        # self-consistent with that.
        if eq.requires_calibration:
            expiry = _calibration_expiry(eq, horizon, tz)
            free =[(s, min(e, expiry)) for (s, e) in free if s < expiry]
        result[eq.id] = [MachineWindow(equipment_id=eq.id, start=s, end=e) for s, e in free]
    return result


def _calibration_expiry(equipment, horizon: HorizonData, tz) -> datetime:
    """The datetime a machine's calibration lapses, clamped for scheduling.
    Returns `horizon.start` (i.e. no availability) when calibration is not current
    or has never been recorded; otherwise the end of the calibration due date (the
    gauge is usable through the due date, unavailable the following day) — the plant's
    midnight (`tz`), not the server's."""
    if not equipment.is_calibration_current:
        return horizon.start
    due = equipment.next_calibration_due  # a date, or None
    if due is None:
        return horizon.start
    return plant_midnight(due + timedelta(days=1), tz=tz)


def get_calibration_lapses(tenant, horizon: HorizonData) -> dict[UUID, datetime]:
    """Machines whose calibration lapses inside the horizon: `{equipment_id: expiry}`.

    `get_machine_availability` truncates a machine's shift windows at the lapse, but
    windows only govern attended machines — a lights-out one stayed bookable after it —
    and a machine truncated to no windows at all read as always available. The solver
    blocks every machine from its lapse with this instead."""
    from Tracker.models import Equipments

    out: dict = {}
    tz = plant_tz(tenant)
    for eq in Equipments.objects.active_current().filter(tenant=tenant):
        if eq.requires_calibration:
            expiry = _calibration_expiry(eq, horizon, tz)
            if expiry < horizon.end:
                out[eq.id] = expiry
    return out


def get_step_labor_models(tenant) -> dict[UUID, str]:
    """Effective labor model per live step (older versions too: a route pinned to one
    read None, as if crew-gated): the step's own `labor_model`, else the
    tenant's `OptimizationConfig.default_labor_model` ('pool' when unconfigured). One of
    'off' | 'pool' | 'named' — how the solver constrains that step's operators.

    An outside-process step is always 'off': the work happens at the vendor, so nobody
    here is kept, filled or booked busy on it — whoever recorded the shipment included."""
    from Tracker.models import OptimizationConfig, Steps

    cfg = OptimizationConfig.objects.filter(tenant=tenant).first()
    default = cfg.default_labor_model if cfg else 'pool'
    return {
        s.id: ('off' if s.is_outside_process else (s.labor_model or default))
        for s in Steps.objects.filter(tenant=tenant, archived=False)  # tenant-safe: explicit tenant filter
    }


def processes_by_step(tenant) -> dict:
    """`step_id -> [process]`: the processes in force using each step — current and not a
    draft, or an approved temporary change (not current, but work orders migrated onto
    it run it) — whose process-level training the solver's crew pools judge the step
    with."""
    from collections import defaultdict
    from django.db.models import Q
    from Tracker.models import ProcessStep
    out: dict = defaultdict(list)
    for ps in (ProcessStep.objects.filter(  # tenant-safe: explicit tenant filter
            Q(process__is_current_version=True) | Q(process__is_temporary=True, process__status='APPROVED'),
            process__tenant=tenant, process__archived=False)
            .exclude(process__status='DRAFT').select_related('process')):
        out[ps.step_id].append(ps.process)
    return out


def required_across(step, processes) -> dict:
    """The training `step` requires under ANY of `processes` (strictest level per type);
    the step's own when it is in none."""
    from Tracker.services.training import get_required_training
    required: dict = {}
    for p in (processes or [None]):
        for tt, level in get_required_training(step, process=p).items():
            required[tt] = max(level, required.get(tt, 0))
    return required


def get_step_operator_pools(tenant) -> dict[UUID, frozenset]:
    """For each TRAINING-GATED step, the dispatchable operators qualified to run it:
    `step_id -> frozenset(user_id)`. Ungated steps are omitted — any operator can run
    them, so they're governed by the total-crew cap, not a per-skill one. Lets Layer-1
    cap a scarce skill (e.g. one assembler) at its trained crew, so that work serializes
    and pushes late instead of piling up uncoverable."""
    from Tracker.models import Steps
    from Tracker.services.training import (
        get_qualified_users_for_step, get_required_training,
    )

    op_ids = {o.user_id for o in get_dispatchable_operators(tenant)}
    # A step is judged with the training of the processes that use it (process-level
    # requirements included, as dispatch and preflight judge it). The pools are keyed by
    # step, so a step several current processes share takes everyone's: whoever is
    # qualified under each — never someone a process's units would refuse.
    processes_of = processes_by_step(tenant)
    pools: dict[UUID, frozenset] = {}
    for step in Steps.objects.filter(tenant=tenant, archived=False):   # older live versions too
        procs = processes_of.get(step.id) or [None]
        gated = [p for p in procs if get_required_training(step, process=p)]
        if not gated:
            continue
        qualified = set(op_ids)
        for p in gated:
            qualified &= {u.id for u in get_qualified_users_for_step(step, process=p, tenant=tenant)}
        pools[step.id] = frozenset(qualified)
    return pools


def get_machine_type_pools(tenant) -> tuple[dict, dict]:
    """Who may run a step ON a machine whose type has its own training (9B, user ruling
    2026-11-16): `({(step_id, equipment_type_id): frozenset(user_id)}, {equipment_id:
    equipment_type_id})`, only for types that carry a training requirement — the start
    gate checks the machine type's training (gates: authorize_start(equipment_type=…)),
    so the plan must not hand a machine to someone it would refuse."""
    from Tracker.models import Equipments, StepEquipmentAffinity, TrainingRequirement
    from Tracker.services.training import get_qualified_users_for_step

    typed = set(TrainingRequirement.objects.filter(  # tenant-safe: explicit tenant filter
        TrainingRequirement.in_force(), tenant=tenant, equipment_type__isnull=False)
        .values_list('equipment_type_id', flat=True))
    if not typed:
        return {}, {}
    op_ids = {o.user_id for o in get_dispatchable_operators(tenant)}
    pools: dict = {}
    for aff in (StepEquipmentAffinity.objects  # tenant-safe: explicit tenant filter
                .filter(tenant=tenant, archived=False, equipment__equipment_type_id__in=typed)
                .select_related('step', 'equipment__equipment_type')):
        key = (aff.step_id, aff.equipment.equipment_type_id)
        if key not in pools:
            pools[key] = frozenset(
                {u.id for u in get_qualified_users_for_step(
                    aff.step, equipment_type=aff.equipment.equipment_type, tenant=tenant)} & op_ids)
    types = dict(Equipments.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, equipment_type_id__in=typed).values_list('id', 'equipment_type_id'))
    return pools, types


def get_unrunnable_steps(tenant, horizon: HorizonData) -> dict:
    """Steps that can't run anywhere in the horizon, `step_id -> (kind, why)`:

    - 'machine_down': every eligible schedulable machine is down for all of it
      (open-ended downtime, say);
    - 'tooling_unavailable': a tooling resource the step requires has none available —
      every tracked item out of service or at its life limit (P3), or a typed quantity
      of 0. Left in, a zero-capacity cumulative made the WHOLE tenant's solve
      infeasible (scheduling review 2026-11-13).

    Like an uncovered certification, the solver plans up to such a step rather than
    failing the whole plan, and Not scheduled says why."""
    from Tracker.models import DowntimeEvent, Equipments

    downtime = get_machine_downtime(tenant, horizon)

    def dead(eid):
        spans = sorted(downtime.get(eid, ()))
        # Downtime reported "now" starts a moment after the horizon does; a sliver
        # that short can't run anything.
        cursor = horizon.start + timedelta(minutes=15)
        for s, e in spans:
            if s > cursor:
                return False
            cursor = max(cursor, e)
        return cursor >= horizon.end

    out: dict = {}
    names: dict = {}
    for sid, affs in get_step_equipment_affinities(tenant).items():
        eligible = [a.equipment_id for a in affs if a.is_schedulable]
        if eligible and all(dead(e) for e in eligible):
            if not names:
                names.update(Equipments.objects.filter(  # tenant-safe: explicit tenant filter
                    tenant=tenant).values_list('id', 'name'))
            reasons = []
            for e in eligible:
                events = DowntimeEvent.objects.filter(  # tenant-safe: explicit tenant filter
                    archived=False, tenant=tenant, equipment_id=e, start_time__lt=horizon.end)
                # The event the machine is down for at the start: covering the horizon's
                # start, an open-ended one first. The latest-starting one could be a
                # planned stop weeks out, named as why it's down now (batch 61, 9).
                from django.db.models import F
                ev = (events.filter(start_time__lte=horizon.start)
                      .filter(Q(end_time__isnull=True) | Q(end_time__gt=horizon.start))
                      .order_by(F('end_time').desc(nulls_first=True), '-start_time', '-pk').first()
                      or events.order_by('-start_time', '-pk').first())
                why = f" ({ev.reason})" if ev is not None and ev.reason else ""
                until = (f" until {timezone.localtime(ev.end_time, plant_tz(tenant)):%b %d}"
                         if ev is not None and ev.end_time else "")
                reasons.append(f"{names.get(e, 'a machine')} is down{until}{why}")
            out[sid] = ('machine_down', "; ".join(reasons))

    from Tracker.models import Fixture
    from Tracker.services.life_tracking.tool_life import fixture_capacity
    for f in Fixture.objects.filter(archived=False, tenant=tenant).prefetch_related('required_by_steps'):
        if fixture_capacity(f) > 0:
            continue
        why = (f"none of {f.name} is available — every tracked item is out of service or "
               f"at its life limit" if f.equipment_type_id is not None
               else f"{f.name} has a quantity of 0")
        for s in f.required_by_steps.all():
            out.setdefault(s.id, ('tooling_unavailable', why))
    return out


def get_first_piece_state(tenant, wos) -> dict:
    """What already stands at each work order's first-piece steps, read the way the
    start gate reads it (services/qms/fpi_scope): `(wo_id, step_id) -> {...}` with

    - 'standing': a PASSED or WAIVED first piece covers what's to come — for the
      work order (Per Work Order), the current shift (Per Shift);
    - 'standing_machines': the machines one stands on (Per Equipment);
    - 'pending': a first piece is waiting for its buy-off.

    Only pairs with a record are listed (scheduling review item 7)."""
    from Tracker.models import FPIRecord, FPIStatus
    from Tracker.services.scheduling.calendars import shift_at

    current = shift_at(tenant)
    out: dict = {}
    rows = (FPIRecord.objects  # tenant-safe: explicit tenant filter
            .filter(tenant=tenant, archived=False, work_order_id__in={w.wo_id for w in wos},
                    status__in=[FPIStatus.PASSED, FPIStatus.WAIVED, FPIStatus.PENDING])
            .select_related('step'))
    for r in rows:
        st = out.setdefault((r.work_order_id, r.step_id),
                            {'standing': False, 'standing_machines': set(), 'pending': False})
        if r.status == FPIStatus.PENDING:
            st['pending'] = True
            continue
        scope = r.step.fpi_scope or 'PER_WORKORDER'
        if scope == 'PER_EQUIPMENT':
            if r.equipment_id:
                st['standing_machines'].add(r.equipment_id)
        elif scope == 'PER_SHIFT':
            if current is not None and r.shift_id == current[0].id and r.shift_date == current[1]:
                st['standing'] = True
        else:
            st['standing'] = True
    return out


def get_deviation_ends(tenant, wos) -> dict:
    """When a work order on a temporary change (a deviation) may no longer start work:
    `wo_id -> datetime`, the start of the day after `temporary_until` — the start gate
    allows work through that date and refuses it after (change_control.temporary).
    Only work orders whose process is temporary with an end date."""
    from Tracker.models import Processes

    by_process = {p_id: until for p_id, until in Processes.objects.filter(  # tenant-safe: explicit tenant filter
        tenant=tenant, id__in={w.process_id for w in wos if w.process_id},
        is_temporary=True, temporary_until__isnull=False).values_list('id', 'temporary_until')}
    tz = plant_tz(tenant)   # "through that date" is the plant's day
    return {w.wo_id: plant_midnight(by_process[w.process_id] + timedelta(days=1), tz=tz)
            for w in wos if w.process_id in by_process}


def get_operator_qualification_lapses(tenant, horizon: HorizonData) -> dict:
    """When a qualified operator's certification for a gated step runs out inside the
    horizon: `step_id -> {user_id: (lapse datetime, training name)}`. Qualification is
    judged on today, so without this an operator whose cert expires next week could be
    planned onto the step the week after. Valid through the expiry date; lapsed from
    the next day — the same convention as machine calibration."""
    from Tracker.models import Steps, TrainingRecord
    from Tracker.services.core.clock import tenant_today
    from Tracker.services.training import (
        _lineage_ids, get_required_training, training_type_lineage,
    )

    pools = get_step_operator_pools(tenant)
    if not pools:
        return {}
    processes_of = processes_by_step(tenant)
    today = tenant_today(tenant)
    tz = plant_tz(tenant)   # lapsed from the plant's next midnight
    lineage = training_type_lineage(tenant.id)
    out: dict = {}
    for step in Steps.objects.filter(tenant=tenant, id__in=list(pools)):
        members = pools[step.id]
        if not members:
            continue
        for tt, min_level in required_across(step, processes_of.get(step.id)).items():
            # Each member's longest-lasting in-date record at the level; None = no expiry.
            best: dict = {}
            for r in (TrainingRecord.objects.filter(  # tenant-safe: ids from the tenant-filtered lineage
                          archived=False, user_id__in=members, level__gte=min_level,
                          training_type_id__in=_lineage_ids(lineage, tt.id))
                      .values('user_id', 'expires_date')):
                d = r['expires_date']
                if d is not None and d < today:
                    continue
                cur = best.get(r['user_id'], 'unset')
                if cur == 'unset' or (cur is not None and (d is None or d > cur)):
                    best[r['user_id']] = d
            for uid, d in best.items():
                if d is None:
                    continue
                lapse = plant_midnight(d + timedelta(days=1), tz=tz)
                if lapse >= horizon.end:
                    continue
                prev = out.setdefault(step.id, {}).get(uid)
                if prev is None or lapse < prev[0]:
                    out[step.id][uid] = (lapse, tt.name)
    return out


def get_attended_only_machines(tenant) -> frozenset:
    """Machines that CANNOT run lights-out: their Layer-1 work is confined to the shift
    calendar (an operator must be present). Everything else runs 24/7, gated only by
    downtime — a lot-operation may span nights.

    Tri-state resolution: a machine's `runs_unattended` overrides; NULL inherits the
    facility default (`OptimizationConfig.default_machine_unattended`, itself defaulting
    to attended — the safe choice)."""
    from Tracker.models import Equipments, OptimizationConfig

    cfg = OptimizationConfig.objects.filter(tenant=tenant).first()
    default_unattended = bool(cfg.default_machine_unattended) if cfg else False
    attended = set()
    for eid, ru in Equipments.objects.active_current().filter(
            tenant=tenant).values_list('id', 'runs_unattended'):
        effective_unattended = ru if ru is not None else default_unattended
        if not effective_unattended:
            attended.add(eid)
    return frozenset(attended)


def get_machine_downtime(tenant, horizon: HorizonData) -> dict[UUID, list[tuple]]:
    """Per equipment: merged [start, end] downtime intervals overlapping the horizon.
    The machine is unavailable during these regardless of lights-out status (a down
    machine is down); the 24/7 default subtracts only these from the timeline."""
    from Tracker.models import DowntimeEvent

    out: dict[UUID, list[tuple]] = {}
    for d in (
        DowntimeEvent.objects.filter(archived=False, tenant=tenant, equipment__isnull=False)
        .filter(start_time__lt=horizon.end)
        .exclude(end_time__lt=horizon.start)
    ):
        out.setdefault(d.equipment_id, []).append(
            (d.start_time, d.end_time or horizon.end)
        )
    return {eq: _merge_intervals(iv) for eq, iv in out.items()}


# Fallback purchase lead time (days) for a BUY component whose Material/PartTypes
# record has no purchase_lead_time_days set. Only the order-by window for
# unconfigured items depends on it; a real lead time on the master data overrides.
_DEFAULT_LEAD_DAYS = 14


def get_material_gates(tenant, horizon: HorizonData):
    """Buy-side material availability, per operation. For each active work order, net its
    released ASSEMBLY BOM's BUY-line demand (line.quantity × WO quantity) against on-hand
    accepted stock of that component. When short:
      - if incoming lots carry a promised delivery date, GATE the consuming operation so it
        can't start before the earliest such date (a release lower bound);
      - otherwise FLAG a shortage (scheduled anyway, surfaced to the planner).
    A reman line that allows harvested components is treated as covered by teardown and
    skipped (new-build never skips). Cores are the reman unit, never purchasable material.

    Returns (release, short, detail): release[(wo_id, step_id | None)] = earliest-start
    minute; short = set of (wo_id, step_id | None); detail[key] = human string naming the
    short component(s), shortfall, and receipt date. A None step = the whole WO (no
    consumed_at_step authored). tenant-safe: all .objects calls auto-scope to the tenant.
    """
    from collections import defaultdict
    from Tracker.models import BOM, BOMLine, MaterialLot, WorkOrder
    from Tracker.services.mes.bom import (
        buy_item_from_values, planned_share, values_row_allows_recovery,
    )

    # Keyed (kind, id): a BUY line points at a raw Material or a buyable PartType, and
    # their stock hangs off different columns of the same lot table.
    def _lot_key(row):
        if row['material_id'] is not None:
            return ('MATERIAL', row['material_id'])
        if row['material_type_id'] is not None:
            return ('PART_TYPE', row['material_type_id'])
        return None

    onhand: dict = {}
    # Our stock only — customer property is drawn only for its owner's job.
    for row in (MaterialLot.objects.filter(archived=False, tenant=tenant).usable(tenant).our_stock()
                .values('material_id', 'material_type_id', 'quantity_remaining')):
        k = _lot_key(row)
        if k is not None:
            onhand[k] = onhand.get(k, 0.0) + float(row['quantity_remaining'] or 0)

    receipts: dict = defaultdict(list)
    for lot in (
        # Our supply only, as on hand is: a customer's lot is theirs, for their job. Not
        # held or already-received stock (`incoming()`): counted as a delivery to come,
        # an accepted lot gated the op on a delivery that had happened.
        MaterialLot.objects.filter(archived=False, tenant=tenant).incoming().our_stock()
        .values('material_id', 'material_type_id', 'promised_date')
    ):
        k = _lot_key(lot)
        if k is not None:
            receipts[k].append(lot['promised_date'])

    bom_cache: dict = {}

    def _bom_lines(pt_id):
        if pt_id not in bom_cache:
            # Latest RELEASED — not is_current_version: an open draft revision flips the
            # released row non-current but the floor still builds to it, so the material
            # gate must keep seeing it (else drafting a rev silently drops the gate).
            bom = BOM.objects.in_force().filter(part_type_id=pt_id).first()
            # tenant-safe: `bom` is a tenant-scoped row; its lines belong to the same tenant.
            bom_cache[pt_id] = (
                list(BOMLine.objects.filter(archived=False, bom=bom).values(
                    'material_id', 'material__name', 'material__purchase_lead_time_days',
                    'component_type_id', 'component_type__name',
                    'component_type__can_buy', 'component_type__can_recover',
                    'component_type__purchase_lead_time_days',
                    'quantity', 'source', 'consumed_at_step_id', 'allow_harvested',
                    'is_optional', 'usage_percent'))
                if bom else [])
        return bom_cache[pt_id]

    excluded = order_status_meaning.WO_NOT_WORKING
    release: dict = {}
    short: set = set()
    detail: dict = {}  # (wo_id, step_id|None) -> [human shortage lines]
    # Receipt dates are the plant's days. The horizon starts in UTC: on a New York
    # evening its UTC date is already tomorrow, and a receipt due today read as past.
    tz = plant_tz(tenant)
    hstart_date = timezone.localtime(horizon.start, tz).date()
    open_wos = list(WorkOrder.objects.filter(archived=False, tenant=tenant, process__isnull=False)
                    .exclude(workorder_status__in=excluded)
                    .select_related('process').prefetch_related('parts__core_role'))
    # On-hand stock is ALLOCATED, not offered whole to every order: each claims what it
    # needs in due-date order (undated first — "as soon as possible"), priority breaking
    # ties, and only the orders left short are gated or flagged (user ruling
    # 2026-12-07). Netted against the full quantity each, 15 on hand covered two orders
    # of 10. The material outlook nets cumulatively by date the same way.
    open_wos.sort(key=lambda w: (w.expected_completion is not None,
                                 w.expected_completion or date.min,
                                 w.priority if w.priority is not None else 99, w.ERP_id or ''))
    remaining = dict(onhand)
    # What each job's units have already drawn: gone from on-hand, so gone from what the
    # job still needs — the Requirements report's rule (services/mes/consumption).
    # Counting it again flagged a part-built job short of parts it already has (audit A).
    from Tracker.services.mes.consumption import drawn_by_work_order, net_of_drawn
    drawn = drawn_by_work_order(tenant, [wo.id for wo in open_wos])
    for wo in open_wos:
        pt_id = wo.process.part_type_id
        if pt_id is None:
            continue
        is_reman = wo.cores.exists()
        for line in _bom_lines(pt_id):
            if line['source'] != 'BUY':
                continue
            # An optional line at its usage % on a new build, not at all otherwise.
            share = planned_share(line)
            if share is None or (line['is_optional'] and is_reman):
                continue
            # Resolved from the item master (override -> can_recover -> no), not the
            # raw flag: a raw-material line can never be recovered, and the flag used to
            # default True on every line including those.
            if is_reman and values_row_allows_recovery(line):
                continue  # a harvested component from teardown covers this line
            item = buy_item_from_values(line)
            if item is None:
                continue  # BUY line with no purchasable component — nothing to net
            required = net_of_drawn(drawn, wo.id, item,
                                    float(line['quantity'] * share) * wo.quantity)
            have = remaining.get(item, 0.0)
            if have >= required:
                remaining[item] = have - required
                continue  # enough on hand → no gate
            remaining[item] = 0.0   # it takes what's left; the rest it waits for
            key = (wo.id, line['consumed_at_step_id'])  # step_id, or None = whole WO
            comp = (line['material__name'] if item[0] == 'MATERIAL'
                    else line['component_type__name']) or "component"
            short_qty = int(round(required - have))
            need = int(round(required))
            future = [d for d in receipts.get(item, []) if d >= hstart_date]
            # Promised before today and not here: still expected, just late. It can't
            # gate (a start can't wait for a date gone by, and it may arrive any
            # minute), and it isn't "no incoming receipt" or not-yet-ordered: the order
            # is short now, waiting on it.
            overdue = [d for d in receipts.get(item, []) if d < hstart_date]
            late = (f" — receipt late (was due {max(overdue):%b %d})" if overdue else "")
            if future:
                d = min(future)
                aware = plant_midnight(d, tz=tz)
                rmin = max(0, int((aware - horizon.start).total_seconds() // 60))
                # Capped at the horizon end, as `_release_minutes` caps a start date: the
                # model's start variables stop at 3 × the horizon, so a receipt promised
                # beyond that gave an op an unreachable earliest start and the whole
                # tenant's solve came back INFEASIBLE. Gated at the end, the op lands past
                # the horizon and Not scheduled names it.
                horizon_min = max(1, int((horizon.end - horizon.start).total_seconds() // 60))
                rmin = min(rmin, horizon_min)
                release[key] = max(release.get(key, 0), rmin)
                msg = f"{comp}: short {short_qty} of {need} (due {d:%b %d}){late}"
            elif overdue:
                short.add(key)
                msg = f"{comp}: short {short_qty} of {need}{late}"
            else:
                # Time-phased: a short BUY line with no incoming receipt is only a
                # shortage EXCEPTION once we're at/after the order-by date
                # (need-by − purchase lead time) — i.e. too late to procure normally.
                # Demand further out simply hasn't been ordered yet: normal, not a
                # shortage. Same need-by − lead-time basis as the sourcing report.
                # An undated active WO reads as imminent (flagged).
                lead = (line.get('material__purchase_lead_time_days')
                        if item[0] == 'MATERIAL'
                        else line.get('component_type__purchase_lead_time_days')
                        ) or _DEFAULT_LEAD_DAYS
                need_by = wo.expected_start or wo.expected_completion
                if need_by is not None and hstart_date < need_by - timedelta(days=lead):
                    continue  # before order-by → still time to procure, not short
                short.add(key)
                msg = f"{comp}: short {short_qty} of {need} (no incoming receipt)"
            detail.setdefault(key, []).append(msg)
    detail = {k: "; ".join(v) for k, v in detail.items()}
    return release, short, detail


# --- Continuous machines / warm-start ---------------------------------------

def get_continuous_machines(tenant) -> list[ContinuousMachineData]:
    """Continuous-feed machines (throughput + bar-change), for the lights-out
    feed-rate constraint."""
    from Tracker.models import ContinuousMachine

    return [
        ContinuousMachineData(
            equipment_id=cm.equipment_id,
            parts_per_hour=cm.parts_per_hour,
            bar_change_interval_hours=cm.bar_change_interval_hours,
            bar_change_duration_minutes=cm.bar_change_duration_minutes,
        )
        for cm in ContinuousMachine.objects.filter(archived=False, tenant=tenant)
    ]


def get_previous_schedule(tenant) -> PreviousScheduleData | None:
    """The active schedule's tasks — warm-start hints + the pinned tasks the
    solver must keep fixed. None when no active schedule exists yet."""
    from Tracker.models import ScheduleResult

    sched = ScheduleResult.objects.in_force().filter(tenant=tenant).first()
    if sched is None:
        return None
    tasks = tuple(
        PreviousTaskData(
            part_id=t.part_id, step_id=t.step_id, machine_id=t.machine_id,
            start_time=t.start_time, end_time=t.end_time, is_pinned=t.is_pinned,
            assigned_operator_id=t.assigned_operator_id, operator_pinned=t.operator_pinned,
        )
        for t in sched.tasks.filter(part__isnull=False)   # core tasks: no pin/warm-start in v1
    )
    return PreviousScheduleData(schedule_id=sched.id, tasks=tasks)


# --- Operator dispatch (Layer 2) --------------------------------------------

# The scheduler treats as shop-floor operators only users in these tenant groups
# (the seeded groups, by their preset keys — groups are renamable). Gating on the group
# keeps non-floor staff — admins, managers, QA, engineering — out of the dispatch roster
# even if they have a shift set.
SHOP_FLOOR_GROUPS = ('operator', 'shift_lead')


def _shop_floor_user_ids(tenant) -> set:
    """Ids of users who belong to the tenant's shop-floor groups (Operator / Shift Lead),
    via UserRole → TenantGroup. Empty when the tenant hasn't put anyone in those groups —
    callers then fall back to the internal+shift roster so scheduling still works."""
    from Tracker.models import User

    # tenant-safe: scoped through user_roles__group__tenant (User is not tenant-scoped).
    return set(
        User.objects.filter(
            user_roles__group__preset_key__in=SHOP_FLOOR_GROUPS,
            user_roles__group__tenant=tenant,
        ).values_list('id', flat=True).distinct()
    )


def get_dispatchable_operators(tenant) -> list[OperatorData]:
    """Internal, active operators eligible for dispatch, with their rostered shift and
    work-center memberships. Dispatchable = the account is enabled, the person has an
    ACTIVE membership in this tenant (User is not tenant-scoped, so we filter
    explicitly), they are in a shop-floor group (Operator / Shift Lead — so admins and
    office staff aren't scheduled), AND they are rostered to a shift (Layer 2 needs an
    availability window). When no one is in a shop-floor group yet, the group gate is
    skipped so an un-configured tenant still schedules."""
    from Tracker.models import User, UserWorkCenterMembership
    from Tracker.services.core.tenant_membership import active_member_q

    # Active members wherever homed (the one membership rule) — a guest operator too.
    # Rostered to a shift that still runs: through the link, the shift's own archived and
    # active flags (the archived-link rule) — a deleted or switched-off shift's crew had
    # no windows, but still counted as dispatchable operators.
    users = list(
        User.objects.filter(active_member_q(tenant), is_active=True, user_type='INTERNAL',
                            default_shift__isnull=False, default_shift__archived=False,
                            default_shift__is_active=True).distinct()
    )
    active_ids = {u.id for u in users}
    shop_ids = _shop_floor_user_ids(tenant)
    if shop_ids:
        users = [u for u in users if u.id in shop_ids]

    wc: dict = {}
    primary: dict = {}
    for m in UserWorkCenterMembership.objects.filter(tenant=tenant):
        wc.setdefault(m.user_id, set()).add(m.work_center_id)
        if m.is_primary:
            primary.setdefault(m.user_id, set()).add(m.work_center_id)

    result: list[OperatorData] = []
    for u in users:
        if active_ids and u.id not in active_ids:
            continue  # has memberships configured but not active here
        name = (f"{u.first_name or ''} {u.last_name or ''}".strip()
                or u.get_username())
        result.append(OperatorData(
            user_id=u.id, name=name, shift_id=u.default_shift_id,
            work_center_ids=frozenset(wc.get(u.id, ())),
            primary_work_center_ids=frozenset(primary.get(u.id, ())),
        ))
    return result
