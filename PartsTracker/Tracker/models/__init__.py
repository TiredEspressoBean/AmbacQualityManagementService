"""
Tracker Models Module

This module provides a unified interface to all Tracker app models,
organized into logical groups:

- CORE: Foundational infrastructure (SecureModel, User, Companies, Documents, enums,
        notifications, archive reasons, approval workflows, utility functions)
- MES_LITE: Core manufacturing operations (PartTypes, Processes, Steps, Orders,
            WorkOrder, Parts, MeasurementDefinition)
- MES_STANDARD: Full traceability and compliance (Equipment, Sampling, MaterialLot,
               BOM, TimeEntry, WorkCenter, Scheduling)
- QMS: Quality Management System models including quality reports, measurements,
       equipment usage, dispositions, step transitions, CAPA, RCA, 3D models,
       and heatmap annotations for quality visualization
- REMAN: Remanufacturing add-on (Core, HarvestedComponent, DisassemblyBOMLine)
- SPC: Statistical Process Control (SPCBaseline)
- DMS: Optional AI/LLM module for document intelligence (vector embeddings,
       semantic search, RAG support)

All models are re-exported from this __init__.py for backward compatibility,
so existing code using `from Tracker.models import SomeModel` will continue to work.
"""

# Core foundational infrastructure
from .core import (
    # Base classes and managers
    SecureQuerySet,
    SecureManager,
    SecureModel,

    # Tenant model (multi-tenancy)
    Tenant,

    # Tenant LLM Provider (per-tenant AI configuration)
    TenantLLMProvider,

    # Facility (multi-site support)
    Facility,

    # Tenant-scoped groups and roles
    TenantGroup,
    UserRole,
    TenantMembership,

    # User and company models
    User,
    Companies,
    UserInvitation,
    PasswordResetLink,

    # External integrations (moved here to avoid circular imports)
    ExternalAPIOrderIdentifier,

    # Utility functions and enums
    part_doc_upload_path,
    ClassificationLevel,

    # Archive reasons
    ArchiveReason,

    # Notifications
    NotificationTask,

    # Approval workflow models and enums
    Approval_Type,
    Approval_Status_Type,
    ApprovalFlows,
    SequenceTypes,
    ApprovalDelegation,
    ApprovalDecision,
    VerificationMethod,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalTemplate,

    # Approver assignment (through models for ApprovalRequest)
    ApproverAssignmentSource,
    ApproverAssignment,
    GroupApproverAssignment,

    # Document management (core infrastructure)
    DocumentType,
    Documents,
    DocumentLink,

    # Permission audit logging
    PermissionChangeLog,
)

# MES Lite - Core Manufacturing operations
from .mes_lite import (
    # Part and process models
    PartTypes,
    Processes,
    MeasurementDefinition,
    StepMeasurementRequirement,
    Steps,
    ProcessStep,
    StepEdge,
    EdgeType,

    # Milestone models (business process tracking)
    MilestoneTemplate,
    Milestone,

    # Order models
    OrderViewer,
    Orders,
    WorkOrder,
    WorkOrderHold,
    WorkOrderHoldReason,
    WorkOrderSplitReason,
    Parts,
    PartSplitReason,

    # Status and type enums
    PartsStatus,
    OrdersStatus,
    WorkOrderStatus,
    OrderLine,
    OrderLineStatus,
    VolumeForecast,
    WorkOrderPriority,
    ProcessStatus,

    # Step execution (workflow tracking)
    StepExecution,

    # Outside processing (subcontract ops — Flow B)
    OutsideProcessShipment,
    CustomerShipment,
    CustomerReturn,

    # Step requirements (workflow engine)
    StepGateKind,
    StepRequirement,
    GateDecision,
    GateDecisionOutcome,
    DecisionDataMissing,
)

# MES Standard - Full traceability and compliance
from .mes_standard import (
    # Equipment (Standard tier)
    EquipmentType,
    EquipmentStatus,
    EquipmentQuerySet,
    EquipmentManager,
    Equipments,

    # Sampling infrastructure (Standard tier)
    SamplingRuleSet,
    SamplingRule,
    SamplingRuleType,
    SamplingTriggerState,
    SamplingSeverityState,
    SamplingTriggerManager,
    StepGateFiring,
    GateMetric,
    GateWindow,
    GateAction,
    SamplingAuditLog,
    SamplingAnalytics,

    # Material lot tracking (Standard tier)
    MaterialLot,
    MaterialUsage,
    MaterialStaging,
    MaterialStagingLine,

    # Time tracking (Standard tier)
    TimeEntry,

    # Bill of Materials (Standard tier)
    BOM,
    BOMLine,
    AssemblyUsage,

    # Work center and scheduling (Standard tier)
    WorkCenter,
    WorkCenterKind,
    UserWorkCenterMembership,
    Shift,
    ScheduleSlot,
    DowntimeEvent,
    PlantCalendarException,
    LaborCalendarBlock,
    OvertimeWindow,
    Material,
    StorageLocation,
    CycleCount,
)

# Remanufacturing add-on
from .reman import (
    Core,
    HarvestedComponent,
    DisassemblyBOMLine,
    RepairCode,
    RebuildScopePreset,
    RebuildSlotOverride,
)

# Digital Work Instructions (substep layer below Steps)
from .dwi import (
    SequencingMode,
    SubstepScope,
    Substep,
    BatchExecution,
    SubstepCompletion,
    SubstepResource,
    SubstepTranslation,
    # Phase 2 — per-node operator state
    SubstepResponseKind,
    SubstepGateCompletion,
    SubstepResponse,
    # Advancement engine phase 1 — sampling decision persistence
    SamplingOutcome,
    SamplingDecision,
)

# Life tracking (unified life-limited parts/materials)
from .life_tracking import (
    LifeLimitDefinition,
    PartTypeLifeLimit,
    LifeTracking,
)

# Scheduling models (OR-Tools CP-SAT foundation — Phase 0)
from .scheduling import (
    StepTiming,
    StepEquipmentAffinity,
    WorkCenterChangeover,
    Fixture,
    OptimizationConfig,
    ScheduleResult,
    ScheduleEdit,
    ScheduledTask,
    ContinuousMachine,
)

# Integration models - HubSpot
from .integrations.hubspot import (
    HubSpotSyncLog,
)
# Note: ExternalAPIOrderIdentifier imported from core (moved to avoid circular imports)

# QMS models
from .qms import (
    # Quality tracking
    QualityErrorsList,
    DefectSeverity,
    QualityReportDefect,
    QualityReports,
    EquipmentRole,
    QualityReportEquipment,
    StepExecutionEquipment,
    PersonnelRole,
    QualityReportPersonnel,
    MeasurementResult,
    QaApproval,
    NCR,
    QuarantineDisposition,
    SupplierQualification,
    SupplierStanding,
    PartApproval,

    # Step transitions
    StepTransitionLog,

    # 3D Models and Heatmap Annotations (quality visualization)
    ModelProcessingStatus,
    ThreeDModel,
    HeatMapAnnotations,

    # CAPA models and enums
    CapaType,
    CapaSeverity,
    CapaStatus,
    CapaTaskType,
    CapaTaskStatus,
    CapaTaskCompletionMode,
    RcaMethod,
    RcaReviewStatus,
    RootCauseVerificationStatus,
    RootCauseCategory,
    RootCauseRole,
    EffectivenessResult,
    CAPA,
    CapaStatusTransition,
    CapaTasks,
    CapaTaskAssignee,
    RcaRecord,
    FiveWhys,
    Fishbone,
    RootCause,
    CapaVerification,

    # Generated Reports (PDF Audit Trail)
    GeneratedReport,

    # Training & Calibration
    CompetencyLevel,
    JobRole,
    TrainingType,
    TrainingRecord,
    TrainingRequirement,
    CalibrationRecordQuerySet,
    CalibrationRecordManager,
    CalibrationRecord,

    # Step Completion & Workflow (FPI, Overrides, Measurements)
    FPIStatus,
    FPIResult,
    FPIRecord,
    BlockType,
    OverrideStatus,
    StepOverride,
    StepExecutionMeasurement,

    # Rollback & Audit
    VoidableModel,
    RecordEdit,
)

# SPC models - Statistical Process Control
from .spc import (
    SPCBaseline,
    ChartType,
    BaselineStatus,
)

# Phase 3 notification rules — three-scope routing with CEL conditions.
from .notifications import (
    NotificationRule,
    NotificationRuleManager,
    ExternalContact,
    SCOPE_CHOICES,
    SCOPE_TENANT,
    SCOPE_CUSTOMER,
    SCOPE_PERSONAL,
)

# Scheduled snapshot deliveries (replaces legacy weekly-report mechanism).
from .notification_schedule import (
    NotificationSchedule,
    NotificationScheduleManager,
    CADENCE_CHOICES,
    CADENCE_WEEKLY,
    CADENCE_MONTHLY,
    SCHEDULE_SCOPE_CHOICES,
)

# Escalation (Phase 4 — rule extension for unacknowledged-event chains).
from .escalation import (
    EscalationPolicy,
    EscalationStep,
    EscalationInstance,
    EscalationStatus,
    MAX_ESCALATION_STEPS,
)

# New unified notification system (Phase 1+) — see Documents/NOTIFICATION_SYSTEM_DESIGN.md
from .notification_outbox import (
    NotificationOutbox,
    NotificationStatus,
)
from .notification_settings import (
    TenantNotificationDefault,
    UserNotificationPreference,
    TenantNotificationBranding,
    NotificationTemplate,
)

# DMS models - AI/LLM document intelligence (optional module)
from .dms import (
    DocChunk,
    ChatSession,
)

# Change Control - PCR/PCO/PCN three-stage workflow (Phase 1: process changes)
from .change_control import (
    # Shared choices
    ChangeControlPriority,
    ChangeControlDataOrigin,
    ProcessChangeMigrationDisposition,

    # Sequencing
    ArtifactSequence,

    # Abstract bases (re-exported for Phase 2 reuse)
    BaseChangeArtifact,
    BaseChangeRequest,
    BaseChangeOrder,
    BaseChangeNotice,

    # Concrete process-change models
    ProcessChangeRequest,
    ProcessChangeOrder,
    ProcessChangeNotice,
)

from .shift_notes import (
    ShiftNote,
    ShiftNoteAck,
    ShiftNotePriority,
)

# Define __all__ for explicit exports
__all__ = [
    # Shift notes (human-authored floor handoff)
    'ShiftNote',
    'ShiftNoteAck',
    'ShiftNotePriority',
    # Core (Foundational Infrastructure)
    'SecureQuerySet',
    'SecureManager',
    'SecureModel',
    'Tenant',
    'TenantLLMProvider',
    'Facility',
    'TenantGroup',
    'UserRole',
    'TenantMembership',
    'User',
    'Companies',
    'UserInvitation',
    'PasswordResetLink',
    'part_doc_upload_path',
    'ClassificationLevel',
    'ArchiveReason',
    'NotificationTask',
    'Approval_Type',
    'Approval_Status_Type',
    'ApprovalFlows',
    'SequenceTypes',
    'ApprovalDelegation',
    'ApprovalDecision',
    'VerificationMethod',
    'ApprovalRequest',
    'ApprovalResponse',
    'ApprovalTemplate',
    'ApproverAssignmentSource',
    'ApproverAssignment',
    'GroupApproverAssignment',
    'DocumentType',
    'Documents',
    'DocumentLink',
    'PermissionChangeLog',

    # MES Lite (Core Manufacturing)
    'PartTypes',
    'Processes',
    'MeasurementDefinition',
    'StepMeasurementRequirement',
    'Steps',
    'ProcessStep',
    'StepEdge',
    'EdgeType',
    'MilestoneTemplate',
    'Milestone',
    'OrderViewer',
    'Orders',
    'WorkOrder',
    'WorkOrderHold',
    'WorkOrderHoldReason',
    'WorkOrderSplitReason',
    'Parts',
    'PartsStatus',
    'OrdersStatus',
    'WorkOrderStatus',
    'OrderLine',
    'OrderLineStatus',
    'VolumeForecast',
    'ProcessStatus',
    'StepExecution',
    'OutsideProcessShipment',
    'CustomerShipment',
    'CustomerReturn',
    'StepGateKind',
    'StepRequirement',
    'GateDecision',
    'GateDecisionOutcome',
    'DecisionDataMissing',

    # MES Standard (Full Traceability & Compliance)
    'EquipmentType',
    'EquipmentStatus',
    'EquipmentQuerySet',
    'EquipmentManager',
    'Equipments',
    'SamplingRuleSet',
    'SamplingRule',
    'SamplingRuleType',
    'SamplingTriggerState',
    'SamplingSeverityState',
    'SamplingTriggerManager',
    'StepGateFiring',
    'GateMetric',
    'GateWindow',
    'GateAction',
    'SamplingAuditLog',
    'SamplingAnalytics',
    'MaterialLot',
    'MaterialUsage',
    'MaterialStaging',
    'MaterialStagingLine',
    'TimeEntry',
    'BOM',
    'BOMLine',
    'AssemblyUsage',
    'WorkCenter',
    'WorkCenterKind',
    'UserWorkCenterMembership',
    'Shift',
    'ScheduleSlot',
    'DowntimeEvent',
    'PlantCalendarException',
    'LaborCalendarBlock',
    'OvertimeWindow',
    'Material',
    'StorageLocation',
    'CycleCount',

    # Remanufacturing Add-on
    'Core',
    'HarvestedComponent',
    'DisassemblyBOMLine',
    'RepairCode',
    'RebuildScopePreset',
    'RebuildSlotOverride',

    # Integrations
    'ExternalAPIOrderIdentifier',
    'HubSpotSyncLog',

    # QMS (Quality Management System including 3D Models, Annotations, and CAPA)
    'QualityErrorsList',
    'DefectSeverity',
    'QualityReportDefect',
    'QualityReports',
    'EquipmentRole',
    'QualityReportEquipment',
    'StepExecutionEquipment',
    'PersonnelRole',
    'QualityReportPersonnel',
    'MeasurementResult',
    'QaApproval',
    'NCR',
    'QuarantineDisposition',
    'SupplierQualification',
    'SupplierStanding',
    'PartApproval',
    'StepTransitionLog',
    'ModelProcessingStatus',
    'ThreeDModel',
    'HeatMapAnnotations',
    'CapaType',
    'CapaSeverity',
    'CapaStatus',
    'CapaTaskType',
    'CapaTaskStatus',
    'CapaTaskCompletionMode',
    'RcaMethod',
    'RcaReviewStatus',
    'RootCauseVerificationStatus',
    'RootCauseCategory',
    'RootCauseRole',
    'EffectivenessResult',
    'CAPA',
    'CapaTasks',
    'CapaTaskAssignee',
    'RcaRecord',
    'FiveWhys',
    'Fishbone',
    'RootCause',
    'CapaVerification',

    # Generated Reports (PDF Audit Trail)
    'GeneratedReport',

    # Training & Calibration
    'CompetencyLevel',
    'JobRole',
    'TrainingType',
    'TrainingRecord',
    'TrainingRequirement',
    'CalibrationRecordQuerySet',
    'CalibrationRecordManager',
    'CalibrationRecord',

    # Step Completion & Workflow (FPI, Overrides, Measurements)
    'FPIStatus',
    'FPIResult',
    'FPIRecord',
    'BlockType',
    'OverrideStatus',
    'StepOverride',
    'StepExecutionMeasurement',

    # Rollback & Audit
    'VoidableModel',
    'RecordEdit',

    # SPC (Statistical Process Control)
    'SPCBaseline',
    'ChartType',
    'BaselineStatus',

    # DMS (Optional AI/LLM Module - Document Intelligence)
    'DocChunk',
    'ChatSession',

    # Phase 3 notification rules (three-scope routing + CEL)
    'NotificationRule',
    'NotificationRuleManager',
    'ExternalContact',
    'SCOPE_CHOICES',
    'SCOPE_TENANT',
    'SCOPE_CUSTOMER',
    'SCOPE_PERSONAL',

    # Scheduled notifications (snapshot deliveries on a cadence)
    'NotificationSchedule',
    'NotificationScheduleManager',
    'CADENCE_CHOICES',
    'CADENCE_WEEKLY',
    'CADENCE_MONTHLY',
    'SCHEDULE_SCOPE_CHOICES',

    # Escalation (rule extension)
    'EscalationPolicy',
    'EscalationStep',
    'EscalationInstance',
    'EscalationStatus',
    'MAX_ESCALATION_STEPS',

    # New unified notification system (Phase 1+)
    'NotificationOutbox',
    'NotificationStatus',
    'TenantNotificationDefault',
    'UserNotificationPreference',
    'TenantNotificationBranding',
    'NotificationTemplate',

    # Change Control (Phase 1: process changes)
    'ChangeControlPriority',
    'ChangeControlDataOrigin',
    'ProcessChangeMigrationDisposition',
    'ArtifactSequence',
    'BaseChangeArtifact',
    'BaseChangeRequest',
    'BaseChangeOrder',
    'BaseChangeNotice',
    'ProcessChangeRequest',
    'ProcessChangeOrder',
    'ProcessChangeNotice',
]
