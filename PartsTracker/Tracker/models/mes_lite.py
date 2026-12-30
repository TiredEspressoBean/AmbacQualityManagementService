"""
MES Lite Models - Core Manufacturing

Contains the Lite tier (49 features) manufacturing models:
- Enums: PartsStatus, OrdersStatus, WorkOrderStatus, ProcessStatus
- Manufacturing: PartTypes, Processes, Steps, ProcessStep, StepEdge, EdgeType
- Orders: Orders, WorkOrder, Parts
- Workflow: StepExecution

Models moved to mes_standard.py (Standard tier):
- Equipment: EquipmentType, Equipments
- Sampling: SamplingRuleSet, SamplingRule, SamplingRuleType, SamplingTriggerState,
            SamplingTriggerManager, SamplingAuditLog, SamplingAnalytics
- MeasurementDefinition

Note: Documents, ThreeDModel, and HeatMapAnnotations are in qms.py/dms.py
"""

import random
import uuid

from django.contrib.contenttypes.fields import GenericRelation
from django.db import models

# __str__ is what history and pickers print: labels, not codes.
from Tracker.utils.str_display import label as _label
from django.utils import timezone

from PartsTrackerApp import settings
from Tracker.services.mes.sampling_applier import SamplingFallbackApplier

from .core import (
    FULFILMENT_MODE_CHOICES, SecureModel, User, Companies, ClassificationLevel,
    ExternalAPIOrderIdentifier, SecureManager, SecureQuerySet, UnscopedSecureManager,
)
from .qms import VoidableModel

# Import Standard tier models for backward compatibility within this module
# These are re-exported from __init__.py for external consumers
from .mes_standard import (
    PURCHASE_UNIT_CHOICES,
    SamplingRuleSet,
    SamplingRule,
    SamplingRuleType,
    SamplingTriggerState,
    SamplingTriggerManager,
    SamplingAuditLog,
    SamplingAnalytics,
)


# ===== ENUMS =====

class PartSplitReason(models.TextChoices):
    """Why a Part was split off from its WorkOrder's cohort and now
    advances independently.

    See `Documents/MES_BEHAVIOR_FLOWS.md` for the lot-cohesion advancement
    model. Splits are the only manual lever for moving parts out of step
    with their siblings; reason + permission + audit row enforced at the
    service layer.

    EXPEDITE / CUSTOMER_PULL are deliberately NOT split reasons — those
    cases reshuffle WO priority (whole lot moves together, faster) rather
    than fragmenting a cohort, since splits create downstream packing /
    shipping pain when the expedited part has to rejoin its siblings at
    finished goods. Use `WorkOrder.workorder_priority` instead.
    """

    QUARANTINE = 'quarantine', 'Quarantine'
    REWORK = 'rework', 'Rework'
    SCRAP = 'scrap', 'Scrap'


class PartsStatus(models.TextChoices):
    """Status values for Parts as they move through manufacturing process"""
    # Before production starts
    PENDING = "PENDING", "Pending"  # Created, not yet started

    # Core flow
    IN_PROGRESS = "IN_PROGRESS", "In Progress"  # Actively being worked on
    AT_OUTSIDE_PROCESS = "AT_OUTSIDE_PROCESS", "At Outside Process"  # Sent out to a subcontract vendor (heat treat, plating, …); left the building
    AWAITING_QA = "AWAITING_QA", "Awaiting QA"  # Step done, waiting for inspection
    READY_FOR_NEXT_STEP = "READY_FOR_NEXT_STEP", "Ready for next step"
    COMPLETED = "COMPLETED", "Completed"  # Fully passed all steps

    # Exceptions
    QUARANTINED = "QUARANTINED", "Quarantined"  # Temporarily flagged for QA review
    REWORK_NEEDED = "REWORK_NEEDED", "Rework Needed"  # Needs rework from QA or operator
    REWORK_IN_PROGRESS = "REWORK_IN_PROGRESS", "Rework In Progress"

    # Waiting — not being worked, not failed, not finished. A unit parked on a decision
    # someone else owns: a customer's authorisation, a release call after teardown.
    # Deliberately NOT terminal (a terminal status would let the work-order cascade
    # close the order around a unit still waiting) and NOT schedulable.
    ON_HOLD = "ON_HOLD", "On Hold"

    # Terminal statuses
    SCRAPPED = "SCRAPPED", "Scrapped"  # Rejected permanently
    CANCELLED = "CANCELLED", "Cancelled"  # Removed before production finished
    SHIPPED = "SHIPPED", "Shipped"  # Shipped to customer
    IN_STOCK = "IN_STOCK", "In Stock"  # Completed, in inventory
    AWAITING_PICKUP = "AWAITING_PICKUP", "Awaiting Pickup"  # Ready for customer pickup
    CORE_BANKED = "CORE_BANKED", "Core Banked"  # Reman: stored as core
    RMA_CLOSED = "RMA_CLOSED", "RMA Closed"  # Return completed
    # Reman: the unit was taken apart and its components became parts of their own.
    # Terminal, but NOT output — it was not built, and must not count as produced.
    DISMANTLED = "DISMANTLED", "Dismantled"
    # A stock part fitted into another unit (an AssemblyUsage holds it): consumed into
    # that unit, its genealogy on the as-built record. Terminal while fitted — not stock,
    # not output, not schedulable; removing it from the unit puts it back IN_STOCK
    # (services/mes/assembly_usage; user ruling 2026-12-15).
    INSTALLED = "INSTALLED", "Installed"


# Statuses at which a unit counts as DONE on an order's progress. A harvested core
# (DISMANTLED) is done: a teardown order's job is to get its units taken apart, and
# counting one as unfinished left a teardown-only order short of 100% for ever. It is
# not OUTPUT — "units produced" metrics must not count it (CORE_AS_PART_DESIGN.md §8).
# SHIPPED / IN_STOCK / AWAITING_PICKUP / CORE_BANKED: a route can end there
# (Steps.terminal_status); short-close counts a banked unit as delivered (2026-12-09).
from Tracker.models import part_status_meaning as status_meaning  # noqa: E402
from Tracker.models import order_status_meaning  # noqa: E402
from Tracker.services.core.clock import plant_year  # noqa: E402

PROGRESS_DONE_STATUSES = tuple(sorted(status_meaning.PROGRESS_DONE))


# ===== MODELS =====

class PartTypes(SecureModel):
    """
    Represents a type/category of part that can be associated with processes and orders.

    Each new change to a PartType results in version increment and a new database entry.
    Useful for maintaining a historical record of part definitions over time.
    """

    _is_versioned = True  # ISO 9001 4.4, MIL-STD-31000 — part master

    documents = GenericRelation('Tracker.Documents')
    """Optional Document related to this type of part"""

    name = models.CharField(max_length=50)
    """Name of the part type, e.g., 'Fuel Injector'."""

    ID_prefix = models.CharField(max_length=50, null=True, blank=True)
    """Optional prefix for autogenerated part IDs, e.g., 'FJ-'."""

    ERP_id = models.CharField(max_length=50, null=True, blank=True)

    requires_supplier_qualification = models.BooleanField(
        default=False,
        help_text="Require an approved SupplierQualification covering the supplier "
                  "before a received lot of this part type can be accepted into stock."
    )
    """When True, receiving soft-holds lots from suppliers without an active qualification."""

    requires_part_approval = models.BooleanField(
        default=False,
        help_text="Require an active PartApproval (PPAP/FAI) covering the "
                  "(part type, supplier) before a received lot of this part type "
                  "can be accepted into stock."
    )
    """When True, receiving soft-holds lots whose (part type, supplier) has no active part approval."""

    # =========================================================================
    # Sourcing (make / buy) — a part can be produced in-house, purchased, or both.
    # Make/buy is a *sourcing attribute* of the one part, not a separate identity:
    # a part may be dual-sourced (made normally, bought when slammed), so both flags
    # can be True. Raw materials / consumables that are never parts live on `Material`.
    # =========================================================================
    can_make = models.BooleanField(
        default=True,
        help_text="This part can be produced in-house (has a production process; "
                  "shortages spawn child work orders)."
    )
    """Whether this part is made in-house."""

    can_recover = models.BooleanField(
        default=False,
        help_text="Whether a used one of these can be recovered from a torn-down core "
                  "and put back into service. The MRO classification — rotable and "
                  "repairable items can; expendables (seals, gaskets, lockwire, most "
                  "springs) are fitted once and discarded.",
    )
    """Completes the sourcing triad with `can_make` / `can_buy`: where an item can come
    from. Recoverability is a property of the ITEM, not of a BOM line's use of it — a
    seal kit is expendable in every BOM, for everyone, and asking per-line invites the
    same part being flagged reusable in one place and not another.

    Default False because the error is asymmetric: treating an expendable as recoverable
    makes a planner expect supply that will never arrive, while the reverse just buys a
    part that could have been harvested."""

    can_buy = models.BooleanField(
        default=False,
        help_text="This part can be purchased from a supplier. May be True alongside "
                  "can_make for dual-sourced parts."
    )
    """Whether this part can be bought (purchasing attributes below apply when set)."""

    purchase_lead_time_days = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Days to source this part from a supplier when bought — drives the "
                  "order-by date in the sourcing report (order-by = need-by − lead time)."
    )
    """Purchase lead time, used when the part is bought."""

    preferred_supplier = models.ForeignKey(
        'Tracker.Companies', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='supplied_part_types',
        help_text="Default supplier when this part is purchased.",
    )
    """Preferred supplier for the buy path."""

    safety_stock = models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True,
        help_text="Buffer held back from planning, as on Material: coverage nets against "
                  "on-hand MINUS this, so the sourcing report warns while there is still "
                  "stock to react with. Does not block issuing.")
    """Planning buffer for the buy path (a quantity; blank = none)."""

    abc_class = models.CharField(
        max_length=1, choices=[('A', 'A'), ('B', 'B'), ('C', 'C')], default='C',
        help_text="Cycle-count class (ABC): how often it's counted — A most often, C least "
                  "(intervals are a tenant setting). Everything starts as C; promote the "
                  "items that matter most.")

    # Receiving controls — the same four on Material (see PURCHASE_UNIT_CHOICES there).
    purchase_unit = models.CharField(
        max_length=10, choices=PURCHASE_UNIT_CHOICES, default="STOCK",
        help_text="How this part is bought and counted at receiving.")
    units_per_purchase_unit = models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True,
        help_text="Stock units in one purchase unit — pieces per box, or pieces per pound. "
                  "Unused when the purchase unit is the stock unit.")
    requires_coc = models.BooleanField(
        default=False,
        help_text="Hold each received lot until its certificate of conformance is uploaded.")
    requires_heat_number = models.BooleanField(
        default=False,
        help_text="Hold each received lot until its heat / melt number is entered.")

    # =========================================================================
    # ITAR / Export Control Fields (inherited by Parts of this type)
    # =========================================================================
    itar_controlled = models.BooleanField(
        default=False,
        help_text="Part type is ITAR-controlled defense article (22 CFR 121 USML)"
    )
    """Default ITAR status for all parts of this type."""

    eccn = models.CharField(
        max_length=20,
        blank=True,
        help_text="Default ECCN for parts of this type (e.g., EAR99, 9A004)"
    )
    """Default Export Control Classification Number inherited by parts."""

    usml_category = models.CharField(
        max_length=10,
        blank=True,
        help_text="USML Category if ITAR-controlled (e.g., IV, XI, XIX)"
    )
    """
    US Munitions List category for ITAR items:
    - IV: Launch vehicles, guided missiles, ballistic missiles
    - XI: Military electronics
    - XIX: Gas turbine engines and associated equipment
    """

    # =========================================================================
    # Reman DWI — canonical disassembly Process preference (Q1 shape D)
    # =========================================================================
    default_disassembly_process = models.ForeignKey(
        'Processes',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='default_for_disassembly',
        help_text=(
            "Canonical preference for the teardown picker. When set, the "
            "operator's bulk-teardown dialog preselects this Process. Optional: "
            "when null, the picker has no preselection and (for automation paths) "
            "WO creation refuses to resolve a default."
        ),
    )
    """Per-PartType canonical disassembly Process preference (Reman DWI Q1)."""

    class Meta:
        verbose_name_plural = 'Part Types'
        verbose_name = 'Part Type'
        permissions = [
            # A buyer keeps the buy-side planning figures current — preferred supplier,
            # its lead time, the safety stock — without authoring the part itself.
            ('change_parttype_sourcing',
             "Can change a part type's sourcing (preferred supplier, lead time, safety stock)"),
        ]

    def __str__(self):
        """
        Returns a human-readable representation of the part type.
        """
        return self.name


class ProcessStatus(models.TextChoices):
    """Approval status for a Process."""
    DRAFT = 'DRAFT', 'Draft'           # Editable, not available for production
    PENDING_APPROVAL = 'PENDING_APPROVAL', 'Pending Approval'  # Submitted, awaiting approval
    APPROVED = 'APPROVED', 'Approved'  # Locked, available for work orders
    DEPRECATED = 'DEPRECATED', 'Deprecated'  # Still works, but hidden from new orders


class Processes(SecureModel):
    """
    Defines a manufacturing process applied to a given part type.

    Each process consists of multiple sequential steps and may have remanufacturing logic.
    The model is versioned to preserve historical configurations via SecureModel.

    Processes have a status workflow: DRAFT → APPROVED → DEPRECATED
    - DRAFT: Editable, not available for work orders
    - APPROVED: Locked, available for work orders
    - DEPRECATED: Still usable by existing work orders, hidden from new ones
    """

    _is_versioned = True  # ISO 9001 4.4, MIL-STD-31000

    # Which versions of a line are in force, for SecureModel.get_version_history: an
    # approved (or deprecated) routing — never an open draft, which carries
    # is_current_version beside the baseline so sibling changes can fork.
    IN_FORCE_STATUSES = ('APPROVED', 'DEPRECATED')
    VERSION_IN_FORCE = models.Q(status__in=IN_FORCE_STATUSES)

    documents = GenericRelation('Tracker.Documents')
    """Optional Document related to this type of process"""

    name = models.CharField(max_length=50)
    """Name of the process, e.g., 'Assembly Line A'."""

    is_remanufactured = models.BooleanField(default=False)
    """Indicates whether this process is for remanufacturing existing parts."""

    is_disassembly = models.BooleanField(
        default=False,
        help_text=(
            "When True, this Process is eligible to be selected as a teardown "
            "process for Cores of its `part_type`. A single core_type may have "
            "multiple eligible disassembly Processes (quick teardown, full "
            "overhaul, failure-analysis); the operator picks at WO creation."
        ),
    )
    """Eligibility flag for the teardown Process picker (Reman DWI R3)."""

    part_type = models.ForeignKey(PartTypes, on_delete=models.CASCADE, related_name='processes')
    """ForeignKey to the PartType this process is associated with."""

    # ===== APPROVAL WORKFLOW (Phase 2 Workflow Engine) =====

    status = models.CharField(
        max_length=20,
        choices=ProcessStatus.choices,
        default=ProcessStatus.DRAFT,
        help_text="Controls editability and availability for work orders"
    )
    """Approval status - DRAFT processes are editable, APPROVED are locked."""

    CATEGORY_CHOICES = [
        ('MANUFACTURING', 'Manufacturing'),
        ('QUALITY', 'Quality'),
        ('MAINTENANCE', 'Maintenance'),
        ('NPI', 'New Product Introduction'),
        ('DOCUMENT', 'Document Control'),
    ]
    category = models.CharField(
        max_length=20,
        choices=CATEGORY_CHOICES,
        default='MANUFACTURING',
        help_text="Process category for workflow engine routing"
    )
    """Category classification for routing and reporting."""

    default_scrap_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=0,
        help_text="Default expected scrap fraction (0–1) applied to steps of this process "
                  "that don't set their own `Steps.scrap_rate`. Used to gross up the started "
                  "quantity so a work order still finishes the requested number of good "
                  "parts (release-11-to-ship-10).",
    )
    """Process-wide default expected scrap fraction; per-step `scrap_rate` overrides it."""

    # Note: Lineage tracking uses SecureModel's `previous_version` field instead of a separate field.
    # This provides: version number, previous_version FK, is_current_version flag.

    change_description = models.TextField(
        null=True,
        blank=True,
        help_text="Description of changes from previous version (for approval review)"
    )
    """What changed in this version - shown to approvers for context."""

    approved_at = models.DateTimeField(null=True, blank=True)
    """When this process was approved for production use."""

    approved_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='approved_processes'
    )
    """User who approved this process."""

    # A temporary change (deviation): approved for NAMED work orders only, so it is
    # never the current version - the baseline stays current and new work keeps using
    # it. Past `temporary_until` its work orders can't proceed until a PCR extends it
    # (services/change_control/temporary.py) or they are moved back to the baseline.
    is_temporary = models.BooleanField(
        default=False,
        help_text="Approved for named work orders only; never the current version.")
    temporary_until = models.DateField(
        null=True, blank=True,
        help_text="Last day a temporary version may be worked. Extended only by an approved PCR.")
    # The temporary PCR this version carries. One deviation can be in force on several
    # versions of the same chain — the one it was drafted on, and each older approved
    # version its work orders still run — so the link runs from each version to the
    # PCR, not the other way round (services/change_control/temporary.py).
    temporary_change = models.ForeignKey(
        'Tracker.ProcessChangeRequest', on_delete=models.PROTECT, null=True, blank=True,
        related_name='temporary_versions',
        help_text="On a temporary version: the PCR that put it in force.")

    class Meta:
        verbose_name_plural = 'Processes'
        verbose_name = 'Process'

    def __str__(self):
        """
        Returns a readable string showing the name, part type, and remanufacture flag.
        """
        return f"{self.name} {self.part_type}{' Reman' if self.is_remanufactured else ''}"

    # ===== APPROVAL & VERSIONING METHODS =====

    @property
    def is_editable(self):
        """Only DRAFT processes can be edited (not PENDING_APPROVAL, APPROVED, or DEPRECATED)."""
        return self.status == ProcessStatus.DRAFT

    def approve(self, user=None):
        """Thin delegate — see `services.mes.processes.approve_process`."""
        from Tracker.services.mes.processes import approve_process
        return approve_process(self, user)

    def submit_for_approval(self, user):
        """Thin delegate — see `services.mes.processes.submit_process_for_approval`."""
        from Tracker.services.mes.processes import submit_process_for_approval
        return submit_process_for_approval(self, user)

    def reject_approval(self):
        """Thin delegate — see `services.mes.processes.reject_process_approval`."""
        from Tracker.services.mes.processes import reject_process_approval
        return reject_process_approval(self)

    def deprecate(self):
        """Thin delegate — see `services.mes.processes.deprecate_process`."""
        from Tracker.services.mes.processes import deprecate_process
        return deprecate_process(self)

    def create_new_version(self, *, user=None, change_description=None, **field_updates):
        """Thin wrapper — delegates to `services.mes.processes.create_new_process_version`.

        Status gating, children copy (ProcessStep, StepEdge, Documents),
        lifecycle reset, and compliance-required change_description
        enforcement live in the service.
        """
        from Tracker.services.mes.processes import create_new_process_version
        return create_new_process_version(
            self,
            user=user,
            change_description=change_description,
            **field_updates,
        )

    def duplicate(self, user=None, name_suffix=" (Copy)"):
        """Thin delegate — see `services.mes.processes.duplicate_process`."""
        from Tracker.services.mes.processes import duplicate_process
        return duplicate_process(self, user=user, name_suffix=name_suffix)

    def get_steps_ordered(self):
        """Get steps in order for this process via ProcessStep junction."""
        return Steps.objects.filter(
            process_memberships__process=self
        ).order_by('process_memberships__order')

    def get_entry_process_step(self):
        """Where a unit enters this route: its authored entry point, else its first step
        by order. This is the one rule every caller (make-up units, a new work order's
        units, a teardown, the reman route, the labour estimate) must use, rather than
        each re-deriving its own notion of entry step."""
        rows = self.process_steps.select_related('step')
        return (rows.filter(is_entry_point=True).order_by('order').first()
                or rows.order_by('order').first())

    def get_entry_step(self):
        """The step a unit enters this route at (`get_entry_process_step`), or None."""
        ps = self.get_entry_process_step()
        return ps.step if ps else None

    def get_step_edges_from(self, step):
        """Get all outgoing edges from a step in this process."""
        return self.step_edges.filter(from_step=step)

    def get_next_step(self, current_step, edge_type='DEFAULT'):
        """Get the next step for a given edge type (never a Repair node: those are
        reached only by repair routing)."""
        edge = self.step_edges.filter(
            from_step=current_step,
            edge_type=edge_type,
            to_step__repair_code__isnull=True,
        ).first()
        return edge.to_step if edge else None

    @classmethod
    def get_available(cls, part_type=None):
        """Processes new work may run: approved and in force, never a temporary change's
        version. "In force" is not archived, NOT `is_current_version` — opening a draft
        revision clears that on the approved row that is still the routing in force."""
        qs = cls.objects.filter(status=ProcessStatus.APPROVED, archived=False, is_temporary=False)
        if part_type:
            qs = qs.filter(part_type=part_type)
        return qs.order_by('name')


# Named so ENUM_NAME_OVERRIDES can pin the long-exported "TypeEnum" schema name
# to this choice set (bare "type" fields collide across serializers).
MEASUREMENT_TYPE_CHOICES = [("NUMERIC", "Numeric"), ("PASS_FAIL", "Pass/Fail")]


class MeasurementDefinition(SecureModel):
    """
    Defines a measurement specification for a step, with tolerances.

    Used for quality inspection and SPC (Statistical Process Control).
    """

    _is_versioned = True  # ISO 9001 4.4, MIL-STD-31000 — measurement spec

    step = models.ForeignKey(
        "Steps",
        on_delete=models.CASCADE,
        related_name="measurement_definitions"
    )
    label = models.CharField(max_length=100)  # e.g. "Outer Diameter"
    type = models.CharField(
        max_length=20,
        choices=MEASUREMENT_TYPE_CHOICES,
    )
    unit = models.CharField(max_length=50, blank=True)  # e.g. "mm", "psi"
    nominal = models.DecimalField(null=True, blank=True, decimal_places=6, max_digits=16)
    upper_tol = models.DecimalField(null=True, blank=True, decimal_places=6, max_digits=16)
    lower_tol = models.DecimalField(null=True, blank=True, decimal_places=6, max_digits=16)
    required = models.BooleanField(default=True)

    # SPC opt-in (tenant configurable per measurement)
    spc_enabled = models.BooleanField(
        default=False,
        help_text="Enable SPC monitoring for this measurement. "
                  "When enabled, values are checked against active SPCBaseline control limits."
    )

    # Balloon number on the drawing (AS9102 / Control Plan reference).
    # Nullable: not every measurement maps to a ballooned characteristic.
    characteristic_number = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        help_text="Balloon number on the drawing (AS9102 / Control Plan reference).",
    )

    # Preferred + fallback gauge/instrument for taking this measurement.
    # Both nullable: visual checks (e.g. looking for burrs with a flashlight)
    # use no equipment at all.
    default_equipment = models.ForeignKey(
        "Equipments",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="default_for_measurements",
        help_text="Preferred gauge/instrument for this measurement (operator default).",
    )
    backup_equipment = models.ForeignKey(
        "Equipments",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="backup_for_measurements",
        help_text="Fallback gauge/instrument when the default is unavailable.",
    )

    @property
    def limits(self):
        """(lower, upper) spec limits — nominal ∓ its tolerance — each None when that
        tolerance isn't set: a one-sided tolerance has one limit, never a made-up 0."""
        if self.nominal is None:
            return None, None
        lower = self.nominal - self.lower_tol if self.lower_tol is not None else None
        upper = self.nominal + self.upper_tol if self.upper_tol is not None else None
        return lower, upper


class StepMeasurementRequirement(models.Model):
    """
    Through model linking Steps to MeasurementDefinition with Control Plan metadata.

    Allows per-step configuration of measurements including sequence, mandatory status,
    and tolerance overrides for Control Plan compliance.
    """
    step = models.ForeignKey('Steps', on_delete=models.CASCADE)
    measurement = models.ForeignKey(MeasurementDefinition, on_delete=models.CASCADE)

    # Control Plan fields
    is_mandatory = models.BooleanField(default=True, help_text="Must be recorded to advance step")
    sequence = models.PositiveIntegerField(default=0, help_text="Display/collection order")

    # Per-step tolerance overrides (null = use MeasurementDefinition defaults)
    tolerance_upper_override = models.FloatField(null=True, blank=True)
    tolerance_lower_override = models.FloatField(null=True, blank=True)

    # DWI: when set, the requirement applies at substep granularity rather
    # than at Op level. Null = Op-level requirement (matches today's behavior).
    substep = models.ForeignKey(
        'Tracker.Substep',
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='measurement_requirements',
        help_text="If set, the requirement applies at substep granularity rather than Op-level.",
    )

    class Meta:
        ordering = ['sequence']
        unique_together = ['step', 'measurement']

    def __str__(self):
        return f"{self.step.name} - {self.measurement.label}"


# Sentinel: distinguishes "no supplier filter" (default, supplier-agnostic) from an
# explicit supplier=None ("all suppliers" ruleset) in get_resolved_sampling_rules.
_SAMPLING_SUPPLIER_UNSET = object()


class Steps(SecureModel):
    """
    Represents a step definition (node) in a manufacturing workflow.

    Steps are independent entities that can be shared across multiple process versions.
    The relationship between steps and processes is managed via ProcessStep (junction)
    and StepEdge (routing) tables, enabling:
    - Lightweight process versioning (copy edges, not nodes)
    - Step reuse across process versions
    - Clean separation of step behavior from process structure

    Note: Order and routing are now defined at the process level via ProcessStep and StepEdge.
    """

    _is_versioned = True  # ISO 9001 4.4, MIL-STD-31000

    # Which versions of a step line are in force, for SecureModel.get_version_history
    # (user ruling 2026-12-10): one used by an in-force process version, or one that
    # isn't a fork of an open draft (used by no draft process) — otherwise an open
    # draft's step fork would show up as the step's history.
    VERSION_IN_FORCE = (
        models.Q(process_memberships__process__status__in=Processes.IN_FORCE_STATUSES)
        | ~models.Q(process_memberships__process__status='DRAFT'))

    # Identity line — every row in the same `previous_version` chain
    # shares this UUID. Lets us find "the current version of this
    # logical step" via a single indexed lookup
    # (`Steps.objects.filter(identity_id=x, is_current_version=True)`)
    # instead of walking the chain. Copied unchanged by
    # `create_new_step_version`; auto-generated for new roots.
    identity_id = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        db_index=True,
    )

    name = models.CharField(max_length=50)
    """Name of the step, e.g., 'Inspection', 'Assembly'."""

    operation_number = models.CharField(
        max_length=20,
        blank=True,
        default="",
        help_text="Human-facing operation number for travelers/routing (e.g. '10', "
                  "'20', 'OP-30'). Free-form; blank falls back to the routing position.",
    )
    """Shop-floor operation number shown on the traveler. Optional label distinct
    from the process routing position (ProcessStep.order)."""

    pass_threshold = models.FloatField(default=1.0)
    """Cohort-readiness fraction for batch steps: the fraction of the lot that must
    be READY_FOR_NEXT_STEP before the batch advances (used with
    `requires_batch_completion`; enforced by `can_advance_step`). 1.0 = whole lot.
    NOT an inspection pass/fail or AQL acceptance threshold (the name is legacy)."""

    documents = GenericRelation('Tracker.Documents')
    """Optional documents related to this step."""

    expected_duration = models.DurationField(null=True, blank=True)
    """The estimated time this step is expected to take."""

    max_continuous_minutes = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Scheduling constraint: maximum continuous minutes for this step "
                  "(e.g. max machine run before a required pause, or max hold before "
                  "the next op must start — cure/dry/transport). Null = unconstrained.",
    )
    """Scheduling: max continuous minutes (min-gap constraint); null = unconstrained."""

    description = models.TextField(null=True, blank=True)
    """Optional human-readable explanation of what this step entails."""

    sequencing_mode = models.CharField(
        max_length=20,
        default='sequential',
        help_text=(
            "How this Op's substeps are ordered for the operator. "
            "'sequential' = substep N requires N-1 complete; "
            "'free_order' = any order. Choices defined in Tracker.models.dwi.SequencingMode."
        ),
    )
    """Substep sequencing mode for DWI (Digital Work Instructions). Values
    come from `Tracker.models.dwi.SequencingMode` ('sequential' or 'free_order').
    Default 'sequential' is a no-op for Steps with no substeps."""

    part_type = models.ForeignKey(PartTypes, related_name='steps', on_delete=models.PROTECT,
                                  null=True, blank=True)
    """Reference to the `PartTypes` this step applies to. Used for filtering and scoping.
    Set on every step but one kind: a Receiving Inspection Plan for a raw material, which
    is keyed to `material` instead (see the CheckConstraint in Meta)."""

    material = models.ForeignKey(
        'Tracker.Material', related_name='receiving_plans', on_delete=models.PROTECT,
        null=True, blank=True,
        help_text="For a Receiving Inspection Plan of a raw material (bulk stock): the "
                  "material it inspects. Only a RECEIVING step may carry one.")
    """The raw material a standalone RECEIVING step (RIP) inspects, when not a part type."""

    # Pooled reusable tooling the step needs (shim kits, identical collet chucks, an NC
    # program): its own link, on the step, so it versions with the process and goes
    # through change control (user ruling 2026-11-16, 10b). Numbered items stay machine
    # affinities; consumed material stays BOM lines. The Fixture is capacity only.
    required_tooling = models.ManyToManyField(
        'Tracker.Fixture', related_name='required_by_steps', blank=True,
        help_text="Tooling this step needs: each running op ties up one of it.")

    work_center = models.ForeignKey(
        'Tracker.WorkCenter',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='steps',
        help_text=(
            "The work-center where this step runs. Primary routing signal for "
            "which surface (operator queue / QA inbox / receiving) the step "
            "belongs on. Nullable during migration; unmapped steps surface in "
            "a 'no-work-center' bucket. See Documents/WORK_CENTER_DESIGN.md."
        ),
    )

    # ===== GATES =====
    # Which gates apply to the step are its `requirements` rows (StepRequirement, user
    # decisions 2026-11-11) — the one source of truth. The read-only properties below
    # answer the questions the step's old flags answered, from those rows.

    QA_SIGNOFF_ASSURANCE = [
        ('NONE', 'Check off - recorded under their login'),
        ('PASSWORD', 'Signature + password - they re-enter their own password'),
    ]

    def _gate(self, gate):
        from Tracker.services.mes.step_gates import gate_row
        return gate_row(self, gate)

    @property
    def block_on_quarantine(self) -> bool:
        """A quarantined part can't move on from this step (the quarantine-hold gate)."""
        return self._gate('quarantine_hold') is not None

    @property
    def requires_qa_signoff(self) -> bool:
        """QA signs the step off before parts move on (the QA sign-off gate)."""
        return self._gate('qa_signoff') is not None

    @property
    def qa_signoff_assurance(self) -> str:
        """How the inspector's identity is proven at the sign-off — a quality-system
        policy decision the process author makes. NONE when there's no sign-off."""
        row = self._gate('qa_signoff')
        return (row.qa_assurance or 'NONE') if row else 'NONE'

    @property
    def first_piece_assurance(self) -> str:
        """How the first-piece buy-off is signed: the first-piece gate's own setting,
        raised to the QA sign-off's when that asks for more (the buy-off is the step's
        QA release either way)."""
        row = self._gate('first_piece')
        own = (row.qa_assurance or 'NONE') if row else 'NONE'
        return 'PASSWORD' if 'PASSWORD' in (own, self.qa_signoff_assurance) else 'NONE'

    @property
    def requires_first_piece_inspection(self) -> bool:
        """A first piece is bought off before the rest move on (the first-piece gate)."""
        return self._gate('first_piece') is not None

    @property
    def fpi_scope(self) -> str:
        """What one first piece releases (services/qms/fpi_scope.py)."""
        row = self._gate('first_piece')
        return (row.fpi_scope or 'PER_WORKORDER') if row else 'PER_WORKORDER'

    @property
    def block_on_measurement_failure(self) -> bool:
        """An out-of-spec reading holds the part (the readings-in-spec gate)."""
        return self._gate('measurement_out_of_spec') is not None

    @property
    def revisit_assignment(self) -> str:
        """Who may work a repeat visit: ANY when the step has no repeat-visit gate."""
        row = self._gate('revisit_rule')
        return (row.revisit_assignment or 'ANY') if row else 'ANY'

    @property
    def revisit_role(self):
        row = self._gate('revisit_rule')
        return row.revisit_role if row and row.revisit_assignment == 'ROLE' else None

    @property
    def revisit_role_id(self):
        row = self._gate('revisit_rule')
        return row.revisit_role_id if row and row.revisit_assignment == 'ROLE' else None

    def has_gate(self, gate: str) -> bool:
        return self._gate(gate) is not None

    @property
    def gate_rows(self) -> list:
        """The step's live gate rows, in order."""
        return sorted((r for r in self.requirements.all() if not r.archived), key=lambda r: r.order)

    # ===== QA & SAMPLING =====

    notification_users = models.ManyToManyField(User, related_name='notification_users', blank=True)
    """Users to notify when parts reach this step."""

    required_measurements = models.ManyToManyField(
        MeasurementDefinition, through='StepMeasurementRequirement', blank=True,
        related_name="required_on_steps",
        help_text="Measurements that must be collected during this step"
    )

    sampling_required = models.BooleanField(default=False)
    """Whether this step requires sampling for quality control."""

    min_sampling_rate = models.FloatField(
        default=0.0,
        help_text="Minimum % of parts that must be sampled at this step"
    )

    # ===== FIRST PIECE INSPECTION =====

    PART_ADVANCEMENT_MODE_CHOICES = [
        ('COHORT', 'Cohort — all-or-none (all parts must clear before any advance)'),
        ('PER_PART', 'Per-part — each part advances independently on its own gate'),
    ]
    part_advancement_mode = models.CharField(
        max_length=16,
        choices=PART_ADVANCEMENT_MODE_CHOICES,
        default='COHORT',
        help_text=(
            "Non-batch steps only. Batch steps are always per-load. "
            "COHORT: classic lot cohesion — the whole (WO, step) cohort waits "
            "until every part clears. Use for shared-context steps where the "
            "batch legitimately moves together. "
            "PER_PART: each part advances on its own gate — a failed part "
            "doesn't hold up passing parts. Use for individually-inspected "
            "QA-decision steps (Nozzle Inspection, Flow Testing, Final Test)."
        ),
    )
    """Non-batch advancement mode. Batch steps (with BATCH-scope substeps) are
    always per-load; this field is ignored for them. For non-batch steps this
    picks between all-or-none cohesion (the historical default) and per-part
    advancement (which better matches per-part QA-decision gates)."""

    labor_model = models.CharField(
        max_length=10, null=True, blank=True,
        choices=[('off', 'Off (no crew constraint)'), ('pool', 'Pool (cap at qualified crew)'),
                 ('named', 'Named (assign a specific operator)')],
        help_text="How the scheduler constrains this step's operators. Null inherits the "
                  "tenant's OptimizationConfig.default_labor_model. POOL caps concurrent "
                  "attended work at the qualified crew; OFF drops the constraint; NAMED "
                  "assigns a specific operator in the solve — reserve NAMED for specialist "
                  "bottlenecks (e.g. a step only one certified operator can run).",
    )
    """Per-step dual-resource labor model; null = inherit the tenant default."""

    scrap_rate = models.DecimalField(
        max_digits=5, decimal_places=4, null=True, blank=True,
        help_text="Expected fraction of parts scrapped AT this step (0–1). Null inherits "
                  "the process default. Today this is an authored estimate; the resolution "
                  "chain (`services.mes.yield_planning`) is built so a statistically-observed "
                  "rate from StepExecution history can later take precedence when there's "
                  "enough data to be confident.",
    )
    """Per-step expected scrap fraction; null = inherit the process default."""

    # What one first piece releases — see services/qms/fpi_scope.py. Per Operator was
    # removed 2026-10-28: it never keyed a record, so it behaved as Per Work Order.
    # The scope is the first-piece gate row's (StepRequirement.fpi_scope).
    FPI_SCOPE_CHOICES = [
        ('PER_WORKORDER', 'Per Work Order'),
        ('PER_SHIFT', 'Per Shift'),
        ('PER_EQUIPMENT', 'Per Equipment'),
    ]

    # ===== WORKFLOW CONTROL =====

    # Kept outside the gate rows by decision (2026-11-11): nothing enforces it yet; it
    # may become a real gate later.
    block_on_spc_violation = models.BooleanField(
        default=False,
        help_text="If True, parts cannot advance if any SPC-enabled measurement is out of control"
    )

    override_expiry_hours = models.PositiveIntegerField(
        default=24,
        help_text="Hours until an override expires and must be re-approved"
    )

    undo_window_minutes = models.PositiveIntegerField(
        default=15,
        help_text="Minutes during which a step completion can be undone"
    )

    rollback_requires_approval = models.BooleanField(
        default=True,
        help_text="Whether rolling back this step requires supervisor approval"
    )

    requires_batch_completion = models.BooleanField(
        default=False,
        help_text="If True, all parts in batch must be ready before any can advance"
    )

    # ===== OUTSIDE PROCESS (subcontract operations — heat treat, plating, …) =====

    is_outside_process = models.BooleanField(
        default=False,
        help_text=(
            "If True, this step is performed by an outside vendor: parts are sent "
            "out (StepExecution send stamps / OutsideProcessShipment) and run a "
            "receiving-style return inspection when they come back. See "
            "services/mes/outside_process.py."
        ),
    )
    """Marks the outbound leg of a subcontract op. The return inspection reuses the
    same DWI receiving-inspection runtime as Flow A (subject = the returned batch)."""

    outside_supplier = models.ForeignKey(
        'Tracker.Companies', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='outside_process_steps',
        help_text="Default subcontract vendor for this outside-process op (overridable per shipment).",
    )
    outside_special_process = models.CharField(
        max_length=120, blank=True, default='',
        help_text=(
            "The special process this outside op performs (e.g. 'Heat treat', 'Nadcap "
            "plating'). When set, parts can only be sent to a vendor holding an active "
            "SPECIAL_PROCESS qualification whose label matches (case-insensitive). Blank "
            "means no qualification is checked at send-out."
        ),
    )
    outside_process_lead_days = models.PositiveIntegerField(
        null=True, blank=True,
        help_text=(
            "Planned vendor turnaround for this outside-process step, in CALENDAR days "
            "(ship-out → return). The scheduler reserves this as an elapsed, no-capacity "
            "interval that gates downstream ops. Overrides the supplier's default; if unset, "
            "the supplier default then the tenant OptimizationConfig default is used. Once a "
            "part is actually shipped, its OutsideProcessShipment.promised_return overrides."
        ),
    )

    # ===== STEP TYPE (Visual representation in flow editor) =====

    STEP_TYPE_CHOICES = [
        ('TASK', 'Task'),
        ('START', 'Start'),
        ('DECISION', 'Decision'),
        ('REWORK', 'Rework'),
        ('TIMER', 'Timer/Wait'),
        ('TERMINAL', 'Terminal'),
        ('RECEIVING', 'Receiving Inspection'),
        ('REPAIR', 'Repair'),
    ]
    step_type = models.CharField(
        max_length=20,
        choices=STEP_TYPE_CHOICES,
        default='TASK',
        help_text="Visual type for flow editor."
    )

    # ===== REPAIR NODE (reman, 2026-10-12) =====
    # A Repair node is the work a repair code calls for, hanging off a check. A unit
    # reaches it only when that code is raised for it (services/reman/repair_routing),
    # and leaves by its own edges back into the flow. Nothing on the main line is
    # skipped; a repair that isn't needed is a branch not taken.
    repair_code = models.ForeignKey(
        'Tracker.RepairCode',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='repair_steps',
        help_text="The repair code this step carries out. Set on a Repair node; a check "
                  "sends a unit here when this code is raised for it.",
    )

    # ===== DECISION BEHAVIOR =====

    is_decision_point = models.BooleanField(default=False)
    """If True, this step routes parts based on a decision (QA result, measurement, or manual)."""

    DECISION_TYPE_CHOICES = [
        ('QA_RESULT', 'Based on QA Pass/Fail'),
        ('MEASUREMENT', 'Based on Measurement Threshold'),
        ('MANUAL', 'Manual Operator Selection'),
        ('AGGREGATE', 'Based on Quality Gate (aggregate signal)'),
    ]
    decision_type = models.CharField(max_length=20, choices=DECISION_TYPE_CHOICES, blank=True)
    """Type of decision logic used at this step. Routing is defined via StepEdge."""

    # ===== TERMINAL STEP SUPPORT =====

    is_terminal = models.BooleanField(default=False)
    """If True, this is an endpoint - parts completing this step are finished."""

    TERMINAL_STATUS_CHOICES = [
        ('COMPLETED', 'Completed Successfully'),
        ('SHIPPED', 'Shipped to Customer'),
        ('STOCK', 'Put into Inventory'),
        ('SCRAPPED', 'Scrapped'),
        ('RETURNED', 'Returned to Supplier'),
        ('AWAITING_PICKUP', 'Awaiting Customer Pickup'),
        ('CORE_BANKED', 'Core Banked'),
        ('RMA_CLOSED', 'RMA Closed'),
    ]
    terminal_status = models.CharField(max_length=20, choices=TERMINAL_STATUS_CHOICES, blank=True)
    """Final status to assign to parts reaching this terminal step."""

    # ===== CYCLE CONTROL (for rework loops) =====

    max_visits = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Max times a part can visit this step. Null = unlimited."
    )
    """Escalation routing when exceeded is defined via StepEdge with type='ESCALATION'."""

    # Who may work a repeat visit: the repeat-visit gate row (StepRequirement); ANY when
    # the step has none.
    REVISIT_ASSIGNMENT_CHOICES = [
        ('ANY', 'Any Qualified Operator'),
        ('SAME', 'Same as Previous'),
        ('DIFFERENT', 'Different Operator'),
        ('ROLE', 'Specific Role'),
    ]

    class Meta:
        verbose_name_plural = 'Steps'
        verbose_name = 'Step'
        ordering = ['part_type', 'name']
        constraints = [
            # Every step belongs to a part type — except a raw material's receiving
            # plan, which belongs to the material. Never both, never neither.
            models.CheckConstraint(
                condition=(
                    (models.Q(part_type__isnull=False) & models.Q(material__isnull=True))
                    | (models.Q(part_type__isnull=True) & models.Q(material__isnull=False)
                       & models.Q(step_type='RECEIVING'))
                ),
                name='step_part_type_xor_receiving_material',
            ),
        ]

    def __str__(self):
        owner = self.part_type or self.material
        return f"{self.name} ({owner.name})" if owner is not None else self.name

    def get_processes(self):
        """Get all processes that include this step."""
        return Processes.objects.filter(process_steps__step=self).distinct()

    @property
    def is_editable(self) -> bool:
        """A Step's content (substeps, measurements, sampling, training) is
        editable when every process using the row is a DRAFT, or none uses it.

        Steps are shared across process versions by design, so a row an
        approved version uses is that version's record and stays as it is. A
        draft edits its own copy instead: `services.mes.steps.step_for_draft`
        makes one the first time the draft touches a shared step, and returns
        it after that. (This was "any consumer is a DRAFT" while no such copy
        existed — which let a draft's edits change the approved version too.)
        """
        memberships = self.process_memberships.select_related('process')
        return all(m.process.status == ProcessStatus.DRAFT for m in memberships)

    def get_resolved_sampling_rules(self, supplier=_SAMPLING_SUPPLIER_UNSET):
        """Get complete resolved sampling rules for this step.

        ``supplier`` scopes which (step, supplier) ruleset to resolve — used by the
        Receiving Inspection Plan editor so per-supplier plans don't collide. Default
        (unset) keeps the supplier-agnostic behavior every other caller relies on."""
        # The primary ruleset in force, through the one resolver (live, active, highest
        # version). An explicit supplier means exactly that supplier's plan.
        from Tracker.services.mes.sampling_rules import primary_ruleset as _primary
        primary_ruleset = (_primary(self) if supplier is _SAMPLING_SUPPLIER_UNSET
                           else _primary(self, supplier, exact=True))

        fallback_ruleset = None
        if primary_ruleset and primary_ruleset.fallback_ruleset:
            fallback_ruleset = primary_ruleset.fallback_ruleset

        pr = primary_ruleset
        active = {
            'id': pr.id if pr else None,
            'name': pr.name if pr else None,
            'rules': list(pr.rules.all().values('id', 'rule_type', 'value', 'order')) if pr else [],
            'fallback_duration': pr.fallback_duration if pr else None,
            'tighten_after': (
                int(pr.gate_threshold)
                if pr and pr.gate_metric == 'CONSECUTIVE_FAILS' and pr.gate_threshold is not None else None),
            # Quality gate (for flow-editor prefill).
            'gate_metric': pr.gate_metric if pr else '',
            'gate_threshold': str(pr.gate_threshold) if (pr and pr.gate_threshold is not None) else None,
            'gate_window': pr.gate_window if pr else '',
            'gate_window_n': pr.gate_window_n if pr else None,
            'gate_min_sample': pr.gate_min_sample if pr else None,
            'gate_actions': (pr.gate_actions or []) if pr else [],
            'gate_capa_type': pr.gate_capa_type if pr else '',
            'gate_capa_severity': pr.gate_capa_severity if pr else '',
            'gate_approval_template': str(pr.gate_approval_template_id) if (pr and pr.gate_approval_template_id) else None,
            # Acceptance sampling.
            'aql': str(pr.aql) if (pr and pr.aql is not None) else None,
            'inspection_level': pr.inspection_level if pr else '',
            'severity': pr.severity if pr else '',
            'strategy': pr.strategy if pr else '',
            'variables_characteristic': str(pr.variables_characteristic_id) if (pr and pr.variables_characteristic_id) else None,
        }
        return {'active_ruleset': active,
                'fallback_ruleset': {'id': fallback_ruleset.id if fallback_ruleset else None,
                                     'name': fallback_ruleset.name if fallback_ruleset else None, 'rules': list(
                        fallback_ruleset.rules.all().values('id', 'rule_type', 'value',
                                                            'order')) if fallback_ruleset else []} if fallback_ruleset else None}

    def create_new_version(self, *, user=None, change_description=None, process=None, **field_updates):
        """Thin wrapper — delegates to `services.mes.steps.create_new_step_version`."""
        from Tracker.services.mes.steps import create_new_step_version
        return create_new_step_version(
            self, user=user, change_description=change_description,
            process=process, **field_updates,
        )

    def apply_sampling_rules_update(self, rules_data, process=None, fallback_rules_data=None,
                                    fallback_duration=None, tighten_after=None,
                                    gate=None, acceptance=None, user=None, supplier=None):
        """Delegate to services.mes.steps.apply_step_sampling_rules_update."""
        from Tracker.services.mes.steps import apply_step_sampling_rules_update
        return apply_step_sampling_rules_update(
            self, rules_data, user=user, process=process,
            fallback_rules_data=fallback_rules_data,
            fallback_duration=fallback_duration,
            tighten_after=tighten_after,
            gate=gate, acceptance=acceptance, supplier=supplier,
        )

    def update_sampling_rules(self, rules_data, process=None, fallback_rules_data=None,
                              fallback_duration=None, user=None):
        """Delegate to services.mes.steps.update_step_sampling_rules."""
        from Tracker.services.mes.steps import update_step_sampling_rules
        return update_step_sampling_rules(
            self, rules_data, user=user, process=process,
            fallback_rules_data=fallback_rules_data,
            fallback_duration=fallback_duration,
        )

    def can_advance_step(self, work_order, step):
        """Fixed method with proper field references"""
        # The live cohort, as the lot advancer counts it: a terminal part left at the
        # step (scrapped, cancelled…) or one split off the lot is never "ready" —
        # counting it would hold ready/total under the pass threshold permanently.
        from Tracker.services.mes.parts import TERMINAL_PART_STATUSES
        parts = (Parts.objects.live().filter(work_order=work_order, step=step,
                                             split_from_lot=False)
                 .exclude(part_status__in=TERMINAL_PART_STATUSES))
        ready_for_next = parts.filter(part_status=PartsStatus.READY_FOR_NEXT_STEP).count()
        total = parts.count()
        if total == 0:
            return True

        if step.block_on_quarantine and parts.filter(part_status='QUARANTINED').exists():
            return False

        # For batch processing, pass threshold should check parts ready to advance
        if ready_for_next / total < step.pass_threshold:
            return False

        # QA sign-off and the first piece are judged for each part in its own context
        # (its shift, its machine) and its own setup — never the clock's shift, which
        # could leave a lot finished after a shift change waiting on a first piece
        # that can never exist.
        # The units about to move — the ready ones (a threshold below 1 leaves stragglers
        # behind, judged when they come) — must each be released by sign-off or by an
        # approved bypass of its visit, honouring the per-unit release gate.
        if step.requires_qa_signoff or step.requires_first_piece_inspection:
            from Tracker.services.mes.step_override import released_for_lot
            ready = parts.filter(part_status=PartsStatus.READY_FOR_NEXT_STEP)
            if not all(released_for_lot(step, work_order, p) for p in ready):
                return False

        return True

    def get_fpi_status(self, work_order, part=None):
        """
        First Piece Inspection status for this step and work order — for `part`'s
        context under the step's scope (its shift or machine), or for all the work
        order's parts at the step when no part is given. See services/qms/fpi_scope.py.

        Returns dict with:
        - status: 'NOT_REQUIRED' | 'PENDING' | 'PASSED' | 'FAILED' | 'WAIVED'
        - fpi_record_id: UUID of the FPIRecord (if any)
        - designated_part_id: UUID of the designated part (if any)
        - blocked_parts_count: Number of parts waiting for FPI to pass
        - context_label: who the first piece is for ("" per work order)
        """
        if not self.requires_first_piece_inspection:
            return {
                'status': 'NOT_REQUIRED',
                'fpi_record_id': None,
                'designated_part_id': None,
                'blocked_parts_count': 0,
                'context_label': '',
            }
        from Tracker.services.qms.fpi_scope import step_status
        return step_status(self, work_order, part=part)

    def needs_fpi(self, work_order, part=None):
        """Whether this step still needs a First Piece Inspection for `part`'s context
        (or the work order's parts at the step)."""
        if not self.requires_first_piece_inspection:
            return False
        return self.get_fpi_status(work_order, part=part)['status'] not in ('PASSED', 'WAIVED')

    def validate_sampling_coverage(self, work_order):
        """Delegate to services.mes.steps.validate_step_sampling_coverage."""
        from Tracker.services.mes.steps import validate_step_sampling_coverage
        return validate_step_sampling_coverage(self, work_order)

    def get_sampling_coverage_report(self, work_order):
        """Generate sampling coverage report for this step"""
        # Import here to avoid circular import
        from .qms import QualityReports

        total_parts = Parts.objects.live().filter(work_order=work_order, step=self).count()
        sampled_parts = Parts.objects.live().filter(work_order=work_order, step=self, requires_sampling=True).count()

        inspected_parts = QualityReports.objects.filter(part__work_order=work_order, step=self).count()

        return {'total_parts': total_parts, 'sampled_parts': sampled_parts, 'inspected_parts': inspected_parts,
                'sampling_rate': (sampled_parts / total_parts * 100) if total_parts > 0 else 0,
                'inspection_completion': (inspected_parts / sampled_parts * 100) if sampled_parts > 0 else 0,
                'meets_minimum': self.validate_sampling_coverage(work_order)}

    def can_advance_from_step(self, step_execution, work_order, apply_overrides=True, part=None,
                              acted=False):
        """
        Release gate: what holds the part at this step, after any approved bypass.
        Thin delegate to `services.mes.gates.release_blockers`, the one release decision.

        An expired deviation is not re-checked here: it is a start gate, and work done
        inside the deviation's window is not refused for finishing after it (user
        decision 2026-11-11).

        Args:
            step_execution: StepExecution instance for the part at this step
            work_order: WorkOrder instance
            apply_overrides: False returns the blockers before approved bypasses clear
                them — for showing what blocks a part and what a bypass covers.
            acted: a person is moving this unit on now (gates.release_blockers).

        Returns:
            tuple: (can_advance: bool, blockers: list of str)
        """
        from Tracker.services.mes.gates import release_blockers
        # `part` for a unit with no visit recorded (step_execution None).
        blockers = release_blockers(self, step_execution, work_order, part=part, acted=acted)
        if blockers and apply_overrides:
            from Tracker.services.mes.step_override import clear_bypassed
            blockers = clear_bypassed(step_execution, blockers)
        return (len(blockers) == 0, [b.message for b in blockers])


class DecisionDataMissing(ValueError):
    """Raised when required data for a decision point is missing."""
    pass


# ===== STEP REQUIREMENTS =====

class StepGateKind(models.TextChoices):
    """The gates a step can carry — `services.mes.gates.GateCode` values. Order and
    stage live in services/mes/step_gates.py and the registry."""
    WORK_ORDER_NOT_WORKABLE = 'work_order_not_workable', 'Work order workable'
    DEVIATION_EXPIRED = 'deviation_expired', 'Deviation in date'
    PART_QUARANTINED = 'part_quarantined', 'Part not quarantined'
    CORE_AWAITING_AUTHORISATION = 'core_awaiting_authorisation', 'Customer authorisation'
    PART_ON_HOLD = 'part_on_hold', 'Part not on hold'
    EQUIPMENT_DOWN = 'equipment_down', 'Machine in service'
    LIFE_LIMIT = 'life_limit', 'Life limit'
    TOOL_LIFE = 'tool_life', 'Tool life'
    TRAINING = 'training_not_authorized', 'Operator trained'
    REVISIT_RULE = 'revisit_rule', 'Repeat visits'
    SUBSTEPS_INCOMPLETE = 'substeps_incomplete', 'Work instruction done'
    QUALIFIED_OPERATOR = 'qualified_operator', 'Qualified operator on record'
    QUARANTINE_HOLD = 'quarantine_hold', 'Quarantine hold'
    QA_SIGNOFF = 'qa_signoff', 'QA sign-off'
    FIRST_PIECE = 'first_piece', 'First piece'
    MEASUREMENT_OUT_OF_SPEC = 'measurement_out_of_spec', 'Readings in spec'


class StepRequirement(SecureModel):
    """One gate on a step, composed by the engineer (user decisions 2026-11-11): a typed
    row per gate, with only its own kind's settings filled. The step's rows are the one
    source of truth for which gates apply to it; a gate with no row doesn't apply.

    Its stage (before start / to move on) and escape are fixed by the registry
    (services/mes/gates.py), not stored here. A new step starts with the floor
    (services/mes/step_gates.FLOOR_GATES)."""

    step = models.ForeignKey(Steps, on_delete=models.CASCADE, related_name='requirements')
    gate = models.CharField(max_length=40, choices=StepGateKind.choices)
    order = models.PositiveIntegerField(default=0, help_text='Display order within the step')

    # first_piece: what one first piece releases (services/qms/fpi_scope.py).
    fpi_scope = models.CharField(
        max_length=20, blank=True, default='',
        choices=[('PER_WORKORDER', 'Per Work Order'), ('PER_SHIFT', 'Per Shift'),
                 ('PER_EQUIPMENT', 'Per Equipment')])
    # first_piece: how many parts make up the first piece (one per fixture nest).
    fpi_quantity = models.PositiveSmallIntegerField(
        default=1, help_text="first_piece: how many parts make up the first piece")
    # qa_signoff: how the inspector's identity is proven at the sign-off.
    qa_assurance = models.CharField(
        max_length=16, blank=True, default='',
        choices=[('NONE', 'Check off - recorded under their login'),
                 ('PASSWORD', 'Signature + password - they re-enter their own password')])
    # revisit_rule: who may work a repeat visit.
    revisit_assignment = models.CharField(
        max_length=20, blank=True, default='',
        choices=[('SAME', 'Same as Previous'), ('DIFFERENT', 'Different Operator'),
                 ('ROLE', 'Specific Role')])
    revisit_role = models.ForeignKey(
        'Tracker.TenantGroup', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+', help_text="The role a repeat visit needs, when the rule is ROLE.")

    class Meta:
        verbose_name = 'Step Requirement'
        verbose_name_plural = 'Step Requirements'
        ordering = ['step', 'order']
        constraints = [
            models.UniqueConstraint(fields=['step', 'gate'], condition=models.Q(archived=False),
                                    name='steprequirement_one_live_gate_per_step'),
        ]

    def __str__(self):
        return f"{self.step.name}: {self.get_gate_display()}"


class GateDecisionOutcome(models.TextChoices):
    PASSED = 'PASSED', 'Passed'
    OVERRIDDEN = 'OVERRIDDEN', 'Supervisor override'
    WAIVED = 'WAIVED', 'Waived'
    BYPASSED = 'BYPASSED', 'Bypass approved'


class GateDecision(SecureModel):
    """The decision log: how one gate was cleared for one visit (user decision
    2026-11-11). Written when the visit starts (START) or leaves the step (RELEASE),
    for passes and escapes alike. Append-only: a later start of the same visit (a
    takeover) adds rows, so an earlier supervisor override stays on record. A refusal
    that is later cleared is not kept — a row records what the work went ahead on.
    Gate codes are `services.mes.gates.GateCode`."""

    step_execution = models.ForeignKey(
        'Tracker.StepExecution', on_delete=models.CASCADE, related_name='gate_decisions')
    gate = models.CharField(max_length=40, help_text="Stable gate code (services.mes.gates.GateCode).")
    stage = models.CharField(max_length=10, choices=[('START', 'Start'), ('RELEASE', 'Release')])
    outcome = models.CharField(max_length=12, choices=GateDecisionOutcome.choices)
    decided_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name='gate_decisions',
        help_text="Who cleared it: the supervisor or approver for an escape, the person "
                  "starting or moving the work for a pass.")
    decided_at = models.DateTimeField()
    reason = models.TextField(blank=True, default='')
    reference = models.CharField(max_length=64, blank=True, default='',
                                 help_text="The escape's own record, e.g. a StepOverride id.")

    class Meta:
        verbose_name = 'Gate Decision'
        verbose_name_plural = 'Gate Decisions'
        ordering = ['decided_at']
        indexes = [models.Index(fields=['step_execution', 'gate', 'stage'],
                                name='gatedecision_visit_gate_idx')]

    def __str__(self):
        return f"{self.gate} {self.stage} {self.outcome}"


# ===== GRAPH STRUCTURE (Process-Step relationships) =====

class ProcessStep(models.Model):
    """
    Junction table linking Steps to Processes with ordering.

    This enables steps to be shared across process versions while maintaining
    process-specific ordering. When a process is versioned, only ProcessStep
    records are copied (lightweight), not the Step definitions themselves.

    Benefits:
    - Steps are only duplicated when actually modified
    - Process versioning is cheap (copy edges, not nodes)
    - Clean separation of step definition from process structure
    """
    process = models.ForeignKey(
        Processes,
        on_delete=models.CASCADE,
        related_name='process_steps'
    )
    step = models.ForeignKey(
        Steps,
        on_delete=models.CASCADE,
        related_name='process_memberships'
    )
    order = models.IntegerField(
        help_text="Position of this step within the process flow"
    )

    # Entry point marker (first step in flow)
    is_entry_point = models.BooleanField(
        default=False,
        help_text="If True, this is the starting step for new parts"
    )

    # Exit point marker (early completion path)
    is_exit_point = models.BooleanField(
        default=False,
        help_text="If True, this step can exit the process early (e.g., early ship)"
    )

    # Auto-advance control
    auto_advance = models.BooleanField(
        default=True,
        help_text="If True, parts auto-advance when step requirements are met"
    )

    class Meta:
        unique_together = [
            ('process', 'step'),  # Each step appears once per process
            ('process', 'order'),  # Each order position is unique per process
        ]
        ordering = ['process', 'order']

    def __str__(self):
        return f"{self.process.name} → Step {self.order}: {self.step.name}"


class EdgeType(models.TextChoices):
    """Types of edges between steps in a process flow."""
    DEFAULT = 'DEFAULT', 'Default/Pass'  # Normal flow or pass condition
    ALTERNATE = 'ALTERNATE', 'Alternate/Fail'  # Fail condition or alternate path
    ESCALATION = 'ESCALATION', 'Escalation'  # Max visits exceeded


class StepEdge(models.Model):
    """
    Directed edge between steps, scoped to a specific process version.

    This is the core of the DAG structure for workflow routing. Each process
    version has its own set of edges, allowing the same steps to have
    different routing in different process versions.

    Edge types:
    - DEFAULT: Normal flow, or "pass" path for decision points
    - ALTERNATE: "Fail" path or alternate condition
    - ESCALATION: Route taken when max_visits exceeded
    """
    process = models.ForeignKey(
        Processes,
        on_delete=models.CASCADE,
        related_name='step_edges'
    )
    from_step = models.ForeignKey(
        Steps,
        on_delete=models.CASCADE,
        related_name='outgoing_edges'
    )
    to_step = models.ForeignKey(
        Steps,
        on_delete=models.CASCADE,
        related_name='incoming_edges'
    )
    edge_type = models.CharField(
        max_length=20,
        choices=EdgeType.choices,
        default=EdgeType.DEFAULT
    )

    # On an edge from a check to a Repair node: whether that repair is pre-approved AT
    # this check. Shown on the check in the editor, stored here because edges belong to
    # one process version (Steps are shared across versions) — so changing what is
    # pre-approved is a process change, under change control. A repair that isn't
    # pre-approved holds the unit at the check for a lead (and, on a customer's own unit,
    # the customer's answer). The same repair can be routine at teardown and not at
    # final test.
    pre_approved = models.BooleanField(
        default=False,
        help_text="On a branch to a Repair node: the repair goes ahead on the inspector's "
                  "finding without anyone approving it.",
    )

    tech_continuity = models.CharField(
        max_length=10,
        choices=[('ANY', 'Any operator'), ('SAME', 'Same operator'),
                 ('DIFFERENT', 'Different operator')],
        default='ANY',
        help_text="Scheduling: whether from→to must be run by the same operator "
                  "(SAME), a different one (DIFFERENT — e.g. independent verification), "
                  "or ANY.",
    )

    max_minutes = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Scheduling: MAX elapsed minutes allowed between from_step finishing and "
                  "to_step starting — a process time limit (e.g. 'coat within 4h of clean', "
                  "passivation dwell, adhesive pot-life). The scheduler treats it as a soft "
                  "upper bound: it schedules to meet it and FLAGS the op when capacity can't, "
                  "rather than blocking the whole solve. Null = no limit (the default).",
    )

    # For measurement-based decision routing (edge-level override)
    # If set, overrides the step's decision settings for this specific edge
    condition_measurement = models.ForeignKey(
        MeasurementDefinition,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='condition_edges',
        help_text="Optional: measurement that triggers this edge"
    )
    condition_operator = models.CharField(
        max_length=10,
        choices=[
            ('gte', '>= (greater or equal)'),
            ('lte', '<= (less or equal)'),
            ('eq', '= (equal)'),
        ],
        blank=True
    )
    condition_value = models.DecimalField(
        max_digits=10,
        decimal_places=4,
        null=True,
        blank=True,
        help_text="Threshold value for measurement-based routing"
    )

    class Meta:
        # Allow multiple edge types between same steps (e.g., default + escalation)
        unique_together = [('process', 'from_step', 'to_step', 'edge_type')]
        ordering = ['process', 'from_step', 'edge_type']

    def __str__(self):
        return f"{self.process.name}: {self.from_step.name} --[{self.edge_type}]--> {self.to_step.name}"


class StepExecutionQuerySet(SecureQuerySet):
    """Row selection on a visit's own fields."""

    def open(self):
        """Visits still open: not exited, not deleted — the one reading of "the unit is
        at this step now" (get_current_execution is built on it). ~45 hand copies in
        three shapes read it, some forgetting `archived`."""
        return self.filter(exited_at__isnull=True, archived=False)

    def completed(self):
        """Completions that stand: finished, and not undone by a step rollback (undone_at)
        — what counts as a step done (operator day, rework carried out, repair passes,
        the visit a rollback undoes next). An undone visit stays on record as worked."""
        return self.filter(status='COMPLETED', undone_at__isnull=True, archived=False)

    def worked(self):
        """Visits that represent work: started (and not skipped or cancelled), or
        COMPLETED straight from the queue without a start. A rolled-back visit that had
        started was worked; one that never started wasn't. Labor, plan-vs-actual and
        actuals read it."""
        return (self.filter(archived=False).exclude(status__in=NOT_WORK_STATUSES)
                .filter(models.Q(started_at__isnull=False) | models.Q(status='COMPLETED', exited_at__isnull=False)))


# Visit statuses that never represent work done (StepExecutionQuerySet.worked).
NOT_WORK_STATUSES = ('PENDING', 'SKIPPED', 'CANCELLED')


def _step_execution_queryset(qs):
    return StepExecutionQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class StepExecutionManager(SecureManager):
    """SecureManager (tenant-scoped) whose querysets carry StepExecutionQuerySet's rules."""

    def get_queryset(self):
        return _step_execution_queryset(super().get_queryset())

    def open(self):
        return self.get_queryset().open()

    def completed(self):
        return self.get_queryset().completed()

    def worked(self):
        return self.get_queryset().worked()


class UnscopedStepExecutionManager(UnscopedSecureManager):
    """`unscoped` / `all_tenants` with the same rules (cross-tenant reads). Also the
    reverse-relation manager's base (`part.step_executions.open()`)."""

    def get_queryset(self):
        return _step_execution_queryset(super().get_queryset())

    def open(self):
        return self.get_queryset().open()

    def completed(self):
        return self.get_queryset().completed()

    def worked(self):
        return self.get_queryset().worked()


class StepExecution(SecureModel):
    """
    Tracks a part's visit to a step - from entry to exit.

    This model provides richer lifecycle tracking than StepTransitionLog:
    - Tracks entry AND exit times (not just transition timestamp)
    - Records visit number for cycle counting (rework loops)
    - Captures decision results for branching workflows
    - Supports operator assignment rules

    Used by the workflow engine for:
    - WIP queries (who's working on what)
    - Cycle limit enforcement (max_visits)
    - Operator assignment (same/different/role rules)
    - Step duration analytics
    """

    objects = StepExecutionManager()
    unscoped = UnscopedStepExecutionManager()
    all_tenants = UnscopedStepExecutionManager()

    part = models.ForeignKey(
        'Parts', on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='step_executions',
        help_text="The part being tracked through this step. A reman core is a part too; "
                  "its role is `part.core_role`."
    )
    step = models.ForeignKey(
        Steps, on_delete=models.PROTECT,
        related_name='executions',
        help_text="The step being executed"
    )
    visit_number = models.PositiveIntegerField(
        default=1,
        help_text="Which visit this is (1st, 2nd, 3rd time at this step)"
    )

    class OpenedBy(models.TextChoices):
        NORMAL = 'NORMAL', 'Normal'
        ROLLBACK = 'ROLLBACK', 'Rollback'
        REWORK = 'REWORK', 'Rework'
        CORRECTION = 'CORRECTION', 'Correction'

    # Why the visit was opened, recorded by whoever opened it (services/mes/parts.
    # open_visit): the traveler reads revisits from it rather than guessing from the
    # status of a neighbouring visit. Blank on visits opened before it was recorded:
    # those read as plain visits.
    opened_by_cause = models.CharField(
        max_length=12, choices=OpenedBy.choices, blank=True, default='',
        help_text="Why the visit was opened: arrival, rollback, rework or a correction.")

    # Entry tracking (set when part enters step).
    # Deliberately auto_now_add — NOT backdatable (user decision 2026-10-07). It is
    # traceability evidence: when the part really reached the step. Making it writable
    # (default=timezone.now) would let any code path, and the serializers, rewrite
    # execution history. History from the ERP at go-live, if ever needed, goes through a
    # separate import path that marks rows as imported — this is why the earlier
    # go-live-history feature was removed. Seeds backdate with a queryset .update().
    entered_at = models.DateTimeField(auto_now_add=True)
    assigned_to = models.ForeignKey(
        User, null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_step_executions',
        help_text="Operator assigned to this step execution"
    )

    # Exit tracking (set when part leaves step)
    exited_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(
        User, null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='completed_step_executions',
        help_text="Operator who completed this step"
    )
    # Set when a step rollback undoes this finished visit (services.mes.parts.
    # rollback_part_step): it stays COMPLETED on record — the work was done — but no
    # longer counts as a step done (StepExecutionQuerySet.completed).
    undone_at = models.DateTimeField(null=True, blank=True,
                                     help_text="When a step rollback undid this completion")
    undone_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='undone_step_executions',
        help_text="Who rolled the step back")
    next_step = models.ForeignKey(
        Steps, null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='incoming_executions',
        help_text="The step this part moved to (for audit trail)"
    )

    # Decision result (for branching steps)
    decision_result = models.CharField(
        max_length=50, blank=True,
        help_text="Result of decision: 'PASS', 'FAIL', measurement value, etc."
    )

    # Workflow tracking fields
    started_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When work actually started on this step"
    )
    needs_reassignment = models.BooleanField(
        default=False,
        help_text="Flag indicating operator reassignment is needed"
    )
    # Why the last start attempt on this visit was refused (a floor gate, or a
    # supervisor gate nobody signed for), until it starts — so the plan-vs-actual board
    # and late-cause can say why planned work didn't begin (scheduling review item 11).
    # Written by a task outside the refused request's transaction; cleared on a start.
    last_refusal_code = models.CharField(max_length=40, blank=True, default='')
    last_refusal_message = models.TextField(blank=True, default='')
    last_refused_at = models.DateTimeField(null=True, blank=True)

    # Training authorization snapshot, captured when work STARTS on this
    # execution (competence evidence at the point of work — AS9100 clause 7.2).
    # Holds the verified/missing training at that moment, and — if a supervisor
    # pushed an unqualified operator through the gate — the override (who, why,
    # when). Null until work is claimed/started; PENDING rows never set it.
    training_authorization = models.JSONField(
        null=True, blank=True,
        help_text=(
            "Snapshot of the operator's training authorization at work start "
            "(audit trail). Includes the supervisor override, if one was used."
        ),
    )

    # The operator's work in progress on this step, {substep_id: {node_id: response}},
    # saved as they move between substeps so a closed tablet or a shift handover resumes
    # where they left off. A draft carries no quality consequences — completions,
    # measurements and reports are written by submit_substep at "Complete step", which
    # removes each substep from the draft as it commits it.
    # Autosaved in-progress answers, not an edit (SecureModel.save).
    _updated_at_ignores = frozenset({'capture_draft'})
    capture_draft = models.JSONField(
        default=dict, blank=True,
        help_text="Uncommitted substep captures, saved between substeps for resume.",
    )

    # FPI tracking
    is_fpi = models.BooleanField(
        default=False,
        help_text="Whether this execution is a First Piece Inspection"
    )
    FPI_STATUS_CHOICES = [
        ('NOT_REQUIRED', 'Not Required'),
        ('PENDING', 'Pending'),
        ('PASSED', 'Passed'),
        ('FAILED', 'Failed'),
        ('WAIVED', 'Waived'),
    ]
    fpi_status = models.CharField(
        max_length=20,
        choices=FPI_STATUS_CHOICES,
        default='NOT_REQUIRED',
        help_text="First Piece Inspection status for this execution"
    )

    # Outside processing: this visit's part was sent out under a shipment (heat
    # treat / plating / grinding). The send/return timestamps + PO reference live
    # on the shipment (single source of truth); this FK records membership. Null
    # for the vast majority of executions (in-house work). See
    # services/mes/outside_process.py.
    outside_process_shipment = models.ForeignKey(
        'Tracker.OutsideProcessShipment', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='step_executions',
        help_text="The subcontract shipment this part left the building under, if any.",
    )

    # Polymorphic subject support (future workflow engine)
    subject_content_type = models.ForeignKey(
        'contenttypes.ContentType',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        help_text="Content type for polymorphic subject (future workflow engine)"
    )
    subject_id = models.UUIDField(
        null=True, blank=True,
        help_text="ID of the polymorphic subject"
    )

    # Status (updated choices)
    EXECUTION_STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('CLAIMED', 'Claimed'),
        ('IN_PROGRESS', 'In Progress'),
        ('COMPLETED', 'Completed'),
        ('SKIPPED', 'Skipped'),
        ('CANCELLED', 'Cancelled'),
        ('ROLLED_BACK', 'Rolled Back'),
    ]
    status = models.CharField(
        max_length=20, choices=EXECUTION_STATUS_CHOICES, default='PENDING'
    )

    class Meta:
        ordering = ['entered_at']
        verbose_name = 'Step Execution'
        verbose_name_plural = 'Step Executions'
        # Its own managers above: SecureModel's manager names restated (test_manager_scoping).
        base_manager_name = 'unscoped'
        default_manager_name = 'unscoped'
        permissions = [
            (
                'override_training_gate',
                'Can override the training authorization gate to start unqualified work',
            ),
            (
                'reassign_stepexecution',
                "Can see everyone's work in progress, and take over or hand off a step",
            ),
        ]
        indexes = [
            models.Index(fields=['part', 'step']),
            models.Index(fields=['status', 'entered_at']),
            models.Index(fields=['assigned_to', 'status']),
        ]
        # No subject constraint: the subject is a part, or rides the polymorphic
        # subject_content_type/subject_id fields (e.g. a MaterialLot at a RECEIVING
        # step). The old part-XOR-core check went when cores became parts.

    def save(self, *args, **kwargs):
        # Auto-fill: the moment work began is the first save as IN_PROGRESS. Arrival
        # (entered_at) is not a start — a PENDING row is a part waiting in the queue.
        if self.status == 'IN_PROGRESS' and self.started_at is None:
            self.started_at = timezone.now()
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = {*update_fields, 'started_at'}
        super().save(*args, **kwargs)

    @property
    def subject_object(self):
        """Resolve the polymorphic subject (subject_content_type + subject_id), if set."""
        if self.subject_content_type_id and self.subject_id:
            model = self.subject_content_type.model_class()
            if model is not None:
                return model._base_manager.filter(pk=self.subject_id).first()
        return None

    @property
    def subject(self):
        """The Part or polymorphic subject (e.g. MaterialLot) this execution tracks."""
        return self.part or self.subject_object

    @property
    def subject_work_order(self):
        """The WorkOrder linked to this execution's subject, if any.

        Polymorphic subjects (e.g. an incoming MaterialLot at a RECEIVING step)
        have no work order — receiving precedes production.
        """
        if self.part_id:
            return self.part.work_order
        return getattr(self.subject_object, 'work_order', None)

    def __str__(self):
        return f"{self.subject} at {self.step} (visit {self.visit_number})"

    @property
    def duration(self):
        """Time spent at this step, or None if still in progress."""
        if self.exited_at and self.entered_at:
            return self.exited_at - self.entered_at
        return None

    @property
    def primary_equipment(self):
        """The production machine that ran this step visit, or None. Reads the
        PRODUCTION-role `equipment_links` (StepExecutionEquipment); uses the
        prefetched set when available."""
        from Tracker.models.qms import EquipmentRole
        links = self.equipment_links.all()  # prefetch-friendly
        for link in links:
            if link.role == EquipmentRole.PRODUCTION:
                return link.equipment
        return None

    @classmethod
    def get_visit_count(cls, part, step):
        """Get how many times a part has visited a specific step."""
        return cls.objects.filter(part=part, step=step).count()

    @classmethod
    def get_attempt_count(cls, part, step):
        """Visits that count toward a step's visit cap (`max_visits`): every visit but
        one inspected "Needs repair". A planned repair sends the unit round again by
        design — it isn't a failed attempt, so it mustn't bring escalation nearer."""
        return (cls.objects.filter(part=part, step=step)
                .exclude(quality_reports__status='REPAIR').distinct().count())

    @classmethod
    def get_visit_count_for_update(cls, part, step):
        """
        Get visit count with row-level locking to prevent race conditions.

        Use this when creating new StepExecution records to ensure
        accurate visit_number assignment under concurrent load.

        Must be called within a transaction (atomic block).
        """
        from django.db import transaction

        # Lock existing executions for this part/step to prevent concurrent inserts
        # from reading stale counts
        with transaction.atomic():
            locked_executions = list(
                cls.objects.select_for_update().filter(
                    part=part, step=step
                ).values_list('id', flat=True)
            )
            return len(locked_executions)

    @classmethod
    def get_current_execution(cls, part):
        """The part's open visit (StepExecutionQuerySet.open — not exited, not deleted)."""
        return cls.objects.open().filter(part=part).first()

    @classmethod
    def get_wip_at_step(cls, step):
        """Get all parts currently at a step (work in progress)."""
        return cls.objects.filter(
            step=step,
            status__in=['PENDING', 'IN_PROGRESS']
        ).select_related('part', 'assigned_to')

    @classmethod
    def get_operator_workload(cls, user):
        """Get all active step executions assigned to an operator."""
        return cls.objects.filter(
            assigned_to=user,
            status__in=['PENDING', 'IN_PROGRESS']
        ).select_related('part', 'step')


class OutsideProcessShipment(SecureModel, VoidableModel):
    """One physical shipment of parts sent out to a subcontract vendor for an
    outside-process operation (heat treat, plating, grinding, …) and received
    back for inspection.

    The aggregate for outside processing (Flow B). It groups the `StepExecution`s
    of the parts that left the building together (one PO / one packing slip), and
    is the AQL lot on return — `quantity` (the linked-execution count) is the
    return-inspection lot size. Send/return timestamps + references live here as
    the single source of truth; the per-part membership is `StepExecution.
    outside_process_shipment`.

    Lifecycle is driven by `services/mes/outside_process.py` (send_parts_out /
    receive_parts_back), never by raw `.save()`.
    """

    # Vendor packing slips, cert of conformance on return, etc.
    documents = GenericRelation('Tracker.Documents')

    SHIPMENT_STATUS_CHOICES = [
        ('SENT', 'Sent Out'),          # parts out at the vendor
        ('RETURNED', 'Returned'),      # back, return inspection open / in progress
        ('CLOSED', 'Closed'),          # return inspection accepted/rejected
    ]

    shipment_number = models.CharField(
        max_length=100, blank=True,
        help_text="Auto-generated, tenant-unique (OSP-YYYY-######).",
    )

    supplier = models.ForeignKey(
        Companies, on_delete=models.PROTECT,
        related_name='outside_process_shipments',
        help_text="The subcontract vendor the parts were sent to.",
    )
    step = models.ForeignKey(
        Steps, on_delete=models.PROTECT,
        related_name='outside_process_shipments',
        help_text="The outside-process step the parts are out for.",
    )
    work_order = models.ForeignKey(
        'Tracker.WorkOrder', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='outside_process_shipments',
        help_text="The work order the shipped parts belong to (usually one).",
    )

    reference = models.CharField(
        max_length=120, blank=True,
        help_text="Outbound PO / packing-slip reference.",
    )
    shipped_at = models.DateTimeField(auto_now_add=True)
    shipped_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='osp_shipments_sent',
    )

    return_reference = models.CharField(
        max_length=120, blank=True,
        help_text="Inbound packing-slip reference on return.",
    )
    returned_at = models.DateTimeField(null=True, blank=True)
    returned_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='osp_shipments_received',
    )

    status = models.CharField(
        max_length=20, choices=SHIPMENT_STATUS_CHOICES, default='SENT',
    )
    notes = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Outside Process Shipment'
        verbose_name_plural = 'Outside Process Shipments'
        ordering = ['-shipped_at']
        indexes = [
            models.Index(fields=['status', 'shipped_at']),
            models.Index(fields=['supplier', 'status']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'shipment_number'],
                condition=models.Q(shipment_number__isnull=False) & ~models.Q(shipment_number=''),
                name='osp_shipment_tenant_number_uniq',
            ),
        ]

    @property
    def quantity(self):
        """Number of parts in this shipment — the AQL lot size on return."""
        return self.step_executions.count()

    @classmethod
    def generate_shipment_number(cls, tenant=None):
        """Auto-generate shipment number: OSP-YYYY-######."""
        from Tracker.utils.sequences import generate_next_sequence

        year = plant_year(tenant)   # the plant's year, not UTC's
        return generate_next_sequence(
            queryset=cls.objects,
            number_field='shipment_number',
            prefix=f"OSP-{year}-",
            padding=6,
            tenant=tenant,
        )

    def save(self, *args, **kwargs):
        """Auto-fill shipment_number on creation, then persist."""
        if not self.shipment_number:
            self.shipment_number = self.generate_shipment_number(self.tenant)
        super().save(*args, **kwargs)

    def __str__(self):
        num = self.shipment_number or 'OSP'
        return f"{num} → {self.supplier} ({_label(self, 'status')})"


class CustomerShipment(SecureModel, VoidableModel):
    """One consignment to a customer: the units that left together, on one day, under
    one paperwork number. Membership is `Parts.customer_shipment`.

    Created by `services/mes/shipping.ship_parts` (never plain CRUD), which completes
    each part's Ship step; `void_shipment` retracts one recorded by mistake. The
    paperwork fields stay editable — a tracking number often arrives after the truck
    leaves. No prices: invoicing is the ERP's, and `reference` is its paperwork number.
    """

    documents = GenericRelation('Tracker.Documents')

    shipment_number = models.CharField(
        max_length=100, blank=True,
        help_text="Auto-generated, tenant-unique (SHP-YYYY-######).",
    )
    customer = models.ForeignKey(
        Companies, on_delete=models.PROTECT, related_name='customer_shipments',
        help_text="Who the units went to.",
    )
    shipped_at = models.DateTimeField(default=timezone.now)
    shipped_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='customer_shipments_sent',
    )
    carrier = models.CharField(max_length=120, blank=True)
    tracking_number = models.CharField(max_length=120, blank=True)
    reference = models.CharField(
        max_length=120, blank=True,
        help_text="The ERP's shipper or packing-slip number, so the two can be matched.",
    )
    expected_delivery = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Customer Shipment'
        verbose_name_plural = 'Customer Shipments'
        ordering = ['-shipped_at']
        permissions = [
            ("void_customershipment", "Can void a shipment"),
        ]
        indexes = [models.Index(fields=['customer', 'shipped_at'])]
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'shipment_number'],
                condition=models.Q(shipment_number__isnull=False) & ~models.Q(shipment_number=''),
                name='customer_shipment_tenant_number_uniq',
            ),
        ]

    @classmethod
    def generate_shipment_number(cls, tenant=None):
        """Auto-generate shipment number: SHP-YYYY-######."""
        from Tracker.utils.sequences import generate_next_sequence

        year = plant_year(tenant)   # the plant's year, not UTC's
        return generate_next_sequence(
            queryset=cls.objects,
            number_field='shipment_number',
            prefix=f"SHP-{year}-",
            padding=6,
            tenant=tenant,
        )

    def save(self, *args, **kwargs):
        """Auto-fill shipment_number on creation, then persist."""
        if not self.shipment_number:
            self.shipment_number = self.generate_shipment_number(self.tenant)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.shipment_number or 'SHP'} → {self.customer}"

class CustomerReturn(SecureModel):
    """A shipped unit the customer sent back (RMA): new work on a known unit, never an
    un-shipment (user rulings 2026-11-30).

    The shipped row is never touched — its status, work order, shipment and CoC stand,
    so every delivery figure stays as it was. Receiving the return makes a new row for
    the same unit (`returned_part`: same serial and part type, `returned_from` the
    shipped row) on its own work order, held under an NCR naming the customer's
    complaint; the work and decisions happen on that row. Its life tracking moves with
    it. How the return ends is read from where the returned unit ends — shipped again,
    scrapped, returned unrepaired (RMA_CLOSED, no CoC), or into stock
    (services/qms/customer_return.outcome).
    """

    return_number = models.CharField(
        max_length=100, blank=True,
        help_text="Auto-generated, tenant-unique (RMA-YYYY-####).",
    )
    customer = models.ForeignKey(
        Companies, on_delete=models.PROTECT, related_name='customer_returns',
        help_text="Who sent it back.",
    )
    customer_reference = models.CharField(
        max_length=120, blank=True,
        help_text="The customer's own RMA or complaint number.",
    )
    complaint = models.TextField(help_text="What the customer says is wrong.")
    original_part = models.ForeignKey(
        'Tracker.Parts', on_delete=models.PROTECT, related_name='customer_returns',
        help_text="The unit as it shipped — left exactly as it was.",
    )
    original_shipment = models.ForeignKey(
        CustomerShipment, null=True, blank=True, on_delete=models.PROTECT,
        related_name='returns',
        help_text="The shipment it went out on, as recorded at receipt.",
    )
    returned_part = models.OneToOneField(
        'Tracker.Parts', on_delete=models.PROTECT, related_name='customer_return',
        help_text="The unit as it came back: the row its return work happens on.",
    )
    work_order = models.ForeignKey(
        'Tracker.WorkOrder', on_delete=models.PROTECT, related_name='customer_returns',
        help_text="The work order the returned unit is worked on.",
    )
    ncr = models.ForeignKey(
        'Tracker.NCR', on_delete=models.PROTECT, related_name='customer_returns',
        help_text="The nonconformance that holds it, raised or adopted at receipt.",
    )
    received_at = models.DateTimeField(default=timezone.now)
    received_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='customer_returns_received',
    )
    receipt_report = models.OneToOneField(
        'Tracker.QualityReports', null=True, blank=True, on_delete=models.PROTECT,
        related_name='customer_return_receipt',
        help_text="The FAIL record filed at receipt, which holds the unit under its NCR. A "
                  "field failure, not the RMA step's own: kept out of first-pass yield and "
                  "step defect rates (user ruling 2026-11-30).",
    )

    STATUS_CHOICES = [('OPEN', 'Open'), ('CLOSED', 'Closed')]
    OUTCOME_CHOICES = [
        ('SHIPPED_AGAIN', 'Shipped again'),
        ('SCRAPPED', 'Scrapped'),
        ('RETURNED_UNREPAIRED', 'Returned unrepaired'),
        ('TO_STOCK', 'Into stock'),
        ('CANCELLED', 'Cancelled'),
    ]
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='OPEN')
    outcome = models.CharField(
        max_length=24, choices=OUTCOME_CHOICES, blank=True,
        help_text="How it ended — set once, by the event that ended its unit "
                  "(services/qms/customer_return.settle).",
    )
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Customer Return'
        verbose_name_plural = 'Customer Returns'
        ordering = ['-received_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'return_number'],
                condition=models.Q(return_number__isnull=False) & ~models.Q(return_number=''),
                name='customer_return_tenant_number_uniq',
            ),
        ]

    @classmethod
    def generate_return_number(cls, tenant=None):
        """Auto-generate return number: RMA-YYYY-####."""
        from Tracker.utils.sequences import generate_next_sequence

        year = plant_year(tenant)   # the plant's year, not UTC's
        return generate_next_sequence(
            queryset=cls.objects,
            number_field='return_number',
            prefix=f"RMA-{year}-",
            padding=4,
            tenant=tenant,
        )

    def save(self, *args, **kwargs):
        """Auto-fill return_number on creation, then persist."""
        if not self.return_number:
            self.return_number = self.generate_return_number(self.tenant)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.return_number or 'RMA'



class OrdersStatus(models.TextChoices):
    RFI = 'RFI', 'RFI'
    PENDING = 'PENDING', "Pending"
    IN_PROGRESS = 'IN_PROGRESS', "In progress"
    COMPLETED = 'COMPLETED', "Completed"
    ON_HOLD = 'ON_HOLD', "On hold"
    CANCELLED = 'CANCELLED', "Cancelled"



class OrderViewer(models.Model):
    """
    Through model tracking who can view an order and how they were granted access.

    Supports portal feature where customers can view order status.
    Tracks invitation metadata for audit trail.
    """
    class InvitationType(models.TextChoices):
        DIRECT = 'DIRECT', 'Direct Invitation'
        COMPANY = 'COMPANY', 'Company Member'
        STAFF = 'STAFF', 'Staff Assigned'

    order = models.ForeignKey('Orders', on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)

    invitation_type = models.CharField(max_length=20, choices=InvitationType.choices, default=InvitationType.DIRECT)
    invited_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='order_invitations_sent')
    invited_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True, help_text="Optional expiration for temporary access")

    class Meta:
        unique_together = ['order', 'user']

    def __str__(self):
        return f"{self.user} can view {self.order}"

    @property
    def is_expired(self):
        if not self.expires_at:
            return False
        return timezone.now() > self.expires_at


class MilestoneTemplate(SecureModel):
    """
    Tenant-defined ordered sequence of business milestones.

    Milestones track where an order is in the business process — from inquiry to delivery.
    This is a universal manufacturing concept (APQP gates, design reviews, phase gates)
    that exists independent of any CRM integration.

    Each tenant can have multiple templates for different order types:
      - "Standard Order Process": Quote → PO → Engineering → Production → Ship
      - "APQP Process": Planning → Design → Process Dev → Validation → Production
      - "Repair Process": Receive → Evaluate → Quote → Repair → Ship
    """

    _is_versioned = True  # engineering judgment

    name = models.CharField(max_length=100)
    """Template name (e.g., 'Standard Order Process', 'APQP Process')."""

    description = models.TextField(blank=True)
    """Optional description of when this template is used."""

    is_default = models.BooleanField(
        default=False,
        help_text="Default template for new orders in this tenant"
    )

    class Meta:
        verbose_name = 'Milestone Template'
        verbose_name_plural = 'Milestone Templates'
        ordering = ['-is_default', 'name']
        constraints = [
            # Partial: only enforced for current versions so historical
            # versions can coexist with the same (tenant, name).
            models.UniqueConstraint(
                fields=['tenant', 'name'],
                condition=models.Q(is_current_version=True),
                name='milestone_template_tenant_name_uniq',
            ),
        ]

    def __str__(self):
        return self.name

    def create_new_version(self, *, user=None, change_description=None, **field_updates):
        """Thin wrapper — delegates to `services.mes.milestone_template.create_new_milestone_template_version`."""
        from Tracker.services.mes.milestone_template import create_new_milestone_template_version
        return create_new_milestone_template_version(
            self, user=user, change_description=change_description, **field_updates,
        )


class Milestone(SecureModel):
    """
    A single milestone within a template.

    Ordered by display_order — represents a checkpoint in the business process.
    Not to be confused with Steps (shop floor operations) or OrdersStatus (state like On Hold).
    """
    template = models.ForeignKey(
        MilestoneTemplate, on_delete=models.CASCADE, related_name='milestones'
    )
    """Which template this milestone belongs to."""

    name = models.CharField(max_length=100)
    """Internal name (e.g., 'Gate Two - Design Review', 'PO Received')."""

    customer_display_name = models.CharField(
        max_length=100, blank=True,
        help_text="Customer-facing name (e.g., 'Design Review' instead of 'Gate Two - Design Review'). Falls back to name if blank."
    )

    display_order = models.IntegerField(default=0)
    """Position in the milestone sequence. Lower = earlier in the process."""

    description = models.TextField(blank=True)
    """Optional description of what this milestone represents or requires."""

    is_active = models.BooleanField(
        default=True,
        help_text="Whether this milestone counts as 'active/in progress' for filtering. "
                  "Set to False for terminal milestones like 'Closed' or 'Cancelled'."
    )

    class Meta:
        verbose_name = 'Milestone'
        verbose_name_plural = 'Milestones'
        ordering = ['template', 'display_order']
        constraints = [
            models.UniqueConstraint(
                fields=['template', 'display_order'],
                name='milestone_template_order_uniq'
            ),
        ]

    def __str__(self):
        return self.name

    def get_display_name(self):
        """Return customer_display_name if set, otherwise name."""
        return self.customer_display_name or self.name


class Orders(SecureModel):
    """
    Represents a production or delivery order submitted by a customer.

    Orders define the high-level context for a batch of parts tied to a customer and company.
    Supports lifecycle tracking via status, estimated deadlines, and soft-archiving for traceability.
    """

    order_number = models.CharField(
        max_length=20,
        blank=True,
        help_text="Auto-generated internal order number: ORD-YYYY-####"
    )
    """Internal order number for consistent reference, auto-generated on creation."""

    name = models.CharField(max_length=200)
    """Internal or customer-facing name for the order."""

    customer_note = models.TextField(null=True, blank=True)
    """Structured timeline of notes. Format: [timestamp | user | visibility]\\nmessage\\n---"""

    documents = GenericRelation('Tracker.Documents')
    """Optional documents associated with this order."""

    customer = models.ForeignKey('User', on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='customer_orders')
    """Optional link to the user who submitted or is responsible for the order."""

    viewers = models.ManyToManyField(
        'User', through='OrderViewer', through_fields=('order', 'user'),
        blank=True, related_name='viewable_orders'
    )
    """Additional users who can view this order (invited by customer or staff)."""

    company = models.ForeignKey('Companies', on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')
    """Company the order is associated with (usually customer company)."""

    estimated_completion = models.DateField(null=True, blank=True)
    """Optional expected date of completion for this order."""

    # The first promised date, kept once the date first moves (a DateField, like
    # estimated_completion, so the two compare as dates). Stamped by
    # services/mes/orders.note_completion_change, never set by hand.
    original_completion_date = models.DateField(null=True, blank=True)

    order_status = models.CharField(max_length=50, choices=OrdersStatus.choices, default=OrdersStatus.PENDING)
    """Current status of the order used to track its lifecycle."""

    # Business milestone tracking
    current_milestone = models.ForeignKey(
        'Milestone', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='orders'
    )
    """Current business milestone for this order. Set manually or synced from CRM/ERP integration."""

    # HubSpot Integration Fields (DEPRECATED — being migrated to integrations app + milestones)
    current_hubspot_gate = models.ForeignKey("ExternalAPIOrderIdentifier", blank=True, null=True,
                                             on_delete=models.SET_NULL)
    """Optional field to track HubSpot pipeline status or stage."""

    hubspot_deal_id = models.CharField(max_length=60, null=True, blank=True, db_index=True)
    """HubSpot deal ID - NULL if order was created locally, not from HubSpot. Unique per tenant."""

    last_synced_hubspot_stage = models.CharField(max_length=100, null=True, blank=True)
    """Cached stage name from last sync."""

    hubspot_last_synced_at = models.DateTimeField(null=True, blank=True)
    """When this order was last synced from HubSpot - NULL if never synced or not a HubSpot order."""

    destroy_unreturned_units = models.BooleanField(
        default=False,
        help_text="Units on this order that are not returned to the customer must be "
                  "destroyed (the customer's contract). Every unit on the order inherits it.")
    """Contract destruction: a unit its customer releases is destroyed, never
    harvested, and the destruction is recorded."""

    completed_by_hand = models.BooleanField(
        default=False,
        help_text="Someone set this order Completed (a short accepted, say): no automatic "
                  "recheck reopens it; only new demand — a new line, new work — does.")

    class Meta:
        verbose_name = 'Order'
        indexes = [
            models.Index(fields=['order_status', 'created_at'], name='orders_status_created_idx'),
            models.Index(fields=['customer', 'order_status'], name='orders_customer_status_idx'),
            models.Index(fields=['company', 'order_status'], name='orders_company_status_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'order_number'],
                condition=models.Q(order_number__isnull=False) & ~models.Q(order_number=''),
                name='orders_tenant_number_uniq'
            ),
            models.UniqueConstraint(
                fields=['tenant', 'hubspot_deal_id'],
                condition=models.Q(hubspot_deal_id__isnull=False) & ~models.Q(hubspot_deal_id=''),
                name='orders_tenant_hubspot_deal_uniq'
            ),
        ]

    @property
    def is_ended(self) -> bool:
        """COMPLETED or CANCELLED (order_status_meaning.ORDER_ENDED)."""
        return self.order_status in order_status_meaning.ORDER_ENDED

    def save(self, *args, **kwargs):
        # Auto-generate order_number on creation
        if not self.order_number:
            self.order_number = self.generate_order_number(self.tenant)

        super().save(*args, **kwargs)

        # TODO: Remove legacy HubSpot push logic after Phase 5 cleanup.
        # Push to HubSpot is now handled by post_save signal on HubSpotOrderLink
        # (integrations/signals.py). This legacy code stays during transition for
        # orders that still use current_hubspot_gate directly.
        # if is_update and self._should_push_to_hubspot(old_stage):
        #     from Tracker.tasks import update_hubspot_deal_stage_task
        #     update_hubspot_deal_stage_task.delay(
        #         self.hubspot_deal_id,
        #         self.current_hubspot_gate.id,
        #         self.id
        #     )

    @classmethod
    def generate_order_number(cls, tenant=None):
        """
        Generate a unique order number with race-condition protection.
        Format: ORD-YYYY-#### (e.g., ORD-2026-0001)
        """
        from django.utils import timezone
        from Tracker.utils.sequences import generate_next_sequence

        year = plant_year(tenant)   # the plant's year, not UTC's
        prefix = f"ORD-{year}-"
        return generate_next_sequence(
            queryset=cls.objects,
            number_field='order_number',
            prefix=prefix,
            padding=4,
            tenant=tenant
        )

    def get_step_distribution(self, exclude_completed=True):
        """Get distribution of parts across steps for this order"""
        from django.db.models import Count

        queryset = self.parts.all()
        if exclude_completed:
            # Units still in the work: an ended one (shipped, in stock, scrapped…) isn't
            # at a step any more — COMPLETED alone would leave them counted there.
            queryset = queryset.exclude(part_status__in=status_meaning.ENDED)

        step_counts = queryset.values("step_id").annotate(count=Count("id"))

        step_id_to_name = {
            step.id: step.name
            # tenant-safe: step_ids sourced from self.parts (already tenant-scoped);
            # .objects would require a ContextVar not always set on superuser paths.
            for step in Steps.unscoped.filter(
                id__in=[s["step_id"] for s in step_counts]
            )
        }

        return [{"id": step["step_id"], "name": step_id_to_name.get(step["step_id"], f"Step {step['step_id']}"),
                 "count": step["count"]} for step in step_counts]

    # TODO: Remove push_to_hubspot and _should_push_to_hubspot after Phase 5 cleanup.
    # Push logic is now on integrations/signals.py (post_save on HubSpotOrderLink).
    def push_to_hubspot(self):
        """DEPRECATED — use integrations app signal instead."""
        pass

    def _should_push_to_hubspot(self, old_stage):
        """DEPRECATED — use integrations app signal instead."""
        return False

    def get_gate_info(self):
        """
        Get milestone/gate progress information for customer display.

        Reads from current_milestone (native model). Falls back to current_hubspot_gate
        (legacy inline field) during transition.

        Returns dict with current gate info and progress through active milestones,
        or None if no milestone/gate is set.
        """
        # Try native milestone first
        if self.current_milestone:
            return self._gate_info_from_milestone()

        # Fallback to legacy HubSpot inline field during transition
        if self.current_hubspot_gate:
            return self._gate_info_from_hubspot_legacy()

        return None

    def _gate_info_from_milestone(self):
        """Build gate_info from native Milestone model."""
        milestone = self.current_milestone
        all_milestones = list(
            milestone.template.milestones.filter(is_active=True).order_by('display_order')
        )

        current_index = None
        for idx, m in enumerate(all_milestones):
            if m.id == milestone.id:
                current_index = idx
                break

        result = {
            'current_gate_name': milestone.get_display_name(),
            'current_gate_full_name': milestone.name,
            'is_in_progress': milestone.is_active,
            'gates': [],
        }

        for idx, m in enumerate(all_milestones):
            gate_data = {
                'name': m.get_display_name(),
                'full_name': m.name,
                'is_current': m.id == milestone.id,
                'is_completed': current_index is not None and idx < current_index,
            }
            result['gates'].append(gate_data)

        if milestone.is_active and current_index is not None and len(all_milestones) > 0:
            result['current_position'] = current_index + 1
            result['total_gates'] = len(all_milestones)
            result['progress_percent'] = round(((current_index + 1) / len(all_milestones)) * 100, 1)

        return result

    def _gate_info_from_hubspot_legacy(self):
        """TODO: Remove after Phase 5 cleanup. Build gate_info from legacy HubSpot inline fields."""
        current_gate = self.current_hubspot_gate
        current_gate_name = current_gate.get_customer_display_name()

        # tenant-safe: pipeline_id sourced from self.current_hubspot_gate (already tenant-scoped)
        active_gates = ExternalAPIOrderIdentifier.objects.filter(
            pipeline_id=current_gate.pipeline_id,
            include_in_progress=True
        ).order_by('display_order')

        result = {
            'current_gate_name': current_gate_name,
            'current_gate_full_name': current_gate.stage_name,
            'is_in_progress': current_gate.include_in_progress,
            'gates': [],
        }

        current_index = None
        for idx, gate in enumerate(active_gates):
            gate_data = {
                'name': gate.get_customer_display_name(),
                'full_name': gate.stage_name,
                'is_current': gate.id == current_gate.id,
                'is_completed': False,
            }
            if gate.id == current_gate.id:
                current_index = idx
            result['gates'].append(gate_data)

        if current_index is not None:
            for i in range(current_index):
                result['gates'][i]['is_completed'] = True

        if current_gate.include_in_progress and current_index is not None:
            try:
                result['current_position'] = current_index + 1
                result['total_gates'] = len(active_gates)
                result['progress_percent'] = round(((current_index + 1) / len(active_gates)) * 100, 1)
            except ZeroDivisionError:
                pass

        return result

    def bulk_increment_parts_at_step(self, step_id, operator=None):
        """Increment all parts at a specific step, as `operator` — who the step's
        material is drawn by (without one nothing can be drawn)."""
        try:
            target_step = Steps.objects.get(id=step_id)
        except Steps.DoesNotExist:
            raise ValueError(f"Step with id {step_id} does not exist")

        parts_to_advance = self.parts.live().filter(step=target_step)
        advanced = 0

        import logging
        logger = logging.getLogger(__name__)

        for part in parts_to_advance:
            try:
                result = part.increment_step(operator=operator)
                # What advance_part_step returns when the part moved on — must match the
                # actual return values or a bulk advance reads "0 advanced" while the
                # parts had gone. "marked_ready" waits for its lot: not moved.
                if result in ("advanced", "completed", "escalated"):
                    advanced += 1
            except Exception as e:
                logger.warning(
                    f"Failed to increment part {part.id} in bulk operation: {e}",
                    exc_info=True
                )
                continue  # Skip failed parts, continue with others

        return {"advanced": advanced, "total": parts_to_advance.count()}

    def bulk_remove_parts(self, part_ids):
        """Thin wrapper — delegates to `services.mes.orders.remove_parts_from_order`."""
        from Tracker.services.mes.orders import remove_parts_from_order
        return {"removed": remove_parts_from_order(self, part_ids)}

    def get_process_stages(self):
        """
        Get stage progression for order based on parts' current steps.

        Uses edge-based traversal (following DEFAULT edges) to order steps.
        Determines completion based on current part positions, not transition history.

        Returns:
            List of stage dicts with: name, is_completed, is_current, step_id, order
        """
        if not self.parts.exists():
            return []

        # Get the process from the work order
        work_orders = self.related_orders.filter(archived=False).select_related('process')
        if not work_orders.exists():
            return []

        first_wo = work_orders.first()
        if not first_wo or not first_wo.process:
            return []

        process = first_wo.process

        # Get ordered steps via edge traversal (happy path)
        ordered_steps = self._get_ordered_steps_via_edges(process)

        if not ordered_steps:
            # Fallback to ProcessStep.order if no edges defined
            process_steps = ProcessStep.objects.filter(
                process=process
            ).select_related('step').order_by('order')
            ordered_steps = [(ps.step, ps.order) for ps in process_steps]

        if not ordered_steps:
            return []

        # Build step_id -> order mapping for this process
        step_order_map = {step.id: order for step, order in ordered_steps}

        # The order's units still at a step: any ended one isn't (status table — shipped,
        # stocked and installed units read as "at" their last step; pattern search 12/17, 6).
        active_parts = self.parts.select_related('step').exclude(
            part_status__in=status_meaning.ENDED
        )
        total_active = active_parts.count()

        # Count parts at each step and track min/max order positions
        parts_at_step = {}  # step_id -> count
        max_part_order = -1  # Track furthest step any part has reached

        for part in active_parts:
            if part.step_id:
                parts_at_step[part.step_id] = parts_at_step.get(part.step_id, 0) + 1
                step_order = step_order_map.get(part.step_id)
                if step_order is not None and step_order > max_part_order:
                    max_part_order = step_order

        # Also check completed parts to see how far the order has progressed
        completed_count = self.parts.filter(part_status__in=status_meaning.PROGRESS_DONE).count()
        if completed_count > 0:
            # Some parts completed the entire workflow
            max_part_order = max(max_part_order, len(ordered_steps))

        stages = []
        for step, order in ordered_steps:
            # is_current: At least one active part is at this step
            is_current = step.id in parts_at_step and parts_at_step[step.id] > 0

            # is_completed: No active parts at this step AND parts have progressed past it
            # A step is completed if it has no active parts and max_part_order > this order
            is_completed = not is_current and order < max_part_order

            stages.append({
                "name": step.name,
                "is_completed": is_completed,
                "is_current": is_current,
                "step_id": step.id,
                "order": order
            })

        return stages

    def _get_ordered_steps_via_edges(self, process):
        """
        Get steps in order by traversing DEFAULT edges from entry point.

        Returns list of (step, order) tuples, or empty list if no edges defined.
        """
        # Get entry step
        entry_ps = process.get_entry_process_step()   # entry point, else first by order
        if not entry_ps:
            return []

        # Get all default edges for this process
        edges = list(process.step_edges.filter(
            edge_type=EdgeType.DEFAULT
        ).select_related('from_step', 'to_step'))

        if not edges:
            return []

        # Build adjacency: from_step_id -> to_step
        next_step_map = {edge.from_step_id: edge.to_step for edge in edges}

        # Traverse from entry point following default edges
        ordered = []
        current = entry_ps.step
        visited = set()
        order = 0

        while current and current.id not in visited:
            visited.add(current.id)
            ordered.append((current, order))
            order += 1
            current = next_step_map.get(current.id)

        return ordered

    def get_detailed_stage_info(self):
        """
        Get detailed stage information with sampling data.

        Extends get_process_stages() with sampling information per step.
        """
        stages = self.get_process_stages()

        # Enhance with sampling information
        for stage in stages:
            step_id = stage['step_id']

            parts_at_step = self.parts.live().filter(step_id=step_id)
            sampled_parts = parts_at_step.filter(requires_sampling=True)
            total_at_step = parts_at_step.count()

            stage['sampling_info'] = {
                'total_parts': total_at_step,
                'sampled_parts': sampled_parts.count(),
                'sampling_rate': (sampled_parts.count() / total_at_step * 100) if total_at_step > 0 else 0
            }

        return stages

    # =========================================================================
    # NOTES TIMELINE METHODS
    # =========================================================================

    def add_note(self, user, message, visibility='VISIBLE'):
        """Thin wrapper — delegates to `services.mes.orders.add_order_note`."""
        from Tracker.services.mes.orders import add_order_note
        return add_order_note(self, user, message, visibility=visibility)

    def get_latest_note(self, customer_view=False):
        """Get the most recent note."""
        notes = self.get_notes(customer_view=customer_view)
        return notes[0] if notes else None

    def get_notes(self, customer_view=False):
        """Parse all notes from the timeline."""
        if not self.customer_note:
            return []

        notes = []
        for block in self.customer_note.split('\n---\n'):
            lines = block.strip().split('\n', 1)
            if lines[0].startswith('[') and ']' in lines[0]:
                parts = lines[0][1:lines[0].index(']')].split(' | ')
                if len(parts) == 3:
                    note = {
                        'timestamp': parts[0],
                        'user': parts[1],
                        'visibility': parts[2],
                        'message': lines[1] if len(lines) > 1 else ''
                    }
                    if not customer_view or note['visibility'].upper() == 'VISIBLE':
                        notes.append(note)
            elif block.strip():
                # Legacy format - treat as visible note
                notes.append({'timestamp': None, 'user': 'Unknown', 'visibility': 'VISIBLE', 'message': block.strip()})

        return notes


class WorkOrderStatus(models.TextChoices):
    PENDING = 'PENDING', "Pending"
    IN_PROGRESS = 'IN_PROGRESS', "In progress"
    COMPLETED = 'COMPLETED', "Completed"
    ON_HOLD = 'ON_HOLD', "On hold"
    CANCELLED = 'CANCELLED', "Cancelled"

    def __str__(self):
        """Returns the order name for human-readable use in admin or logs."""
        return self.name


class OrderLineStatus(models.TextChoices):
    OPEN = 'OPEN', "Open"
    CANCELLED = 'CANCELLED', "Cancelled"


class OrderLine(SecureModel):
    """One thing a customer asked for: a part type, a quantity, and a date.

    `Orders` records the customer engagement — who, which company, the milestone, the
    documents — but it never recorded the DEMAND. There was nowhere to say "customer X
    wants 50 of type Y by date Z", so quantity and part type existed only on a
    WorkOrder, i.e. only after somebody had already decided by hand what to build. An
    order could be attached to work after the fact; it could not become work.

    That is what a line is for, and why header-plus-lines is the ERP norm rather than
    an ambition: one order routinely covers several part types with different
    quantities and different dates, and a single set of fields on the header cannot
    hold that.

    Deliberately ADDITIVE. `WorkOrder.related_order` still works and is still what
    `cascade_order_status` reads; existing orders simply have no lines. Nothing is
    backfilled, because inferring a line from the work orders somebody already created
    would be inventing demand that was never recorded and then presenting it as though
    the customer had asked for it.

    Not versioned: demand is a transactional record, not a controlled specification.
    Changes are tracked by django-auditlog like any other operational row.
    """

    order = models.ForeignKey(
        Orders, on_delete=models.CASCADE, related_name='lines')
    line_number = models.PositiveIntegerField(
        help_text="Position on the order, as the customer's paperwork numbers it.")

    part_type = models.ForeignKey(
        'Tracker.PartTypes', on_delete=models.PROTECT, related_name='order_lines')
    quantity = models.PositiveIntegerField()

    # Per LINE, not per order. Two lines on one order routinely ship on different
    # dates, and the header's `estimated_completion` cannot express that.
    due_date = models.DateField(null=True, blank=True)

    # How the customer is served on this line (2026-11-03). A new build, or remanufacture
    # of the customer's own unit — repair & return, or an exchange from stock against
    # their core — with the same modes a core carries. Set when the line is entered, so
    # a reman line never uses up the NEW-BUILD forecast, from entry rather than from the
    # day its cores arrive (an exchange's core may arrive after the due date).
    fulfilment = models.CharField(
        max_length=20, default='NEW_BUILD',
        choices=[('NEW_BUILD', 'New build'), *FULFILMENT_MODE_CHOICES],
        help_text="New build, or remanufacture of the customer's unit (repair & return / "
                  "exchange). Reman lines don't use up the new-build forecast.")

    status = models.CharField(
        max_length=20, choices=OrderLineStatus.choices,
        default=OrderLineStatus.OPEN)
    notes = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Order Line'
        verbose_name_plural = 'Order Lines'
        ordering = ['order', 'line_number']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'order', 'line_number'],
                name='unique_order_line_number',
            ),
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0),
                name='orderline_quantity_positive',
            ),
        ]
        indexes = [models.Index(fields=['tenant', 'status', 'due_date'])]

    def __str__(self):
        return f"{self.order.order_number} L{self.line_number}: {self.quantity} × {self.part_type}"

    @property
    def planned_quantity(self) -> int:
        """Units already covered by work orders pegged to this line.

        Cancelled work orders don't count — they cover nothing — so cancelling a job
        returns its units to the line's remaining demand rather than leaving the line
        looking satisfied by work that will never run. A short-closed work order counts
        less the units its closer chose to give back.

        Also covered: a unit received FOR the order (`Parts.order`) of this line's type
        that is already being worked on some other work order — a repair-and-return core
        torn down and rebuilt on its teardown WO. Planning the line again would build a
        second unit for one the customer sent. Those units belong to the order, not to a
        line, so they are dealt out ONCE across the order's live lines of this part type,
        in line order, each taking what its work orders leave uncovered — counted against
        every line, a mixed order read as covered twice over (the Ship lane deals the same
        way, so the two agree).
        """
        from Tracker.services.mes.order_line import wo_covers

        def _pegged(line) -> int:
            # What each of its work orders covers (order_line.wo_covers, the one home).
            # tenant-safe: reverse FK from an in-tenant OrderLine row.
            return sum(wo_covers(wo) for wo in line.work_orders.filter(archived=False))

        pegged = _pegged(self)
        from Tracker.services.mes.order_book import deal_to_lines, linked_units, unit_cutoff, unit_fulfilment
        # tenant-safe: reverse FK from an in-tenant Orders row.
        # The one owed-back rule — except a unit destroyed at the customer's instruction,
        # which fulfils its line (destroyed_for_customer_q).
        pool = list(linked_units(self.order.parts.filter(archived=False, part_type_id=self.part_type_id))
                    .exclude(Parts.wont_ship_back_q() & ~Parts.destroyed_for_customer_q())
                    .select_related('core_role', 'work_order').order_by('ERP_id'))
        if not pool:
            return pegged
        # Dealt by the one deal the order page and Shipping card use (deal_to_lines).
        # tenant-safe: reverse FK from an in-tenant Orders row.
        lines = list(self.order.lines.filter(archived=False, part_type_id=self.part_type_id)
                     .exclude(status=OrderLineStatus.CANCELLED))
        covered = {ln.pk: (pegged if ln.pk == self.pk else _pegged(ln)) for ln in lines}
        dealt = deal_to_lines(lines, [(p, p.part_type_id, unit_fulfilment(p), unit_cutoff(p)) for p in pool],
                              covered)
        return pegged + len(dealt.get(self.pk, []))

    @property
    def is_reman(self) -> bool:
        return self.fulfilment != 'NEW_BUILD'

    @property
    def remaining_quantity(self) -> int:
        """Demand not yet turned into work. Zero once the line is fully planned."""
        return max(0, self.quantity - self.planned_quantity)


class VolumeForecast(SecureModel):
    """Expected volume of one part type in one month: the demand nobody has ordered yet.

    By part type only — no customer — and new builds only (2026-11-02). Firm orders and
    RFI deals CONSUME it: planning takes max(forecast, firm + tentative) for the part
    type and month, so a forecast already met by orders adds nothing, and the outlook
    shows the unclaimed remainder apart.

    One row per (part type, month), upserted by the forecast sheet and the grid; a
    cleared cell is archived rather than deleted, so the audit trail keeps what the
    forecast said. Not versioned: a forecast is a planning input revised every month,
    not a controlled specification.
    """

    part_type = models.ForeignKey(
        'Tracker.PartTypes', on_delete=models.PROTECT, related_name='volume_forecasts')
    # Always the first of the month — the month is the unit, not a day in it.
    month = models.DateField()
    quantity = models.PositiveIntegerField()

    class Meta:
        verbose_name = 'Volume Forecast'
        verbose_name_plural = 'Volume Forecasts'
        ordering = ['part_type', 'month']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'part_type', 'month'],
                condition=models.Q(archived=False),
                name='unique_live_volume_forecast',
            ),
        ]

    def __str__(self):
        return f"{self.part_type} {self.month:%Y-%m}: {self.quantity}"


class WorkOrderPriority(models.IntegerChoices):
    """Priority levels for work orders. Lower number = higher priority."""
    URGENT = 1, "Urgent"
    HIGH = 2, "High"
    NORMAL = 3, "Normal"
    LOW = 4, "Low"


class WorkOrderSplitReason(models.TextChoices):
    QUANTITY = 'QUANTITY', 'Quantity'
    OPERATION = 'OPERATION', 'Operation'
    REWORK = 'REWORK', 'Rework'


class LiveRowsQuerySet(SecureQuerySet):
    """Which rows count as there, in one home (CLAUDE.md: a "which rows count" rule lives
    on the model) — for WorkOrder and Parts. Inherits tenant scoping and the rest."""

    def live(self):
        """Not deleted (archived). A deleted work order or unit isn't one: it held its
        order open, and was offered as a short-close target (shop-floor close-out,
        2026-12-09)."""
        return self.filter(archived=False)


def _live_queryset(qs):
    return LiveRowsQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class LiveRowsManager(SecureManager):
    """SecureManager (tenant-scoped) whose querysets carry LiveRowsQuerySet's rule."""

    def get_queryset(self):
        return _live_queryset(super().get_queryset())

    def live(self):
        return self.get_queryset().live()


class UnscopedLiveRowsManager(UnscopedSecureManager):
    """`unscoped` / `all_tenants` — and the default and related managers — with the rule."""

    def get_queryset(self):
        return _live_queryset(super().get_queryset())

    def live(self):
        return self.get_queryset().live()


class WorkOrderQuerySet(LiveRowsQuerySet):
    """A work order's row rules (pattern search 12/17, batch 58): live (above), and
    whether it's ended or still open (ON_HOLD included) — order_status_meaning's sets."""

    def open(self):
        """Live and not ended (an order on hold is open)."""
        return self.live().filter(workorder_status__in=order_status_meaning.WO_OPEN)

    def ended(self):
        return self.filter(workorder_status__in=order_status_meaning.WO_ENDED)


def _work_order_queryset(qs):
    return WorkOrderQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class WorkOrderManager(LiveRowsManager):
    def get_queryset(self):
        return _work_order_queryset(super().get_queryset())

    def open(self):
        return self.get_queryset().open()

    def ended(self):
        return self.get_queryset().ended()


class UnscopedWorkOrderManager(UnscopedLiveRowsManager):
    def get_queryset(self):
        return _work_order_queryset(super().get_queryset())

    def open(self):
        return self.get_queryset().open()

    def ended(self):
        return self.get_queryset().ended()


class WorkOrder(SecureModel):
    """
    Represents a production Work Order derived from a customer Order.

    Work Orders are internal job assignments typically associated with a factory operator.
    Each is traceable to its parent `Orders` record and includes both estimated and actual
    timing data for operational tracking and audit.

    This model supports lifecycle management via statuses and soft notes fields.
    """

    # The same managers as every SecureModel, carrying WorkOrderQuerySet's rules
    # (`.live()`, `.open()`, `.ended()`).
    objects = WorkOrderManager()
    unscoped = UnscopedWorkOrderManager()
    all_tenants = UnscopedWorkOrderManager()

    workorder_status = models.CharField(max_length=50, choices=WorkOrderStatus.choices, default=WorkOrderStatus.PENDING)
    """Current status of the work order (e.g., in progress, completed)."""

    priority = models.IntegerField(
        choices=WorkOrderPriority.choices,
        default=WorkOrderPriority.NORMAL,
        help_text="Work order priority. Lower number = higher priority for scheduling."
    )
    """Priority level for scheduling and queue ordering."""

    quantity = models.IntegerField(default=1)
    """Parts STARTED for this work order (grossed up for expected scrap when planned
    with yield). See `target_good_quantity` for the number of GOOD parts owed."""

    target_good_quantity = models.IntegerField(
        null=True, blank=True,
        help_text="The number of GOOD parts this work order owes (the ordered quantity, "
                  "before yield gross-up). `quantity` is what was started to hit it. "
                  "Make-up planning tops parts back up to this when actual scrap outruns "
                  "the expected gross-up. Null on legacy WOs (falls back to `quantity`).")
    """Ordered good-part count; make-up planning replaces scrap to keep parts alive up to it."""

    optional_usage_passes = models.JSONField(
        default=dict, blank=True,
        help_text="Units that have left a step drawing an optional BOM line at its usage "
                  "%, keyed '<bom line id>:<step id>' — the running count the rate draw "
                  "rounds against (services/mes/optional_usage). Kept here because not "
                  "every path leaves a step execution to count.")

    documents = GenericRelation('Tracker.Documents')
    """Optional document relating to this Work Order"""

    ERP_id = models.CharField(max_length=50)
    """External ERP identifier used to sync or reference the work order."""

    related_order = models.ForeignKey('Orders', on_delete=models.PROTECT, related_name='related_orders', null=True,
                                      blank=True)
    """The customer-facing order this work order is derived from."""

    order_line = models.ForeignKey(
        'OrderLine', on_delete=models.PROTECT, related_name='work_orders',
        null=True, blank=True,
        help_text="The demand line this job satisfies. Narrower than `related_order`: "
                  "an order says which customer, a line says which of their requests "
                  "and how many of it are still unplanned.")
    """The `OrderLine` this work order was planned against, when it was planned from one.

    Kept ALONGSIDE `related_order` rather than replacing it. `related_order` is read by
    `cascade_order_status`, set by CSV import and by the work-order form, and carried by
    every seeded fixture; repointing it would be a migration across all of that for no
    gain, since a line already knows its order. A job planned from a line sets both."""

    process = models.ForeignKey('Processes', on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='work_orders')
    """The manufacturing process this work order follows. Locked at creation for version control."""

    expected_start = models.DateField(null=True, blank=True)
    """Projected calendar date this work order is scheduled to start."""

    # --- Release gate (only consulted when OptimizationConfig.release_mode is MANUAL) ---
    released_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text="When a planner authorized this work order for scheduling. Null = "
                  "not released. Only gates the solver under release_mode=MANUAL; "
                  "under AUTO it is recorded when set but never filters.")
    """Timestamp of planner release; the scheduler's admission gate under MANUAL mode."""

    released_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
        help_text="Who released it. Kept for the audit trail even after un-release.")
    """The planner who released this work order."""

    release_override_reason = models.TextField(
        blank=True, default='',
        help_text="Recorded justification when a work order was released despite a "
                  "failing readiness check. Blank when it released clean. The gate is "
                  "advisory by design — a planner who knows the shortage is covered "
                  "must be able to proceed, but the override is on the record.")
    """Why the planner released over a failing readiness check (blank if it passed)."""

    expected_completion = models.DateField(null=True, blank=True)
    """Projected calendar date by which the work order should be complete."""

    expected_duration = models.DurationField(null=True, blank=True)
    """Planned time span estimated for completing this work order."""

    true_completion = models.DateField(null=True, blank=True)
    # Set when the order closed BY ITSELF, every unit having ended: the unit whose ending
    # did it. Undoing that unit's ending (reopening a scrapped core) reopens the order.
    auto_closed_by = models.ForeignKey(
        'Tracker.Parts', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text="The unit whose ending closed this order automatically.")
    """Actual calendar date when the work was completed."""

    true_duration = models.DurationField(null=True, blank=True)
    """Measured time taken to complete the work order."""

    # Short-close: COMPLETED with fewer built than planned, on purpose. Each unfinished
    # unit was scrapped or moved to another work order at the time
    # (services/mes/work_order.short_close_work_order).
    short_closed = models.BooleanField(default=False)
    short_close_reason = models.TextField(blank=True, default='')
    short_closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name='short_closed_work_orders')
    short_closed_at = models.DateTimeField(null=True, blank=True)
    # Unbuilt units the closer chose to give back to the order line as demand still to
    # plan. Fixed at close; the line's planned quantity subtracts it.
    short_close_returned_quantity = models.PositiveIntegerField(default=0)

    notes = models.TextField(null=True, blank=True)
    """Optional notes or remarks logged during execution or review.
    Length-uncapped - CSV imports append new lines, so the field grows
    monotonically over a WO's lifetime (with de-dupe on identical re-imports)."""

    parent_workorder = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='child_workorders',
        db_index=True,
    )
    """Parent WO when this WO was created via a split. PROTECT preserves provenance."""

    split_reason = models.CharField(
        max_length=16,
        choices=WorkOrderSplitReason.choices,
        null=True,
        blank=True,
    )
    split_at = models.DateTimeField(null=True, blank=True)
    split_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    split_target_taken = models.IntegerField(
        null=True, blank=True,
        help_text="On a split child: the good-unit target the split took from its parent, so "
                  "undoing it gives back exactly that. Null on older splits.",
    )

    # Assembly-convergence peg (plan #9) — DISTINCT from parent_workorder (split
    # provenance only). Set when this WO makes an in-house component consumed by a
    # parent assembly WO; lets the scheduler add the cross-WO precedence (child
    # finish + staging ≤ parent assembly-step start).
    pegged_to_workorder = models.ForeignKey(
        'self',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='component_pegs',
        help_text="Parent assembly WO this in-house component job feeds (plan #9).",
    )
    pegged_to_bom_line = models.ForeignKey(
        'Tracker.BOMLine',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='pegged_workorders',
        help_text="The parent BOM line this component job fills (plan #9).",
    )
    lockstep_batch = models.BooleanField(
        null=True, blank=True,
        help_text="Lot cohesion intent for this WO's cohort. NOTE: currently informational "
                  "only — the scheduler always schedules co-located cohort parts as one "
                  "cohesive lot (one occupancy, one start) and carves a rework straggler "
                  "into its own lot so the cohort keeps progressing; ON and OFF behave "
                  "identically today. The OFF meaning (let a large lot break into transfer "
                  "batches to pipeline) is reserved for the future transfer-batching work. "
                  "Null inherits OptimizationConfig.default_lockstep_batch.",
    )
    """Per-WO lot cohesion; null = inherit the tenant default. New-manufacturing lots
    default (via the tenant config) to lock-step so a batch stays together."""

    class Meta:
        verbose_name = "Work Order"
        verbose_name_plural = "Work Orders"
        # SecureModel's defaults, restated: redeclaring `objects` above would otherwise
        # make the raising scoped manager Django's default (test_manager_scoping).
        default_manager_name = 'unscoped'
        base_manager_name = 'unscoped'
        ordering = ["priority", "-created_at"]
        indexes = [
            models.Index(fields=['workorder_status', 'created_at'], name='workorder_status_created_idx'),
            models.Index(fields=['related_order', 'workorder_status'], name='workorder_order_status_idx'),
            models.Index(fields=['process', 'workorder_status'], name='workorder_process_status_idx'),
            models.Index(fields=['priority', 'workorder_status'], name='workorder_priority_status_idx'),
        ]
        permissions = [
            # Cancelling abandons a commitment to a customer and strands whatever is
            # already on the job. Without this, `cancel` fell through to the generic
            # POST default (`add_workorder`), which every staff role holds — so an
            # operator could cancel a work order. Manager-tier only, matching the
            # intent the role guides already described.
            ('cancel_workorder', 'Can cancel a work order'),
            # Reprioritising — expediting — is a planning call (user ruling
            # 2026-11-12): change_workorder, which every staff role holds for the
            # order's other fields, doesn't carry it.
            ('change_workorder_priority', "Can change a work order's priority"),
            # Clearing a hold of any kind is for leads and up (user ruling 2026-11-16):
            # an operator had it through change_workorder.
            ('clear_workorder_hold', 'Can clear a work order hold'),
            # Releasing to the floor, and taking back, is for planners, production,
            # leads and engineering (user ruling 2026-11-16) — not operators.
            ('release_workorder', 'Can release and un-release work orders'),
        ]

    @property
    def is_ended(self) -> bool:
        """COMPLETED or CANCELLED (order_status_meaning.WO_ENDED)."""
        return self.workorder_status in order_status_meaning.WO_ENDED

    @property
    def good_target(self) -> int:
        """The good units this work order is for: its target, 0 meaning 0 — a legacy
        order with none set reads its quantity. The one reading of it
        (order_line.wo_covers builds on it); `target or quantity` read a target of 0 as
        the whole quantity."""
        return self.target_good_quantity if self.target_good_quantity is not None else (self.quantity or 0)

    @property
    def is_working(self) -> bool:
        """Open and not held: planned, and its parts may move (WO_WORKING)."""
        return self.workorder_status in order_status_meaning.WO_WORKING

    @property
    def cores(self):
        """The reman cores on this work order — cores whose PART is on it.

        A core is a part, so it sits on a work order through its part. This replaces
        the reverse relation the old `Core.work_order` foreign key provided, keeping
        `wo.cores.filter(...)` / `.exists()` working. Not prefetchable — prefetch
        `parts__core_role` instead where that matters.
        """
        from Tracker.models.reman import Core
        return Core.objects.filter(part__work_order=self)  # tenant-safe: scoped by `part__work_order` FK

    def __str__(self):
        """Returns a string representation for admin and logs."""
        # The ERP id is the work order's name: a "WO-" prefix doubled up on ids that
        # already carry it ("WO-WO-ASSESS-PM-001"; walk 2026-12-03).
        return self.ERP_id

    def save(self, *args, **kwargs):
        """Enhanced save with sampling lifecycle management"""
        # `_state.adding` — not `self.pk is None`. SecureModel assigns
        # uuid7 pks at instantiation. Capture the flag before super().save()
        # because the save flips it.
        is_new = self._state.adding
        old_status = None

        if not is_new:
            try:
                old_instance = WorkOrder.objects.get(pk=self.pk)
                old_status = old_instance.workorder_status
            except WorkOrder.DoesNotExist:
                pass

        super().save(*args, **kwargs)

        # Update related order's expected completion date
        if self.related_order and self.expected_completion:
            current_order_completion = self.related_order.estimated_completion

            # Set to the maximum of current order date and this work order's date
            if current_order_completion is None:
                new_completion = self.expected_completion
            else:
                new_completion = max(current_order_completion, self.expected_completion)

            # Only update if the date actually changed to avoid unnecessary saves
            if self.related_order.estimated_completion != new_completion:
                self.related_order.estimated_completion = new_completion
                self.related_order.save(update_fields=['estimated_completion'])
                from Tracker.services.mes.orders import note_completion_change
                note_completion_change(self.related_order, current_order_completion)

        # Handle status transitions
        if old_status != self.workorder_status:
            self._handle_status_change(old_status)

    def _handle_status_change(self, old_status):
        """Handle work order status changes affecting sampling"""
        if self.workorder_status == WorkOrderStatus.IN_PROGRESS and old_status == WorkOrderStatus.PENDING:
            # Initialize sampling for all parts when work order starts
            self._initialize_sampling()

        elif self.workorder_status == WorkOrderStatus.COMPLETED:
            # Generate final sampling analytics
            self._generate_final_sampling_report()

        elif self.workorder_status == WorkOrderStatus.ON_HOLD:
            # Pause any active fallback triggers
            self._pause_sampling_triggers()

    def _initialize_sampling(self):
        """Initialize sampling evaluation for all parts in work order"""
        parts_without_sampling = self.parts.filter(requires_sampling__isnull=True)

        if parts_without_sampling.exists():
            self._bulk_evaluate_sampling(list(parts_without_sampling))

    def _bulk_evaluate_sampling(self, parts_list):
        """Evaluate sampling for multiple parts efficiently"""
        updates = []
        for part in parts_list:
            evaluator = SamplingFallbackApplier(part=part)
            result = evaluator.evaluate()

            part.requires_sampling = result.get("requires_sampling", False)
            part.sampling_rule = result.get("rule")
            part.sampling_ruleset = result.get("ruleset")
            part.sampling_context = result.get("context", {})
            updates.append(part)

        # Bulk update sampling fields
        Parts.objects.bulk_update(updates,
                                  ["requires_sampling", "sampling_rule", "sampling_ruleset", "sampling_context"])

    def _generate_final_sampling_report(self):
        """Generate comprehensive sampling report for completed work order"""
        # This could create a summary document or trigger reporting
        pass

    def _pause_sampling_triggers(self):
        """Pause active sampling triggers when work order is on hold"""
        SamplingTriggerState.objects.filter(work_order=self, active=True).update(active=False)

    def create_parts_batch(self, part_type, step, quantity=None):
        """Thin wrapper — delegates to `services.mes.work_order.create_parts_batch`."""
        from Tracker.services.mes.work_order import create_parts_batch
        return create_parts_batch(self, part_type, step, quantity=quantity)

    @classmethod
    def process_csv_date(cls, date_string):
        """Process various date formats from CSV uploads"""
        from datetime import datetime
        from django.utils.dateparse import parse_date

        if not date_string or str(date_string).strip() == '':
            return None

        # Try standard ISO format first
        parsed = parse_date(str(date_string).strip())
        if parsed:
            return parsed

        # Try various formats
        date_formats = ["%b %d", "%B %d", "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y"]

        for fmt in date_formats:
            try:
                dt = datetime.strptime(str(date_string).strip(), fmt)
                # The plant's today (the import's tenant): the server's turned the year
                # over at 19:00 on Dec 31 in New York (batch 61, 6).
                from Tracker.services.core.clock import tenant_today
                today = tenant_today()
                year = today.year

                # For formats without year, assume next year if date has passed
                if fmt in ["%b %d", "%B %d"]:
                    if dt.month < today.month or (dt.month == today.month and dt.day < today.day):
                        year += 1
                    return dt.replace(year=year).date()
                else:
                    return dt.date()
            except (ValueError, TypeError):
                continue

        raise ValueError(f"Invalid date format: {date_string}")

    @classmethod
    def create_from_csv_row(cls, row_data, user=None):
        """Create or update work order from CSV row data"""
        erp_id = row_data.get('ERP_id')
        if not erp_id:
            raise ValueError("ERP_id is required")

        # Process related order lookup
        related_order = None
        related_order_erp = row_data.get("related_order_erp_id")
        if related_order_erp:
            try:
                # Scope by user when available; fall back to cross-tenant lookup
                # only for legacy callers that don't pass user (RLS still applies).
                if user is not None:
                    related_order = Orders.objects.for_user(user).get(ERP_id=related_order_erp)
                else:
                    related_order = Orders.objects.get(ERP_id=related_order_erp)  # tenant-safe: legacy path, caller didn't pass user; relies on RLS
            except Orders.DoesNotExist:
                pass  # Continue without related order

        # Process expected completion date
        expected_completion = None
        warnings = []
        if row_data.get("expected_completion"):
            try:
                expected_completion = cls.process_csv_date(row_data["expected_completion"])
            except ValueError as e:
                warnings.append(f"Invalid date format: {e}")

        # Create or update work order
        work_order, created = cls.objects.update_or_create(ERP_id=erp_id,
                                                           defaults={'quantity': row_data.get('quantity', 1),
                                                                     'expected_completion': expected_completion,
                                                                     'notes': row_data.get('notes', ''),
                                                                     'workorder_status': row_data.get(
                                                                         'workorder_status', WorkOrderStatus.PENDING),
                                                                     'related_order': related_order,
                                                                     'expected_duration': row_data.get(
                                                                         'expected_duration'),
                                                                     'true_duration': row_data.get('true_duration')})

        return work_order, created, warnings

    @classmethod
    def bulk_create_from_csv(cls, file_data, user=None):
        """Process CSV file and create multiple work orders"""
        results = []

        for i, row in enumerate(file_data, start=1):
            try:
                work_order, created, warnings = cls.create_from_csv_row(row, user)
                result = {"row": i, "status": "success" if created else "updated", "id": work_order.id}
                if warnings:
                    result["warnings"] = warnings
                results.append(result)

            except Exception as e:
                results.append({"row": i, "status": "error", "errors": str(e)})

        return results


class WorkOrderHoldReason(models.TextChoices):
    MATERIAL = 'MATERIAL', 'Material'
    QUALITY = 'QUALITY', 'Quality'
    TOOLING = 'TOOLING', 'Tooling'
    OPERATOR = 'OPERATOR', 'Operator'
    CUSTOMER = 'CUSTOMER', 'Customer'
    OTHER = 'OTHER', 'Other'


class WorkOrderHoldQuerySet(SecureQuerySet):
    def open(self):
        """Holds in force: not cleared, not voided (pattern search 12/17, batch 58)."""
        return self.filter(cleared_at__isnull=True, is_voided=False)


def _hold_queryset(qs):
    return WorkOrderHoldQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class WorkOrderHoldManager(SecureManager):
    def get_queryset(self):
        return _hold_queryset(super().get_queryset())

    def open(self):
        return self.get_queryset().open()


class UnscopedWorkOrderHoldManager(UnscopedSecureManager):
    def get_queryset(self):
        return _hold_queryset(super().get_queryset())

    def open(self):
        return self.get_queryset().open()


class WorkOrderHold(SecureModel, VoidableModel):
    """Tracks a hold placed on a WorkOrder. At most one active (cleared_at IS NULL) per WO."""

    objects = WorkOrderHoldManager()
    unscoped = UnscopedWorkOrderHoldManager()
    all_tenants = UnscopedWorkOrderHoldManager()

    work_order = models.ForeignKey(
        WorkOrder,
        on_delete=models.CASCADE,
        related_name='holds',
    )
    reason = models.CharField(max_length=16, choices=WorkOrderHoldReason.choices)
    notes = models.TextField(blank=True)
    placed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    placed_at = models.DateTimeField(default=timezone.now)
    expected_clear_at = models.DateTimeField(null=True, blank=True)
    cleared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    cleared_at = models.DateTimeField(null=True, blank=True)
    # The supervisor who signed in to authorise a clear by someone who may not clear
    # holds themselves (user ruling 2026-11-16); null when the clearer held the right.
    cleared_authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    clear_notes = models.TextField(
        blank=True,
        help_text="What resolved the hold, recorded when it is cleared. Required for "
                  "Quality and Tooling holds (work_order.HOLD_REASONS_NEEDING_RESOLUTION).")

    class Meta:
        indexes = [
            models.Index(fields=['work_order', 'cleared_at']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['work_order'],
                condition=models.Q(cleared_at__isnull=True, is_voided=False),
                name='workorderhold_one_open_per_wo',
            ),
        ]
        # Its own managers above: SecureModel's manager names restated (test_manager_scoping).
        base_manager_name = 'unscoped'
        default_manager_name = 'unscoped'

    def __str__(self):
        return f"Hold({self.work_order_id}, {self.reason})"

    @property
    def is_open(self) -> bool:
        return self.cleared_at is None and not self.is_voided


class Parts(SecureModel):
    """
    Represents an individual part undergoing a manufacturing process.

    Parts are linked to Orders, Work Orders, and a specific PartType and Step.
    This model tracks a part's lifecycle status, position in the process chain,
    and is capable of version-safe archiving and step progression.

    Lifecycle transitions and traceability are critical for quality control and compliance audits.
    """

    # The same managers as every SecureModel, carrying LiveRowsQuerySet's rule (`.live()`).
    objects = LiveRowsManager()
    unscoped = UnscopedLiveRowsManager()
    all_tenants = UnscopedLiveRowsManager()

    class Meta:
        # SecureModel's defaults, restated (see WorkOrder.Meta).
        default_manager_name = 'unscoped'
        base_manager_name = 'unscoped'
        verbose_name_plural = 'Parts'
        verbose_name = 'Part'
        indexes = [
            models.Index(fields=['part_status', 'work_order'], name='parts_status_workorder_idx'),
            models.Index(fields=['part_status', 'step'], name='parts_status_step_idx'),
            models.Index(fields=['work_order', 'step'], name='parts_workorder_step_idx'),
            models.Index(fields=['order', 'part_status'], name='parts_order_status_idx'),
        ]
        permissions = [
            # 4a — resolving a MANUAL decision-point step (choosing the routing
            # branch) is a manager/lead-tier call, not routine advancement.
            ("resolve_step_decision", "Can resolve a manual decision-point step (choose the routing branch)"),
            # A lead's correction of a wrong part status, with its reason
            # (services/mes/part_status; user ruling 2026-11-30).
            ("correct_part_status", "Can correct a part's recorded status"),
            ("force_advance_part", "Can force a part on to its next step"),
        ]

    ERP_id = models.CharField(max_length=50)
    """External ERP identifier used to reference this part in outside systems."""

    documents = GenericRelation('Tracker.Documents')

    part_type = models.ForeignKey(PartTypes, on_delete=models.SET_NULL, null=True, blank=True, related_name='parts')
    """The part type defining process steps and classification of this part."""

    step = models.ForeignKey(Steps, on_delete=models.SET_NULL, null=True, blank=True, related_name='active_parts')
    """The current step the part is undergoing in its manufacturing process."""

    order = models.ForeignKey(Orders, on_delete=models.CASCADE, related_name='parts', null=True, blank=True)
    """Reference to the customer Order that this part belongs to."""

    part_status = models.CharField(max_length=50, choices=PartsStatus.choices, default=PartsStatus.PENDING)
    """Lifecycle status indicating part progress through the workflow."""

    work_order = models.ForeignKey(WorkOrder, on_delete=models.SET_NULL, null=True, blank=True, related_name='parts')
    """Optional reference to the internal Work Order this part is attached to."""

    customer_shipment = models.ForeignKey(
        'CustomerShipment', on_delete=models.PROTECT, null=True, blank=True, related_name='parts')
    """The shipment this unit left on (services/mes/shipping.py). Null until it ships."""

    returned_from = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.PROTECT, related_name='returned_as')
    """For a unit a customer sent back: the row it shipped as. The return is new work on
    a known unit — this row, its work order and its NCR — and the shipped row is left as
    it went (services/qms/customer_return.py)."""

    location = models.ForeignKey(
        'StorageLocation', null=True, blank=True, on_delete=models.PROTECT, related_name='parts')
    """Where the unit sits when it isn't on a step — a shelf, a cage, the yard. Changed
    only by a recorded move (services/mes/locations.py)."""

    @property
    def storage_location(self) -> str:
        """The location's name ('' for none) — what lists and reports print."""
        return self.location.name if self.location_id else ""

    @staticmethod
    def wont_ship_back_q(prefix: str = '') -> models.Q:
        """A customer's unit that won't go back to them as itself (with `prefix`, of
        something reaching a part): scrapped or cancelled, dismantled for parts, or an
        exchange core rebuilt to stock — ours now. Order lines, the order page and
        on-time delivery read it."""
        return (models.Q(**{f'{prefix}part_status__in': status_meaning.WONT_SHIP_BACK})
                | models.Q(**{f'{prefix}core_role__status': 'REBUILT_TO_STOCK'}))

    @staticmethod
    def destroyed_for_customer_q(prefix: str = '') -> models.Q:
        """A customer's unit they released and that was destroyed under their order's
        destroy-unreturned rule, its destruction recorded (user ruling 12/30): it won't go
        back, yet it fulfils its line — nothing more is owed for it, as an installed or
        banked unit is delivered."""
        return (models.Q(**{f'{prefix}core_role__status': 'SCRAPPED',
                            f'{prefix}core_role__customer_released_at__isnull': False})
                & ~models.Q(**{f'{prefix}core_role__destruction_method': ''}))

    @property
    def destroyed_for_customer(self) -> bool:
        """`destroyed_for_customer_q`, for a unit already in hand."""
        core = getattr(self, 'core_role', None)
        return bool(core is not None and core.status == 'SCRAPPED' and core.customer_released_at
                    and core.destruction_method)

    @property
    def ships_back(self) -> bool:
        """`wont_ship_back_q`'s negation, for a unit already in hand."""
        if self.part_status in status_meaning.WONT_SHIP_BACK:
            return False
        core = getattr(self, 'core_role', None)
        return not (core is not None and core.status == 'REBUILT_TO_STOCK')

    # String reference: Core lives in models/reman.py, which imports THIS module.
    # PROTECT rather than SET_NULL. Nothing hits it today — hard delete is disabled
    # repo-wide and a voided core keeps its row, so the reservation survives a delete
    # either way. It is the right default for the day a retention policy makes row
    # removal possible: SET_NULL would then free the customer's parts into stock as a
    # silent side effect of a purge, which is the exact failure this field prevents.
    reserved_for_core = models.ForeignKey(
        'Tracker.Core',
        null=True, blank=True,
        on_delete=models.PROTECT,
        related_name='reserved_parts',
        help_text="Set when this part was harvested from a core whose own unit goes "
                  "back to the customer. The part is that customer's property, not "
                  "stock: it may only be consumed by work on the core it came from.",
    )
    """Non-null means the part is spoken for. Written by
    `services.reman.harvested_component.accept_component_to_inventory` from the core's
    `allows_pooled_harvest`, and enforced by
    `services.reman.reservation.assert_work_order_allowed`."""

    # Cores that arrive in bulk — counted, unserialised — are received as a MaterialLot
    # of the core type and given an identity one at a time
    # (`services.reman.core_lot.assign_core_identity`). This is the trace from the unit
    # back to that receipt. PROTECT: a lot that units were identified from is history.
    received_in_lot = models.ForeignKey(
        'Tracker.MaterialLot',
        null=True, blank=True,
        on_delete=models.PROTECT,
        related_name='identified_units',
        help_text="The bulk receipt this unit was given its identity from, if any.",
    )

    is_makeup = models.BooleanField(
        default=False,
        help_text="This part was created by make-up planning to replace scrapped units "
                  "and keep the work order on track for its ordered good quantity.")
    """True for a make-up/replacement part spawned to cover scrap over the expected yield."""

    requires_sampling = models.BooleanField(default=False)
    """Whether this part requires quality inspection at its current step, determined by SamplingRule evaluation."""

    sampling_rule = models.ForeignKey(SamplingRule, null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name="sampled_parts")
    """The specific sampling rule that triggered inspection for this part."""

    sampling_ruleset = models.ForeignKey(SamplingRuleSet, null=True, blank=True, on_delete=models.SET_NULL,
                                         related_name="sampled_parts")
    """The full sampling rule set used to evaluate this part for inspection."""

    sampling_context = models.JSONField(default=dict, blank=True)
    """Context data for sampling decisions, used by SamplingFallbackApplier."""

    total_rework_count = models.IntegerField(default=0)
    """Total number of times this part has been reworked across all steps."""

    status_before_quarantine = models.CharField(max_length=50, blank=True, default='')
    """The status the part had when it was last quarantined — what a decision that lets
    it carry on gives back (a stocked unit goes back to stock). Written by
    services/mes/part_status.quarantine; blank before it was kept."""

    # =========================================================================
    # Lot-cohesion advancement: per-part lot-split fields
    # =========================================================================
    # See `Documents/DIGITAL_WORK_INSTRUCTIONS_DESIGN.md` for the lot-cohesion
    # advancement model. Non-split parts at the same (WorkOrder, Step) advance
    # as a cohort, all-or-none. A lot-split removes a part from that cohort so it
    # advances independently (quarantine, rework, scrap), and it re-converges via
    # `rejoin_part_to_lot`. NB: these are the PART-grain lot-split fields — distinct
    # from WorkOrder.split_reason/split_at, which record a WO-grain split into a
    # child WorkOrder. See `Documents/COHORT_VS_WORKORDER_SPLIT_RECONCILIATION.md`.

    split_from_lot = models.BooleanField(
        default=False,
        help_text=(
            "True iff this part has been pulled off its WorkOrder cohort and now "
            "advances independently. Set via the split_part_from_lot service; cleared "
            "by rejoin_part_to_lot when the part re-converges with its siblings."
        ),
    )
    """When True, the part is excluded from cohort gating in
    `try_advance_lot()` and evaluated on a per-part basis. Quarantine,
    rework, and scrap all set this flag."""

    lot_split_reason = models.CharField(
        max_length=20,
        choices=PartSplitReason.choices,
        blank=True,
        help_text="Reason this part was split off its lot; blank when split_from_lot=False.",
    )

    lot_split_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="UTC timestamp when the lot-split happened. Set together with split_from_lot.",
    )

    rejoined_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "UTC timestamp when a previously-split part rejoined its cohort's flow "
            "(via the rejoin_part_to_lot service). split_from_lot is cleared on rejoin "
            "but lot_split_reason/lot_split_at are RETAINED — the split→rejoin pair is an "
            "immutable genealogy record of the detour (rework/quarantine) the part took."
        ),
    )

    """Set when a reworked/cleared part re-converges with its siblings. The part
    re-enters cohort gating (`try_advance_lot`) and the scheduler re-collapses it into
    the lot, while its quality genealogy (lot_split_reason, lot_split_at, rework counts)
    stays on the record. See `split_from_lot`."""

    # =========================================================================
    # ITAR / Export Control Fields
    # =========================================================================
    itar_controlled = models.BooleanField(
        default=False,
        help_text="Part is ITAR-controlled defense article (22 CFR 121)"
    )
    """Indicates part is subject to ITAR export restrictions (USML item)."""

    eccn = models.CharField(
        max_length=20,
        blank=True,
        help_text="Export Control Classification Number (e.g., EAR99, 9A004)"
    )
    """
    ECCN from Commerce Control List for EAR-controlled items.
    Inherited from PartType by default, can be overridden per part.
    """

    export_license_required = models.BooleanField(
        default=False,
        help_text="Whether export license is required for this specific part"
    )
    """Cached determination of whether license is needed based on ECCN + destination."""

    country_of_origin = models.CharField(
        max_length=3,
        blank=True,
        help_text="ISO 3166-1 alpha-3 country code for country of origin"
    )
    """Country where part was manufactured - relevant for FMS and re-export."""

    # =========================================================================
    # FPI (First Piece Inspection) Tracking
    # =========================================================================
    is_fpi_candidate = models.BooleanField(
        default=False,
        help_text="Whether this part is designated as a First Piece Inspection candidate"
    )
    """Marks this part as the FPI candidate for setup verification."""

    fpi_override_reason = models.CharField(
        max_length=200,
        blank=True,
        help_text="Reason if FPI was overridden or waived"
    )
    """Reason for waiving or overriding FPI requirement on this part."""

    # ===== WORKFLOW ENGINE METHODS (Phase 1) =====

    def _check_cycle_limit(self, target_step):
        """
        Check if part has exceeded max visits for target step.
        Returns escalation_step if limit exceeded, else target_step.

        Used for rework loop control - after N failures, route to scrap decision
        instead of allowing endless rework cycles.
        """
        if target_step is None or target_step.max_visits is None:
            return target_step

        current_visits = StepExecution.get_attempt_count(self, target_step)
        # Each MRB rework decision buys the capped step one more visit.
        from Tracker.services.qms.mrb import extra_visits
        allowed = target_step.max_visits + extra_visits(self, target_step)

        if current_visits >= allowed:
            # Limit exceeded - route to escalation (MRB Review)
            process = self.work_order.process if self.work_order else None
            if process:
                escalation_edge = StepEdge.objects.filter(
                    process=process,
                    from_step=target_step,
                    edge_type=EdgeType.ESCALATION
                ).first()
                if escalation_edge:
                    # Read by advance_part_step: it holds the part there and opens
                    # the decision (services/qms/mrb.py).
                    self._escalated_from = (target_step, current_visits)
                    return escalation_edge.to_step
            # No escalation route: refuse. Returning None here read as "end of the
            # route", so a part failing rework past its cap was marked COMPLETED (or,
            # held, left with no next step and no message).
            raise ValueError(
                f"{target_step.name} has been visited {current_visits} time(s), its limit, "
                f"and the process has no escalation route from it. A lead must decide "
                f"what happens to this part (disposition it, or add an escalation route).")

        return target_step

    def _get_edge(self, from_step, edge_type):
        """Get a StepEdge for the current process context."""
        process = self.work_order.process if self.work_order else None
        if not process:
            return None
        # Edges to Repair nodes are taken only by repair routing (repair_route), never
        # as a check's ordinary pass/fail branch — with both on a check, `.first()`
        # could otherwise send a failed inspection down a repair instead of to rework.
        edge = StepEdge.objects.filter(
            process=process,
            from_step=from_step,
            edge_type=edge_type,
            to_step__repair_code__isnull=True,
        ).first()
        return edge.to_step if edge else None

    def get_next_step(self, decision_result=None):
        """
        Determine next step based on current step configuration.
        Supports linear flow, decision branching, and cycle limits.

        Args:
            decision_result: 'PASS', 'FAIL', 'DEFAULT', 'ALTERNATE', or measurement value.
                             If None, will look up from QualityReport for qa_result decisions.

        Returns:
            Steps instance or None if terminal/completed.
        """
        current = self.step

        if not current:
            return None

        # Terminal step - no next
        if current.is_terminal:
            return None

        # A check with Repair nodes sends a reman unit down the repair its raised codes
        # call for, or holds it for a decision (services/reman/repair_routing). Nothing
        # called for → the step's own routing below, as for any step.
        from Tracker.services.reman.repair_routing import assert_repair_result_routed, repair_route
        repair_step = repair_route(self, current)
        if repair_step is not None:
            return self._check_cycle_limit(repair_step)
        # Inspected "Needs repair" but nothing to repair: hold, never the Rework branch.
        assert_repair_result_routed(self, current)

        # Decision point - route based on result
        if current.is_decision_point:
            # The visit being routed: its own evidence decides, never an earlier visit's
            # or a voided report (services/qms/quality_report.visit_reports; batch 16,
            # 10b). No report of its own: it waits, as a unit with none ever does.
            from Tracker.services.qms.quality_report import visit_reports
            visit = (StepExecution.objects  # tenant-safe: FK-correlated to this part
                     .filter(part=self, step=current, archived=False)
                     .order_by('-visit_number').first())
            # A bypass of this visit's inspection that stated the route (user ruling
            # 2026-12-09, 10c) stands in for the report it bypassed.
            from Tracker.services.mes.step_override import stated_outcome
            if current.decision_type == 'QA_RESULT':
                # The visit's verdict if not provided: the WORST of its live reports
                # (visit_verdict; user ruling 2026-12-09) — the latest could be a PENDING
                # placeholder beside a FAIL, and PENDING took the fail branch.
                if decision_result is None:
                    from Tracker.services.qms.quality_report import visit_verdict
                    verdict, latest_qr = visit_verdict(self, current, visit)
                    if not latest_qr:
                        decision_result = stated_outcome(visit) or None
                    if not latest_qr and decision_result is None:
                        raise DecisionDataMissing(
                            f"QualityReport required for qa_result decision at step '{current.name}'"
                        )
                    if verdict == 'PENDING':
                        raise DecisionDataMissing(
                            f"The inspection at step '{current.name}' is still pending")
                    if latest_qr:
                        decision_result = verdict
                    # A failure QA has since decided routes by the decision, not the
                    # report: use as is / not a nonconformance go on the pass path
                    # (services/qms/nonconformance.py; user ruling 2026-11-17).
                    # The decision on THIS visit's failures, by the link — a second FAIL
                    # joins the first's (older) disposition, so matching by time sent a
                    # use-as-is down the Fail edge (quality hunt 1 round 2, M1).
                    if decision_result == 'FAIL' and latest_qr:
                        from Tracker.services.qms.nonconformance import decided_outcome
                        failures = list(visit_reports(self, current, visit).filter(status='FAIL'))
                        decision_result = (decided_outcome(self, current, failures=failures)
                                           or decision_result)

                if decision_result == 'PASS':
                    return self._check_cycle_limit(self._get_edge(current, EdgeType.DEFAULT))
                else:
                    return self._check_cycle_limit(self._get_edge(current, EdgeType.ALTERNATE))

            elif current.decision_type == 'MEASUREMENT':
                # Evaluate measurement against threshold from StepEdge condition
                process = self.work_order.process if self.work_order else None
                if process:
                    # Get edges to check conditions
                    edges = StepEdge.objects.filter(
                        process=process,
                        from_step=current
                    ).select_related('condition_measurement')

                    for edge in edges:
                        if edge.condition_measurement and edge.condition_value is not None:
                            # Get measurement value if not provided
                            if decision_result is None:
                                from .qms import MeasurementResult
                                # Three wrong field names lived here: the FK is
                                # `report` (not `quality_report`), the definition FK is
                                # `definition` (not `measurement_definition`), and the
                                # value is `value_numeric` (not `actual_value`). Two of
                                # them are ORM lookups, so this raised FieldError rather
                                # than misrouting — MEASUREMENT decision steps could not
                                # auto-route at all. MANUAL is guarded in advancement.py
                                # for exactly this shape of failure; MEASUREMENT was not,
                                # and nothing covered it.
                                #
                                # The reading is this visit's when it's taken here; a
                                # reading taken at another step (the definition's) is
                                # that step's latest live one. An earlier visit's, a
                                # voided one, or a made-up 0 never routes: with none,
                                # the unit waits for it (batch 16, 10b).
                                definition = edge.condition_measurement
                                at = definition.step if definition.step_id else current
                                reports = visit_reports(
                                    self, at, visit if at.pk == current.pk else None)
                                latest_mr = MeasurementResult.objects.filter(  # tenant-safe: reports of a scoped part
                                    report__in=reports, definition=definition,
                                    value_numeric__isnull=False,
                                ).order_by('-created_at').first()
                                if latest_mr is None:
                                    outcome = stated_outcome(visit)
                                    if outcome:
                                        return self._check_cycle_limit(self._get_edge(
                                            current, EdgeType.DEFAULT if outcome == 'PASS'
                                            else EdgeType.ALTERNATE))
                                    raise DecisionDataMissing(
                                        f"A {definition.label} reading is required for the "
                                        f"measurement decision at step '{current.name}'")
                                decision_result = float(latest_mr.value_numeric)

                            threshold = float(edge.condition_value)
                            if edge.condition_operator == 'gte':
                                passed = float(decision_result) >= threshold
                            elif edge.condition_operator == 'lte':
                                passed = float(decision_result) <= threshold
                            else:  # eq
                                passed = float(decision_result) == threshold

                            if passed and edge.edge_type == EdgeType.DEFAULT:
                                return self._check_cycle_limit(edge.to_step)
                            elif not passed and edge.edge_type == EdgeType.ALTERNATE:
                                return self._check_cycle_limit(edge.to_step)

                # Fallback to default edge if no condition matched
                return self._check_cycle_limit(self._get_edge(current, EdgeType.DEFAULT))

            elif current.decision_type == 'MANUAL':
                # Require explicit decision_result
                if decision_result in ('DEFAULT', 'PASS'):
                    return self._check_cycle_limit(self._get_edge(current, EdgeType.DEFAULT))
                elif decision_result in ('ALTERNATE', 'FAIL'):
                    return self._check_cycle_limit(self._get_edge(current, EdgeType.ALTERNATE))
                else:
                    raise ValueError("Manual decision required: 'DEFAULT'/'PASS' or 'ALTERNATE'/'FAIL'")

            elif current.decision_type == 'AGGREGATE':
                # Route on the step's quality gate: if the gate has fired for this
                # part's (work_order, step), divert to the ALTERNATE edge; otherwise
                # take DEFAULT. The firing is evaluated when THIS part advances, so
                # only parts not yet past the gate are diverted — parts that already
                # advanced on DEFAULT are not pulled back.
                from Tracker.models import StepGateFiring
                from Tracker.services.qms.quality_gate import gate_ruleset_for_step

                ruleset = gate_ruleset_for_step(current, self.part_type)
                gate_fired = bool(ruleset) and StepGateFiring.objects.filter(
                    ruleset=ruleset, step=current, work_order=self.work_order
                ).exists()
                edge_type = EdgeType.ALTERNATE if gate_fired else EdgeType.DEFAULT
                return self._check_cycle_limit(self._get_edge(current, edge_type))

        # Non-decision point: use default edge
        default_next = self._get_edge(current, EdgeType.DEFAULT)
        if default_next:
            return self._check_cycle_limit(default_next)

        # Fallback: get next step by ProcessStep order
        process = self.work_order.process if self.work_order else None
        if process:
            current_ps = ProcessStep.objects.filter(process=process, step=current).first()
            if current_ps:
                next_ps = ProcessStep.objects.filter(
                    process=process,
                    order=current_ps.order + 1
                ).first()
                if next_ps:
                    return self._check_cycle_limit(next_ps.step)

        return None

    def increment_step(self, operator=None, decision_result=None):
        """Thin delegate — see `services.mes.parts.advance_part_step`."""
        from Tracker.services.mes.parts import advance_part_step
        return advance_part_step(self, operator=operator, decision_result=decision_result)

    def _cascade_work_order_completion(self):
        """Thin delegate — see `services.mes.parts._cascade_work_order_completion`."""
        from Tracker.services.mes.parts import _cascade_work_order_completion
        return _cascade_work_order_completion(self)

    @property
    def needs_qa(self):
        """
        Returns True if this part requires QA inspection but hasn't passed yet.

        A part needs QA if:
        1. It requires sampling (was selected for QA at its current step)
        2. It has NOT passed at that step, this visit — a PASS from an earlier step
           doesn't count (services/qms/qa_status.py holds the rule).
        """
        if not self.requires_sampling:
            return False
        from Tracker.services.qms.qa_status import part_passed_qa_here
        return not part_passed_qa_here(self)

    @property
    def qa_completed(self):
        """
        Returns True if this part has completed QA (has a pass report).
        Inverse of needs_qa for parts that require sampling.
        """
        if not self.requires_sampling:
            return False  # Doesn't require QA, so not "completed"
        from Tracker.services.qms.qa_status import part_passed_qa_here
        return part_passed_qa_here(self)

    def has_quality_errors(self):
        """Check if part has any quality errors"""
        # A superseded FAIL was withdrawn (its capture voided); it isn't a standing error.
        return self.error_reports.live().filter(status='FAIL').exists()

    def get_latest_quality_status(self):
        """The most recent live quality report's status (QualityReportsQuerySet.live): a
        voided or superseded one isn't the part's result."""
        latest_report = self.error_reports.live().order_by('-created_at').first()
        return latest_report.status if latest_report else None

    def get_sampling_display_info(self):
        """Get sampling information for display purposes"""
        return {'requires_sampling': self.requires_sampling,
                'sampling_rule_type': self.sampling_rule.rule_type if self.sampling_rule else None,
                'sampling_rule_value': self.sampling_rule.value if self.sampling_rule else None,
                'ruleset_name': self.sampling_ruleset.name if self.sampling_ruleset else None,
                'is_fallback_active': bool(
                    SamplingTriggerState.objects.filter(work_order=self.work_order, step=self.step,
                                                        active=True).exists()) if self.work_order and self.step else False}

    def get_work_order_display_info(self):
        """Get work order information for display"""
        if not self.work_order:
            return None

        return {'erp_id': self.work_order.ERP_id, 'status': self.work_order.workorder_status,
                'quantity': self.work_order.quantity, 'expected_completion': self.work_order.expected_completion}

    def get_sampling_history(self):
        """Get complete sampling history for this part"""
        return {'current_sampling': {'requires_sampling': self.requires_sampling,
                                     'rule': {'id': self.sampling_rule.id, 'rule_type': self.sampling_rule.rule_type,
                                              'value': self.sampling_rule.value,
                                              'order': self.sampling_rule.order} if self.sampling_rule else None,
                                     # ✅ Convert to dict
                                     'ruleset': {'id': self.sampling_ruleset.id, 'name': self.sampling_ruleset.name,
                                                 'version': self.sampling_ruleset.version,
                                                 'active': self.sampling_ruleset.active} if self.sampling_ruleset else None,
                                     # ✅ Convert to dict
                                     'context': self.sampling_context}, 'quality_reports': list(
            self.error_reports.all().values('status', 'created_at', 'sampling_method', 'description')),
                'audit_logs': list(SamplingAuditLog.objects.filter(part=self).values('sampling_decision', 'timestamp',
                                                                                     'ruleset_type')) if 'SamplingAuditLog' in globals() else []}

    def can_rollback_step(self, operator=None):
        """
        Check if this part can be rolled back to the previous step.

        Returns:
            tuple: (can_rollback: bool, reason: str, requires_approval: bool)
        """
        from django.utils import timezone
        from .qms import StepOverride, OverrideStatus, BlockType

        if not self.step:
            return (False, "Part has no current step", False)

        # The visit the part is on now — what a rollback ends. It looked for a COMPLETED
        # visit at the current step, which a part sitting at a step never has, so
        # rollback could not succeed in normal use (walk 2026-10-22).
        current_execution = StepExecution.get_current_execution(self)
        if current_execution is None or current_execution.step_id != self.step_id:
            return (False, "The part has no open visit at its step to roll back", False)

        # The finished visit that led here and still stands (rollback_part_step's lookup)
        previous_execution = StepExecution.objects.completed().filter(
            part=self,
            next_step=self.step,
        ).order_by('-exited_at').first()

        if not previous_execution:
            # Check if we're at the first step
            first_step = None
            if self.part_type and self.work_order and self.work_order.process:
                # The route's start: entry point, else first by order (the one rule)
                first_process_step = self.work_order.process.get_entry_process_step()
                if first_process_step:
                    first_step = first_process_step.step

            if self.step == first_step:
                return (False, "Cannot rollback from the first step", False)
            return (False, "No previous step execution found", False)

        # Undo window: from when the previous step was completed — the advance being undone.
        # Past it, the rollback is sent for approval rather than refused (user decision
        # 2026-10-26: there was otherwise no way back at all).
        undo_window_minutes = getattr(self.step, 'undo_window_minutes', 15)
        late = False
        if previous_execution.exited_at:
            elapsed = timezone.now() - previous_execution.exited_at
            late = elapsed.total_seconds() / 60 > undo_window_minutes

        # Check if rollback requires approval
        requires_approval = late or getattr(self.step, 'rollback_requires_approval', True)

        if requires_approval:
            # Check for existing approved override for this execution
            approved_override = StepOverride.objects.filter(
                step_execution=current_execution,
                block_type=BlockType.ROLLBACK,
                status=OverrideStatus.APPROVED,
                used=False
            ).first()

            if approved_override:
                # Mark the time-sensitive check
                if approved_override.expires_at and approved_override.expires_at < timezone.now():
                    return (False, "Rollback approval has expired", True)
                return (True, "Rollback approved", False)  # Has approval, doesn't need more

            return (True,
                    f"Past the {undo_window_minutes}-minute undo window — the rollback needs approval"
                    if late else "Rollback requires approval", True)

        return (True, "Rollback allowed", False)

    def rollback_step(self, operator, reason=None, override_id=None):
        """Thin delegate — see `services.mes.parts.rollback_part_step`."""
        from Tracker.services.mes.parts import rollback_part_step
        return rollback_part_step(self, operator, reason=reason, override_id=override_id)

    @classmethod
    def get_filtered_queryset(cls, user=None, filters=None):
        """Get optimized queryset with common select_related/prefetch_related"""
        qs = cls.objects.select_related('part_type', 'step', 'order', 'work_order', 'sampling_rule',
                                        'sampling_ruleset').prefetch_related('error_reports')
        return qs

    def save(self, *args, **kwargs):
        """Enhanced save method with sampling evaluation"""
        # `_state.adding` — not `self.pk is None`. SecureModel assigns
        # uuid7 pks at instantiation time, so `self.pk is None` is always
        # False. Capture BEFORE super().save() because save flips the flag.
        is_new = self._state.adding
        super().save(*args, **kwargs)

        # Evaluate sampling requirements for new parts
        if is_new and self.step and self.part_type and self.work_order:
            self._evaluate_initial_sampling()

    def _evaluate_initial_sampling(self):
        """Evaluate sampling requirements when part is first created"""
        evaluator = SamplingFallbackApplier(part=self)
        result = evaluator.evaluate()

        # Update sampling fields
        self.requires_sampling = result.get("requires_sampling", False)
        self.sampling_rule = result.get("rule")
        self.sampling_ruleset = result.get("ruleset")
        self.sampling_context = result.get("context", {})

        # Save without triggering recursion
        Parts.objects.filter(pk=self.pk).update(requires_sampling=self.requires_sampling,
                                                sampling_rule=self.sampling_rule,
                                                sampling_ruleset=self.sampling_ruleset,
                                                sampling_context=self.sampling_context)

    def __str__(self):
        """
        Returns a human-readable identifier combining ERP ID, Order, and PartType.
        """
        deal_name = getattr(self.order, 'name', 'Unknown Deal') if self.order else 'Unknown Deal'
        part_type_name = getattr(self.part_type, 'name', 'Unknown Part Type') if self.part_type else 'Unknown Part Type'
        return f"{self.ERP_id} {deal_name} {part_type_name}"


# Note: Equipment and Sampling models have been moved to mes_standard.py
# Note: ExternalAPIOrderIdentifier and HubSpotSyncLog are in integrations/hubspot.py
