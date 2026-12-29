"""
Scheduling models (OR-Tools CP-SAT foundation) — Phase 0.

New models the solver reads from and writes to. No solver code lives here; these
are pure data + small timing accessors. See
`Documents/SCHEDULING_IMPLEMENTATION_PLAN.md` (Phase 0) and
`Documents/OR_TOOLS_INTEGRATION.md`.

Design notes:
- All tenant-scoped models inherit `SecureModel` (tenant isolation + soft delete).
  None are versioned — these are operational/config records, not controlled docs.
- Timing is stored decomposed (setup / cycle / load-unload / external-setup) rather
  than a single `expected_duration`, so the solver can reason about transfer
  batches, SMED overlap, and multi-machine tending. `StepTiming` carries the
  accessors ported from the scheduling playground's `OperationTiming`.
- `ScheduledTask` is the single authoritative **Layer-1** (machine) solver schedule
  (see plan #3); operator dispatch (Layer 2) is a separate concern.
"""
from __future__ import annotations

from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

# __str__ is what history and pickers print: labels, not codes.
from Tracker.utils.str_display import label as _label

from .core import SecureManager, SecureModel, SecureQuerySet, UnscopedSecureManager


class AttentionType(models.TextChoices):
    """How much of a step's run time occupies an operator.

    Orthogonal to `Steps.labor_model`, which says WHETHER a crew constraint applies at
    all (off / pool / named); this says how much of the run one occupies when it does.
    """
    FULL = 'full', 'Full attention (operator tied to the machine)'
    LOAD_UNLOAD = 'load_unload', 'Load/unload only (machine runs unattended between)'
    # Arithmetically this is LOAD_UNLOAD with a zero touch time, which the model could
    # already express. It exists because that zero was ambiguous: "a cobot feeds it" and
    # "nobody entered the touch time" looked identical, and only one of them is a fact.
    # Stating it explicitly also makes `operator_attended_time` ignore any stale
    # per-piece value rather than quietly charging it.
    #
    # Setup is still charged — someone sets the job and the robot up. A step needing NO
    # operator at all, setup included, is `labor_model = OFF`.
    # Note this governs LABOR only. The capacity win for a robot-fed cell — running
    # nights and weekends — comes from `Equipments.runs_unattended`, which switches the
    # work centre from shift hours to calendar hours.
    UNATTENDED = 'unattended', 'Unattended (robot/cobot fed — setup only)'


class ReleasePolicyChoice(models.TextChoices):
    """Which resources gate order release from the pre-shop pool.

    Simulation work comparing drum-buffer-rope against workload control found
    bottleneck SEVERITY to be the determinant: balancing every resource wins in a
    shop without a dominant constraint, and loses its advantage entirely once one
    resource governs output. Since a product can't know which shape a tenant is —
    and a tenant can change shape by buying one machine — this is a setting rather
    than an assumption, with balancing as the default.
    """
    WORKLOAD = 'wlc', 'Balance every resource'
    CONSTRAINT = 'constraint', 'Pace to the bottleneck'


class ReleaseMode(models.TextChoices):
    """Whether the scheduler plans everything open, or only what a planner authorized.

    Larger ERPs model this as a chain of order objects (planned → firm planned →
    production order → released). At 50-500 people that ceremony costs more than it
    buys: the same person plans and schedules, and a second object to convert is pure
    overhead. So the gate is a flag on the work order, not a new aggregate — AUTO
    keeps today's date-driven behaviour, MANUAL makes release an explicit act.
    """
    AUTO = 'auto', 'Date-driven (no release step)'
    MANUAL = 'manual', 'Planner releases work'


class AutoResolveMode(models.TextChoices):
    """What the periodic re-solve beat does when a tenant's live schedule drifts
    stale (a quality hold, new demand, lost capacity, a receipt, etc.):
    - OFF: nothing — the plan is only flagged stale for a planner to re-solve by
      hand (default; the floor plan never changes without a human);
    - LIVE: re-solve and supersede the live schedule automatically. The frozen
      zone + planner pins protect committed near-term work, so only the drifted
      tail moves."""
    OFF = 'off', 'Off (flag stale only; planner re-solves by hand)'
    LIVE = 'live', 'Live (auto re-solve and supersede the schedule)'


class LaborModel(models.TextChoices):
    """How the Layer-1 solver constrains the operators a step needs (the dual-resource
    labor model, selectable per step — see PlanetTogether's Named/Shared/Pool split):
    - OFF: no crew constraint — the step runs machine-only, dispatch is advisory;
    - POOL: cap concurrent attended work at the qualified crew on shift (cheap,
      approximate — a multi-skilled operator counts in every pool);
    - NAMED: assign a SPECIFIC operator inside the solve (exact — use for a specialist
      bottleneck like one certified assembler; costs solve time, so reserve it)."""
    OFF = 'off', 'Off (no crew constraint)'
    POOL = 'pool', 'Pool (cap at qualified crew)'
    NAMED = 'named', 'Named (assign a specific operator)'


class StepTiming(SecureModel):
    """Decomposed time elements for a step, replacing a single `expected_duration`.

    All minute fields are per the OR-Tools timing model. `cycle_time_minutes` is a
    deterministic per-piece machine cycle (for CNC, from the program — not a
    historical average); the duration-fallback chain uses it before
    `StepExecution` history and `Steps.expected_duration`.
    """

    step = models.OneToOneField(
        'Tracker.Steps', on_delete=models.CASCADE, related_name='timing',
        help_text="The step these timings describe.",
    )
    setup_minutes = models.FloatField(
        default=0, validators=[MinValueValidator(0)],
        help_text="Internal (machine-stopped) setup / changeover minutes.",
    )
    cycle_time_minutes = models.FloatField(
        default=0, validators=[MinValueValidator(0)],
        help_text="Deterministic per-piece machine cycle time (minutes).",
    )
    load_unload_per_piece = models.FloatField(
        default=0, validators=[MinValueValidator(0)],
        help_text="Operator touch time to load/unload one piece (minutes).",
    )
    attention_type = models.CharField(
        max_length=12, choices=AttentionType.choices, default=AttentionType.FULL,
        help_text="Whether the operator is tied to the machine (full) or only "
                  "loads/unloads (enables multi-machine tending in Layer 2).",
    )
    external_setup_minutes = models.FloatField(
        default=0, validators=[MinValueValidator(0)],
        help_text="SMED external setup that can overlap the previous op's run time.",
    )
    first_piece_buyoff_minutes = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="At a first-piece step, the minutes from the first piece being done to "
                  "QA's buy-off — the rest of the run waits that long in the plan. "
                  "Blank: the wait isn't planned.",
    )

    class Meta:
        verbose_name = 'Step Timing'
        verbose_name_plural = 'Step Timings'

    def __str__(self):
        return f"Timing for {self.step} (cycle {self.cycle_time_minutes}m)"

    def machine_wall_time(self, quantity: int) -> float:
        """Minutes the machine is occupied for a batch: internal setup + run."""
        return self.setup_minutes + self.cycle_time_minutes * max(0, quantity)

    def operator_attended_time(self, quantity: int) -> float:
        """Minutes of operator attention a batch needs. Full-attention ties the
        operator to the whole machine run; load/unload only needs setup plus a
        touch per piece (the rest runs unattended)."""
        quantity = max(0, quantity)
        if self.attention_type == AttentionType.FULL:
            return self.machine_wall_time(quantity)
        return self.setup_minutes + self.load_unload_per_piece * quantity


class StepEquipmentAffinity(SecureModel):
    """Which machines can run a step, and how well. Drives eligibility + preference
    in the solver's machine-assignment decision."""

    class Affinity(models.TextChoices):
        ELIGIBLE = 'eligible', 'Eligible'
        PREFERRED = 'preferred', 'Preferred'
        DIALED_IN = 'dialed_in', 'Dialed in (proven best)'

    step = models.ForeignKey(
        'Tracker.Steps', on_delete=models.CASCADE, related_name='equipment_affinities',
    )
    equipment = models.ForeignKey(
        'Tracker.Equipments', on_delete=models.CASCADE, related_name='step_affinities',
    )
    affinity = models.CharField(
        max_length=10, choices=Affinity.choices, default=Affinity.ELIGIBLE,
    )
    cycle_time_override = models.FloatField(
        null=True, blank=True, validators=[MinValueValidator(0)],
        help_text="Per-piece cycle on THIS machine, overriding StepTiming (a faster "
                  "or slower machine for the same step).",
    )

    class Meta:
        verbose_name = 'Step-Equipment Affinity'
        verbose_name_plural = 'Step-Equipment Affinities'
        constraints = [
            models.UniqueConstraint(
                fields=['step', 'equipment'], name='step_equipment_affinity_uniq',
            ),
        ]
        indexes = [models.Index(fields=['equipment', 'affinity'])]

    def __str__(self):
        return f"{self.step} @ {self.equipment} ({_label(self, 'affinity')})"

    def get_additional_data(self):
        """auditlog: a row the setup workbook loaded says so (10b; routing_lock)."""
        from Tracker.services.change_control.routing_lock import audit_source
        return audit_source()


class WorkCenterChangeover(SecureModel):
    """Sequence-dependent setup: minutes to reconfigure `equipment` when switching
    from running `from_step` to `to_step`. Feeds the solver's changeover matrix."""

    equipment = models.ForeignKey(
        'Tracker.Equipments', on_delete=models.CASCADE, related_name='changeovers',
    )
    from_step = models.ForeignKey(
        'Tracker.Steps', on_delete=models.CASCADE, related_name='changeovers_from',
    )
    to_step = models.ForeignKey(
        'Tracker.Steps', on_delete=models.CASCADE, related_name='changeovers_to',
    )
    changeover_minutes = models.FloatField(
        default=0, validators=[MinValueValidator(0)],
    )

    class Meta:
        verbose_name = 'Work-Center Changeover'
        verbose_name_plural = 'Work-Center Changeovers'
        constraints = [
            models.UniqueConstraint(
                fields=['equipment', 'from_step', 'to_step'],
                name='workcenter_changeover_uniq',
            ),
        ]

    def __str__(self):
        return f"{self.equipment}: {self.from_step} → {self.to_step} ({self.changeover_minutes}m)"


class Fixture(SecureModel):
    """A shared, quantity-limited resource an operation ties up while it runs — a
    cumulative (capacity) constraint: at most `quantity` steps using it can run at once.
    Covers fixtures, cutting tools, dies, and NC programs (all the same scheduling
    mechanic — a scarce shared thing an op needs); `kind` only categorises it."""

    KIND_CHOICES = [
        ('FIXTURE', 'Fixture'),
        ('TOOL', 'Cutting tool'),
        ('DIE', 'Die / mold'),
        ('PROGRAM', 'NC program'),
        ('OTHER', 'Other'),
    ]

    name = models.CharField(max_length=100)
    kind = models.CharField(
        max_length=10, choices=KIND_CHOICES, default='FIXTURE',
        help_text="What kind of shared resource this is (categorisation only — the "
                  "scheduling constraint is identical for all kinds).",
    )
    quantity = models.PositiveIntegerField(
        default=1, help_text="How many of this resource exist (concurrency limit).",
    )
    # Tracked tooling: when set, the capacity is the type's items in service and within
    # life (tool_life.fixture_capacity), and `quantity` is not used.
    equipment_type = models.ForeignKey(
        'Tracker.EquipmentType', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='fixtures',
        help_text="The equipment type whose items are this resource. When set, capacity is "
                  "how many are in service and within life; otherwise `quantity`.",
    )
    lead_time_days = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Days to acquire or produce this tooling if it's short — drives the "
                  "order-by date in the sourcing report.",
    )
    # The steps that need it are authored on the step (`Steps.required_tooling`, reverse
    # `required_by_steps`), under change control with the process (10b, 2026-11-16).

    class Meta:
        verbose_name = 'Fixture'
        verbose_name_plural = 'Fixtures'

    def __str__(self):
        return f"{self.name} (x{self.quantity})"


class OptimizationConfig(SecureModel):
    """Per-tenant solver knobs: cost rates, lateness penalties, time-fence zone
    widths, PFD allowance, and the CP-SAT gap limit. One row per tenant."""

    shop_rate_per_hour = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal('75.00'),
        help_text="Labor + overhead cost per shop hour (objective input).",
    )
    overtime_multiplier = models.DecimalField(
        max_digits=4, decimal_places=2, default=Decimal('1.50'),
    )
    late_penalty_urgent = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('1000.00'))
    late_penalty_high = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('500.00'))
    late_penalty_normal = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('100.00'))
    late_penalty_low = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('25.00'))
    frozen_zone_days = models.PositiveIntegerField(
        default=2, help_text="Days from now within which tasks are pinned (frozen).",
    )
    slushy_zone_days = models.PositiveIntegerField(
        default=7, help_text="Days after the frozen zone where moves are discouraged.",
    )
    # Forecast consumption in the demand outlook (services.planning.forecast). Shop
    # practice, so tenant settings rather than constants.
    demand_time_fence_days = models.PositiveIntegerField(
        default=30, validators=[MaxValueValidator(365)],
        help_text="Days from the plant's today in which forecast is not planned — only "
                  "orders count, since unsold forecast that close in won't arrive. A "
                  "forecast month straddling the fence is planned only for its days past "
                  "it. 0 = off.")
    forecast_consumption_window_months = models.PositiveIntegerField(
        default=1, validators=[MaxValueValidator(12)],
        help_text="How many months either side of its due month an order may use up "
                  "forecast: earlier months first (nearest first), then later. "
                  "0 = its due month only.")
    default_outside_process_turnaround_days = models.PositiveIntegerField(
        default=7,
        help_text="Fallback outside-process turnaround (calendar days) when neither the step "
                  "nor the vendor specifies one — so an OSP step always reserves elapsed time.",
    )
    default_machine_unattended = models.BooleanField(
        default=False,
        help_text="This facility's operating model: whether machines run lights-out "
                  "(unattended, 24/7) BY DEFAULT. False (default): machines only run on shift "
                  "unless a specific machine is marked lights-out — the safe choice, since "
                  "assuming capacity a shop can't staff produces an unexecutable plan. True: "
                  "an automated shop where machines run overnight by default. Each machine's "
                  "`runs_unattended` overrides this; a machine left unset inherits it.",
    )
    pfd_allowance_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('15.00'),
        help_text="Personal/fatigue/delay allowance added to attended time (%).",
    )
    relative_gap_limit = models.FloatField(
        default=0.02, validators=[MinValueValidator(0)],
        help_text="CP-SAT relative optimality gap to stop at (e.g. 0.02 = 2%).",
    )
    solver_time_limit_seconds = models.PositiveIntegerField(
        default=180, validators=[MinValueValidator(1)],
        help_text="CP-SAT wall-clock cap per solve (seconds); best-so-far is returned "
                  "when it elapses. With match_operators on it's split across the "
                  "machine (~40%) and operator (~60%) phases.",
    )
    # --- in-flight background run (tenant-wide, so every client can see it) -------
    # The task id used to live only in the requesting tab's React state, so a solve was
    # invisible to everyone else: a second planner saw a stale board with no explanation
    # of why it wasn't changing. Kept here because OptimizationConfig is already
    # per-tenant and already polled by the board.
    # The in-flight run marker, not a settings change (SecureModel.save).
    _updated_at_ignores = frozenset({'active_run_task_id', 'active_run_kind', 'active_run_started_at'})
    active_run_task_id = models.CharField(
        max_length=64, blank=True, default='',
        help_text="Celery id of the solve/dispatch currently in flight, or blank.",
    )
    active_run_kind = models.CharField(
        max_length=16, blank=True, default='',
        help_text="What's running: 'solve', 'draft' or 'dispatch'.",
    )
    active_run_started_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When it was QUEUED (not when a worker picked it up). Combined with "
                  "the time limit this bounds the wait — CP-SAT runs to a cap, so the "
                  "end is known rather than guessed. Also how a dead run is detected: "
                  "past the cap plus a grace period with no result means the worker "
                  "died, and the board must stop claiming a solve is running.",
    )
    active_run_limit_seconds = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="The in-flight run's own time limit, recorded when it was queued: whether "
                  "it died is judged by it, not by the setting as it stands now.",
    )
    plan_changed_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When something last changed that makes a plan out of date (set where "
                  "the live plan is marked stale). A plan going live — committed or "
                  "restored — solved before this is stale.",
    )

    staging_buffer_minutes = models.PositiveIntegerField(
        default=0,
        help_text="Minutes between a component WO finishing and its parent assembly "
                  "WO being allowed to start (move/stage time). Assembly-convergence "
                  "peg — plan #9.",
    )
    job_change_minutes = models.PositiveIntegerField(
        default=10,
        help_text="Setup minutes charged when a resource switches to a different work "
                  "order on the SAME operation — keeps a job's parts batched together. "
                  "Kept below operation-change setups by design: staying on the same "
                  "operation matters more than staying on the same work order.",
    )
    default_move_minutes = models.PositiveIntegerField(
        default=0,
        help_text="Move/queue time between consecutive operations of a route — the next "
                  "operation can't start until this many minutes after the prior one "
                  "finishes (transport + queue). Applied to every intra-route hand-off; "
                  "0 = parts flow with no transfer delay. (Distinct from staging_buffer, "
                  "which is the cross-work-order assembly-convergence gap.)",
    )
    default_labor_model = models.CharField(
        max_length=10, choices=LaborModel.choices, default=LaborModel.POOL,
        help_text="The labor model applied to steps that don't set their own "
                  "(`Steps.labor_model`): POOL caps attended work at the qualified crew "
                  "on shift; OFF drops the crew constraint; NAMED assigns a specific "
                  "operator in the solve (reserve for specialist bottlenecks).",
    )
    match_operators = models.BooleanField(
        default=False,
        help_text="Two-phase solve: first schedule machines (fast, pooled labor), then "
                  "re-solve assigning a SPECIFIC operator to every attended op, warm-"
                  "started from the machine plan. Guarantees a real operator↔operation "
                  "matching (scarce skills push work late, never silently uncovered) at "
                  "the cost of a longer solve. Off = single fast machine solve.",
    )
    default_lockstep_batch = models.BooleanField(
        default=True,
        help_text="Default lot-cohesion intent for work orders that don't set their own "
                  "(`WorkOrder.lockstep_batch`). NOTE: currently informational only — the "
                  "solver always schedules co-located cohort parts as one cohesive lot and "
                  "carves a rework straggler into its own lot so the cohort keeps "
                  "progressing (it does NOT hold the WO); ON and OFF behave identically "
                  "today. The OFF meaning (allow a large lot to break into transfer batches "
                  "to pipeline) is reserved for the future transfer-batching work.",
    )
    horizon_days = models.PositiveIntegerField(
        default=30,
        help_text="How far ahead CP-SAT plans in DETAIL. Work releasing past this "
                  "window is out of scope for the solve — its capacity is the "
                  "rough-cut (RCCP) layer's business until the window rolls far "
                  "enough to reach it. Longer windows plan more but solve slower, "
                  "and the far end is guesswork anyway: a month out, the routing "
                  "and the crew are known; a year out they are not.",
    )
    workload_norm_pct = models.PositiveIntegerField(
        default=100,
        help_text="Release ceiling per resource, as a percentage of that resource's "
                  "capacity over the planning window. Orders are released from the "
                  "pool while no resource they touch would exceed its ceiling. Below "
                  "100 keeps deliberate slack for expedites and variability; above "
                  "100 admits a queue on purpose. A resource with NO committed work "
                  "is always fed regardless — a ceiling is a cap on commitment, never "
                  "a reason to let a resource stand idle.",
    )
    release_policy = models.CharField(
        max_length=12, choices=ReleasePolicyChoice.choices,
        default=ReleasePolicyChoice.WORKLOAD,
        help_text="Which resources gate release. WORKLOAD balances across every "
                  "resource — the right default, and what the research favours for "
                  "shops without a dominant bottleneck. CONSTRAINT paces release to "
                  "the work centres flagged `is_constraint` and ignores the rest, "
                  "for a shop whose output is genuinely governed by one resource.",
    )
    release_mode = models.CharField(
        max_length=6, choices=ReleaseMode.choices, default=ReleaseMode.AUTO,
        help_text="Who decides what the scheduler may plan. AUTO (default): every "
                  "open work order is schedulable as soon as its dates allow — the "
                  "plan is date-driven, which is right for a shop where the planner "
                  "and the scheduler are the same person. MANUAL: a work order is "
                  "invisible to the solver until a planner RELEASES it, so the board "
                  "only ever shows authorized work. Manual adds a gate, not a "
                  "hierarchy — there are no separate planned-order objects to "
                  "convert; releasing stamps `released_at` on the work order itself.",
    )
    auto_resolve = models.CharField(
        max_length=10, choices=AutoResolveMode.choices, default=AutoResolveMode.OFF,
        help_text="Automatic rescheduling when the live plan drifts stale. OFF "
                  "(default): the plan is only flagged for a planner to re-solve by "
                  "hand — nothing on the floor changes automatically. LIVE: a "
                  "background beat re-solves and supersedes the live schedule; the "
                  "frozen zone + planner pins protect committed near-term work, so "
                  "only the drifted tail moves.",
    )
    auto_resolve_min_interval_minutes = models.PositiveIntegerField(
        default=30,
        help_text="Anti-churn floor for LIVE auto-resolve: don't re-solve a schedule "
                  "sooner than this many minutes after its last solve, so a burst of "
                  "changes batches into one re-solve.",
    )
    timing_drift_pct = models.PositiveIntegerField(
        default=25,
        help_text="Step Timings flags an authored setup or cycle time whose measured "
                  "value differs from it by more than this percentage. 0 = no flag. "
                  "A flag only points; the authored time is never changed for you.",
    )

    class Meta:
        verbose_name = 'Optimization Config'
        verbose_name_plural = 'Optimization Configs'
        constraints = [
            models.UniqueConstraint(fields=['tenant'], name='optimization_config_one_per_tenant'),
        ]

    def __str__(self):
        return f"Optimization config (${self.shop_rate_per_hour}/hr)"


class SolverStatus(models.TextChoices):
    OPTIMAL = 'OPTIMAL', 'Optimal'
    FEASIBLE = 'FEASIBLE', 'Feasible'
    INFEASIBLE = 'INFEASIBLE', 'Infeasible'
    MODEL_INVALID = 'MODEL_INVALID', 'Model invalid'
    UNKNOWN = 'UNKNOWN', 'Unknown'
    # The optimizer ran out of time before finding any plan, so the dispatch-rule plan
    # (machine times; crew limits and changeovers not checked) was written instead —
    # only when there was no live plan to keep, or for a draft.
    QUICK = 'QUICK', 'Quick plan (rule-based)'


class ScheduleResultQuerySet(SecureQuerySet):
    def in_force(self):
        """The schedule in force: live, active, not a draft — newest first. A draft is a
        what-if until committed (committing promotes it); the readers spelled this
        three ways, two letting a draft or a deleted schedule through (batch 61, 9).
        `.first()` on it, for a tenant, is THE active schedule."""
        return (self.filter(archived=False, is_active=True, is_draft=False)
                .order_by('-created_at', '-pk'))


def _schedule_queryset(qs):
    return ScheduleResultQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class ScheduleResultManager(SecureManager):
    def get_queryset(self):
        return _schedule_queryset(super().get_queryset())

    def in_force(self):
        return self.get_queryset().in_force()


class UnscopedScheduleResultManager(UnscopedSecureManager):
    def get_queryset(self):
        return _schedule_queryset(super().get_queryset())

    def in_force(self):
        return self.get_queryset().in_force()


class ScheduleResult(SecureModel):
    """One run of the solver over a horizon. Holds the solve metadata; the tasks
    hang off it. `is_active` marks the schedule currently in force; `is_stale`
    marks one superseded by new demand/actuals."""

    # The same managers as every SecureModel, carrying `.in_force()`.
    objects = ScheduleResultManager()
    unscoped = UnscopedScheduleResultManager()
    all_tenants = UnscopedScheduleResultManager()

    horizon_start = models.DateTimeField()
    horizon_end = models.DateTimeField()
    # When the solve read the shop: a change after it makes the plan out of date as it
    # goes live (staleness.out_of_date). horizon_start is floored to the minute, so it
    # can't say whether a change in that minute came before or after.
    data_read_at = models.DateTimeField(null=True, blank=True)
    solver_status = models.CharField(
        max_length=15, choices=SolverStatus.choices, default=SolverStatus.UNKNOWN,
    )
    solve_time_ms = models.PositiveIntegerField(
        default=0,
        help_text="Total CP-SAT wall-clock across all phases (ms).",
    )
    machine_solve_ms = models.PositiveIntegerField(
        default=0,
        help_text="Wall-clock of the machine (Layer-1) phase (ms). Equals "
                  "solve_time_ms for a single-phase solve (match_operators off).",
    )
    operator_solve_ms = models.PositiveIntegerField(
        default=0,
        help_text="Wall-clock of the named-operator (Layer-2 in-solve) phase (ms); "
                  "0 when match_operators is off and operators come from Dispatch.",
    )
    objective_value_cents = models.BigIntegerField(
        default=0,
        help_text="Raw CP-SAT objective (lateness + makespan + slushy stickiness + "
                  "tie-breakers). NOT money despite the legacy 'cents' name. Kept for "
                  "solve-to-solve comparison; surface weighted_lateness to planners.",
    )
    weighted_lateness = models.BigIntegerField(
        default=0,
        help_text="Priority-weighted lateness only (Σ part late-minutes × the WO's "
                  "priority penalty) — the objective's lateness term, isolated from "
                  "makespan and pin penalties. The 'how late, weighted by priority' "
                  "signal shown in the UI.",
    )
    relative_gap = models.FloatField(
        null=True, blank=True,
        help_text="CP-SAT proven optimality gap: (objective − best_bound) / |objective|. "
                  "0.0 = proven OPTIMAL; a small positive value on a FEASIBLE result means "
                  "the solver proved the schedule is within that fraction of the best "
                  "possible objective before the time limit. Null when nothing was solved.",
    )
    relaxed_pin_count = models.PositiveIntegerField(
        default=0,
        help_text="Frozen/planner-pinned tasks re-planned because they could no longer "
                  "happen where they were (len(frozen_freed)).",
    )
    frozen_kept = models.PositiveIntegerField(
        default=0,
        help_text="Frozen-zone and planner-pinned lot-operations held exactly where the "
                  "live plan had them (start, machine, operator). The fence is hard.")
    frozen_freed = models.JSONField(
        default=list, blank=True,
        help_text="Frozen/pinned operations that went back to normal planning because "
                  "they couldn't happen where they were: [{part, step, reason_code, "
                  "reason, was_pinned}]. A freed planner pin is released (unpinned).")
    stickiness_cost = models.BigIntegerField(
        default=0,
        help_text="The objective's slushy-zone term: what moving slushy work off the "
                  "live plan cost, on the lateness scale. Shown beside weighted_lateness "
                  "so the gap reads as plan quality.")
    infeasible_reason = models.TextField(
        blank=True, default='',
        help_text="Why the solve produced no plan, in the planner's terms (usually "
                  "'more work than the window holds', naming the short resource). "
                  "CP-SAT reports INFEASIBLE with no explanation, and an empty board "
                  "with no reason is the worst result the scheduler can give. Blank "
                  "on any solve that produced a plan.",
    )
    past_horizon = models.JSONField(
        default=list, blank=True,
        help_text="Work orders (ids) with operations that didn't fit inside the horizon: "
                  "the shop was full. Those operations aren't on the board; their units "
                  "are reported in Not scheduled.",
    )
    is_stale = models.BooleanField(default=False, db_index=True)
    # A cache flag, not an edit of the schedule (SecureModel.save).
    _updated_at_ignores = frozenset({'is_stale'})
    is_active = models.BooleanField(default=False, db_index=True)
    is_draft = models.BooleanField(
        default=False, db_index=True,
        help_text="A proposed 'what-if' schedule the planner reviews against the live "
                  "one and then commits or discards. A draft never supersedes the active "
                  "schedule until committed; committing promotes it to is_active.",
    )
    # The live schedule this one replaced when its draft was committed — kept so a
    # commit made by mistake can be taken back one step (Corrections #38).
    superseded = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        help_text="The live schedule this one replaced on commit; restoring brings it back.",
    )
    # When it went live — not when it was solved. A draft solved at 9:00 and committed
    # at 11:00 governed nothing before 11:00, and a solve that found no plan never went
    # live at all (None). Plan-vs-actual judges each op by the plan live at the time.
    activated_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text="When this schedule went live (solved live, committed or restored); "
                  "empty for one that never did.",
    )

    class Meta:
        # Its own managers above: SecureModel's manager names restated (test_manager_scoping).
        base_manager_name = 'unscoped'
        default_manager_name = 'unscoped'
        verbose_name = 'Schedule Result'
        verbose_name_plural = 'Schedule Results'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['is_active', 'is_stale']),
            models.Index(fields=['is_draft']),
        ]
        constraints = [
            # One live schedule per tenant. Two solves finishing together each
            # deactivated the other's predecessor and both went live.
            models.UniqueConstraint(fields=['tenant'], condition=models.Q(is_active=True),
                                    name='one_active_schedule_per_tenant'),
        ]

    def save(self, *args, **kwargs):
        # Auto-fill: one created already live went live now. (Going live later —
        # a solve, a commit, a restore — is stamped by scenario.go_live.)
        if self._state.adding and self.is_active and self.activated_at is None:
            from django.utils import timezone
            self.activated_at = timezone.now()
        super().save(*args, **kwargs)

    def __str__(self):
        from django.utils import timezone
        return f"Schedule {timezone.localtime(self.created_at):%Y-%m-%d %H:%M} ({self.solver_status})"


class FenceZone(models.TextChoices):
    FROZEN = 'frozen', 'Frozen'
    SLUSHY = 'slushy', 'Slushy'
    LIQUID = 'liquid', 'Liquid'


class ScheduledTask(SecureModel):
    """A single solver-assigned operation: one part+step on one machine in a time
    window. The authoritative Layer-1 (machine) schedule (plan #3)."""

    schedule = models.ForeignKey(
        ScheduleResult, on_delete=models.CASCADE, related_name='tasks',
    )
    part = models.ForeignKey(
        'Tracker.Parts', null=True, blank=True, on_delete=models.CASCADE,
        related_name='scheduled_tasks',
    )
    step = models.ForeignKey(
        'Tracker.Steps', on_delete=models.PROTECT, related_name='scheduled_tasks',
    )
    machine = models.ForeignKey(
        'Tracker.Equipments', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='scheduled_tasks',
        help_text="Assigned machine (null if the step needs none).",
    )
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    is_pinned = models.BooleanField(
        default=False, help_text="Planner-pinned: the solver must keep this fixed.",
    )
    fence_zone = models.CharField(
        max_length=6, choices=FenceZone.choices, default=FenceZone.LIQUID,
    )
    # Layer 2 (operator dispatch): filled by `dispatch_operators`, not Layer 1.
    requires_operator = models.BooleanField(
        default=True,
        help_text="Whether this task needs an operator (false for unattended runs).",
    )
    assigned_operator = models.ForeignKey(
        'Tracker.User', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='dispatched_tasks',
        help_text="Layer-2 operator assignment; null on an attended task means "
                  "the dispatcher could not cover it (no qualified operator free).",
    )
    operator_pinned = models.BooleanField(
        default=False,
        help_text="The operator was chosen by hand (reassign): Dispatch keeps it, as it "
                  "keeps a pinned or frozen op's operator.",
    )
    material_shortage = models.BooleanField(
        default=False,
        help_text="A purchased component this operation consumes is short on hand with no "
                  "known incoming receipt date — the op is scheduled but flagged for the "
                  "planner (material-constrained scheduling, buy-side).",
    )
    material_detail = models.CharField(
        max_length=300, blank=True, default="",
        help_text="Human summary of the material situation for this op — short component(s), "
                  "shortfall, and any incoming receipt date. Empty when material is on hand. "
                  "Set post-solve alongside material_shortage.",
    )
    late_cause = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Heuristic reason this task finishes late — the binding constraint "
                  "(material / uncovered operator / machine contention / late release / "
                  "tight lead time). Empty when the task is on time. Set post-solve by "
                  "services.scheduling.late_cause.",
    )
    cure_window_violation = models.BooleanField(
        default=False,
        help_text="This op starts later than a max-time-between-operations limit on its "
                  "incoming edge allows (e.g. a cure/coat/passivation window) — capacity "
                  "couldn't meet the window, so it's scheduled but flagged: the part will "
                  "scrap or need rework unless expedited. Set post-solve (soft constraint).",
    )
    in_progress = models.BooleanField(
        default=False,
        help_text="This operation was physically running at solve time (open "
                  "StepExecution) — the solver pinned it at 'now' with only its remaining "
                  "duration. Distinguishes a running lock from a planner pin on the Gantt.",
    )
    actual_start = models.DateTimeField(
        null=True, blank=True,
        help_text="Real start of this operation, stamped from the part/core's "
                  "StepExecution entry (capture-only; for planned-vs-actual). Null until "
                  "the unit reaches this step.",
    )
    actual_end = models.DateTimeField(
        null=True, blank=True,
        help_text="Real completion, stamped from the StepExecution exit. Null while the "
                  "op is unstarted or still running.",
    )
    # The plan as it stood when the op started, taken from the schedule live at that
    # moment. A re-solve pins a running op at "now" and rewrites its end, so judging the
    # finish against the current plan would hide the slip (plan vs actual, 2026-10-26).
    planned_start_at_start = models.DateTimeField(
        null=True, blank=True,
        help_text="Planned start of this op in the schedule live when it actually started.",
    )
    planned_end_at_start = models.DateTimeField(
        null=True, blank=True,
        help_text="Planned finish of this op in the schedule live when it actually "
                  "started — what its finish is judged against.",
    )

    class Meta:
        verbose_name = 'Scheduled Task'
        verbose_name_plural = 'Scheduled Tasks'
        ordering = ['start_time']
        indexes = [
            models.Index(fields=['schedule', 'start_time']),
            models.Index(fields=['machine', 'start_time']),
            models.Index(fields=['part', 'step']),
            models.Index(fields=['assigned_operator', 'start_time']),
        ]
        constraints = [
            # Every task is for a part. A reman core is a part too — the part-XOR-core
            # check went when cores became parts.
            models.CheckConstraint(
                name='scheduledtask_has_part',
                check=models.Q(part__isnull=False),
            ),
        ]

    def __str__(self):
        from django.utils import timezone
        return f"{self.part} · {self.step} @ {self.machine} [{timezone.localtime(self.start_time):%m-%d %H:%M}]"


class ContinuousMachine(SecureModel):
    """A continuous-feed machine (e.g. bar-fed screw machine, extruder) modeled by
    throughput rather than per-piece cycle, with periodic bar-change interruptions."""

    equipment = models.OneToOneField(
        'Tracker.Equipments', on_delete=models.CASCADE, related_name='continuous_profile',
    )
    parts_per_hour = models.FloatField(
        default=0, validators=[MinValueValidator(0)],
    )
    bar_change_interval_hours = models.FloatField(
        null=True, blank=True, validators=[MinValueValidator(0)],
        help_text="Hours of run between bar changes (null = no bar changes).",
    )
    bar_change_duration_minutes = models.FloatField(
        default=0, validators=[MinValueValidator(0)],
    )

    class Meta:
        verbose_name = 'Continuous Machine'
        verbose_name_plural = 'Continuous Machines'

    def __str__(self):
        return f"{self.equipment} ({self.parts_per_hour}/hr)"


class ScheduleEdit(SecureModel):
    """One planner edit to a schedule, with enough prior state to undo it.

    Direct manipulation used to be self-reversing: a drag moved one bar, and dragging it
    back put it where it was. Rippling ends that — one drag can move a dozen downstream
    operations, and nobody can reconstruct twelve positions by hand. An edit that cannot
    be undone is an edit a planner is right to be afraid of, so the cascade and its undo
    arrive together.

    Deliberately a small event table rather than fields on `ScheduledTask`: the thing
    being recorded is the EDIT (one action, N tasks), and per-task "previous_start"
    columns could not express that grouping — undoing would restore one bar and leave
    the other eleven where the cascade put them.

    `payload` is `[{task, start_time, end_time, is_pinned}]` as it was BEFORE the edit.
    JSON rather than a child table because it is an opaque restore blob: nothing queries
    inside it, and `ScheduledTask` rows are replaced wholesale by each solve, so a real
    FK would either block solves or cascade the history away.
    """

    schedule = models.ForeignKey(
        ScheduleResult, on_delete=models.CASCADE, related_name='edits')
    kind = models.CharField(
        max_length=32,
        help_text="What the planner did — move, batch-move, reassign. Shown in the "
                  "undo affordance so it reads as 'Undo move' rather than 'Undo'.")
    payload = models.JSONField(default=list)
    created_by = models.ForeignKey(
        'Tracker.User', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='schedule_edits')
    undone_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Set when this edit is reversed. An undone edit stays on the record "
                  "rather than being deleted — what someone tried is part of the "
                  "history — and cannot be undone a second time.")

    class Meta:
        verbose_name = 'Schedule Edit'
        verbose_name_plural = 'Schedule Edits'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['tenant', 'schedule', '-created_at'])]

    def __str__(self):
        return f"{self.kind} on {self.schedule_id} ({len(self.payload or [])} tasks)"
