"""
QMS (Quality Management System) Models Module

This module contains all Quality Management System related models including:
- Quality reports and error tracking
- Measurement results
- Quarantine disposition workflows
- Equipment usage tracking
- Step transitions and QA approvals
- CAPA (Corrective and Preventive Actions)
- Root Cause Analysis (RCA)
- 3D Models and Heatmap Annotations for spatial quality inspection

Note: Sampling models (SamplingRuleSet, SamplingRule, etc.) are in mes_lite.py
      MeasurementDefinition is in mes_lite.py
      SecureModel, User, and Documents are in core.py
"""

from django.db import models
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from django.conf import settings

# __str__ is what history and pickers print: labels and readable times, not codes.
from Tracker.utils.str_display import label as _label, when as _when

from .core import SecureModel, SecureManager, SecureQuerySet, UnscopedSecureManager, User


class QualityErrorsList(SecureModel):
    """
    Defines a type of known quality error that can be associated with a part inspection.

    This model serves as a reference catalog of defect types, optionally scoped to a specific part type.
    Each entry includes a name and a textual example to help inspectors identify and classify errors accurately.
    """

    _is_versioned = True  # engineering judgment — defect catalog audit

    documents = GenericRelation('Tracker.Documents')
    """Reference photos, acceptance criteria visuals, or documentation for this error type."""

    error_name = models.CharField(max_length=50)
    """Short descriptive name of the error (e.g., 'Crack', 'Surface Porosity')."""

    error_example = models.TextField()
    """Detailed example or explanation of what the error typically looks like."""

    part_type = models.ForeignKey("PartTypes", on_delete=models.SET_NULL, null=True, blank=True)
    """
    Optional link to a specific `PartType` this error is associated with.
    If unset, the error may be considered general-purpose or applicable across multiple part types.
    """

    requires_3d_annotation = models.BooleanField(default=False)
    """
    Indicates whether this error type requires 3D model annotation when reported.
    If True, inspectors must annotate the defect location on the 3D model when creating a quality report.
    Spatial defects (e.g., Crack, Porosity, Burn Mark) should set this to True.
    Process defects (e.g., Wrong Material, Late Delivery) can leave this False.
    """

    def __str__(self):
        """
        Returns a readable label showing the error name and associated part type.
        """
        return f"{self.error_name} ({self.part_type})" if self.part_type else self.error_name


class DefectSeverity(models.TextChoices):
    """Severity classification for individual defect instances."""
    MINOR = 'MINOR', 'Minor'
    MAJOR = 'MAJOR', 'Major'
    CRITICAL = 'CRITICAL', 'Critical'


class QualityReportDefectQuerySet(models.QuerySet):
    def findings(self):
        """Defects FOUND — what judges a report, opens an NCR and counts in the defect
        Pareto. Not a rework's corrections (user ruling 2026-12-09): the failing
        inspection already recorded that defect."""
        return self.filter(is_correction=False)

    def corrections(self):
        """Defects a rework CORRECTED: recorded as work done, never a finding."""
        return self.filter(is_correction=True)

    def counted_on(self, reports):
        """The findings a defect Pareto counts, on `reports` (a QualityReports queryset,
        already scoped and filtered): findings, on reports that stand
        (QualityReportsQuerySet.live). Counting through QualityErrorsList skipped live(),
        so a voided-and-recaptured FAIL kept its bar while its drill-down didn't."""
        return self.findings().filter(report__in=reports.live())

    def tally_by_name(self):
        """[{error_name, count}] largest first: defects counted (a "Scratch × 5" entry is
        five — Sum of `count`, not rows) and grouped by NAME — the catalogue is versioned
        (an edit is a new row) and a name repeats across part types, so grouping by row
        split what one bar shows. A retired (archived) type's findings still count. The
        one tally the Pareto, repeat defects and the filter options read."""
        from django.db.models import F, Sum
        return (self.values(error_name=F('error_type__error_name'))
                .annotate(count=Sum('count')).order_by('-count', 'error_name'))


class QualityReportDefect(models.Model):
    """
    Through model linking QualityReports to QualityErrorsList with per-defect metadata.

    Enables proper QMS tracking:
    - Defect counts for Pareto analysis
    - Location tracking for pattern detection
    - Per-instance severity classification
    """
    objects = QualityReportDefectQuerySet.as_manager()

    report = models.ForeignKey(
        'QualityReports',
        on_delete=models.CASCADE,
        related_name='defects'
    )
    error_type = models.ForeignKey(
        QualityErrorsList,
        on_delete=models.PROTECT,
        related_name='report_instances'
    )

    count = models.PositiveIntegerField(
        default=1,
        help_text="Number of this defect type found"
    )
    location = models.CharField(
        max_length=100,
        blank=True,
        help_text="Location on part (e.g., 'Near bore #3', 'Left edge')"
    )
    severity = models.CharField(
        max_length=20,
        choices=DefectSeverity.choices,
        default=DefectSeverity.MAJOR,
        help_text="Severity of this specific defect instance"
    )
    notes = models.TextField(
        blank=True,
        help_text="Additional details about this defect"
    )
    # Recorded in a "defects corrected" capture (an errorTypesField authored with
    # purpose 'corrected' — a rework's): work done, not a finding. It never fails the
    # report, opens an NCR or counts again in the Pareto (user ruling 2026-12-09, F3).
    is_correction = models.BooleanField(
        default=False,
        help_text="A defect a rework corrected, not one found: never a finding.")

    class Meta:
        ordering = ['-severity', 'error_type__error_name']

    def __str__(self):
        return f"{self.count}x {self.error_type.error_name} ({_label(self, 'severity')})"


class PersonnelRole(models.TextChoices):
    """Role a user played on a QualityReports record. Replaces the
    flat-trio of `detected_by` / `operators` / `verified_by` with a single
    M2M so we can capture more roles (inspector, witness, trainer, trainee)
    without schema churn, and so Pareto / responsibility queries don't
    need to UNION three columns."""

    DETECTED_BY = 'DETECTED_BY', 'Detected by'
    OPERATOR = 'OPERATOR', 'Operator on the job'
    VERIFIED_BY = 'VERIFIED_BY', 'Verified by (second sig)'
    INSPECTOR = 'INSPECTOR', 'Inspector'
    WITNESS = 'WITNESS', 'Witness'
    TRAINER = 'TRAINER', 'Trainer / supervisor'
    TRAINEE = 'TRAINEE', 'Trainee under supervision'


class QualityReportPersonnel(models.Model):
    """Through table for QualityReports → User M2M with per-row role.

    A single inspection event often involves multiple users in different
    capacities (operator + detector + verifier + witness, plus optional
    trainer/trainee on training shifts). The role field preserves "who
    did what" cleanly, replacing the legacy `detected_by` / `operators` /
    `verified_by` triple.
    """

    quality_report = models.ForeignKey(
        'QualityReports',
        on_delete=models.CASCADE,
        related_name='personnel_links',
    )
    user = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='quality_report_personnel_links',
    )
    role = models.CharField(
        max_length=20,
        choices=PersonnelRole.choices,
        help_text="What role this user played on this report.",
    )
    signed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the user attested to their role (signature timestamp). "
            "Null for non-signing roles like OPERATOR."
        ),
    )
    notes = models.CharField(
        max_length=200,
        blank=True,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['quality_report', 'user', 'role'],
                name='qrp_report_user_role_uniq',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'role'], name='qrp_user_role_idx'),
        ]

    def __str__(self):
        return f"{self.user} ({_label(self, 'role')}) → {self.quality_report}"


class EquipmentRole(models.TextChoices):
    """Role an Equipment played in producing / inspecting the part under
    review. Lets a single QualityReports row attribute a defect to the
    correct combination of equipment for accurate root-cause analysis."""

    PRODUCTION = 'PRODUCTION', 'Production machine'
    FIXTURE = 'FIXTURE', 'Fixture / hold-down'
    TOOL = 'TOOL', 'Cutting / forming tool'
    GAUGE = 'GAUGE', 'Inspection gauge / instrument'
    OTHER = 'OTHER', 'Other'


class QualityReportEquipment(models.Model):
    """Through table for QualityReports → Equipments M2M with per-row role.

    A single inspection event (cell op, multi-station Step, fixture + tool
    interaction) often implicates several pieces of equipment. The role
    field preserves the "which one did what" signal that a flat M2M would
    lose, while still letting Pareto / root-cause queries filter by role.

    Not a SecureModel — scoping is inherited from the parent QualityReports
    via cascade. Treating this as a junction-only table keeps the schema
    light.
    """

    quality_report = models.ForeignKey(
        'QualityReports',
        on_delete=models.CASCADE,
        related_name='equipment_links',
    )
    equipment = models.ForeignKey(
        'Equipments',
        on_delete=models.CASCADE,
        related_name='quality_report_links',
    )
    role = models.CharField(
        max_length=20,
        choices=EquipmentRole.choices,
        default=EquipmentRole.PRODUCTION,
        help_text="What role this equipment played for this report.",
    )
    notes = models.CharField(
        max_length=200,
        blank=True,
        help_text="Optional context (e.g. which station in a multi-station cell).",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['quality_report', 'equipment', 'role'],
                name='qreq_report_equipment_role_uniq',
            ),
        ]
        indexes = [
            models.Index(fields=['equipment', 'role'], name='qreq_equipment_role_idx'),
        ]

    def __str__(self):
        return f"{self.equipment} ({_label(self, 'role')}) → {self.quality_report}"


class StepExecutionEquipment(models.Model):
    """Through table for StepExecution → Equipments with a per-row role.

    The multi-equipment record of what a part's step visit actually used: the
    production machine (CNC), measurement instruments (a Keyence, a CMM, a handheld
    caliper), fixtures, tooling. Mirrors ``QualityReportEquipment`` and reuses
    ``EquipmentRole``. This is the machine-attribution home for scheduling duration
    / OEE (PRODUCTION role) and calibration / gauge tracking (GAUGE role).

    *Every* equipment touch is tracked here regardless of whether it is a
    schedulable resource — the solver reserves only those flagged
    ``Equipments.is_schedulable`` (so a plentiful handheld is recorded but never
    scheduled in three places at once). Not a SecureModel — scoping is inherited
    from the parent StepExecution via cascade.
    """

    step_execution = models.ForeignKey(
        'Tracker.StepExecution', on_delete=models.CASCADE, related_name='equipment_links',
    )
    equipment = models.ForeignKey(
        'Equipments', on_delete=models.CASCADE, related_name='step_execution_links',
    )
    role = models.CharField(
        max_length=20, choices=EquipmentRole.choices, default=EquipmentRole.PRODUCTION,
        help_text="What role this equipment played in this step visit.",
    )
    notes = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['step_execution', 'equipment', 'role'],
                name='stepexec_equipment_role_uniq',
            ),
        ]
        indexes = [
            models.Index(fields=['equipment', 'role'], name='stepexec_equipment_role_idx'),
        ]

    def __str__(self):
        return f"{self.equipment} ({_label(self, 'role')}) → {self.step_execution}"


# Whether a failed report needed a CAPA (ISO 9001 10.2.1(b): evaluate the need for
# action). Null on the report = nobody has decided yet. Module-level so the API names
# one enum for it.
CAPA_DECISION_CHOICES = [
    ('PROMOTED', 'CAPA raised'),
    ('NOT_REQUIRED', 'No CAPA needed'),
    ('DEFERRED', 'Deferred'),
]


class QualityReportsQuerySet(SecureQuerySet):
    """Which reports count, in one home (CLAUDE.md: a "which rows count" rule lives on the
    model). Inherits tenant scoping and the rest."""

    def live(self):
        """Results that stand: not voided (archived) and not superseded — a superseded
        report's capture was voided and taken again, and the re-capture is the result.
        Dashboards counted both, so a corrected FAIL stayed on the scrap Pareto and the
        FPY (sibling sweep 12/15, 2)."""
        return self.filter(archived=False, superseded_at__isnull=True)

    def decided(self):
        """Reports with a result. A PENDING report has none yet: it is out of first-pass
        yield and of every rate over inspections, on both sides (user rulings 12/03,
        12/29) — not a not-pass."""
        return self.exclude(status='PENDING')

    def of_process(self):
        """Reports that judge the shop's own steps: not a customer return's receipt
        inspection — its FAIL is a field failure, not the step's (user rulings 11/30,
        12/29) — and not a receiving inspection of a purchased lot (a report on a lot,
        with no unit): incoming quality is the dock's and the supplier's, not production
        FPY (12/29). First-pass yield, the rates and every process/step view read this;
        the defect records list keeps both."""
        return (self.filter(customer_return_receipt__isnull=True)
                .exclude(material_lot__isnull=False, part__isnull=True))


def _report_queryset(qs):
    return QualityReportsQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class QualityReportsManager(SecureManager):
    """SecureManager (tenant-scoped) whose querysets carry QualityReportsQuerySet's rule."""

    def get_queryset(self):
        return _report_queryset(super().get_queryset())

    def live(self):
        return self.get_queryset().live()


class UnscopedQualityReportsManager(UnscopedSecureManager):
    """`unscoped` / `all_tenants` with the rule."""

    def get_queryset(self):
        return _report_queryset(super().get_queryset())

    def live(self):
        return self.get_queryset().live()


class QualityReports(SecureModel):
    """
    Records an instance of a quality issue or operational anomaly identified during part production.

    This model captures contextual information such as the affected part, the machine in use,
    who detected/verified the defect, a textual description, and the defect types observed.

    Personnel tracking uses named roles for proper QMS compliance:
    - detected_by: Who found the defect (required)
    - operator: Who was running the process (optional, for root cause)
    - verified_by: Second signature for critical items (optional)

    Defect types are linked via QualityReportDefect through model, enabling:
    - Counts per defect type for Pareto analysis
    - Location tracking for pattern detection
    - Per-instance severity classification
    """

    # REPAIR (2026-10-21): at a reman check with repair branches, a component found
    # worse is often planned repair work, not a nonconformance. It is an inspection
    # result — inspected, not failed — so it never opens a disposition or NCR, never
    # counts as a failed attempt, and is left out of first-pass yield (a separate
    # "needed repair" rate reports it). Offered and enforced by
    # services/reman/repair_routing.repair_result_refusal.
    STATUS_CHOICES = [("PASS", "Pass"), ("FAIL", "Fail"), ("PENDING", "Pending"),
                      ("REPAIR", "Needs repair")]

    # The same managers as every SecureModel, carrying `.live()`.
    objects = QualityReportsManager()
    unscoped = UnscopedQualityReportsManager()
    all_tenants = UnscopedQualityReportsManager()

    report_number = models.CharField(
        max_length=20,
        blank=True,
        help_text="Auto-generated: QR-YYYY-######"
    )
    """Unique report number for audit reference, auto-generated on creation."""

    documents = GenericRelation('Tracker.Documents')
    """Documents attached to this quality report (inspection photos, test results, etc.)"""

    step = models.ForeignKey("Steps", on_delete=models.SET_NULL, null=True, blank=True)

    part = models.ForeignKey("Parts", on_delete=models.SET_NULL, null=True, blank=True, related_name="error_reports")
    """The specific part associated with this error report (if known)."""

    equipments = models.ManyToManyField(
        "Equipments",
        through="QualityReportEquipment",
        through_fields=("quality_report", "equipment"),
        related_name="quality_reports",
        blank=True,
        help_text=(
            "Equipment implicated in this report, with per-row role "
            "(production machine, fixture, tool, gauge, other). Replaces "
            "the single `machine` FK so cell ops and multi-station steps "
            "are captured accurately for Pareto / root-cause analysis."
        ),
    )

    # Named operator/inspector roles (replaces M2M for proper QMS tracking)
    detected_by = models.ForeignKey(
        User, on_delete=models.PROTECT,
        null=True, blank=False,  # Nullable for migration, but required in forms
        related_name='defects_detected',
        help_text="DEPRECATED - use `personnel` (role=DETECTED_BY). Kept for back-compat.",
    )
    """DEPRECATED - superseded by `personnel` M2M with `role=DETECTED_BY`."""

    operators = models.ManyToManyField(
        User,
        blank=True,
        related_name='defects_during_operation',
        help_text="DEPRECATED - use `personnel` (role=OPERATOR). Kept for back-compat.",
    )
    """DEPRECATED - superseded by `personnel` M2M with `role=OPERATOR`."""

    verified_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='defects_verified',
        help_text="DEPRECATED - use `personnel` (role=VERIFIED_BY). Kept for back-compat.",
    )
    """DEPRECATED - superseded by `personnel` M2M with `role=VERIFIED_BY`."""

    personnel = models.ManyToManyField(
        User,
        through="QualityReportPersonnel",
        through_fields=("quality_report", "user"),
        related_name="quality_report_personnel",
        blank=True,
        help_text=(
            "Users involved in this report with per-row role (detected_by, "
            "operator, verified_by, inspector, witness, trainer, trainee). "
            "Replaces the legacy `detected_by` / `operators` / `verified_by` "
            "trio so any user role can be captured without schema churn."
        ),
    )

    sampling_method = models.CharField(max_length=50, default="manual")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES)
    # The verdict a person gave explicitly (an inspector's InspectionStatus, a reject),
    # blank when the status is only derived. The status is the WORST of this, the
    # readings and the findings (quality_report.resolve_report_status; user ruling
    # 2026-12-09): a derived status never overrides or blocks an explicit one, and an
    # explicit Pending waits.
    explicit_status = models.CharField(max_length=10, choices=STATUS_CHOICES, blank=True,
                                       default='')

    # Superseded: the capture behind this report was voided and taken again. The report
    # stays exactly as recorded — a recorded result is frozen — and the re-capture
    # writes a new one (`replaced_by`). User decision 2026-10-22: a false FAIL used to
    # be rewritten to PASS in place, leaving only the audit log to say it ever failed.
    superseded_at = models.DateTimeField(null=True, blank=True)
    superseded_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    superseded_reason = models.TextField(blank=True)
    replaced_by = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='replaces')

    is_first_piece = models.BooleanField(
        default=False,
        help_text="If True, this inspection is a First Piece Inspection (FPI) for setup verification"
    )
    """
    First Piece Inspection flag - marks this inspection as an FPI.
    FPI inspections verify setup correctness before full production begins.
    A passing FPI unlocks production for subsequent parts at this step.
    """

    description = models.TextField(max_length=300, null=True, blank=True)
    """A detailed description of the issue or anomaly observed."""

    file = models.ForeignKey("Documents", null=True, blank=True, on_delete=models.SET_NULL)
    """Optional file attachment providing supporting evidence (e.g., photo, scan, or log)."""

    errors = models.ManyToManyField(
        QualityErrorsList,
        through='QualityReportDefect',
        blank=True,
        related_name='quality_reports'
    )
    """Defect types with counts, location, and severity via QualityReportDefect."""

    # A back-link filled in after the report exists, not an edit (SecureModel.save).
    _updated_at_ignores = frozenset({'sampling_audit_log'})
    sampling_audit_log = models.ForeignKey('Tracker.SamplingAuditLog', null=True, blank=True, on_delete=models.SET_NULL,
                                           help_text="Links to the sampling decision that triggered this inspection")
    """Link to the sampling audit log that triggered this quality report."""

    # ===== RECEIVING INSPECTION (incoming purchased material) =====
    material_lot = models.ForeignKey(
        'Tracker.MaterialLot', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='quality_reports',
        help_text="Set when this report is a receiving inspection of an incoming lot (mutually exclusive with `part`).",
    )
    """The incoming material lot this report inspects (receiving inspection). At most one of
    `part` / `material_lot` / `osp_shipment` is set - enforced by a CheckConstraint."""

    sample_size = models.PositiveIntegerField(null=True, blank=True,
        help_text="Acceptance-sampling sample size (n) snapshot at inspection time.")
    accept_number = models.PositiveIntegerField(null=True, blank=True,
        help_text="Acceptance-sampling accept number (Ac) snapshot.")
    reject_number = models.PositiveIntegerField(null=True, blank=True,
        help_text="Acceptance-sampling reject number (Re) snapshot.")
    defectives_found = models.PositiveIntegerField(null=True, blank=True,
        help_text="Bulk/attribute capture: number of defectives found across the sample "
                  "(used when units aren't measured individually). Null = per-unit capture.")
    # Z1.9 variables snapshot — set instead of Ac/Re when the plan is variables.
    # A non-null k is the "this report is variables" signal for the evaluator.
    acceptability_constant_k = models.FloatField(null=True, blank=True,
        help_text="Z1.9 acceptability constant (k) snapshot; accept when x̄/s index ≥ k.")
    # The plan the sample was drawn to, as it stood at inspection: the record printed
    # today's plan name and "receiving_aql", not the standard, AQL and level it used
    # (reports hunt 2026-12-09, R3).
    sampling_plan = models.JSONField(default=dict, blank=True,
        help_text="Snapshot at inspection: plan, standard, aql, inspection_level, severity.")
    # When the report first resolved (PASS or FAIL): the once-per-report effects — its
    # sampling-audit link and the analytics count — ran then, and never again
    # (quality_report.on_report_resolved). Written only there.
    resolved_at = models.DateTimeField(null=True, blank=True,
        help_text="When the report first resolved to PASS or FAIL. Null while pending.")
    # What this lot contributed to Z1.4 switching ('A' accept, 'G' reduced gap, 'R'
    # reject) and when: a lot counts once, as its final verdict — a changed verdict
    # replaces its entry rather than adding another (quality hunt 2 round 2, Q2). Written
    # only by severity_switching.update_after_lot.
    counted_outcome = models.CharField(max_length=1, blank=True, default="")
    counted_at = models.DateTimeField(null=True, blank=True)
    variables_characteristic = models.ForeignKey(
        'Tracker.MeasurementDefinition', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='variables_reports',
        help_text="The characteristic measured for a Z1.9 variables acceptance decision.")

    # ===== OUTSIDE-PROCESS RETURN INSPECTION (Flow B) =====
    osp_shipment = models.ForeignKey(
        'Tracker.OutsideProcessShipment', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='quality_reports',
        help_text="Set when this report is the return inspection of a subcontract shipment "
                  "(mutually exclusive with `part` / `material_lot`).",
    )
    """The returned outside-process shipment this report inspects. At most one of
    `part` / `material_lot` / `osp_shipment` is set (subject-agnostic acceptance)."""

    # ===== INSPECTION EVENT PROVENANCE (which capture produced this report) =====
    # `part` says *what* was inspected; these say *when* — which visit to the step,
    # and which substep of it. A part that reworks through the same step twice gets
    # a distinct StepExecution per visit, so without these two the visits' reports
    # are indistinguishable except by timestamp.
    #
    # Both null when no single capture event owns the report: hand-logged anomaly
    # reports, and receiving / OSP inspections (which are subject-keyed via
    # material_lot / osp_shipment and deliberately shared across every substep of
    # the inspection, so no one substep can claim them). Null means "no owning
    # capture event" — never "unknown part".
    step_execution = models.ForeignKey(
        'Tracker.StepExecution', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='quality_reports',
        help_text="The part-visit whose capture produced this report (DWI inspection points).",
    )
    substep = models.ForeignKey(
        'Tracker.Substep', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='quality_reports',
        help_text="The substep whose capture produced this report. One report per "
                  "(step_execution, substep) or (batch_execution, substep) event.",
    )
    batch_execution = models.ForeignKey(
        'Tracker.BatchExecution', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='quality_reports',
        help_text="The batch whose capture produced this report, for BATCH-scope "
                  "inspection substeps (wash/heat-treat/plating cycles). Mutually "
                  "exclusive with step_execution - a report is per-part OR per-batch, "
                  "never both.",
    )

    # The NCR a failed record belongs to (services/qms/ncr.py — every FAIL has one).
    # Whether it needed a CAPA is decided on the NCR.
    ncr = models.ForeignKey('NCR', on_delete=models.PROTECT, null=True, blank=True, related_name='reports')

    class Meta:
        # Was 'Error Report', a legacy name nothing else uses; it leaked into the
        # admin, validation messages and audit timelines. Codenames are unchanged.
        verbose_name_plural = 'Quality Reports'
        verbose_name = 'Quality Report'
        # SecureModel's defaults, restated: redeclaring `objects` above would otherwise
        # make the raising scoped manager Django's default (test_manager_scoping).
        default_manager_name = 'unscoped'
        base_manager_name = 'unscoped'
        # No custom permissions. A quality report is not approved — there is no
        # QUALITY_REPORT approval type. The authorized act is the disposition
        # (`approve_disposition`), and self-approval is controlled per approval
        # template by `ApprovalTemplate.allow_self_approval`, not by a perm.
        indexes = [
            models.Index(fields=['part', 'status'], name='qr_part_status_idx'),
            models.Index(fields=['step', 'created_at'], name='qr_step_created_idx'),
            models.Index(fields=['status', 'created_at'], name='qr_status_created_idx'),
            models.Index(fields=['step_execution', 'substep'], name='qr_exec_substep_idx'),
            models.Index(fields=['batch_execution', 'substep'], name='qr_batch_substep_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'report_number'],
                condition=models.Q(report_number__isnull=False) & ~models.Q(report_number=''),
                name='qualityreport_tenant_number_uniq'
            ),
            # One report per inspection event. Both capture paths (inline measurement
            # promotion and the operator-runtime substep submit) find-or-create against
            # this pair, so the constraint is what makes those two races converge on one
            # row instead of minting duplicates. Partial: the many reports with no
            # capture behind them (receiving, OSP, hand-logged) leave both null.
            # One LIVE report per pair: an archived one (a manager's Archive) is no
            # longer the pair's, so the re-capture gets a new one. Counting archived
            # rows here while the capture paths looked only at live ones gave an
            # IntegrityError after an archive (DWI hunt round 2, P5).
            models.UniqueConstraint(
                fields=['step_execution', 'substep'],
                condition=(models.Q(step_execution__isnull=False) & models.Q(substep__isnull=False)
                           & models.Q(superseded_at__isnull=True) & models.Q(archived=False)),
                name='qualityreport_exec_substep_uniq',
            ),
            # Batch counterpart: one report per (batch, substep) inspection event.
            # BATCH-scope substeps key here instead of on step_execution.
            models.UniqueConstraint(
                fields=['batch_execution', 'substep'],
                condition=(models.Q(batch_execution__isnull=False) & models.Q(substep__isnull=False)
                           & models.Q(superseded_at__isnull=True) & models.Q(archived=False)),
                name='qualityreport_batch_substep_uniq',
            ),
            # The two provenance modes are exclusive: a report is per-part
            # (step_execution) OR per-batch (batch_execution), never both. Both
            # null is still fine — receiving / OSP / hand-logged reports.
            models.CheckConstraint(
                check=~(models.Q(step_execution__isnull=False) & models.Q(batch_execution__isnull=False)),
                name='qualityreport_not_both_provenance',
            ),
            # A report targets at most one subject — a part, an incoming lot, or a
            # returned outside-process shipment — never two at once. `part` is
            # legitimately nullable (general anomaly reports), so this is
            # "at most one" (pairwise not-both) rather than "exactly one", which
            # keeps existing subject-less rows valid.
            models.CheckConstraint(
                check=(
                    ~(models.Q(part__isnull=False) & models.Q(material_lot__isnull=False))
                    & ~(models.Q(part__isnull=False) & models.Q(osp_shipment__isnull=False))
                    & ~(models.Q(material_lot__isnull=False) & models.Q(osp_shipment__isnull=False))
                ),
                name='qualityreport_at_most_one_subject',
            ),
        ]

    def __str__(self):
        """
        Returns a summary string indicating which part the report refers to and the date.
        """
        subject = self.material_lot or self.osp_shipment or self.part
        if self.report_number:
            return f"{self.report_number} - {subject}"
        from django.utils import timezone
        return f"Quality Report for {subject} on {timezone.localdate(self.created_at)}"

    @classmethod
    def generate_report_number(cls, tenant=None):
        """Auto-generate report number: QR-YYYY-######

        Uses SELECT FOR UPDATE to prevent race conditions under concurrent load.
        """
        from Tracker.utils.sequences import generate_next_sequence

        from Tracker.services.core.clock import plant_year
        year = plant_year(tenant)   # the plant's year, not UTC's (batch 61, 6)
        prefix = f"QR-{year}-"

        return generate_next_sequence(
            queryset=cls.objects,
            number_field='report_number',
            prefix=prefix,
            padding=6,
            tenant=tenant
        )

    def save(self, *args, **kwargs):
        """Auto-generate report_number on creation, then persist."""
        if not self.report_number:
            self.report_number = self.generate_report_number(self.tenant)
        super().save(*args, **kwargs)

    def clean(self):
        """Validate that sampled parts have sampling requirements"""
        if self.part and not self.part.requires_sampling:
            from django.core.exceptions import ValidationError
            raise ValidationError("Cannot create quality report for non-sampled part")

    @property
    def decided_by_plan(self) -> bool:
        """A sampled lot's or return's report: a receiving lot (`material_lot`) or an
        outside-process return (`osp_shipment`). Its verdict is its sampling plan's —
        defectives vs the snapshot Ac/Re, or x̄/s vs k — never any-reading-fails or one
        substep's verdict (DWI hunt round 2, D3: an OSP return was failed on its first
        defective with Ac ≥ 1). The one test every capture path reads."""
        return bool(self.material_lot_id or self.osp_shipment_id)

    @property
    def primary_machine(self):
        """Canonical read for "which machine produced the part on this report."

        The production-role equipment from the `equipment_links` through table.
        """
        # Iterates `.all()` so the list's prefetch of equipment_links serves it; lowest pk,
        # as `.filter(...).first()` on this unordered table was.
        prod_link = min((l for l in self.equipment_links.all() if l.role == EquipmentRole.PRODUCTION),
                        key=lambda l: l.pk, default=None)
        return prod_link.equipment if prod_link else None

    def _role_users(self, role):
        """Users in `role` from `personnel_links` — signed first, then by when added.
        Iterates `.all()` so a `prefetch_related('personnel_links__user')` serves it."""
        rows = [l for l in self.personnel_links.all() if l.role == role]
        rows.sort(key=lambda l: (l.signed_at is None, l.pk))
        return [l.user for l in rows]

    @property
    def primary_detector(self):
        """Canonical read for "who detected the defect."

        The DETECTED_BY role (a signed detection first), else the deprecated
        `detected_by` FK, else the INSPECTOR — the inspector who opened a receiving or
        OSP inspection is its detector (user decision 2026-11-04). Prefer this over
        `.detected_by`.
        """
        return ((self._role_users(PersonnelRole.DETECTED_BY) or [None])[0]
                or self.detected_by
                or (self._role_users(PersonnelRole.INSPECTOR) or [None])[0])

    @property
    def primary_verifier(self):
        """Canonical read for "who verified the inspection (second sig)."

        The VERIFIED_BY role (signed first), falling back to the deprecated
        `verified_by` FK.
        """
        return (self._role_users(PersonnelRole.VERIFIED_BY) or [None])[0] or self.verified_by

    @property
    def operator_list(self):
        """Canonical read for "who was on the job": OPERATOR roles plus the deprecated
        `operators` M2M, once each — from prefetched rows when they're there."""
        seen, out = set(), []
        for u in self._role_users(PersonnelRole.OPERATOR) + list(self.operators.all()):
            if u.pk not in seen:
                seen.add(u.pk)
                out.append(u)
        return out

    @property
    def operator_users(self):
        """Canonical read for "who was operating when the defect occurred."

        Returns a queryset of Users. Reads role=OPERATOR from
        `personnel_links` and unions the deprecated `operators` M2M so
        callers see both old and new rows during the transition.
        """
        from django.db.models import Q
        new_ids = self.personnel_links.filter(
            role=PersonnelRole.OPERATOR
        ).values_list('user_id', flat=True)
        legacy_ids = self.operators.values_list('id', flat=True)
        return User.objects.filter(Q(pk__in=new_ids) | Q(pk__in=legacy_ids)).distinct()


class CurrentReadingManager(SecureManager):
    """Tenant-scoped readings, current versions only.

    A reading re-captured after its substep was voided supersedes the earlier one
    (`previous_version` chain, `is_current_version=False` on the old row) — user
    decision 2026-10-21. Everything that reads readings (SPC, capability, a report's
    pass/fail, the traveler) sees the reading that stands; `unscoped` still holds the
    superseded ones, linked, for history."""

    def get_queryset(self):
        return super().get_queryset().filter(is_current_version=True)


class CurrentReadingUnscopedManager(UnscopedSecureManager):
    """The default manager for readings: what `report.measurements` and prefetches
    use. Current versions only; not tenant-filtered (reverse relations are scoped by
    their FK), like the `unscoped` manager it narrows."""

    def get_queryset(self):
        return super().get_queryset().filter(is_current_version=True)


class MeasurementResult(SecureModel):
    """
    Records the result of a single measurement taken during quality inspection.

    Automatically evaluates whether the measurement is within specification.
    """
    report = models.ForeignKey("QualityReports", on_delete=models.CASCADE, related_name="measurements")
    definition = models.ForeignKey("MeasurementDefinition", on_delete=models.CASCADE)
    value_numeric = models.FloatField(null=True, blank=True)
    value_pass_fail = models.CharField(max_length=4, choices=[("PASS", "Pass"), ("FAIL", "Fail")], null=True,
                                       blank=True)
    is_within_spec = models.BooleanField()
    sample_number = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="1-based index of the sampled unit within an acceptance-sampling "
                  "inspection. Null = single/lot-level capture. A unit is a defective "
                  "if any of its results is out of spec.",
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)

    # Current versions only (see CurrentReadingManager); `unscoped` sees superseded.
    objects = CurrentReadingManager()
    current = CurrentReadingUnscopedManager()

    class Meta(SecureModel.Meta):  # keeps SecureModel's tenant index
        # Reverse relations (report.measurements) and prefetches use the default
        # manager, so it's the current-only one. The base manager stays unfiltered:
        # saves, cascades and previous_version must still reach superseded rows.
        default_manager_name = 'current'
        base_manager_name = 'unscoped'

    def save(self, *args, **kwargs):
        # Auto-calculate is_within_spec before saving
        self.is_within_spec = self.evaluate_spec()
        super().save(*args, **kwargs)

    def evaluate_spec(self):
        if self.definition.type == "NUMERIC":
            if self.value_numeric is None:
                return False
            d = self.definition
            # A one-sided spec judges its one side; no nominal, nothing to judge against.
            # (None arithmetic here was a TypeError on every such reading: hunt #20.)
            if d.nominal is None:
                return True
            from decimal import Decimal
            v = Decimal(str(self.value_numeric))
            if d.lower_tol is not None and v < d.nominal - d.lower_tol:
                return False
            if d.upper_tol is not None and v > d.nominal + d.upper_tol:
                return False
            return True
        if self.definition.type == "PASS_FAIL":
            return self.value_pass_fail == "PASS"
        return False


class StepTransitionLog(SecureModel):
    """
    Logs each transition of a part from one step to the next within a manufacturing process.

    This model enables historical tracking of part progression for auditing, traceability,
    and metrics collection. Each log entry captures the part, the step it moved to,
    the operator who performed the transition, and the timestamp of the event.
    """

    step = models.ForeignKey("Steps", on_delete=models.SET_NULL, null=True, blank=True,
                             help_text="The step the part transitioned to.")
    """ForeignKey to the `Steps` instance representing the current step reached."""

    part = models.ForeignKey("Parts", on_delete=models.SET_NULL, null=True, blank=True,
                             help_text="The part that transitioned to the step. A reman core is a part too.")
    """ForeignKey to the `Parts` instance being tracked."""

    """ForeignKey to the `Core` instance being tracked."""

    operator = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                 help_text="The user (operator) who performed the step transition.")
    """ForeignKey to the `User` who executed the step transition."""

    # Second-person routing: a MANUAL decision point can be resolved by a lead
    # co-signing at an operator's station. `operator` stays the person who
    # performed the move (so it keeps its documented meaning consistently);
    # `authorized_by` names the lead who authorized the routing when that's a
    # different person, else null. Symmetric with FPIRecord.inspected_by /
    # performed_by.
    authorized_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='+',
                                      help_text="User who authorized the transition when different from "
                                                "the operator who performed it (co-signed routing). Null otherwise.")
    """ForeignKey to the `User` who authorized a co-signed transition (else null)."""

    reason = models.TextField(
        blank=True,
        help_text="Why, for a transition someone had to justify — a rollback's reason. The "
                  "WO Control dialog asked for it and the record dropped it (walk 2026-10-22).")

    timestamp = models.DateTimeField(auto_now_add=True,
                                     help_text="Timestamp automatically recorded at the time of transition.")
    """Datetime when the step transition occurred (auto-generated)."""

    class Meta:
        verbose_name_plural = 'Step Transition Log'
        verbose_name = 'Step Transition Log'

    @property
    def subject(self):
        """The Part or Core this log entry references (whichever is set)."""
        return self.part or self.core

    def __str__(self):
        """
        Return a human-readable summary of the transition event.
        """
        step_name = self.step.name if self.step else "(unknown step)"
        return f"Step '{step_name}' for {self.subject} completed {_when(self.timestamp)}"


class QaApproval(SecureModel):
    """
    Records QA staff approval for a work order at a specific step.

    Ensures proper authorization and audit trail for quality signoff requirements.

    The evidence fields below mirror `SubstepGateCompletion`: this row is what says a
    step released product, so it should say how sure we were of who released it. How
    much is asked of the inspector is the process author's choice
    (`Steps.qa_signoff_assurance`), not a fixed rule - the same two levels a substep's
    sign-off block offers. Rows written before 2026-10-14, and rows for a step whose
    author asked only for a check-off, are `NONE`: recorded under the signer's login
    and honest about it.
    """
    VERIFICATION_METHODS = [('NONE', 'Session only'), ('PASSWORD', 'Password re-entered')]

    step = models.ForeignKey("Steps", related_name='qa_approvals', on_delete=models.PROTECT)
    work_order = models.ForeignKey("WorkOrder", related_name='qa_approvals', on_delete=models.PROTECT)
    qa_staff = models.ForeignKey(User, related_name='qa_approvals', on_delete=models.PROTECT)
    fpi_record = models.ForeignKey(
        "FPIRecord", related_name='qa_approvals', on_delete=models.SET_NULL, null=True, blank=True,
        help_text="The first-piece pass/waive that released it. On a Per Shift / Per Equipment "
                  "step each context earns its own release; null = a direct step sign-off, "
                  "which releases the whole work order.")

    verification_method = models.CharField(max_length=16, choices=VERIFICATION_METHODS, default='NONE')
    """How the signer's identity was proven: the session alone, or a re-entered password."""

    signature_meaning = models.CharField(max_length=255, blank=True)
    """What was accepted, in words - server-derived from the step and work order, so
    the record says what the signature was for without reading the schema."""

    verified_at = models.DateTimeField(null=True, blank=True)
    """Server time at which the password was accepted. Null when none was asked for."""

    ip_address = models.GenericIPAddressField(null=True, blank=True)
    """Where the signature came from."""


class NCR(SecureModel):
    """A nonconformance: what is wrong, where it was found, how it was contained and
    whether it needs a CAPA. What is DECIDED about each thing it covers is a
    QuarantineDisposition under it — one per part (or per rejected lot quantity).

    Every failed inspection record belongs to one (services/qms/ncr.py): a single part's
    failure is an NCR with one part, a failed batch load or first-piece run is one NCR
    over its parts, and a person can raise one over parts they pick. A part that fails
    again while its NCR is open joins it. Open while anything under it is undecided or
    not yet done; closes when every disposition under it is closed.
    """

    STATE_CHOICES = [('OPEN', 'Open'), ('CLOSED', 'Closed')]
    SEVERITY_CHOICES = [
        ('CRITICAL', 'Critical'),   # Safety/regulatory, requires special handling
        ('MAJOR', 'Major'),         # Affects function, correctable
        ('MINOR', 'Minor'),         # Cosmetic, no function impact
    ]

    ncr_number = models.CharField(max_length=20, editable=False)
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default='OPEN')
    closed_at = models.DateTimeField(null=True, blank=True)

    description = models.TextField(blank=True)
    severity = models.CharField(max_length=10, choices=SEVERITY_CHOICES, default='MAJOR')
    # Set once a person writes the header (raises it with words, or edits it): until
    # then the description and severity follow the records as their findings land
    # (services/qms/ncr.refresh_description); after, they're the person's.
    header_by_hand = models.BooleanField(default=False)
    # The lowest the records may take the severity: a severity a person set on an NCR
    # combined into this one (ncr.combine_ncrs). The description still follows the
    # records; follow_severity never goes below this. Blank: no floor.
    severity_floor = models.CharField(max_length=10, choices=SEVERITY_CHOICES, blank=True,
                                      default='')

    # Where it was found. The parts' own dispositions keep the step each part is held
    # at, which routing reads; this is the header.
    step = models.ForeignKey('Steps', on_delete=models.PROTECT, null=True, blank=True, related_name='ncrs')
    work_order = models.ForeignKey('WorkOrder', on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='ncrs')
    # A failed batch cycle: the NCR covers the load.
    batch_execution = models.ForeignKey(
        'Tracker.BatchExecution', on_delete=models.PROTECT, null=True, blank=True, related_name='ncrs')
    raised_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='ncrs_raised')
    # Who owns it: its containment, its CAPA call, and its decisions (assigned with it —
    # services/qms/ncr.assign_ncr). Unowned, it waits in the QA queue to be taken.
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='ncrs_assigned')
    # Combined into another NCR (services/qms/ncr.combine_ncrs): its decisions and
    # records moved there, and it closed. Kept, not deleted — the history both ways.
    combined_into = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='combined_from')

    # Containment: the immediate action taken to prevent escape. Recorded once, for
    # everything the nonconformance covers. *_completed_by / *_at are who RECORDED it
    # (server-stamped); *_performed_by is who physically did it, when someone else
    # (user decision 2026-10-07).
    containment_action = models.TextField(blank=True, help_text="Immediate action taken to prevent escape")
    containment_completed_at = models.DateTimeField(null=True, blank=True)
    containment_completed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='ncr_containments')
    containment_performed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text="Who carried out the containment, if not the person recording it.")
    # A correction to recorded containment (services/qms/ncr.correct_containment) — the
    # only way it changes once recorded. The first wording stays, and the latest
    # correction says who, when and why; auditlog holds every step between.
    containment_original_action = models.TextField(blank=True, default='')
    containment_corrected_at = models.DateTimeField(null=True, blank=True)
    containment_corrected_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    containment_correction_reason = models.TextField(blank=True, default='')

    # Whether it needed a CAPA (services/qms/capa_decision.py). Null = undecided, which
    # nothing defaults: an NCR nobody promoted must be distinguishable from one nobody
    # looked at. PROMOTED is stamped when a CAPA links it.
    capa_decision = models.CharField(max_length=20, choices=CAPA_DECISION_CHOICES, null=True, blank=True,
                                     verbose_name='CAPA decision')
    capa_decision_note = models.TextField(blank=True, default='')
    capa_decided_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='ncr_capa_decisions')
    capa_decided_at = models.DateTimeField(null=True, blank=True)

    documents = GenericRelation('Documents')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'NCR'
        verbose_name_plural = 'NCRs'
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'ncr_number'], name='ncr_tenant_number_uniq'),
        ]
        indexes = [
            models.Index(fields=['state', 'created_at'], name='ncr_state_created_idx'),
        ]

    def __str__(self):
        return f"{self.ncr_number} - {self.get_state_display()}"

    def save(self, *args, **kwargs):
        if not self.ncr_number:
            from Tracker.services.core.clock import plant_year
            from Tracker.utils.sequences import generate_next_sequence
            # Numbered within its own tenant: with the tenant known, scope by it rather
            # than by the request's context (a beat task or fixture has none).
            self.ncr_number = generate_next_sequence(
                queryset=NCR.unscoped if self.tenant_id else NCR.objects,  # tenant-safe: filtered by tenant below
                number_field='ncr_number',
                prefix=f'NCR-{plant_year(self.tenant_id)}-', padding=6,   # the plant's year
                tenant=self.tenant if self.tenant_id else None)
        super().save(*args, **kwargs)


class QuarantineDispositionQuerySet(SecureQuerySet):
    """Row selection on a disposition's own fields (pattern search 12/17, batch 58)."""

    def live(self):
        """Not deleted."""
        return self.filter(archived=False)

    def open(self):
        """Live and not closed — still to decide or carry out."""
        return self.live().exclude(current_state='CLOSED')

    def undecided(self):
        """No decision type chosen."""
        return self.filter(models.Q(disposition_type='') | models.Q(disposition_type__isnull=True))

    def decided(self):
        """A decision someone made (is_decided): a type, and not a whole-lot reject
        request nobody has confirmed — a request carries the outcome asked for."""
        return (self.exclude(models.Q(disposition_type='') | models.Q(disposition_type__isnull=True))
                .exclude(material_lot__isnull=False, decision_authorized_by__isnull=True))


def _disposition_queryset(qs):
    return QuarantineDispositionQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class QuarantineDispositionManager(SecureManager):
    def get_queryset(self):
        return _disposition_queryset(super().get_queryset())

    def live(self):
        return self.get_queryset().live()

    def open(self):
        return self.get_queryset().open()


class UnscopedQuarantineDispositionManager(UnscopedSecureManager):
    """`unscoped` / `all_tenants`, and the reverse-relation base (`part.quarantinedisposition_set`,
    `ncr.dispositions`) — with the same rules."""

    def get_queryset(self):
        return _disposition_queryset(super().get_queryset())

    def live(self):
        return self.get_queryset().live()

    def open(self):
        return self.get_queryset().open()


class QuarantineDisposition(SecureModel):
    """
    The decision on one thing an NCR covers: a part, or a quantity of a rejected lot.

    Tracks the workflow for handling quarantined parts including rework, repair, scrap,
    use-as-is, and return-to-supplier decisions. Supports AS9100D and IATF 16949 requirements
    for automotive, aerospace, and remanufacturing industries. What is wrong — the
    description, severity and containment — is the NCR's (`ncr`).
    """

    STATE_CHOICES = [('OPEN', 'Open'), ('IN_PROGRESS', 'In Progress'), ('CLOSED', 'Closed'), ]

    DISPOSITION_TYPES = [
        ('REWORK', 'Rework'),           # Return to full conformance via process
        ('REPAIR', 'Repair'),           # AS9100: May deviate from spec, requires approval
        ('SCRAP', 'Scrap'),
        ('USE_AS_IS', 'Use As Is'),
        ('RETURN_TO_SUPPLIER', 'Return to Supplier'),
        # The finding was never real: its capture was voided and its report superseded.
        # Closes the record; the part carries on (user decision 2026-10-22).
        ('NOT_NONCONFORMANCE', 'Not a nonconformance'),
        # A customer's unit sent back to them as it came, unrepaired, with no CoC — QA's
        # decision on a customer-return NCR only (user ruling 2026-11-30); the returns
        # desk then ships it back (services/qms/customer_return.return_unrepaired).
        ('RETURN_TO_CUSTOMER', 'Return to customer unrepaired'),
    ]

    objects = QuarantineDispositionManager()
    unscoped = UnscopedQuarantineDispositionManager()
    all_tenants = UnscopedQuarantineDispositionManager()

    # Basic fields
    disposition_number = models.CharField(max_length=20, editable=False)
    current_state = models.CharField(max_length=15, choices=STATE_CHOICES, default='OPEN')
    disposition_type = models.CharField(max_length=20, choices=DISPOSITION_TYPES, blank=True)

    # The nonconformance this decides part of. Null only on rows made outside the
    # product's paths (services/qms/ncr.py puts every disposition under one).
    ncr = models.ForeignKey(NCR, on_delete=models.PROTECT, null=True, blank=True, related_name='dispositions')
    # False when the part wasn't held by it: a failed load's part already past the step,
    # a part already shipped when the NCR was raised. Its decision is a record; it holds
    # nothing (services/qms/nonconformance).
    held = models.BooleanField(default=True)

    # QA workflow: the decision is the work item QA takes.
    assigned_to = models.ForeignKey(User, on_delete=models.PROTECT, related_name='assigned_dispositions', null=True,
                                    blank=True)
    due_date = models.DateField(
        null=True, blank=True,
        help_text="Target resolution date - drives the due dot on quality inboxes")
    # *_completed_by / *_at record who RECORDED the step, stamped by the server (the
    # logged-in user, now). *_performed_by is who physically did it, when that was
    # someone else (a clerk entering work done on the floor). Kept apart on purpose:
    # the record must say who vouched for it as well as who did it (user decision
    # 2026-10-07).
    resolution_notes = models.TextField(blank=True)

    # Customer approval tracking (simple - airgapped LAN)
    requires_customer_approval = models.BooleanField(default=False)
    customer_approval_received = models.BooleanField(default=False)
    customer_approval_reference = models.CharField(
        max_length=100, blank=True,
        help_text="PO#, email reference, or approval document number"
    )
    customer_approval_date = models.DateField(null=True, blank=True)

    # Scrap verification (optional, not enforced as gate)
    scrap_verified = models.BooleanField(default=False)
    scrap_verification_method = models.CharField(
        max_length=100, blank=True,
        help_text="How product was rendered unusable: crushed, marked, etc."
    )
    scrap_verified_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='scrap_verifications'
    )
    scrap_verified_at = models.DateTimeField(null=True, blank=True)

    # Resolution tracking
    resolution_completed = models.BooleanField(default=False)
    resolution_completed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='completed_dispositions')
    resolution_completed_at = models.DateTimeField(null=True, blank=True)
    resolution_performed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text="Who carried out the resolution (rework, repair, scrap), if not the person closing it.",
    )

    # Decision authorization. The disposition decision (choosing the
    # disposition_type) is the authorized act, per AS9100/ISO 9001 8.7 and
    # 21 CFR 820.90: the record must carry the signature of the individual
    # authorizing the disposition. Set by `services.qms.disposition.decide_disposition`
    # (which is co-signable via `approve_disposition`); USE_AS_IS / REPAIR
    # additionally require recorded customer approval before the decision is taken.
    decision_authorized_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='authorized_dispositions')
    decision_authorized_at = models.DateTimeField(null=True, blank=True)

    # Relationships
    part = models.ForeignKey('Parts', on_delete=models.PROTECT, null=True, blank=True)
    # A rejected lot of purchased material, and how much of it — in pieces (stock
    # units), so a supplier's defect rate can be told from its lot reject rate.
    material_lot = models.ForeignKey(
        'Tracker.MaterialLot', on_delete=models.PROTECT, null=True, blank=True,
        related_name='dispositions',
        help_text="The rejected material lot this disposition decides.")
    quantity = models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True,
        help_text="How much is dispositioned, in the lot's stock unit.")
    # A lot rejected or scrapped AFTER it was accepted (expiry, damage here, a defect
    # found later) counts against its supplier only when this says so (user ruling
    # 2026-12-21): a required yes/no on that reject. Empty for a reject decided at
    # receiving inspection, which counts as before.
    supplier_caused = models.BooleanField(
        null=True, blank=True,
        help_text="For a lot rejected after acceptance: whether the supplier caused it.")
    # A whole-lot reject REQUEST whose inspector asked for a SCAR: it is raised when the
    # reject is confirmed, and dropped if the request is declined (lot_reject).
    scar_on_confirm = models.BooleanField(
        default=False,
        help_text="Raise a SCAR on the lot's supplier when this whole-lot request is confirmed.")
    step =models.ForeignKey('Steps', on_delete=models.PROTECT, null=True, blank=True, related_name='dispositions')
    quality_reports = models.ManyToManyField('QualityReports', related_name='dispositions')
    documents = GenericRelation('Documents')

    # MRB: set when a part was escalated here by a step's visit cap — the step whose
    # cap it hit. The decision routes the part out (services/qms/mrb.py), and each
    # rework decision buys that step one more visit (user decision 2026-10-22).
    escalated_from_step = models.ForeignKey(
        'Steps', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    # Closed as moot when another decision ended the part (scrapped or returned under it):
    # nothing left to decide. Correcting that ending reopens the ones it closed
    # (services/qms/part_decisions; user ruling 2026-12-15).
    moot_under = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='mooted')
    # What carrying this decision out actually did (services/qms/disposition — the effect
    # record; quality hunt 1 round 6): for a part its kind (ENDED, ROUTED_TO_REWORK,
    # RELEASED, NO_EFFECT), the status and step before and after, the order it closed or
    # reopened, the rework count change; for a lot each piece of the delivery as it was.
    # Null until carried out. A correction undoes exactly this, or refuses when the part
    # has moved on from it. Replaces ended_from_status (0367), carried into it.
    effect = models.JSONField(null=True, blank=True)

    @property
    def awaiting_rework(self) -> bool:
        """A part's rework or repair not yet done — a thin wrapper over
        services.qms.part_decisions.rework_outstanding, which reads whether it was done
        off the effect record and the part's visits."""
        from Tracker.services.qms.part_decisions import rework_outstanding
        return rework_outstanding(self)

    # Rework tracking
    rework_attempt_at_step = models.IntegerField(default=1)
    """Which rework attempt this is at the specific step (1st, 2nd, 3rd, etc.)"""

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Disposition'
        verbose_name_plural = 'Dispositions'
        # Its own managers above: SecureModel's manager names restated (test_manager_scoping).
        base_manager_name = 'unscoped'
        default_manager_name = 'unscoped'
        permissions = [
            ("approve_disposition", "Can approve disposition decisions"),
            ("close_disposition", "Can close dispositions"),
        ]
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'disposition_number'], name='disposition_tenant_number_uniq'),
        ]
        indexes = [
            models.Index(fields=['current_state', 'created_at'], name='disposition_state_created_idx'),
            models.Index(fields=['part', 'current_state'], name='disposition_part_state_idx'),
        ]

    def __str__(self):
        return f"{self.disposition_number} - {self.get_current_state_display()}"

    def save(self, *args, **kwargs):
        from Tracker.models import PartsStatus

        old_disposition_type = None
        old_state = None

        # Track changes for status updates. Use `_state.adding`, not
        # `self.pk` — SecureModel assigns pks at instantiation, so
        # `if self.pk:` is always True and fires on insert too.
        if not self._state.adding:
            try:
                old_instance = QuarantineDisposition.objects.get(pk=self.pk)
                old_disposition_type = old_instance.disposition_type
                old_state = old_instance.current_state
            except QuarantineDisposition.DoesNotExist:
                pass

        if not self.disposition_number:
            self.disposition_number = self._generate_disposition_number()

        # Auto-set requires_customer_approval for use_as_is or repair
        if self.disposition_type in ['USE_AS_IS', 'REPAIR']:
            self.requires_customer_approval = True

        # Auto-transition from open to in_progress when disposition type is set
        if self.disposition_type and self.current_state == 'OPEN':
            self.current_state = 'IN_PROGRESS'

        # Block transition to closed if annotations are pending
        if self.current_state == 'CLOSED' and old_state != 'CLOSED':
            has_pending, pending_reports = self.has_pending_annotations()
            if has_pending:
                raise ValueError(
                    f"Cannot close disposition: 3D annotations required for {len(pending_reports)} inspection record(s). "
                    "Complete annotations before closing."
                )

        super().save(*args, **kwargs)

        # Apply the decision to the part only when the disposition_type is set or
        # changed (the OPEN->IN_PROGRESS decision) — NOT on a pure state change such
        # as close, so a later close can't re-apply or re-increment the rework
        # counter. Business logic lives in services.qms.disposition, not save().
        if old_disposition_type != self.disposition_type and self.disposition_type and self.part:
            from Tracker.services.qms.disposition import apply_disposition_to_part
            apply_disposition_to_part(self)

    def _generate_disposition_number(self):
        """Generate disposition number with race condition protection.

        Uses SELECT FOR UPDATE to prevent duplicates under concurrent load.
        """
        from Tracker.utils.sequences import generate_next_sequence

        from Tracker.services.core.clock import plant_year
        year = plant_year(self.tenant_id)   # the plant's year, not UTC's (batch 61, 6)
        prefix = f'DISP-{year}-'

        return generate_next_sequence(
            queryset=QuarantineDisposition.objects,
            number_field='disposition_number',
            prefix=prefix,
            padding=6,
            tenant=self.tenant if self.tenant_id else None
        )

    def complete_resolution(self, completed_by_user):
        """Thin wrapper — delegates to `services.qms.disposition.complete_disposition_resolution`."""
        from Tracker.services.qms.disposition import complete_disposition_resolution
        return complete_disposition_resolution(self, completed_by_user)

    def has_pending_annotations(self):
        """
        Check if any linked quality reports require 3D annotations but don't have any.
        Returns tuple: (has_pending: bool, pending_reports: list of report IDs)
        """
        pending_reports = []

        # A superseded report was withdrawn (its capture voided): annotating the defect it
        # claimed would record one that wasn't there (walk 2026-10-22).
        # Walks `.all()` so the disposition list's prefetch serves it (it asked per row,
        # twice — can_be_completed and the blockers; slow-page review 2026-12-02).
        for report in self.quality_reports.all():
            if report.superseded_at is not None:
                continue
            # Check if any error type on this report requires 3D annotation
            requires_annotation = any(e.requires_3d_annotation for e in report.errors.all())

            if requires_annotation:
                # Check if the report has any annotations
                has_annotations = report.annotations.exists()
                if not has_annotations:
                    pending_reports.append(report.id)

        return (len(pending_reports) > 0, pending_reports)

    @property
    def is_decided(self) -> bool:
        """Has a decision someone made — not a whole-lot reject request, which carries the
        outcome asked for and waits to be confirmed (or declined) on the lot."""
        return bool(self.disposition_type) and not (
            self.material_lot_id and not self.decision_authorized_by_id)

    def can_be_completed(self):
        """Check if disposition is ready to be marked as completed"""
        if not self.is_decided:  # Must have a decision someone made
            return False
        if self.current_state not in ['OPEN', 'IN_PROGRESS']:  # Must be active
            return False
        if self.resolution_completed:  # Not already completed
            return False
        if self.awaiting_rework:  # closes itself on re-inspection
            return False

        # Check for pending 3D annotations
        has_pending, _ = self.has_pending_annotations()
        if has_pending:
            return False

        return not self._needs_containment()

    def _needs_containment(self) -> bool:
        """Containment (AS9100, Level 1): a CRITICAL/MAJOR nonconformance must record a
        containment action, on its NCR, before a decision under it is completed. A
        withdrawn finding (NOT_NONCONFORMANCE) had nothing to contain (re-walk 2026-10-22)."""
        ncr = self.ncr
        return (ncr is not None and ncr.severity in ('CRITICAL', 'MAJOR')
                and not (ncr.containment_action or '').strip()
                and self.disposition_type != 'NOT_NONCONFORMANCE')

    def get_completion_blockers(self, *, rework_verified: bool = False):
        """Get list of reasons why disposition cannot be completed. ``rework_verified``:
        the reworked part passed re-inspection (2e's close)."""
        blockers = []
        if self.awaiting_rework and not rework_verified:
            blockers.append("A rework or repair closes itself when the reworked part passes "
                            "re-inspection; to change course, Correct decision")

        if not self.disposition_type:
            blockers.append("No disposition decision selected")
        elif not self.is_decided:
            # A whole-lot reject request (quality round 3, 2): the outcome it asks for
            # isn't a decision until someone confirms it on the lot.
            blockers.append("This is a reject request for the lot: decide it from the lot "
                            "(Confirm or Decline)")
        if self.current_state not in ['OPEN', 'IN_PROGRESS']:
            blockers.append(f"Disposition is {self.get_current_state_display()}, not active")
        if self.resolution_completed:
            blockers.append("Resolution already completed")

        has_pending, pending_reports = self.has_pending_annotations()
        if has_pending:
            blockers.append(f"3D annotations required for {len(pending_reports)} inspection record(s)")

        if self._needs_containment():
            blockers.append(f"Containment action required on {self.ncr.ncr_number} before closing "
                            f"a decision on a CRITICAL/MAJOR nonconformance")

        return blockers

    def get_step_rework_count(self):
        """Get number of rework attempts at this step for this part"""
        if not self.part or not self.step:
            return 0

        return QuarantineDisposition.objects.filter(part=self.part, step=self.step, disposition_type='REWORK',
            current_state='CLOSED').count()

    def check_rework_limit_exceeded(self, max_attempts=2):
        """Check if rework limit exceeded at this step (default 2 attempts)"""
        if not self.step or self.disposition_type != 'REWORK':
            return False

        current_count = self.get_step_rework_count()
        return current_count >= max_attempts

    def calculate_rework_attempt_number(self):
        """Calculate which rework attempt this is at the current step"""
        if not self.part or not self.step:
            return 1

        existing_rework_count = QuarantineDisposition.objects.filter(part=self.part, step=self.step,
            disposition_type='REWORK').count()

        return existing_rework_count + 1


# ============================================================================
# 3D MODELS AND HEATMAP ANNOTATIONS
# ============================================================================

class CapaType(models.TextChoices):
    CORRECTIVE = 'CORRECTIVE', 'Corrective Action'
    PREVENTIVE = 'PREVENTIVE', 'Preventive Action'
    CUSTOMER_COMPLAINT = 'CUSTOMER_COMPLAINT', 'Customer Complaint'
    INTERNAL_AUDIT = 'INTERNAL_AUDIT', 'Internal Audit'
    SUPPLIER = 'SUPPLIER', 'Supplier Issue'


class CapaSeverity(models.TextChoices):
    CRITICAL = 'CRITICAL', 'Critical'
    MAJOR = 'MAJOR', 'Major'
    MINOR = 'MINOR', 'Minor'


class CapaStatus(models.TextChoices):
    OPEN = 'OPEN', 'Open'
    IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
    PENDING_VERIFICATION = 'PENDING_VERIFICATION', 'Pending Verification'
    CLOSED = 'CLOSED', 'Closed'
    CANCELLED = 'CANCELLED', 'Cancelled'


# A CAPA that is over: closed, or cancelled — by its stored status or its computed one
# (the status every page shows). CAPA.is_open and `.open()` below read both.
CAPA_ENDED_STATUSES = frozenset({CapaStatus.CLOSED, CapaStatus.CANCELLED})


class SupplierQualification(SecureModel):
    """Approved-supplier-list / qualification record: a supplier approved for a
    scope (part type, commodity, or special process), with a lifecycle + expiry.

    The ASL is the set of records with an active, in-date APPROVED/CONDITIONAL
    status — a derived query, not a separate table. Re-qualification creates a new
    record (history preserved); status changes are auditlog-tracked mutations.
    Lifecycle transitions live in services/qms/supplier_qualification.py — save()
    only auto-fills the sequence number.
    """

    SCOPE_PART_TYPE = 'PART_TYPE'
    SCOPE_COMMODITY = 'COMMODITY'
    SCOPE_SPECIAL_PROCESS = 'SPECIAL_PROCESS'
    SCOPE_TYPE_CHOICES = [
        (SCOPE_PART_TYPE, 'Part Type'),
        (SCOPE_COMMODITY, 'Commodity'),
        (SCOPE_SPECIAL_PROCESS, 'Special Process'),
    ]

    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('CONDITIONAL', 'Conditional'),
        ('SUSPENDED', 'Suspended'),
        ('EXPIRED', 'Expired'),
        ('DISQUALIFIED', 'Disqualified'),
    ]
    ACTIVE_STATUSES = ('APPROVED', 'CONDITIONAL')
    # In force as a record: an active status, not deleted, and its supplier not deleted.
    # The expiry sweeps and reminders read it: a deleted record expired again (and
    # re-held released lots); a deleted supplier's kept being reminded about.
    LIVE = models.Q(archived=False, supplier__archived=False, status__in=ACTIVE_STATUSES)

    BASIS_CHOICES = [
        ('AUDIT', 'Audit'),
        ('PPAP', 'PPAP'),
        ('FAI', 'First Article'),
        ('SURVEY', 'Survey'),
        ('HISTORICAL', 'Historical'),
        # The supplier holds a third-party certificate — each cert is its own record,
        # with its own expiry, so the expiry sweeps and reminders cover it unchanged.
        ('CERTIFICATION', 'Certification'),
    ]
    CERTIFICATION_TYPE_CHOICES = [
        ('ISO9001', 'ISO 9001'),
        ('IATF16949', 'IATF 16949'),
        ('AS9100', 'AS9100'),
        ('NADCAP', 'Nadcap'),
        ('OTHER', 'Other'),
    ]

    qualification_number = models.CharField(max_length=20, editable=False)
    supplier = models.ForeignKey('Tracker.Companies', on_delete=models.CASCADE, related_name='qualifications')
    scope_type = models.CharField(max_length=20, choices=SCOPE_TYPE_CHOICES, default=SCOPE_PART_TYPE)
    part_type = models.ForeignKey(
        'Tracker.PartTypes', on_delete=models.CASCADE, null=True, blank=True,
        related_name='supplier_qualifications',
        help_text='Scope target when scope_type=PART_TYPE.')
    scope_label = models.CharField(
        max_length=120, blank=True,
        help_text='Commodity or special-process name for COMMODITY/SPECIAL_PROCESS scopes.')

    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='PENDING')
    basis = models.CharField(max_length=15, choices=BASIS_CHOICES, blank=True)
    certification_type = models.CharField(
        max_length=12, choices=CERTIFICATION_TYPE_CHOICES, blank=True,
        help_text="Which certificate, when the basis is Certification.")
    effective_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)

    approval_request = models.ForeignKey(
        'Tracker.ApprovalRequest', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    qualified_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    notes = models.TextField(blank=True)
    documents = GenericRelation('Documents')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Supplier Qualification'
        verbose_name_plural = 'Supplier Qualifications'
        permissions = [
            ('approve_supplierqualification', 'Can grant/approve supplier qualifications'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'qualification_number'],
                name='supplierqualification_tenant_number_uniq'),
        ]
        indexes = [
            models.Index(fields=['supplier', 'status'], name='squal_supplier_status_idx'),
            models.Index(fields=['status', 'expiry_date'], name='squal_status_expiry_idx'),
        ]

    def __str__(self):
        return f"{self.qualification_number} - {self.supplier.name} [{self.status}]"

    @property
    def scope_display(self):
        if self.scope_type == self.SCOPE_PART_TYPE and self.part_type_id:
            return self.part_type.name
        return self.scope_label or self.get_scope_type_display()

    def save(self, *args, **kwargs):
        if not self.qualification_number:
            self.qualification_number = self._generate_number()
        super().save(*args, **kwargs)

    def _generate_number(self):
        from Tracker.utils.sequences import generate_next_sequence
        from Tracker.services.core.clock import plant_year
        year = plant_year(self.tenant_id)   # the plant's year, not UTC's (batch 61, 6)
        return generate_next_sequence(
            queryset=SupplierQualification.objects,
            number_field='qualification_number',
            prefix=f'SQUAL-{year}-',
        )


class SupplierStanding(SecureModel):
    """The standing review's state for one supplier: the recommendation in force and when
    its spell began — a breach that has run on unbroken since then. Written only by
    supplier_standing.review_and_notify. Its notice is keyed on (action, since): a repeat
    within a spell doesn't re-send, and a fresh breach after a recovery does. Its own
    table because the supplier (Companies) is versioned and this is not an edit of it."""
    supplier = models.OneToOneField('Companies', on_delete=models.CASCADE, related_name='standing')
    action = models.CharField(max_length=32, blank=True, default='',
                              help_text="The recommendation in force; empty when none.")
    since = models.DateTimeField(null=True, blank=True,
                                 help_text="When the current recommendation's spell began.")
    statuses = models.CharField(max_length=200, blank=True, default='',
                                help_text="The supplier's active qualification statuses the "
                                          "spell was judged on; a change starts a new spell.")

    def __str__(self):
        return f"{self.supplier} standing: {self.action or 'none'}"


class PartApproval(SecureModel):
    """Part-approval gate: a (part_type, supplier) approved for production via **PPAP**
    (auto/IATF) or **FAI / AS9102** (aero), with a lifecycle + expiry. The receiving gate
    checks for an active (APPROVED/CONDITIONAL), in-date record for the lot's
    (part_type, supplier). Re-approval creates a new record (history preserved); status
    changes are auditlog-tracked mutations. Lifecycle transitions live in
    services/qms/part_approval.py; save() only auto-fills the sequence number.

    Approval-STATE only — full PPAP-element / AS9102 form management stays external
    (consistent with SupplierQualification and the change_control customer-notification flag).
    """

    APPROVAL_PPAP = 'PPAP'
    APPROVAL_FAI = 'FAI'
    APPROVAL_TYPE_CHOICES = [
        (APPROVAL_PPAP, 'PPAP'),
        (APPROVAL_FAI, 'First Article (FAI / AS9102)'),
    ]

    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('CONDITIONAL', 'Conditional'),
        ('SUSPENDED', 'Suspended'),
        ('EXPIRED', 'Expired'),
        ('DISQUALIFIED', 'Disqualified'),
    ]
    ACTIVE_STATUSES = ('APPROVED', 'CONDITIONAL')
    # In force as a record: an active status, not deleted, and its supplier not deleted.
    # The expiry sweeps and reminders read it: a deleted record expired again (and
    # re-held released lots); a deleted supplier's kept being reminded about.
    LIVE = models.Q(archived=False, supplier__archived=False, status__in=ACTIVE_STATUSES)

    approval_number = models.CharField(max_length=20, editable=False)
    part_type = models.ForeignKey(
        'Tracker.PartTypes', on_delete=models.CASCADE, related_name='part_approvals')
    supplier = models.ForeignKey(
        'Tracker.Companies', on_delete=models.CASCADE, related_name='part_approvals')
    approval_type = models.CharField(max_length=10, choices=APPROVAL_TYPE_CHOICES, default=APPROVAL_PPAP)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='PENDING')
    reference = models.CharField(
        max_length=120, blank=True,
        help_text='PPAP/FAI package or submission reference (the artifact stays external).')
    effective_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)

    approval_request = models.ForeignKey(
        'Tracker.ApprovalRequest', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    approved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    notes = models.TextField(blank=True)
    documents = GenericRelation('Documents')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Part Approval'
        verbose_name_plural = 'Part Approvals'
        permissions = [
            ('approve_partapproval', 'Can grant/approve part approvals'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'approval_number'],
                name='partapproval_tenant_number_uniq'),
        ]
        indexes = [
            models.Index(fields=['part_type', 'supplier', 'status'], name='partappr_pt_sup_status_idx'),
            models.Index(fields=['status', 'expiry_date'], name='partappr_status_expiry_idx'),
        ]

    def __str__(self):
        pt = self.part_type.name if self.part_type_id else '-'
        sup = self.supplier.name if self.supplier_id else '-'
        return f"{self.approval_number} - {pt} / {sup} [{_label(self, 'status')}]"

    def save(self, *args, **kwargs):
        if not self.approval_number:
            self.approval_number = self._generate_number()
        super().save(*args, **kwargs)

    def _generate_number(self):
        from Tracker.utils.sequences import generate_next_sequence
        from Tracker.services.core.clock import plant_year
        year = plant_year(self.tenant_id)   # the plant's year, not UTC's (batch 61, 6)
        return generate_next_sequence(
            queryset=PartApproval.objects,
            number_field='approval_number',
            prefix=f'PA-{year}-',
        )


class CapaQuerySet(SecureQuerySet):
    def open(self):
        """Live and not over: not deleted, and neither closed nor cancelled, stored or
        computed (CAPA.is_open's rule, in SQL) — as the other models' open() are live."""
        return (self.filter(archived=False)
                .exclude(status__in=CAPA_ENDED_STATUSES)
                .annotate(_open_status=CAPA.computed_status_annotation())
                .exclude(_open_status__in=CAPA_ENDED_STATUSES))


def _capa_queryset(qs):
    return CapaQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class CapaManager(SecureManager):
    def get_queryset(self):
        return _capa_queryset(super().get_queryset())

    def open(self):
        return self.get_queryset().open()


class UnscopedCapaManager(UnscopedSecureManager):
    def get_queryset(self):
        return _capa_queryset(super().get_queryset())

    def open(self):
        return self.get_queryset().open()


class CAPA(SecureModel):
    """
    Corrective and Preventive Action tracking model.

    Manages the full CAPA lifecycle from problem identification through
    root cause analysis, corrective actions, verification, and closure.
    """

    # The same managers as every SecureModel, carrying CapaQuerySet's `.open()`.
    objects = CapaManager()
    unscoped = UnscopedCapaManager()
    all_tenants = UnscopedCapaManager()

    capa_number = models.CharField(max_length=30, help_text="Auto-generated: CAPA-{type}-{year}-{seq}")
    capa_type = models.CharField(max_length=30, choices=CapaType.choices)
    severity = models.CharField(max_length=20, choices=CapaSeverity.choices)
    status = models.CharField(max_length=30, choices=CapaStatus.choices, default=CapaStatus.OPEN)

    # Problem description
    problem_statement = models.TextField(help_text="Clear description of the problem")
    immediate_action = models.TextField(null=True, blank=True, help_text="Containment action taken immediately")

    # Assignment and dates
    initiated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='capas_initiated')
    # The plant's day it was raised, set on insert (save) — `auto_now_add` stamped the
    # server's (UTC) date: a SCAR raised in a New York evening read tomorrow (reports
    # hunt 2a, O2).
    initiated_date = models.DateField(editable=False)
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='capas_assigned')
    due_date = models.DateField(null=True, blank=True, help_text="User-set due date")
    completed_date = models.DateField(null=True, blank=True)

    # Verification
    verified_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='capas_verified')

    # Approval workflow fields (for Critical/Major CAPAs)
    approval_required = models.BooleanField(
        default=False,
        help_text="Whether this CAPA requires management approval (auto-set for Critical/Major)"
    )
    approval_status = models.CharField(
        max_length=20,
        choices=[
            ('NOT_REQUIRED', 'Not Required'),
            ('PENDING', 'Pending'),
            ('APPROVED', 'Approved'),
            ('REJECTED', 'Rejected'),
        ],
        default='NOT_REQUIRED',
        help_text="Approval workflow status"
    )
    approved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='capas_approved'
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    allow_self_verification = models.BooleanField(default=False, help_text="Allow initiator/assignee to verify their own CAPA (requires justification)")

    # Context links
    part = models.ForeignKey('Parts', on_delete=models.SET_NULL, null=True, blank=True, help_text="Representative part if applicable")
    step = models.ForeignKey('Steps', on_delete=models.SET_NULL, null=True, blank=True, help_text="Process step where issue occurred")
    work_order = models.ForeignKey('WorkOrder', on_delete=models.SET_NULL, null=True, blank=True)
    supplier = models.ForeignKey(
        'Tracker.Companies', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='supplier_capas',
        help_text="Supplier this CAPA is raised against (Supplier Corrective Action / SCAR).",
    )

    # Links to triggering issues
    quality_reports = models.ManyToManyField('QualityReports', blank=True, related_name='capas')
    dispositions = models.ManyToManyField('QuarantineDisposition', blank=True, related_name='capas')
    # The nonconformances it acts on; its affected parts are theirs. Linking a report or
    # a disposition links its NCR too (services/qms/ncr.link_capa_ncrs).
    ncrs = models.ManyToManyField('NCR', blank=True, related_name='capas')

    # Documents
    documents = GenericRelation('Documents')

    class Meta:
        # Its own managers above: SecureModel's manager names restated, or the raising
        # scoped manager becomes Django's default (test_manager_scoping).
        base_manager_name = 'unscoped'
        default_manager_name = 'unscoped'
        ordering = ['-initiated_date']
        verbose_name = 'CAPA'
        verbose_name_plural = 'CAPAs'
        indexes = [
            models.Index(fields=['capa_number']),
            models.Index(fields=['status', 'due_date']),
            models.Index(fields=['severity', 'status']),
        ]
        permissions = [
            ("initiate_capa", "Can initiate new CAPAs"),
            # Closure is the `verify_capa` effectiveness decision — there is no
            # separate close action, so there is no `close_capa`. Approval of a
            # CAPA plan is a CAPA_APPROVAL request, authorized by the template's
            # approver bindings like every other approval type, so there is no
            # `approve_capa` either. Both existed and gated nothing (removed
            # 2026-10-15).
            ("verify_capa", "Can verify CAPA effectiveness"),
        ]
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'capa_number'], name='capa_tenant_number_uniq'),
        ]

    def __str__(self):
        return f"{self.capa_number} - {self.get_severity_display()} - {self.get_status_display()}"

    @property
    def approval_status_label(self) -> str:
        """The plan-approval state in words, for every reader (the screen's
        approval_status_display and the CAPA report). Required but not asked for — a
        withdrawn request (approval.withdraw reverts to NOT_REQUIRED), or never asked —
        read "Not required" on a Major CAPA (reports hunt r1 round 2, R7)."""
        if self.approval_required and self.approval_status == 'NOT_REQUIRED':
            return "Approval required — not yet requested"
        return self.get_approval_status_display()

    @property
    def scar_number(self) -> str:
        """The supplier-facing number for a supplier CAPA: SCAR-… (the record stays the
        CAPA; supplier CAPA numbers are "CAPA-SU-YYYY-NNN"). One display rule for every
        document that names the SCAR — the RTV sheet printed the raw CAPA number while
        the SCAR said SCAR-… (reports hunt 2a, K5)."""
        return (self.capa_number or "").replace("CAPA-SU-", "SCAR-").replace("CAPA-", "SCAR-")

    def save(self, *args, **kwargs):
        """Auto-generate CAPA number on creation; capture prior assignee for
        reassignment-detection in `notify_assignment` signal handler.

        The `_old_assigned_to_id` snapshot mirrors the `_old_status` pattern
        on `ApprovalRequest`. Without it, signal-driven reassignment
        notifications fire only on create because no other write populates
        an "assigned_to changed" predicate.
        """
        if self._state.adding:
            # Auto-fill, as auto_now_add did — on insert, always — on the plant's day.
            from Tracker.services.core.clock import tenant_today
            self.initiated_date = tenant_today(self.tenant)
        if not self.capa_number:
            self.capa_number = self.generate_capa_number(self.capa_type, self.initiated_date, self.tenant)

        # Snapshot the previously-persisted assignee on update so the post_save
        # signal can detect reassignment without an ad-hoc `_changed_fields`
        # contract. `_state.adding` is the canonical insert-vs-update flag for
        # SecureModel (which pre-assigns pks at instantiation).
        if not self._state.adding:
            try:
                old = CAPA.all_tenants.only('assigned_to_id').get(pk=self.pk)
                self._old_assigned_to_id = old.assigned_to_id
            except CAPA.DoesNotExist:
                self._old_assigned_to_id = None

        super().save(*args, **kwargs)

    @classmethod
    def generate_capa_number(cls, capa_type, initiated_date, tenant=None):
        """Auto-generate CAPA number: CAPA-{type_code}-{year}-{sequence}

        Uses SELECT FOR UPDATE to prevent race conditions under concurrent load.

        Examples:
        - CAPA-CA-2025-001 (Corrective Action)
        - CAPA-PA-2025-002 (Preventive Action)
        - CAPA-CC-2025-003 (Customer Complaint)
        """
        from Tracker.utils.sequences import generate_next_sequence

        type_codes = {
            'corrective': 'CA',
            'preventive': 'PA',
            'customer_complaint': 'CC',
            'internal_audit': 'IA',
            'supplier': 'SU'
        }
        year = initiated_date.year
        # CapaType values are uppercase ('SUPPLIER'); the code map is keyed lowercase.
        type_code = type_codes.get((capa_type or '').lower(), 'XX')
        prefix = f"CAPA-{type_code}-{year}-"

        return generate_next_sequence(
            queryset=cls.objects,
            number_field='capa_number',
            prefix=prefix,
            padding=3,
            tenant=tenant
        )

    @classmethod
    def suggest_due_date(cls, severity, initiated_date):
        """Suggest default due date based on severity

        - CRITICAL: 30 business days
        - MAJOR: 60 business days
        - MINOR: 90 business days
        """
        from datetime import timedelta
        days_map = {'critical': 30, 'major': 60, 'minor': 90}
        days = days_map.get(severity, 90)
        # Simple calendar days for now, could add business day calculation
        return initiated_date + timedelta(days=days)

    def rca_complete(self):
        """The RCA has a root cause written down. A blank summary is not one — this
        used to check `is not None`, so an empty string counted as complete."""
        if not hasattr(self, 'rca_records') or not self.rca_records.exists():
            return False
        return bool((self.rca_records.first().root_cause_summary or '').strip())

    def rca_verified(self):
        """The root cause is complete AND verified (approved under the independence
        rule). The 8D order — verify the cause (D4) before choosing and checking
        actions — is how ISO 9001 10.2.1(b) / IATF 10.2.3 are read: effectiveness
        can't be checked against a cause nobody confirmed. Containment and tasks are
        deliberately not gated on it."""
        if not self.rca_complete():
            return False
        return (self.rca_records.first().root_cause_verification_status
                == RootCauseVerificationStatus.VERIFIED)

    def _live_tasks(self):
        """The CAPA's tasks, less deleted ones. Deleting a task archives it, and every
        reader below counted it still — a CAPA with a deleted open task could never
        reach verification (hunt 2026-11-10, N1)."""
        return self.tasks.filter(archived=False)

    # A task in one of these is done with; every other is still to do.
    DONE_TASK_STATUSES = ('COMPLETED', 'CANCELLED')

    def _open_tasks(self):
        """Tasks still to do. A cancelled task is done with — it stays on record as
        cancelled, and it blocked closing the CAPA forever (round-3 #2)."""
        return self._live_tasks().exclude(status__in=self.DONE_TASK_STATUSES)

    # The readers below walk `.all()` rather than `.filter()`, so CAPAViewSet's prefetch
    # of tasks and verifications serves a whole list page; a `.filter()` is a fresh
    # query every time, and the CAPA list ran ~30 per row (slow-page review 2026-12-02).
    def _live_task_list(self):
        return [t for t in self.tasks.all() if not t.archived]

    def _open_task_list(self):
        return [t for t in self._live_task_list()
                if t.status not in self.DONE_TASK_STATUSES]

    def all_tasks_completed(self):
        """Check if all tasks are completed"""
        if not hasattr(self, 'tasks'):
            return True
        return not self._open_task_list()

    def has_confirmed_verification(self):
        """Check if there's a verification with CONFIRMED effectiveness"""
        if not hasattr(self, 'verifications'):
            return False
        return any(v.effectiveness_result == 'CONFIRMED' for v in self.verifications.all())

    @property
    def computed_status(self):
        """Derive CAPA status from task/RCA/verification state.

        Status logic:
        - CLOSED: Has verified effectiveness confirmed
        - PENDING_VERIFICATION: All tasks complete + RCA done, awaiting verification
        - IN_PROGRESS: At least one task exists or RCA started
        - OPEN: No work started yet
        - CANCELLED: cancelled (stored) — nothing derives past it. Without this branch a
          cancelled CAPA read Open / In progress and counted overdue (batch 60).
        """
        if self.status == CapaStatus.CANCELLED:
            return CapaStatus.CANCELLED
        # Check for closure first
        if self.has_confirmed_verification():
            return CapaStatus.CLOSED

        # Check if ready for verification
        if self.all_tasks_completed() and self.rca_verified():
            # Has tasks and they're all done, plus RCA is complete
            if hasattr(self, 'tasks') and self._live_task_list():
                return CapaStatus.PENDING_VERIFICATION

        # A plan awaiting its approval (or rejected) hasn't started, whatever containment
        # tasks it holds: work begins once approved (ruling 2026-10-20). It read "In
        # progress" beside "needs approval before work can begin" (walk 2026-12-02).
        if self.approval_status in ('PENDING', 'REJECTED'):
            return CapaStatus.OPEN

        # Check if work has started
        has_tasks = hasattr(self, 'tasks') and bool(self._live_task_list())
        has_rca = hasattr(self, 'rca_records') and self.rca_records.exists()
        if has_tasks or has_rca:
            return CapaStatus.IN_PROGRESS

        return CapaStatus.OPEN

    @staticmethod
    def computed_status_annotation():
        """SQL mirror of `computed_status`, for filtering and ordering.

        `computed_status` is a Python property, so it can't be filtered in the
        database. Without this, `filterset_fields = ['status', ...]` filtered
        the *stored* `status` column while the API and table rendered the
        *computed* one — so filtering by the status you could see returned the
        wrong rows (filter "In Progress" and you'd get one of the five rows
        displaying In Progress; filter "Open" and you'd get rows displaying
        In Progress).

        Deliberately defined next to `computed_status` so the two are edited
        together, and `test_capa_computed_status_annotation.py` asserts they
        agree across every branch — a divergence here is exactly the bug this
        was added to fix.

        One known, accepted difference: `rca_complete()` inspects
        `rca_records.first()`, while this checks whether *any* RcaRecord has a
        `root_cause_summary`. They can only disagree on a CAPA with multiple
        RCA records whose first has no summary; the schema and every writer
        treat RCA as one-per-CAPA.
        """
        from django.db.models import Case, CharField, Exists, OuterRef, Value, When

        # tenant-safe: each subquery is tied to the outer CAPA row via
        # capa=OuterRef('pk'), and the outer queryset is already scoped
        confirmed = CapaVerification.objects.filter(
            capa=OuterRef('pk'), effectiveness_result='CONFIRMED')
        any_task = CapaTasks.objects.filter(capa=OuterRef('pk'), archived=False)
        open_task = CapaTasks.objects.filter(capa=OuterRef('pk'), archived=False).exclude(
            status__in=[CapaTaskStatus.COMPLETED, CapaTaskStatus.CANCELLED])
        # Mirrors rca_verified(): a non-blank summary AND a verified root cause.
        rca_done = RcaRecord.objects.filter(
            capa=OuterRef('pk'), root_cause_summary__regex=r'\S',
            root_cause_verification_status=RootCauseVerificationStatus.VERIFIED)
        any_rca = RcaRecord.objects.filter(capa=OuterRef('pk'))

        return Case(
            When(status=CapaStatus.CANCELLED, then=Value(CapaStatus.CANCELLED)),
            When(Exists(confirmed), then=Value(CapaStatus.CLOSED)),
            When(
                Exists(any_task) & ~Exists(open_task) & Exists(rca_done),
                then=Value(CapaStatus.PENDING_VERIFICATION),
            ),
            # Awaiting (or refused) plan approval: not started (see computed_status).
            When(approval_status__in=['PENDING', 'REJECTED'], then=Value(CapaStatus.OPEN)),
            When(
                Exists(any_task) | Exists(any_rca),
                then=Value(CapaStatus.IN_PROGRESS),
            ),
            default=Value(CapaStatus.OPEN),
            output_field=CharField(),
        )

    @property
    def latest_verification(self):
        """The CAPA's most recent effectiveness verification, or None. A CAPA has
        several (`verifications`); code that read a singular `capa.verification` never
        found one — it raised in the verification-complete notification and silently
        dropped the verification quarter of the completion percentage."""
        # An undecided plan has no date: Postgres sorts NULL first descending, which
        # made it "latest" ahead of the decided verification.
        # Sorted in Python off verifications.all() so a prefetch serves it.
        current = [v for v in self.verifications.all() if not v.archived and v.is_current_version]
        dated = sorted((v for v in current if v.verification_date is not None),
                       key=lambda v: (v.verification_date, v.created_at), reverse=True)
        undated = sorted((v for v in current if v.verification_date is None),
                         key=lambda v: v.created_at, reverse=True)
        return (dated + undated)[0] if current else None

    def calculate_completion_percentage(self):
        """Calculate overall CAPA completion progress

        Weighted by stage:
        - RCA completed: 25%
        - All tasks completed: 50%
        - Verification completed: 25%
        """
        progress = 0
        if self.rca_complete():
            progress += 25

        # Cancelled tasks are neither done nor to do: out of the count.
        counted = ([t for t in self._live_task_list() if t.status != CapaTaskStatus.CANCELLED]
                   if hasattr(self, 'tasks') else [])
        if counted:
            completed = sum(1 for t in counted if t.status == CapaTaskStatus.COMPLETED)
            progress += int((completed / len(counted)) * 50)

        verification = self.latest_verification
        if verification and verification.effectiveness_result == EffectivenessResult.CONFIRMED:
            progress += 25

        return progress

    def get_blocking_items(self):
        """Identify what's preventing CAPA closure

        Returns: List of blocker strings
        """
        blockers = []

        if not self.rca_complete():
            blockers.append("RCA not completed")
        elif not self.rca_verified():
            blockers.append("Root cause not verified")

        if hasattr(self, 'tasks'):
            incomplete_tasks = self._open_task_list()
            if incomplete_tasks:
                blockers.append(f"{len(incomplete_tasks)} task(s) still pending")

        if not hasattr(self, 'verifications') or not self.verifications.all():
            blockers.append("Verification not performed")
        elif not self.has_confirmed_verification():
            blockers.append("Effectiveness not confirmed")

        return blockers

    @property
    def is_open(self) -> bool:
        """Live and not over: not deleted, and neither closed nor cancelled — stored (a
        close or a cancel recorded) or computed (the status every page shows: a confirmed
        verification closes it). CapaQuerySet.open in SQL."""
        return (not self.archived
                and self.status not in CAPA_ENDED_STATUSES
                and self.computed_status not in CAPA_ENDED_STATUSES)

    def is_overdue(self):
        """Check if CAPA is overdue based on due_date

        Returns: bool - True if overdue, False otherwise
        """
        from django.utils import timezone

        # A CAPA that is over (closed or cancelled) is never overdue.
        if not self.is_open:
            return False

        # No due date means not overdue
        if not self.due_date:
            return False

        # Check if due date has passed (on the plant's clock)
        from Tracker.services.core.clock import tenant_today
        today = tenant_today(self.tenant)
        return today > self.due_date

    def request_approval(self, user):
        """Thin wrapper — delegates to `services.qms.capa.request_capa_approval`."""
        from Tracker.services.qms.capa import request_capa_approval
        return request_capa_approval(self, user)

    def transition_to(self, new_status, user, notes=None):
        """Thin wrapper — delegates to `services.qms.capa.transition_capa`.

        Kept as a method for backward compat with existing callers (tests
        + a handful of model.transition_to(...) usages). Business logic
        lives in the service module; this stays thin per the Phase 3
        "save is storage, services are behavior" discipline.
        """
        from Tracker.services.qms.capa import transition_capa
        return transition_capa(self, new_status, user, notes=notes)


class CapaStatusTransition(SecureModel):
    """
    Records CAPA status transitions for audit trail.

    Captures who changed the status, when, and why - important for
    QMS compliance and traceability.
    """

    capa = models.ForeignKey(
        CAPA,
        on_delete=models.CASCADE,
        related_name='status_transitions',
        help_text="The CAPA that was transitioned"
    )
    from_status = models.CharField(
        max_length=30,
        choices=CapaStatus.choices,
        help_text="Status before transition"
    )
    to_status = models.CharField(
        max_length=30,
        choices=CapaStatus.choices,
        help_text="Status after transition"
    )
    transitioned_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='capa_transitions',
        help_text="User who performed the transition"
    )
    notes = models.TextField(
        blank=True,
        help_text="Reason or notes for the transition"
    )

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'CAPA Status Transition'
        verbose_name_plural = 'CAPA Status Transitions'

    def __str__(self):
        return f"{self.capa.capa_number}: {self.from_status} → {self.to_status}"


class CapaTaskType(models.TextChoices):
    CONTAINMENT = 'CONTAINMENT', 'Containment'
    CORRECTIVE = 'CORRECTIVE', 'Corrective Action'
    PREVENTIVE = 'PREVENTIVE', 'Preventive Action'


class CapaTaskStatus(models.TextChoices):
    NOT_STARTED = 'NOT_STARTED', 'Not Started'
    IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
    COMPLETED = 'COMPLETED', 'Completed'
    CANCELLED = 'CANCELLED', 'Cancelled'


class CapaTaskCompletionMode(models.TextChoices):
    SINGLE_OWNER = 'SINGLE_OWNER', 'Single Owner'
    ANY_ASSIGNEE = 'ANY_ASSIGNEE', 'Any Assignee'
    ALL_ASSIGNEES = 'ALL_ASSIGNEES', 'All Assignees'


class CapaTasks(SecureModel):
    """Individual action items within a CAPA"""

    capa = models.ForeignKey(CAPA, on_delete=models.CASCADE, related_name='tasks')
    task_number = models.CharField(max_length=40, help_text="Auto-generated: {capa_number}-T{seq}")

    task_type = models.CharField(max_length=20, choices=CapaTaskType.choices)
    description = models.TextField()
    status = models.CharField(max_length=20, choices=CapaTaskStatus.choices, default=CapaTaskStatus.NOT_STARTED)

    # Assignment
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='capa_tasks_assigned')
    completion_mode = models.CharField(max_length=20, choices=CapaTaskCompletionMode.choices, default=CapaTaskCompletionMode.SINGLE_OWNER)

    # Completion requirements
    due_date = models.DateField(null=True, blank=True)
    requires_signature = models.BooleanField(default=False, help_text="If true, task completion requires signature and password verification")

    # Completion tracking
    completed_date = models.DateField(null=True, blank=True)
    completed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='capa_tasks_completed')
    completion_notes = models.TextField(null=True, blank=True)
    completion_signature = models.TextField(null=True, blank=True, help_text="Base64-encoded signature image data")

    # Evidence/Documentation
    documents = GenericRelation('Tracker.Documents')
    """Supporting documents and completion evidence for this task (e.g., updated procedures, photos, test results)."""

    class Meta:
        ordering = ['capa', 'created_at']
        verbose_name = 'CAPA Task'
        verbose_name_plural = 'CAPA Tasks'
        indexes = [
            models.Index(fields=['capa', 'status']),
        ]
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'task_number'], name='capatask_tenant_number_uniq'),
        ]

    def __str__(self):
        return f"{self.task_number} - {self.description[:50]}"

    def save(self, *args, **kwargs):
        """Auto-generate task number if not set.

        Uses SELECT FOR UPDATE to prevent race conditions under concurrent load.
        """
        if not self.task_number:
            from Tracker.utils.sequences import generate_next_child_sequence

            # Generate task number: {capa_number}-T{seq}
            prefix = f"{self.capa.capa_number}-T"

            self.task_number = generate_next_child_sequence(
                queryset=CapaTasks.objects,
                number_field='task_number',
                prefix=prefix,
                separator='-T',
                padding=3,
                tenant=self.tenant if self.tenant_id else None
            )

        super().save(*args, **kwargs)

    def mark_completed(self, user, notes, signature_data=None, password=None):
        """Thin wrapper — delegates to `services.qms.capa.complete_capa_task`."""
        from Tracker.services.qms.capa import complete_capa_task
        return complete_capa_task(
            self,
            user,
            notes,
            signature_data=signature_data,
            password=password,
        )

    def check_overdue(self):
        """Determine if task is overdue

        Returns: (is_overdue: bool, days_overdue: int)
        """
        from django.utils import timezone

        if self.status in CAPA.DONE_TASK_STATUSES or self.due_date is None:   # a cancelled task is done with
            return (False, 0)

        from Tracker.services.core.clock import tenant_today
        today = tenant_today(self.tenant)
        if today > self.due_date:
            return (True, (today - self.due_date).days)

        return (False, 0)


class CapaTaskAssignee(SecureModel):
    """Multi-person task assignment tracking"""

    task = models.ForeignKey(CapaTasks, on_delete=models.CASCADE, related_name='assignees')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='capa_task_assignments')

    status = models.CharField(max_length=20, choices=CapaTaskStatus.choices, default=CapaTaskStatus.NOT_STARTED)
    completed_at = models.DateTimeField(null=True, blank=True)
    completion_notes = models.TextField(null=True, blank=True)

    class Meta:
        unique_together = [['task', 'user']]
        verbose_name = 'CAPA Task Assignee'
        verbose_name_plural = 'CAPA Task Assignees'

    def __str__(self):
        return f"{self.user.get_full_name()} - {self.task.task_number}"


class RcaMethod(models.TextChoices):
    FIVE_WHYS = 'FIVE_WHYS', '5 Whys'
    FISHBONE = 'FISHBONE', 'Fishbone Diagram'
    FAULT_TREE = 'FAULT_TREE', 'Fault Tree'
    PARETO = 'PARETO', 'Pareto Analysis'


class RcaReviewStatus(models.TextChoices):
    NOT_REQUIRED = 'NOT_REQUIRED', 'Not Required'
    REQUIRED = 'REQUIRED', 'Required'
    COMPLETED = 'COMPLETED', 'Completed'


class RootCauseVerificationStatus(models.TextChoices):
    UNVERIFIED = 'UNVERIFIED', 'Unverified'
    VERIFIED = 'VERIFIED', 'Verified'
    DISPUTED = 'DISPUTED', 'Disputed'


class RcaRecord(SecureModel):
    """Root Cause Analysis record for CAPA"""

    capa = models.ForeignKey(CAPA, on_delete=models.CASCADE, related_name='rca_records')
    rca_method = models.CharField(max_length=20, choices=RcaMethod.choices)

    problem_description = models.TextField()
    root_cause_summary = models.TextField(null=True, blank=True)

    # Review and verification
    rca_review_status = models.CharField(max_length=20, choices=RcaReviewStatus.choices, default=RcaReviewStatus.NOT_REQUIRED)
    root_cause_verification_status = models.CharField(max_length=20, choices=RootCauseVerificationStatus.choices, default=RootCauseVerificationStatus.UNVERIFIED)
    root_cause_verified_at = models.DateTimeField(null=True, blank=True)
    root_cause_verified_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='rca_verifications')
    self_verified = models.BooleanField(default=False, help_text="True if conductor verified their own RCA")
    # The record of WHY, for a self-verification: approve_rca demands 10+ characters
    # of justification there, and an auditor's "why did the same person do both?"
    # needs the answer kept, not merely typed once (2026-10-07).
    verification_notes = models.TextField(
        blank=True, help_text="Notes given at verification; the justification for a self-verification")

    # Conductor
    conducted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='rca_conducted')
    conducted_date = models.DateField(null=True, blank=True)

    # Links to triggering issues
    quality_reports = models.ManyToManyField('QualityReports', blank=True, related_name='rca_records')
    dispositions = models.ManyToManyField('QuarantineDisposition', blank=True, related_name='rca_records')
    ncrs = models.ManyToManyField('NCR', blank=True, related_name='rca_records')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'RCA Record'
        verbose_name_plural = 'RCA Records'
        permissions = [
            ("conduct_rca", "Can conduct root cause analysis"),
            ("review_rca", "Can review RCA findings"),
        ]

    def __str__(self):
        return f"RCA for {self.capa.capa_number} - {self.get_rca_method_display()}"

    def validate_completeness(self):
        """Thin wrapper — delegates to `services.qms.rca.validate_rca_completeness`."""
        from Tracker.services.qms.rca import validate_rca_completeness
        return validate_rca_completeness(self)

    def verify_root_cause(self, user, verification_notes=None):
        """Thin wrapper — delegates to `services.qms.rca.verify_root_cause`."""
        from Tracker.services.qms.rca import verify_root_cause
        return verify_root_cause(self, user, verification_notes=verification_notes)


class FiveWhys(SecureModel):
    """5 Whys analysis structure"""

    rca_record = models.OneToOneField(RcaRecord, on_delete=models.CASCADE, related_name='five_whys')

    why_1_question = models.TextField(null=True, blank=True)
    why_1_answer = models.TextField(null=True, blank=True)
    why_2_question = models.TextField(null=True, blank=True)
    why_2_answer = models.TextField(null=True, blank=True)
    why_3_question = models.TextField(null=True, blank=True)
    why_3_answer = models.TextField(null=True, blank=True)
    why_4_question = models.TextField(null=True, blank=True)
    why_4_answer = models.TextField(null=True, blank=True)
    why_5_question = models.TextField(null=True, blank=True)
    why_5_answer = models.TextField(null=True, blank=True)

    identified_root_cause = models.TextField(null=True, blank=True)

    class Meta:
        verbose_name = '5 Whys Analysis'
        verbose_name_plural = '5 Whys Analyses'

    def __str__(self):
        return f"5 Whys for {self.rca_record.capa.capa_number}"


class Fishbone(SecureModel):
    """Fishbone (Ishikawa) diagram structure"""

    rca_record = models.OneToOneField(RcaRecord, on_delete=models.CASCADE, related_name='fishbone')

    problem_statement = models.TextField()

    # 6M categories (stored as JSON arrays)
    man_causes = models.JSONField(default=list, blank=True, help_text="Array of cause strings")
    machine_causes = models.JSONField(default=list, blank=True)
    material_causes = models.JSONField(default=list, blank=True)
    method_causes = models.JSONField(default=list, blank=True)
    measurement_causes = models.JSONField(default=list, blank=True)
    environment_causes = models.JSONField(default=list, blank=True)

    identified_root_cause = models.TextField(null=True, blank=True)

    class Meta:
        verbose_name = 'Fishbone Diagram'
        verbose_name_plural = 'Fishbone Diagrams'

    def __str__(self):
        return f"Fishbone for {self.rca_record.capa.capa_number}"


class RootCauseCategory(models.TextChoices):
    MAN = 'MAN', 'Man (People)'
    MACHINE = 'MACHINE', 'Machine (Equipment)'
    MATERIAL = 'MATERIAL', 'Material'
    METHOD = 'METHOD', 'Method (Process)'
    MEASUREMENT = 'MEASUREMENT', 'Measurement'
    ENVIRONMENT = 'ENVIRONMENT', 'Environment'
    OTHER = 'OTHER', 'Other'


class RootCauseRole(models.TextChoices):
    PRIMARY = 'PRIMARY', 'Primary'
    CONTRIBUTING = 'CONTRIBUTING', 'Contributing'


class RootCause(SecureModel):
    """Individual root cause identification"""

    rca_record = models.ForeignKey(RcaRecord, on_delete=models.CASCADE, related_name='root_causes')
    description = models.TextField()
    category = models.CharField(max_length=20, choices=RootCauseCategory.choices)
    role = models.CharField(max_length=20, choices=RootCauseRole.choices, default=RootCauseRole.PRIMARY)
    sequence = models.IntegerField(default=1, help_text="Order in causal chain")

    class Meta:
        ordering = ['rca_record', 'sequence']
        verbose_name = 'Root Cause'
        verbose_name_plural = 'Root Causes'

    def __str__(self):
        return f"{self.get_category_display()} - {self.description[:50]}"


class EffectivenessResult(models.TextChoices):
    CONFIRMED = 'CONFIRMED', 'Confirmed Effective'
    NOT_EFFECTIVE = 'NOT_EFFECTIVE', 'Not Effective'
    INCONCLUSIVE = 'INCONCLUSIVE', 'Inconclusive'


class CapaVerification(SecureModel):
    """Verification of CAPA effectiveness"""

    capa = models.ForeignKey(CAPA, on_delete=models.CASCADE, related_name='verifications')

    verification_method = models.TextField(help_text="How effectiveness was verified")
    verification_criteria = models.TextField(help_text="What defines success")
    verification_date = models.DateField(null=True, blank=True)
    verified_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='capa_verifications_performed')

    effectiveness_result = models.CharField(max_length=20, choices=EffectivenessResult.choices, default=EffectivenessResult.INCONCLUSIVE)
    effectiveness_decided_at = models.DateTimeField(null=True, blank=True)
    verification_notes = models.TextField(null=True, blank=True)
    self_verified = models.BooleanField(default=False, help_text="True if initiator/assignee verified their own CAPA")

    class Meta:
        verbose_name = 'CAPA Verification'
        verbose_name_plural = 'CAPA Verifications'

    def __str__(self):
        return f"Verification for {self.capa.capa_number} - {self.get_effectiveness_result_display()}"

    def verify_effectiveness(self, user, confirmed, notes):
        """Thin wrapper — delegates to `services.qms.capa.verify_capa_effectiveness`."""
        from Tracker.services.qms.capa import verify_capa_effectiveness
        return verify_capa_effectiveness(self, user, confirmed, notes)



# ===== 3D MODEL AND VISUALIZATION =====


def threed_model_upload_path(self, filename):
    """
    Constructs a secure, tenant-isolated upload path for 3D model files.

    The final path structure is:
        models/{tenant_slug}/{YYYY-MM-DD}/{uuid}_{filename}

    - tenant_slug: isolates files per tenant (uses 'default' if tenant not set)
    - date: enables time-based organization and backups
    - uuid prefix: prevents path enumeration and filename collisions

    Args:
        filename (str): The original name of the uploaded file.

    Returns:
        str: A structured path to store the uploaded file.
    """
    import os
    import uuid
    from datetime import date

    tenant_slug = self.tenant.slug if self.tenant else 'default'
    today = date.today().isoformat()
    unique_id = uuid.uuid4().hex[:12]

    return os.path.join("models", tenant_slug, today, f"{unique_id}_{filename}")


class ModelProcessingStatus(models.TextChoices):
    """Processing status for 3D model conversion and optimization."""
    PENDING = 'PENDING', 'Pending'
    PROCESSING = 'PROCESSING', 'Processing'
    COMPLETED = 'COMPLETED', 'Completed'
    FAILED = 'FAILED', 'Failed'


class ThreeDModel(SecureModel):
    """
    3D model files for quality inspection and heatmap visualization.

    This model represents 3D model files (in formats like GLB, GLTF, OBJ) that are used
    for interactive visualization and annotation in quality inspection heatmap viewers.
    Each model can be linked to a specific part type and optionally to a process step.

    These models serve as reference geometry for quality inspectors to annotate defects
    and measurements spatially during inspection processes.

    Supported upload formats:
        - CAD: STEP (.step, .stp), IGES (.iges, .igs) - converted to GLB via cascadio
        - Mesh: STL, OBJ, PLY - optimized and converted to GLB
        - glTF: GLB, glTF - optimized if needed

    All uploads are processed asynchronously:
        1. File uploaded with processing_status='PENDING'
        2. Celery task converts/optimizes to GLB
        3. Status updated to 'COMPLETED' or 'FAILED'
    """

    _is_versioned = True  # engineering judgment — product definition

    documents = GenericRelation('Tracker.Documents')
    """Related documents (2D drawings, revision notes, source CAD files, etc.)"""

    name = models.CharField(max_length=255)
    file = models.FileField(upload_to=threed_model_upload_path)
    part_type = models.ForeignKey('Tracker.PartTypes', on_delete=models.CASCADE, related_name='three_d_models')
    step = models.ForeignKey('Tracker.Steps', on_delete=models.CASCADE, related_name='three_d_models', null=True, blank=True,
                             help_text="Optional: Link to specific step if this shows intermediate state")
    uploaded_at = models.DateTimeField(auto_now_add=True)
    file_type = models.CharField(max_length=50, blank=True, help_text="Output format after processing (always 'glb')")

    # Processing status tracking
    processing_status = models.CharField(
        max_length=20,
        choices=ModelProcessingStatus.choices,
        default=ModelProcessingStatus.PENDING,
        help_text="Current processing state"
    )
    # Background conversion state, not an edit (SecureModel.save).
    _updated_at_ignores = frozenset({'processing_status', 'processing_error'})
    processing_error = models.TextField(
        blank=True,
        help_text="Error message if processing failed"
    )
    processed_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When processing completed"
    )

    # Original file info (before conversion)
    original_filename = models.CharField(
        max_length=255, blank=True,
        help_text="Original uploaded filename"
    )
    original_format = models.CharField(
        max_length=20, blank=True,
        help_text="Original file format (e.g., 'step', 'stl', 'obj')"
    )
    original_size_bytes = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Original file size in bytes"
    )

    # Processing metrics (after optimization)
    face_count = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Number of triangles in processed mesh"
    )
    vertex_count = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Number of vertices in processed mesh"
    )
    final_size_bytes = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Final GLB file size in bytes"
    )

    class Meta:
        verbose_name = '3D Model'
        verbose_name_plural = '3D Models'

    def __str__(self):
        return f"{self.name} ({self.file_type or self.original_format or 'unknown'})"

    @property
    def is_ready(self) -> bool:
        """True if model is processed and ready for viewing."""
        return self.processing_status == ModelProcessingStatus.COMPLETED

    @property
    def compression_ratio(self) -> float | None:
        """Calculate size reduction from original to final."""
        if self.original_size_bytes and self.final_size_bytes:
            return round(1 - (self.final_size_bytes / self.original_size_bytes), 3)
        return None


class HeatMapAnnotations(SecureModel):
    """
    User-placed annotations on 3D models for heatmap visualization during quality inspection.

    This model represents annotations that quality inspectors place on 3D models to mark defects,
    measurements, or areas of interest. Annotations can be linked to quality reports
    to provide visual evidence and context for quality findings.

    This is quality inspection data captured spatially on reference 3D models.

    Fields:
        model (ForeignKey): Reference to the ThreeDModel being annotated
        part (ForeignKey): Reference to the Part being inspected
        quality_reports (ManyToManyField): Links to QualityReports that reference this annotation
        position_x, position_y, position_z (float): 3D coordinates of the annotation
        measurement_value (float): Optional measured value at this location
        defect_type (str): Type/classification of defect (if applicable)
        severity (str): Severity level: 'low', 'medium', 'high', 'critical'
        notes (str): Additional notes about the annotation
        created_by (ForeignKey): User who created the annotation

    Inherited from SecureModel:
        created_at, updated_at, archived, deleted_at, tenant, version, etc.
    """
    model = models.ForeignKey(ThreeDModel, on_delete=models.CASCADE, related_name='annotations')
    part = models.ForeignKey('Tracker.Parts', on_delete=models.CASCADE, related_name='heatmap_annotations')

    quality_reports = models.ManyToManyField('Tracker.QualityReports', blank=True, related_name='annotations')

    position_x = models.FloatField()
    position_y = models.FloatField()
    position_z = models.FloatField()

    measurement_value = models.FloatField(null=True, blank=True)
    defect_type = models.CharField(max_length=255, null=True, blank=True)
    severity = models.CharField(
        max_length=50,
        choices=[
            ('LOW', 'Low'),
            ('MEDIUM', 'Medium'),
            ('HIGH', 'High'),
            ('CRITICAL', 'Critical')
        ],
        null=True,
        blank=True
    )

    notes = models.TextField(blank=True)
    created_by = models.ForeignKey('Tracker.User', on_delete=models.SET_NULL, null=True, related_name='heatmap_annotations')
    # Note: created_at and updated_at inherited from SecureModel

    class Meta:
        verbose_name = 'Heatmap Annotation'
        verbose_name_plural = 'Heatmap Annotations'
        permissions = [
            # Deleting an annotation on a finished quality report removes evidence a
            # disposition gate reads. Draft ones (all linked reports PENDING) go with
            # plain delete — see services/qms/annotations.py.
            ("delete_submitted_heatmapannotations",
             "Can delete an annotation on a finished quality report"),
        ]
        indexes = [
            models.Index(fields=['model', 'part']),
            # created_at index inherited from SecureModel via ['tenant', 'created_at']
        ]

    def __str__(self):
        return f"Annotation on {self.model.name} for {self.part} at ({self.position_x}, {self.position_y}, {self.position_z})"


# ===== GENERATED REPORTS (PDF AUDIT TRAIL) =====

class GeneratedReport(SecureModel):
    """
    Audit trail for PDF reports generated by the system.

    Tracks all PDF reports generated by the Typst report pipeline
    (see Tracker/reports/), providing compliance traceability for who
    requested what report and when. Supports QMS audit requirements for
    document control.

    The actual PDF file is stored as a Document (part of DMS), referenced by
    the 'document' field. This ensures generated reports benefit from the
    document management system's versioning, access control, and audit features.

    Fields:
        report_type: Type of report (spc, capa, quality_report, etc.)
        generated_by: User who requested the report
        generated_at: When the report was generated
        parameters: JSON of parameters used to generate the report (for reproducibility)
        document: Reference to the Document containing the PDF file
        emailed_to: Email address the report was sent to
        status: Generation status (pending, completed, failed)
        error_message: Error details if generation failed
    """

    class ReportStatus(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'

    report_type = models.CharField(
        max_length=50,
        help_text="Type of report: spc, capa, quality_report, etc."
    )
    generated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='generated_reports'
    )
    generated_at = models.DateTimeField(auto_now_add=True)
    parameters = models.JSONField(
        default=dict,
        help_text="Parameters used to generate the report (for reproducibility)"
    )

    # Document reference (PDF stored in DMS)
    document = models.ForeignKey(
        'Tracker.Documents',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='generated_reports',
        help_text="The Document containing the generated PDF file"
    )

    # Delivery tracking
    emailed_to = models.EmailField(
        null=True,
        blank=True,
        help_text="Email address the report was sent to"
    )
    emailed_at = models.DateTimeField(null=True, blank=True)
    # A sent marker, not an edit (SecureModel.save).
    _updated_at_ignores = frozenset({'emailed_to', 'emailed_at'})

    # Status tracking
    status = models.CharField(
        max_length=20,
        choices=ReportStatus.choices,
        default=ReportStatus.PENDING
    )
    error_message = models.TextField(
        null=True,
        blank=True,
        help_text="Error details if generation failed"
    )

    class Meta:
        ordering = ['-generated_at']
        verbose_name = 'Generated Report'
        verbose_name_plural = 'Generated Reports'
        indexes = [
            models.Index(fields=['report_type', 'generated_at']),
            models.Index(fields=['generated_by', 'generated_at']),
            models.Index(fields=['status']),
        ]

    def __str__(self):
        user_name = self.generated_by.get_full_name() if self.generated_by else "Unknown"
        return f"{_label(self, 'report_type')} report by {user_name}, {_when(self.generated_at)}"

    def mark_completed(self, document):
        """Thin wrapper — delegates to `services.qms.generated_report.mark_report_completed`."""
        from Tracker.services.qms.generated_report import mark_report_completed
        return mark_report_completed(self, document)

    def mark_failed(self, error_message: str):
        """Thin wrapper — delegates to `services.qms.generated_report.mark_report_failed`."""
        from Tracker.services.qms.generated_report import mark_report_failed
        return mark_report_failed(self, error_message)

    def mark_emailed(self, email_address: str):
        """Thin wrapper — delegates to `services.qms.generated_report.mark_report_emailed`."""
        from Tracker.services.qms.generated_report import mark_report_emailed
        return mark_report_emailed(self, email_address)


# ===== TRAINING & CALIBRATION =====

class CompetencyLevel(models.IntegerChoices):
    """Ordered shop-floor competency scale (the de-facto 4-rung ILUO scale).

    The number is the durable, comparable thing; the label is local dialect.
    Level 3 (Qualified) is the "works unsupervised" line: 1-2 are below it
    (still supervised / still checked), 4 is above (independent + can train).
    Higher value = more competent, so authorization is a simple `held >= min`.
    """

    TRAINEE = 1, 'Level 1 - Trainee (supervised)'
    ASSISTED = 2, 'Level 2 - Assisted (output checked)'
    QUALIFIED = 3, 'Level 3 - Qualified (independent)'
    EXPERT = 4, 'Level 4 - Expert (can train/sign off others)'


class JobRole(SecureModel):
    """
    A job role / position (e.g. 'CMM Inspector', 'Machinist', 'Assembler').

    Distinct from TenantGroup — which is a permission/security construct. JobRole
    is the HR / organizational axis that competency requirements hang off: users
    are assigned a primary `job_role`, and TrainingRequirement rows scoped to a
    JobRole define that role's required competence profile (the required-vs-held
    gap that drives the training matrix, onboarding, and audit views).
    """

    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    active = models.BooleanField(
        default=True,
        help_text="Inactive roles are hidden from assignment pickers.",
    )

    class Meta:
        verbose_name = 'Job Role'
        verbose_name_plural = 'Job Roles'
        ordering = ['name']

    def __str__(self):
        return self.name


class TrainingType(SecureModel):
    """
    Defines a type of training or qualification that personnel can hold.

    Examples: 'Blueprint Reading', 'CMM Operation', 'Soldering IPC-A-610'
    """

    _is_versioned = True  # engineering judgment — training curriculum spec

    documents = GenericRelation('Tracker.Documents')
    """Linked training materials, SOPs, or work instructions."""

    name = models.CharField(max_length=100)
    """Name of the training/qualification."""

    description = models.TextField(blank=True)
    """Description of what this training covers."""

    validity_period_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Default number of days training is valid. Null = never expires."
    )

    completion_only = models.BooleanField(
        default=False,
        help_text="Done or not done (e.g. a mandated awareness course): records show "
                  "Completed rather than a competency level, and any in-date record "
                  "satisfies a requirement for it.",
    )

    complete_within_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="A new person has this many days from joining before a requirement "
                  "for it counts as missing. Null = due from day one.",
    )

    class Meta:
        verbose_name = 'Training Type'
        verbose_name_plural = 'Training Types'
        ordering = ['name']

    def __str__(self):
        return self.name

    def create_new_version(self, *, user=None, change_description=None, **field_updates):
        """Thin wrapper — delegates to `services.training.create_new_training_type_version`,
        which repoints TrainingRequirements (configuration) to the new current row.
        TrainingRecords (history) stay on the version they were earned against;
        qualification reads compare across the version chain."""
        from Tracker.services.training import create_new_training_type_version
        return create_new_training_type_version(
            self, user=user, change_description=change_description, **field_updates,
        )


class TrainingRecord(SecureModel):
    """
    Records that a user has completed a specific training.

    Tracks completion date, expiration, trainer, and evidence documentation.
    """

    documents = GenericRelation('Tracker.Documents')
    """Evidence documents - signed training records, certificates, etc."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='training_records'
    )
    """The person who received the training."""

    training_type = models.ForeignKey(
        TrainingType,
        on_delete=models.PROTECT,
        related_name='records'
    )
    """The type of training completed."""

    completed_date = models.DateField()
    """Date training was completed."""

    level = models.PositiveSmallIntegerField(
        choices=CompetencyLevel.choices,
        default=CompetencyLevel.QUALIFIED,
        help_text="Assessed competency level reached by this record (1-4). "
                  "This is the assessed result, not mere attendance - clause 7.2 evidence.",
    )
    """Competency level demonstrated. A user may hold several records for one
    training type over time (renewals / progression); the current competency
    is the max level among their in-date records."""

    expires_date = models.DateField(
        null=True,
        blank=True,
        help_text="Date training expires. Null = never expires."
    )
    """When this training expires. Defaulted from TrainingType.validity_period_days when not
    set, by `services.training.save_training_record`."""

    expiry_derived = models.BooleanField(
        default=False, editable=False,
        help_text="The expiry was calculated (completion + the type's validity), not typed "
                  "in: correcting the completion date or the training type recalculates it.",
    )

    trainer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='trainings_given',
        help_text="Person who conducted the training"
    )
    # Certified by the trainee themselves — they trained themselves, or recorded their
    # own completion. Allowed (a new plant has nobody else to certify), always marked:
    # set by services.training.save_training_record, shown on the API, the UI and the
    # printed training record (user ruling 2026-12-17).
    self_certified = models.BooleanField(default=False, editable=False)

    notes = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Training Record'
        verbose_name_plural = 'Training Records'
        ordering = ['-completed_date']
        permissions = [
            # Org-wide competency matrix is a supervisor/HR/quality view — kept
            # distinct from view_trainingrecord so line operators (who hold the
            # record-view perm) don't get the cross-workforce grid.
            ("view_training_matrix", "Can view the org-wide training competency matrix"),
        ]

    def __str__(self):
        return f"{self.user} - {self.training_type} ({_when(self.completed_date)})"

    # No save() override: the expiry default (completed_date + the training type's
    # validity_period_days) reads another model, so it lives in
    # `services.training.save_training_record`, which every creator calls.

    @property
    def is_current(self):
        """Returns True if training has not expired."""
        if not self.expires_date:
            return True
        from Tracker.services.core.clock import tenant_today
        return self.expires_date >= tenant_today(self.tenant)

    @property
    def status(self):
        """Returns 'CURRENT', 'EXPIRING_SOON', or 'EXPIRED'."""
        if not self.expires_date:
            return 'CURRENT'
        from Tracker.services.core.clock import tenant_today
        today = tenant_today(self.tenant)
        if self.expires_date < today:
            return 'EXPIRED'
        from datetime import timedelta
        if self.expires_date <= today + timedelta(days=30):
            return 'EXPIRING_SOON'
        return 'CURRENT'


class TrainingRequirement(SecureModel):
    """
    Links a TrainingType to work activities (Step, Process, or EquipmentType).

    Exactly one of step/process/equipment_type must be set.
    If no requirements are defined for a Step/Process, no training checks apply.

    Usage:
        # Get all requirements for a step
        step.training_requirements.all()

        # Get all requirements across the system
        TrainingRequirement.objects.filter(tenant=tenant)

        # Check what training a user needs for a step
        required = set(r.training_type for r in step.training_requirements.all())
    """

    training_type = models.ForeignKey(
        TrainingType,
        on_delete=models.CASCADE,
        related_name='requirements'
    )

    min_level = models.PositiveSmallIntegerField(
        choices=CompetencyLevel.choices,
        default=CompetencyLevel.QUALIFIED,
        help_text="Minimum competency level required to be authorized (1-4). "
                  "Default Qualified (3) = must be independently qualified.",
    )
    """The minimum level a user must hold in `training_type` to satisfy this
    requirement. A user is authorized when their current level >= min_level."""

    # Target - exactly one should be set
    step = models.ForeignKey(
        'Tracker.Steps',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='training_requirements'
    )
    process = models.ForeignKey(
        'Tracker.Processes',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='training_requirements'
    )
    equipment_type = models.ForeignKey(
        'Tracker.EquipmentType',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='training_requirements'
    )
    job_role = models.ForeignKey(
        'Tracker.JobRole',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='training_requirements',
        help_text="Role-scoped requirement: the competence this job role must hold.",
    )
    all_staff = models.BooleanField(
        default=False,
        help_text="Required of every active staff user, whatever their role "
                  "(e.g. a mandated annual course).",
    )

    notes = models.TextField(
        blank=True,
        help_text="Why is this required? e.g., 'Per WI-042' or 'Customer requirement'"
    )

    # The requirements in force: not deleted, and neither is the training type nor (for
    # a role's) the job role it names. A deleted type still gated Start Work and the
    # scheduler, invisibly — the Due view and pickers had dropped it. Every reader
    # filters by it (`path` for a query through a relation, e.g. 'training_requirements__').
    @staticmethod
    def in_force(path: str = ''):
        return (models.Q(**{f'{path}archived': False, f'{path}training_type__archived': False})
                & (models.Q(**{f'{path}job_role__isnull': True})
                   | models.Q(**{f'{path}job_role__archived': False})))

    class Meta:
        verbose_name = 'Training Requirement'
        verbose_name_plural = 'Training Requirements'
        constraints = [
            # Prevent duplicate training requirements for same target. Live ones only:
            # removing a requirement archives it, and an archived row blocked adding it
            # back for good (hunt 2026-11-10, N5).
            models.UniqueConstraint(
                fields=['training_type', 'step'],
                condition=models.Q(step__isnull=False, archived=False),
                name='unique_training_per_step'
            ),
            models.UniqueConstraint(
                fields=['training_type', 'process'],
                condition=models.Q(process__isnull=False, archived=False),
                name='unique_training_per_process'
            ),
            models.UniqueConstraint(
                fields=['training_type', 'equipment_type'],
                condition=models.Q(equipment_type__isnull=False, archived=False),
                name='unique_training_per_equipment_type'
            ),
            models.UniqueConstraint(
                fields=['training_type', 'job_role'],
                condition=models.Q(job_role__isnull=False, archived=False),
                name='unique_training_per_job_role'
            ),
            models.UniqueConstraint(
                fields=['training_type'],
                condition=models.Q(all_staff=True, archived=False),
                name='unique_training_all_staff'
            ),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        targets = [self.step, self.process, self.equipment_type, self.job_role]
        count = sum(1 for t in targets if t is not None) + (1 if self.all_staff else 0)
        if count != 1:
            raise ValidationError(
                "Exactly one of step, process, equipment_type, job_role or all staff must be set."
            )

    # No save() override: validation (clean() + the unique constraints, via
    # full_clean) runs in `services.training.save_training_requirement`, which
    # every creator and editor calls.

    @property
    def target(self):
        """Returns the Step, Process, EquipmentType, or JobRole this applies to."""
        return self.step or self.process or self.equipment_type or self.job_role

    @property
    def scope(self):
        """Returns 'step', 'process', 'equipment_type', 'job_role' or 'all_staff'."""
        if self.step:
            return 'step'
        if self.process:
            return 'process'
        if self.equipment_type:
            return 'equipment_type'
        if self.all_staff:
            return 'all_staff'
        return 'job_role'

    def __str__(self):
        return f"{self.training_type} → {self.target or 'All staff'}"


class CalibrationRecordQuerySet(SecureQuerySet):
    """Custom queryset for CalibrationRecord.

    Inherits tenant scoping, soft-delete, versioning, and export-control
    chaining from SecureQuerySet.
    """

    # "Today" is the plant's day. `tenant` defaults to the current request/task
    # tenant (ContextVar); pass it explicitly from code that spans tenants.

    def due_soon(self, within_days=30, tenant=None):
        """Calibration records with due date within N days."""
        from datetime import timedelta
        from Tracker.services.core.clock import tenant_today
        today = tenant_today(tenant)
        cutoff = today + timedelta(days=within_days)
        return self.filter(due_date__lte=cutoff, due_date__gte=today)

    def overdue(self, tenant=None):
        """Calibration records past due date."""
        from Tracker.services.core.clock import tenant_today
        return self.filter(due_date__lt=tenant_today(tenant))

    def current(self, tenant=None):
        """Calibration records that are current (not overdue, not failed)."""
        from Tracker.services.core.clock import tenant_today
        return self.filter(
            due_date__gte=tenant_today(tenant)
        ).exclude(result='FAIL')

    def for_equipment(self, equipment):
        """Calibration records for a specific piece of equipment."""
        return self.filter(equipment=equipment)

    def latest_per_equipment(self):
        """Return only the most recent calibration record per equipment.

        A deleted (archived) record isn't one — it kept deciding the gauge's due date and
        the nag (round-1 #22). Same-day records (a FAIL, then the after-repair PASS)
        are ordered by when they were entered, not arbitrarily.

        Per GAUGE, not per equipment row: editing a gauge makes a new version, and its
        calibrations stay on the version they were recorded against — keyed on the row,
        the edited gauge read never calibrated and a failed one stopped reading FAILED
        (round-3 #19). The record kept is the latest across the version chain."""
        from Tracker.models import Equipments
        live = self.filter(archived=False)
        rows = list(live.values_list('id', 'equipment_id', 'calibration_date', 'created_at'))
        if not rows:
            return live.none()
        # Every version link in the tenants concerned, then each row's chain root.
        tenant_ids = set(live.values_list('tenant_id', flat=True))
        parent = dict(Equipments.all_tenants  # tenant-safe: limited to the records' tenants
                      .filter(tenant_id__in=tenant_ids)
                      .values_list('id', 'previous_version_id'))

        def root(eid):
            seen = {eid}
            while parent.get(eid) is not None and parent[eid] not in seen:
                eid = parent[eid]
                seen.add(eid)
            return eid
        best = {}
        for rid, eid, cal_date, created in rows:
            key = root(eid)
            if key not in best or (cal_date, created) > best[key][1]:
                best[key] = (rid, (cal_date, created))
        return live.filter(id__in=[rid for rid, _ in best.values()])


class CalibrationRecordManager(SecureManager):
    """Manager using CalibrationRecordQuerySet.

    Inherits .for_user(), .for_tenant(), .active(), etc. from SecureManager.
    """

    def get_queryset(self):
        # On top of SecureManager's tenant-scoped queryset. Building a fresh one here
        # skipped the scoping: CalibrationRecord.objects read every tenant's records
        # (2026-12-08; test_manager_scoping lints for it).
        qs = super().get_queryset()
        return CalibrationRecordQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)

    def due_soon(self, within_days=30, tenant=None):
        return self.get_queryset().due_soon(within_days, tenant=tenant)

    def overdue(self, tenant=None):
        return self.get_queryset().overdue(tenant=tenant)

    def current(self, tenant=None):
        return self.get_queryset().current(tenant=tenant)

    def for_equipment(self, equipment):
        return self.get_queryset().for_equipment(equipment)

    def latest_per_equipment(self):
        return self.get_queryset().latest_per_equipment()


class UnscopedCalibrationRecordManager(UnscopedSecureManager):
    """`unscoped` / `all_tenants`, with CalibrationRecordQuerySet's methods."""

    def get_queryset(self):
        qs = super().get_queryset()
        return CalibrationRecordQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class CalibrationRecord(SecureModel):
    """
    Records a calibration event for a piece of equipment.

    Tracks calibration date, result, next due date, certificate info, and traceability.
    Standards_used field captures traceability to national/international standards
    as required by ISO 9001.
    """

    class CalibrationResult(models.TextChoices):
        PASS = 'PASS', 'Pass'
        FAIL = 'FAIL', 'Fail'
        LIMITED = 'LIMITED', 'Limited/Restricted Use'

    class CalibrationType(models.TextChoices):
        SCHEDULED = 'SCHEDULED', 'Scheduled'
        INITIAL = 'INITIAL', 'Initial'
        AFTER_REPAIR = 'AFTER_REPAIR', 'After Repair'
        AFTER_ADJUSTMENT = 'AFTER_ADJUSTMENT', 'After Adjustment'
        VERIFICATION = 'VERIFICATION', 'Verification Check'

    documents = GenericRelation('Tracker.Documents')
    """Calibration certificate and related documentation."""

    equipment = models.ForeignKey(
        'Tracker.Equipments',
        on_delete=models.CASCADE,
        related_name='calibration_records'
    )
    """The equipment that was calibrated."""

    # === CORE CALIBRATION DATA ===

    calibration_date = models.DateField()
    """Date calibration was performed."""

    due_date = models.DateField()
    """Date next calibration is due."""

    result = models.CharField(
        max_length=10,
        choices=CalibrationResult.choices,
        default=CalibrationResult.PASS
    )
    """Result of the calibration."""

    calibration_type = models.CharField(
        max_length=20,
        choices=CalibrationType.choices,
        default=CalibrationType.SCHEDULED
    )
    """Type of calibration event."""

    # === WHO PERFORMED IT ===

    performed_by = models.CharField(
        max_length=200,
        blank=True,
        help_text="Person or lab that performed calibration"
    )
    """Who performed the calibration - could be internal user or external lab name."""

    external_lab = models.CharField(
        max_length=200,
        blank=True,
        help_text="External calibration lab name if sent out"
    )
    """Name of external lab if calibration was outsourced."""

    # === TRACEABILITY (ISO 9001 requirement) ===

    certificate_number = models.CharField(
        max_length=100,
        blank=True,
        help_text="Calibration certificate number for traceability"
    )

    standards_used = models.TextField(
        blank=True,
        help_text="Reference standards used with traceability info (e.g., 'NIST-traceable gauge blocks, cert #12345')"
    )
    """Standards used during calibration, with certificate/traceability information."""

    # === AS-FOUND / AS-LEFT ===

    as_found_in_tolerance = models.BooleanField(
        null=True,
        blank=True,
        help_text="Was equipment within tolerance when received for calibration?"
    )
    """Whether equipment was in tolerance before any adjustments. Null = not recorded."""

    adjustments_made = models.BooleanField(
        default=False,
        help_text="Were adjustments made during calibration?"
    )
    """Whether the equipment required adjustment during calibration."""

    notes = models.TextField(blank=True)

    objects = CalibrationRecordManager()
    unscoped = UnscopedCalibrationRecordManager()
    all_tenants = UnscopedCalibrationRecordManager()

    class Meta:
        verbose_name = 'Calibration Record'
        # As SecureModel's Meta (a concrete Meta doesn't inherit it): Django internals
        # use `unscoped`; the redeclared `objects` had become the default.
        base_manager_name = 'unscoped'
        default_manager_name = 'unscoped'
        verbose_name_plural = 'Calibration Records'
        ordering = ['-calibration_date']
        get_latest_by = 'calibration_date'

    def __str__(self):
        return f"{self.equipment} - {_when(self.calibration_date)} ({_label(self, 'result')})"

    # === STATUS PROPERTIES ===

    @property
    def is_current(self) -> bool:
        """Returns True if calibration has not expired and passed."""
        if self.result == self.CalibrationResult.FAIL:
            return False
        from Tracker.services.core.clock import tenant_today
        return self.due_date >= tenant_today(self.tenant)

    @property
    def status(self) -> str:
        """Returns 'CURRENT', 'DUE_SOON', 'OVERDUE', or 'FAILED'."""
        if self.result == self.CalibrationResult.FAIL:
            return 'FAILED'
        from Tracker.services.core.clock import tenant_today
        today = tenant_today(self.tenant)
        if self.due_date < today:
            return 'OVERDUE'
        from datetime import timedelta
        if self.due_date <= today + timedelta(days=30):
            return 'DUE_SOON'
        return 'CURRENT'

    @property
    def days_until_due(self) -> int:
        """Days until calibration due. Negative if overdue."""
        from Tracker.services.core.clock import tenant_today
        return (self.due_date - tenant_today(self.tenant)).days

    @property
    def days_overdue(self) -> int | None:
        """Days overdue, or None if not overdue."""
        days = self.days_until_due
        return abs(days) if days < 0 else None

    # === IMPACT ASSESSMENT ===

    def get_affected_parts(self):
        """Return parts inspected by this equipment during this calibration period.

        Date range: from this calibration_date to (next calibration date or due_date).
        Critical for impact assessment when calibration fails or equipment found out of tolerance.
        """
        from Tracker.models import Parts
        if not self.equipment_id:
            return Parts.objects.none()

        # Find end date: next calibration record or this due_date
        next_cal = CalibrationRecord.objects.filter(
            equipment=self.equipment,
            calibration_date__gt=self.calibration_date
        ).order_by('calibration_date').first()

        end_date = next_cal.calibration_date if next_cal else self.due_date

        # Delegate to the equipment-level query (production ∪ inspection touch).
        return self.equipment.get_affected_parts(self.calibration_date, end_date)

    def get_previous_calibration(self):
        """Return the calibration record this one supersedes, or None."""
        return CalibrationRecord.objects.filter(
            equipment=self.equipment,
            calibration_date__lt=self.calibration_date
        ).order_by('-calibration_date').first()


# ===== STEP COMPLETION & WORKFLOW MODELS =====

class FPIStatus(models.TextChoices):
    """First Piece Inspection status choices."""
    NOT_REQUIRED = 'NOT_REQUIRED', 'Not Required'
    PENDING = 'PENDING', 'Pending'
    PASSED = 'PASSED', 'Passed'
    FAILED = 'FAILED', 'Failed'
    WAIVED = 'WAIVED', 'Waived'
    # A pass given in error, voided with a reason (a RecordEdit of `status`). Kept as
    # recorded; a fresh PENDING record takes its place and the run holds behind it.
    VOIDED = 'VOIDED', 'Voided'
    # A waiver corrected by a new first piece (user decision 2026-10-28, B2). Kept as
    # recorded — waived, waived_by and waive_reason stand — but it releases nothing:
    # the newer record decides.
    SUPERSEDED = 'SUPERSEDED', 'Superseded'


class FPIResult(models.TextChoices):
    """FPI result choices."""
    PASS = 'PASS', 'Pass'
    FAIL = 'FAIL', 'Fail'
    CONDITIONAL = 'CONDITIONAL', 'Conditional Pass'


class FPIRecord(SecureModel):
    """
    First Piece Inspection (FPI) record.

    Tracks FPI requirements and results for a work order/step/equipment combination.
    FPI verifies setup correctness before full production begins.

    FPI scope options (defined on Step; enforced by services/qms/fpi_scope.py):
    - per_workorder: One FPI per work order at this step
    - per_shift: One FPI per run of a shift (shift + shift_date) per step per work order
    - per_equipment: One FPI per equipment per step per work order
    """

    work_order = models.ForeignKey(
        'Tracker.WorkOrder',
        on_delete=models.CASCADE,
        related_name='fpi_records'
    )
    step = models.ForeignKey(
        'Tracker.Steps',
        on_delete=models.PROTECT,
        related_name='fpi_records'
    )
    part_type = models.ForeignKey(
        'Tracker.PartTypes',
        on_delete=models.PROTECT,
        related_name='fpi_records'
    )
    designated_part = models.ForeignKey(
        'Tracker.Parts',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='fpi_records',
        help_text='The part designated for FPI'
    )
    # The first piece is the first N distinct parts started in the context (N is the
    # first-piece gate row's quantity; one per fixture nest). `designated_part` is the
    # first of them. Until the record passes or is waived, only these may start.
    first_piece_parts = models.ManyToManyField(
        'Tracker.Parts', blank=True, related_name='first_piece_runs',
        help_text='The parts that make up this first piece (the first N started in its context)')
    # A failed multi-piece first piece names the bad parts; FAIL reports land on those.
    failed_parts = models.ManyToManyField(
        'Tracker.Parts', blank=True, related_name='+',
        help_text='The pieces of this first piece that failed (a FAIL verdict names them)')
    # When a declared new setup ended the setup this record verified. Parts started
    # before it were made under that setup and stay covered by it.
    setup_ended_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When a declared new setup superseded this first piece')
    equipment = models.ForeignKey(
        'Tracker.Equipments',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='fpi_records',
        help_text='Equipment being used (for per-equipment FPI)'
    )
    shift_date = models.DateField(
        null=True,
        blank=True,
        help_text='Date of the shift for per-shift FPI'
    )
    # The shift version that was current when the first piece was made — history, so
    # it isn't repointed when the shift is edited; fpi_scope matches every version.
    shift = models.ForeignKey(
        'Tracker.Shift',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='fpi_records',
        help_text='Shift for per-shift FPI (null when no shift calendar was configured)'
    )

    status = models.CharField(
        max_length=20,
        choices=FPIStatus.choices,
        default=FPIStatus.PENDING,
        help_text='Current status of the FPI'
    )
    result = models.CharField(
        max_length=20,
        choices=FPIResult.choices,
        blank=True,
        help_text='Final result of the FPI'
    )

    inspected_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='fpi_inspections',
        help_text='User who performed the inspection'
    )
    inspected_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When inspection was completed'
    )
    # Second-person buy-off: when an operator lacking `sign_off_fpi` fetches QA
    # to co-sign at their station, `inspected_by` is the QA person who attested
    # (correct — they own the verdict) and `performed_by` is the operator whose
    # station it was. Null on a direct QA sign-off (no separate station). Makes
    # the co-signature relationship queryable instead of only a note string.
    performed_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        help_text="Operator at whose station a QA person co-signed this buy-off "
                  "(distinct from inspected_by, the attester). Null for a direct "
                  "QA sign-off."
    )
    # The co-signer's drawn signature (base64 PNG, as ApprovalResponse.signature_data).
    # Stored only on the co-sign path, after their email and password verified: the
    # drawing accompanies a proven identity, it never establishes one. Null on a
    # direct sign-off, where nothing is drawn.
    signature_data = models.TextField(
        null=True, blank=True,
        help_text="Co-signer's drawn signature (base64 PNG). Null on a direct sign-off.",
    )

    # The visible waiting-state loop: a machine and an operator may be idle
    # behind a pending FPI, so "did QA see this?" must be answerable from the
    # record (sent → seen → verdict), not by walking the floor.
    acknowledged_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        help_text='QA user who acknowledged the pending request (is on it)'
    )
    acknowledged_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When the pending request was acknowledged'
    )
    ready_for_buyoff_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When the operator had the first piece done and it waited only on the "
                  "buy-off (the hand-off to QA). Measured setup and run stop here, so the "
                  "QA wait isn't counted as work (the timing adds the buy-off on its own).",
    )

    waived = models.BooleanField(
        default=False,
        help_text='Whether FPI requirement was waived'
    )
    waived_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        help_text='User who waived the FPI'
    )
    waive_reason = models.TextField(
        blank=True,
        help_text='Reason for waiving FPI requirement'
    )
    notes = models.TextField(
        blank=True,
        help_text='Inspector notes captured at pass / fail time (audit trail)'
    )
    quality_report = models.ForeignKey(
        'Tracker.QualityReports',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='fpi_records',
        help_text="The designated first piece's QualityReport this buy-off was made against",
    )

    class Meta:
        verbose_name = 'FPI Record'
        verbose_name_plural = 'FPI Records'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['work_order', 'step', 'status']),
            models.Index(fields=['equipment', 'shift_date']),
        ]
        permissions = [
            # Independent buy-off authority: who may pass / fail / waive an FPI.
            # Operators initiate (add) and run the first piece, but the setup
            # verification is signed off by someone else (QA / lead / manager).
            ('sign_off_fpi', 'Can sign off (buy off) a First Piece Inspection'),
        ]

    def __str__(self):
        return f"FPI for {self.work_order.ERP_id} @ {self.step.name}"

    def pass_inspection(self, user, notes='', performed_by=None, signature_data=None, **assurance):
        """Thin wrapper — delegates to `services.qms.fpi.pass_fpi`.

        `**assurance` carries `password` / `ip_address` / `identity_verified` through
        to the service when the step's author asked for a verified signature."""
        from Tracker.services.qms.fpi import pass_fpi
        return pass_fpi(self, user, notes=notes, performed_by=performed_by,
                        signature_data=signature_data, **assurance)

    def fail_inspection(self, user, notes='', performed_by=None, signature_data=None,
                        bad_part_ids=None):
        """Thin wrapper — delegates to `services.qms.fpi.fail_fpi`."""
        from Tracker.services.qms.fpi import fail_fpi
        return fail_fpi(self, user, notes=notes, performed_by=performed_by,
                        signature_data=signature_data, bad_part_ids=bad_part_ids)

    def waive(self, user, reason, performed_by=None, signature_data=None, **assurance):
        """Thin wrapper — delegates to `services.qms.fpi.waive_fpi`. See
        `pass_inspection` for `**assurance`."""
        from Tracker.services.qms.fpi import waive_fpi
        return waive_fpi(self, user, reason, performed_by=performed_by,
                         signature_data=signature_data, **assurance)


class BlockType(models.TextChoices):
    """Types of blocks that can prevent step advancement."""
    QA_SIGNOFF = 'QA_SIGNOFF', 'QA Signoff Required'
    FPI_REQUIRED = 'FPI_REQUIRED', 'FPI Required'
    MEASUREMENT_FAILED = 'MEASUREMENT_FAILED', 'Measurement Failed'
    QUARANTINE = 'QUARANTINE', 'Part Quarantined'
    SAMPLING_REQUIRED = 'SAMPLING_REQUIRED', 'Sampling Required'
    BATCH_INCOMPLETE = 'BATCH_INCOMPLETE', 'Batch Incomplete'
    TRAINING_EXPIRED = 'TRAINING_EXPIRED', 'Training Expired'
    CALIBRATION_EXPIRED = 'CALIBRATION_EXPIRED', 'Calibration Expired'
    REGULATORY_HOLD = 'REGULATORY_HOLD', 'Regulatory Hold'
    ROLLBACK = 'ROLLBACK', 'Step Rollback'
    OTHER = 'OTHER', 'Other'


class OverrideStatus(models.TextChoices):
    """Status of an override request."""
    PENDING = 'PENDING', 'Pending'
    APPROVED = 'APPROVED', 'Approved'
    REJECTED = 'REJECTED', 'Rejected'
    EXPIRED = 'EXPIRED', 'Expired'


class StepOverride(SecureModel):
    """
    Override record for bypassing step advancement blocks.

    Used when parts need to advance despite failing validation checks.
    Requires approval workflow and maintains audit trail.
    """

    step_execution = models.ForeignKey(
        'Tracker.StepExecution',
        on_delete=models.CASCADE,
        related_name='overrides'
    )
    block_type = models.CharField(
        max_length=30,
        choices=BlockType.choices,
        help_text='Type of block being overridden'
    )

    requested_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='override_requests'
    )
    requested_at = models.DateTimeField(
        auto_now_add=True,
        help_text='When override was requested'
    )
    reason = models.TextField(
        help_text='Justification for the override'
    )

    approved_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='override_approvals',
        help_text='User who approved/rejected the override'
    )
    approved_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When override was approved'
    )
    status = models.CharField(
        max_length=20,
        choices=OverrideStatus.choices,
        default=OverrideStatus.PENDING,
        help_text='Current status of the override request'
    )

    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When this override expires'
    )
    used = models.BooleanField(
        default=False,
        help_text='Whether this override has been used'
    )
    used_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When this override was used'
    )
    # At a decision step a bypass of its inspection leaves nothing to route on: the
    # approver states the route, or the unit waits for inspection (user ruling
    # 2026-12-09). Blank: no route stated.
    decision_outcome = models.CharField(
        max_length=8,
        blank=True,
        default='',
        choices=[('PASS', 'Pass route'), ('FAIL', 'Fail route')],
        help_text='The route the approver chose at a decision step: pass or fail'
    )

    class Meta:
        verbose_name = 'Step Override'
        verbose_name_plural = 'Step Overrides'
        permissions = [
            # Approving / rejecting lets a part past a block (a failed measurement, a
            # missing QA sign-off) — quality authority, never the requester's own.
            ("approve_stepoverride", "Can approve or reject step override requests"),
        ]
        ordering = ['-requested_at']
        indexes = [
            models.Index(fields=['step_execution', 'status']),
            models.Index(fields=['status', 'expires_at']),
        ]

    def __str__(self):
        return f"Override for {self.step_execution}: {self.get_block_type_display()}"

    def approve(self, user, expiry_hours=None):
        """Thin wrapper — delegates to `services.mes.step_override.approve_step_override`."""
        from Tracker.services.mes.step_override import approve_step_override
        return approve_step_override(self, user, expiry_hours=expiry_hours)

    def reject(self, user, reason=''):
        """Thin wrapper — delegates to `services.mes.step_override.reject_step_override`."""
        from Tracker.services.mes.step_override import reject_step_override
        return reject_step_override(self, user, reason=reason)

    def mark_used(self):
        """Thin wrapper — delegates to `services.mes.step_override.mark_override_used`."""
        from Tracker.services.mes.step_override import mark_override_used
        return mark_override_used(self)

    @property
    def is_valid(self):
        """Check if override is approved and not expired or used."""
        if self.status != OverrideStatus.APPROVED:
            return False
        if self.used:
            return False
        if self.expires_at and timezone.now() > self.expires_at:
            return False
        return True


class StepExecutionMeasurementQuerySet(SecureQuerySet):
    """Which routine readings count, in one home."""

    def counting(self):
        """Readings that stand: the current version, not deleted, and not taken back. A
        reading whose substep completion was voided is taken back until it is re-captured
        (the void reopens the substep for re-capture; user decision 2026-10-21) — it
        stayed in SPC, Cp/Cpk, the OOS count and the traveler, and forever if never
        re-captured (reports hunt 2a round 2, S2). A re-capture writes a live completion
        and a new current reading, which counts."""
        from django.db.models import Exists, OuterRef
        from Tracker.models import SubstepCompletion

        def completions(owner, voided):
            return SubstepCompletion.unscoped.filter(  # tenant-safe: correlated to a scoped reading
                **{f"{owner}_id": OuterRef(f"{owner}_id")}, substep_id=OuterRef("substep_id"),
                is_voided=voided)

        visit, batch = (Exists(completions(o, True)) & ~Exists(completions(o, False))
                        for o in ("step_execution", "batch_execution"))
        return (self.filter(is_current_version=True, archived=False)
                .exclude(visit | batch))


def _reading_queryset(qs):
    """`qs` (already scoped by its manager) as a StepExecutionMeasurementQuerySet."""
    return StepExecutionMeasurementQuerySet(qs.model, query=qs.query, using=qs._db, hints=qs._hints)


class StepExecutionMeasurementManager(CurrentReadingManager):
    """Tenant-scoped current readings, with `.counting()`."""

    def get_queryset(self):
        return _reading_queryset(super().get_queryset())

    def counting(self):
        return self.get_queryset().counting()


class CurrentStepExecutionMeasurementManager(CurrentReadingUnscopedManager):
    """The default manager (current versions, not tenant-filtered), with `.counting()`."""

    def get_queryset(self):
        return _reading_queryset(super().get_queryset())

    def counting(self):
        return self.get_queryset().counting()


class UnscopedStepExecutionMeasurementManager(UnscopedSecureManager):
    """`unscoped` / `all_tenants`, every version, with `.counting()`."""

    def get_queryset(self):
        return _reading_queryset(super().get_queryset())

    def counting(self):
        return self.get_queryset().counting()


class StepExecutionMeasurement(SecureModel):
    """
    Measurement recorded during step execution.

    Links measurements to specific step executions rather than quality reports,
    enabling real-time validation during production.
    """

    step_execution = models.ForeignKey(
        'Tracker.StepExecution',
        on_delete=models.CASCADE,
        related_name='measurements',
        null=True, blank=True,
        help_text='The part-visit this reading belongs to. Null for BATCH-scope '
                  'measurements, which key on batch_execution instead.',
    )
    batch_execution = models.ForeignKey(
        'Tracker.BatchExecution',
        on_delete=models.CASCADE,
        related_name='measurements',
        null=True, blank=True,
        help_text='The batch this reading belongs to, for BATCH-scope substeps '
                  '(one cycle reading for the whole load). Mutually exclusive '
                  'with step_execution.',
    )
    measurement_definition = models.ForeignKey(
        'Tracker.MeasurementDefinition',
        on_delete=models.PROTECT,
        related_name='execution_measurements'
    )

    value = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        null=True,
        blank=True,
        help_text='Numeric measurement value'
    )
    string_value = models.CharField(
        max_length=100,
        blank=True,
        help_text='String value for pass/fail or text measurements'
    )
    is_within_spec = models.BooleanField(
        null=True,
        help_text='Whether measurement is within specification (auto-calculated)'
    )

    recorded_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='recorded_measurements'
    )
    recorded_at = models.DateTimeField(
        auto_now_add=True,
        help_text='When measurement was recorded'
    )
    equipment = models.ForeignKey(
        'Tracker.Equipments',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='step_measurements',
        help_text='Equipment used for measurement'
    )

    substep = models.ForeignKey(
        'Tracker.Substep',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='step_execution_measurements',
        help_text=(
            'Substep this measurement was captured from, when the source was '
            'a DWI MeasurementInput node. Null means the measurement was '
            'recorded at the Op level (legacy path or non-DWI workflow).'
        ),
    )
    # Which unit of the sample the reading is of, when a substep reads several units of
    # one characteristic: a re-capture supersedes that unit's reading, not the newest
    # of any (quality hunt 2026-12-09, P1). Null for single-reading captures.
    sample_number = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Unit of the sample this reading is of (multi-unit captures).',
    )

    # Current versions only (see CurrentReadingManager); `unscoped` sees superseded. All
    # carry `.counting()` — the readings that stand (not taken back by a void).
    objects = StepExecutionMeasurementManager()
    current = CurrentStepExecutionMeasurementManager()
    unscoped = UnscopedStepExecutionMeasurementManager()
    all_tenants = UnscopedStepExecutionMeasurementManager()

    class Meta:
        verbose_name = 'Step Execution Measurement'
        verbose_name_plural = 'Step Execution Measurements'
        ordering = ['recorded_at']
        # See MeasurementResult.Meta: current-only default, unfiltered base.
        default_manager_name = 'current'
        base_manager_name = 'unscoped'
        indexes = [
            models.Index(fields=['step_execution', 'measurement_definition']),
            models.Index(fields=['substep', 'recorded_at'], name='dwi_sem_substep_time_idx'),
            models.Index(fields=['batch_execution', 'measurement_definition'], name='dwi_sem_batch_def_idx'),
        ]
        constraints = [
            # A reading belongs to exactly one target: a part-visit or a batch,
            # never both and never neither. (QualityReports allows "neither" for
            # subject-less reports; a raw measurement always has a source.)
            models.CheckConstraint(
                check=(
                    models.Q(step_execution__isnull=False, batch_execution__isnull=True)
                    | models.Q(step_execution__isnull=True, batch_execution__isnull=False)
                ),
                name='sem_exactly_one_target',
            ),
        ]

    def __str__(self):
        return f"{self.measurement_definition.label}: {self.value or self.string_value}"

    def save(self, *args, **kwargs):
        # Auto-calculate is_within_spec
        self.is_within_spec = self.evaluate_spec()
        super().save(*args, **kwargs)

    def evaluate_spec(self):
        """Evaluate if measurement is within specification."""
        defn = self.measurement_definition
        if defn.type == "NUMERIC":
            if self.value is None:
                return None
            from decimal import Decimal
            # A one-sided spec judges its one side (as MeasurementResult does); with no
            # nominal or no tolerance at all there's nothing to judge (None). It needed
            # all three, so a max-only reading never got a verdict (round-3 #14).
            if defn.nominal is None or (defn.lower_tol is None and defn.upper_tol is None):
                return None
            v = Decimal(str(self.value))
            if defn.lower_tol is not None and v < defn.nominal - defn.lower_tol:
                return False
            if defn.upper_tol is not None and v > defn.nominal + defn.upper_tol:
                return False
            return True
        elif defn.type == "PASS_FAIL":
            return self.string_value.upper() == "PASS"
        return None


# =============================================================================
# VOIDABLE MODEL MIXIN
# =============================================================================

class VoidableModel(models.Model):
    """
    Abstract mixin for models that can be voided instead of deleted.

    Voiding preserves the record for audit trail while marking it as invalid.
    Voided records can optionally point to a replacement record.
    """
    is_voided = models.BooleanField(
        default=False,
        help_text='Whether this record has been voided'
    )
    voided_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When this record was voided'
    )
    voided_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        help_text='User who voided this record'
    )
    void_reason = models.TextField(
        blank=True,
        help_text='Reason for voiding this record'
    )

    class Meta:
        abstract = True

    def void(self, user, reason):
        """Void this record."""
        from django.utils import timezone
        self.is_voided = True
        self.voided_at = timezone.now()
        self.voided_by = user
        self.void_reason = reason
        self.save(update_fields=['is_voided', 'voided_at', 'voided_by', 'void_reason'])


# =============================================================================
# RECORD EDIT (AUDIT TRAIL)
# =============================================================================

class RecordEdit(SecureModel):
    """
    Tracks field-level edits to records for audit trail.

    Used when records are edited (not voided) to maintain history
    of what was changed, by whom, and why.
    """
    # What was edited (generic foreign key)
    content_type = models.ForeignKey(
        'contenttypes.ContentType',
        on_delete=models.CASCADE,
        help_text='Type of the edited record'
    )
    object_id = models.UUIDField(
        help_text='ID of the edited record'
    )

    # Field-level tracking
    field_name = models.CharField(
        max_length=100,
        help_text='Name of the field that was edited'
    )
    old_value = models.TextField(
        blank=True,
        help_text='Previous value (serialized)'
    )
    new_value = models.TextField(
        blank=True,
        help_text='New value (serialized)'
    )
    # The records the values name, by id, where the value is a record (a location move):
    # a value is a display name, which a rename changes and a new record can take.
    old_ref = models.CharField(max_length=64, blank=True, default='',
                               help_text='Id of the record the old value names, if any')
    new_ref = models.CharField(max_length=64, blank=True, default='',
                               help_text='Id of the record the new value names, if any')

    # Why
    reason = models.TextField(
        help_text='Reason for the edit'
    )

    # Who/when
    edited_by = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='record_edits',
        help_text='User who made the edit'
    )
    edited_at = models.DateTimeField(
        auto_now_add=True,
        help_text='When the edit was made'
    )

    class Meta:
        ordering = ['-edited_at']
        verbose_name = 'Record Edit'
        verbose_name_plural = 'Record Edits'
        indexes = [
            models.Index(fields=['content_type', 'object_id']),
            models.Index(fields=['edited_by', 'edited_at']),
        ]

    def __str__(self):
        return f"{self.content_type.model}.{self.field_name} edited by {self.edited_by}"
