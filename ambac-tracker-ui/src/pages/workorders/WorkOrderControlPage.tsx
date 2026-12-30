import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import { ClearHoldDialog, type HoldSupervisor } from "@/components/workorders/ClearHoldDialog";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { apiErrorBody } from "@/lib/api/describeApiError";
import { WorkOrderHoldBanner } from "@/components/workorders/WorkOrderHoldBanner";
import { QualityResultBadge } from "@/components/quality/QualityResultBadge";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useParams, useNavigate, useSearch } from "@tanstack/react-router";
import {
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
} from "@/components/ui/table";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import { Card, CardContent } from "@/components/ui/card";
import { WorkOrderDocuments } from "@/components/reports/WorkOrderDocuments";
import { Skeleton } from "@/components/ui/skeleton";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
    Dialog,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
} from "@/components/ui/dialog";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Label } from "@/components/ui/label";
import {
    Sheet,
    SheetContent,
    SheetDescription,
    SheetHeader,
    SheetTitle,
} from "@/components/ui/sheet";
import { StatusBadge as WoStatusBadge } from "@/components/flow/overlays/StatusBadge";
import { StatusBadge as PartStatusBadge, getStatusColors } from "@/components/ui/status-badge";
import {
    AlertTriangle,
    ArrowLeft,
    ChevronDown,
    ChevronLeft,
    ChevronRight,
    CircleAlert,
    FileWarning,
    GitBranch,
    MoreHorizontal,
    PauseCircle,
    ShieldAlert,
    Split,
    Undo2,
    Wrench,
    X,
    XCircle,
    Search,
    FileText,
} from "lucide-react";
import { UndoSplitButton } from "./SplitWorkOrderUndo";
import { FlagOverrideButton } from "@/components/training/FlagOverrideButton";
import { ReportExceptionDialog } from "./ReportExceptionDialog";

type SplitMode = "QUANTITY" | "OPERATION" | "REWORK";
import { cn, plural } from "@/lib/utils";
import { RequiredMark } from "@/components/ui/required-mark";
import {
    type ExceptionItem,
    type MockPart,
    type MockPartStatus,
    type MockStep,
    type MockStepEdge,
    type MockStepType,
    type MockWorkOrder,
    type MockStepVisit,
} from "./mockData";
import { WO_PRIORITY_LABELS, HOLD_REASONS, STATUS_BAR_FILL, type HoldReason } from "./constants";
import { useRetrieveWorkOrder } from "@/hooks/useRetrieveWorkOrder";
import { WorkOrderCoresCard } from "@/components/WorkOrderCoresCard";
import { useRetrieveParts } from "@/hooks/parts";
import { usePartTraveler } from "@/hooks/parts";
import { useRetrieveProcessWithSteps } from "@/hooks/useRetrieveProcessWithSteps";
import { useRetrieveProcesses } from "@/hooks/useRetrieveProcesses";
import { useBulkIncrementParts } from "@/hooks/parts";
import { useBulkRollbackParts } from "@/hooks/parts";
import { usePartStatusAction } from "@/hooks/parts";
import {
    CoreScrapFields, coreScrapBody, coreScrapReady, emptyCoreScrap, type CoreScrapValue,
} from "@/components/reman/CoreScrapFields";
import { useSplitPartFromLot, useRejoinPartToLot } from "@/hooks/parts";
import type { PartSplitReason } from "@/hooks/parts";
import { PendingDecisionsPanel } from "@/components/dwi/PendingDecisionsPanel";
import { StepCompletionsList } from "@/components/dwi/StepCompletionsList";
import { PartSamplingDecisions } from "@/components/parts/PartSamplingDecisions";
import { PendingFpiPanel } from "@/components/workorders/PendingFpiPanel";
import { OutsideProcessPanel } from "@/components/workorder/OutsideProcessPanel";
import { usePlaceOnHoldWorkOrder } from "@/hooks/usePlaceOnHoldWorkOrder";
import { useClearHoldWorkOrder } from "@/hooks/useClearHoldWorkOrder";
import { useSplitWorkOrder } from "@/hooks/useSplitWorkOrder";
import { useUndoSplitWorkOrder } from "@/hooks/useUndoSplitWorkOrder";
import { useWorkOrderStepMetrics, type StepLiveMetrics } from "@/hooks/useWorkOrderStepMetrics";
import { ReactFlowProvider } from "@xyflow/react";
import { FlowCanvas } from "@/components/flow";
import type { StepData as FlowStepData } from "@/components/flow/use-steps-to-flow";
import "@xyflow/react/dist/style.css";
import { useExceptions } from "./useExceptions";
import type {
    TravelerStepEntry,
    StepEdge,
} from "@/lib/api/generated";
import type { Schema as ApiSchema } from "@/lib/api/types";
import { enumLabel, formatDate, formatDateTime, parseDateOnly } from "@/lib/date-only";
import { toast } from "sonner";
import { ReasonPromptDialog } from "@/components/change-control/ReasonPromptDialog";
import { DONE_STATUSES } from "@/components/qa-progress-section";
// `useRetrieveProcessWithSteps` returns the with-steps payload; this is the
// shape adaptProcessSteps consumes.
type ProcessRecord = ApiSchema<"ProcessWithSteps">;
import type { Schema } from "@/lib/api/types";
type WorkOrder = Schema<"WorkOrder">;
type PartRow = Schema<"Parts">;

// Adapt the real detail serializer to the shape the component body uses.
// Steps/edges start empty; the process-with-steps useEffect fills them once
// `useRetrieveProcessWithSteps` resolves.
function adaptWorkOrderDetail(w: WorkOrder): MockWorkOrder {
    const proc = (w.process_info ?? {}) as { id?: string; name?: string; part_type_name?: string };
    const order = (w.related_order_info ?? {}) as { company_name?: string; name?: string };
    return {
        id: w.id,
        erp_id: w.ERP_id,
        status: (w.workorder_status ?? "PENDING") as MockWorkOrder["status"],
        priority: (w.priority ?? 3) as 1 | 2 | 3 | 4,
        quantity: w.quantity ?? 0,
        expected_completion: w.expected_completion ?? "",
        process_name: proc.name ?? "—",
        customer: order.company_name ?? order.name ?? "—",
        part_type: proc.part_type_name ?? "—",
        is_batch: false,
        parent_workorder_id: w.parent_workorder_id ?? null,
        split_reason: null,
        steps: [],
        edges: [],
        parts: [],
    };
}

function adaptProcessSteps(proc: ProcessRecord): { steps: MockStep[]; edges: MockStepEdge[] } {
    const steps: MockStep[] = (proc.process_steps ?? [])
        .slice()
        .sort((a, b) => a.order - b.order)
        .map((ps) => ({
            id: ps.step.id,
            order: ps.order,
            name: ps.step.name,
            requires_qa: ps.step.requires_qa_signoff ?? false,
            node_type: (ps.step.step_type ?? "TASK") as MockStepType,
        }));
    const edges: MockStepEdge[] = (proc.step_edges ?? []).map((e: StepEdge) => ({
        from_step: e.from_step,
        to_step: e.to_step,
        edge_type: (e.edge_type ?? "default") as MockStepEdge["edge_type"],
    }));
    return { steps, edges };
}

function adaptPart(p: PartRow): MockPart {
    return {
        id: p.id,
        serial: p.ERP_id,
        step_id: p.step ?? "",
        status: (p.part_status ?? "PENDING") as MockPartStatus,
        updated_at: p.updated_at,
        operator: p.current_operator_name ?? null, // the open execution's operator
        rework_count: p.total_rework_count,
        requires_sampling: p.requires_sampling,
        traveler: [], // fetched lazily via usePartTraveler on row expand
        split_from_lot: p.split_from_lot ?? false,
        lot_split_reason: p.lot_split_reason ?? null,
    };
}

function adaptTravelerEntry(t: TravelerStepEntry): MockStepVisit {
    const op = (t.operator as { name?: string } | null)?.name ?? null;
    // A step can use multiple equipment (production machine + gauges); join them
    // rather than silently dropping all but the first (multi-equipment model).
    const eq = t.equipment_used && t.equipment_used.length > 0
        ? t.equipment_used.map((e) => (e as { name?: string }).name).filter(Boolean).join(", ")
        : null;
    const qs = t.quality_status;
    return {
        step_order: t.step_order,
        step_name: t.step_name,
        visit_number: t.visit_number ?? 1,
        started_at: t.started_at ?? "",
        ended_at: t.completed_at ?? null,
        operator: op,
        equipment: eq,
        quality_status: qs === "PASS" || qs === "FAIL" || qs === "REPAIR" ? qs : null,
        step_execution_ids: t.step_execution_ids ?? [],
        completion_count: t.completion_count ?? 0,
        voided_completion_count: t.voided_completion_count ?? 0,
        batch_cycles: (t.batch_cycles ?? []).map((b) => ({
            batch_id: b.batch_id,
            part_count: b.part_count,
        })),
        training_overrides: t.training_overrides ?? [],
    };
}

/** Traveler timestamps are absent for steps the part hasn't reached. Rendering
 *  those through `new Date("")` printed a literal "Invalid Date" in the table. */
function formatTravelerTime(value: string | null | undefined): string {
    return formatDateTime(value);
}

function StepHistoryPanelLive({ partId }: { partId: string }) {
    const { data, isLoading, error } = usePartTraveler(partId);
    if (isLoading) {
        return <div className="rounded-md border bg-muted/30 p-3 text-xs text-muted-foreground">Loading traveler…</div>;
    }
    if (error) {
        return (
            <div className="rounded-md border border-destructive bg-destructive/10 p-3 text-xs text-destructive">
                Traveler unavailable: {error.message}
            </div>
        );
    }
    // PartTravelerResponse.traveler is typed via the OpenAPI schema and
    // structurally matches TravelerStepEntry at runtime; widen for the adapter.
    // eslint-disable-next-line local/no-double-cast-via-unknown -- traveler array uses zodios passthrough type; TravelerStepEntry is the correct structural type
    const visits = ((data?.traveler ?? []) as unknown as TravelerStepEntry[]).map(adaptTravelerEntry);
    const part: MockPart = {
        id: partId,
        serial: data?.part_erp_id ?? partId,
        step_id: data?.current_step_id ?? "",
        status: "PENDING",
        updated_at: "",
        operator: null,
        rework_count: 0,
        requires_sampling: false,
        traveler: visits,
    };
    return (
        <div className="space-y-2">
            <StepHistoryPanel part={part} />
            <PartSamplingDecisions partId={partId} />
        </div>
    );
}

const STATUS_OPTIONS: MockPartStatus[] = [
    "PENDING",
    "IN_PROGRESS",
    "AWAITING_QA",
    "READY_FOR_NEXT_STEP",
    "COMPLETED",
    "QUARANTINED",
    "REWORK_NEEDED",
    "REWORK_IN_PROGRESS",
    "SCRAPPED",
];

/** Units that have left the work: no rework, force advance or scrap from here
 *  (services/mes/parts.LEFT_THE_WORK). */
const GONE_STATUSES = new Set(["SHIPPED", "RMA_CLOSED", "SCRAPPED", "CANCELLED", "DISMANTLED"]);

/** What a lead's correction may set (services/mes/part_status.CORRECTABLE_STATUSES, plus
 *  Cancelled for a unit that shouldn't exist). Everything else has its own action. */
const CORRECTABLE_STATUSES = ["PENDING", "IN_PROGRESS", "IN_STOCK", "AWAITING_PICKUP", "CANCELLED"] as const;
type CorrectableStatus = (typeof CORRECTABLE_STATUSES)[number];

function prettyStatus(s: string) {
    return s.replace(/_/g, " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

function hoursSince(iso: string) {
    return Math.round((Date.now() - new Date(iso).getTime()) / 3600_000);
}

// Status colors for the per-step distribution bar. Theme-token fills only —
// primary (positive work), destructive (problems), muted/secondary (idle).
// Ordered so "good" states stack left, "exception" states stack right.
const STEP_BAR_BUCKETS: { key: MockPartStatus[]; className: string; label: string }[] = [
    { key: ["COMPLETED", "READY_FOR_NEXT_STEP"], className: STATUS_BAR_FILL.COMPLETED, label: "Complete / ready" },
    { key: ["IN_PROGRESS"], className: STATUS_BAR_FILL.IN_PROGRESS, label: "In progress" },
    { key: ["AWAITING_QA"], className: STATUS_BAR_FILL.AWAITING_QA, label: "Awaiting QA" },
    { key: ["PENDING"], className: STATUS_BAR_FILL.PENDING, label: "Pending" },
    { key: ["REWORK_NEEDED", "REWORK_IN_PROGRESS"], className: STATUS_BAR_FILL.REWORK_NEEDED, label: "Rework" },
    { key: ["QUARANTINED"], className: STATUS_BAR_FILL.QUARANTINED, label: "Quarantined" },
    { key: ["SCRAPPED"], className: STATUS_BAR_FILL.SCRAPPED, label: "Scrapped" },
];

/** Compact KPI chip for the Control summary strip. A non-zero count gets the
 *  shared status colour (so it matches the part-status badges in the table);
 *  zero stays muted. Links to the WO's dispositions when a target is given. */
function KpiChip({
    count,
    status,
    label,
    to,
    search,
}: {
    count: number;
    status: string;
    label: string;
    to?: string;
    search?: Record<string, unknown>;
}) {
    if (count === 0) {
        return <span className="text-xs text-muted-foreground">0 {label}</span>;
    }
    const chip = (
        <span
            className={cn(
                "inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-xs font-medium",
                getStatusColors(status),
            )}
        >
            <span className="tabular-nums">{count}</span> {label}
        </span>
    );
    return to ? (
        <Link to={to} search={search} className="transition-opacity hover:opacity-80">
            {chip}
        </Link>
    ) : (
        chip
    );
}

function StepDistributionBar({ parts }: { parts: MockPart[] }) {
    if (parts.length === 0) {
        return <div className="h-1.5 w-full rounded-full bg-muted" />;
    }
    const total = parts.length;
    return (
        <div className="flex h-1.5 w-full overflow-hidden rounded-full bg-muted">
            {STEP_BAR_BUCKETS.map((b) => {
                const n = parts.filter((p) => b.key.includes(p.status)).length;
                if (n === 0) return null;
                return (
                    <div
                        key={b.label}
                        className={cn("h-full", b.className)}
                        style={{ width: `${(n / total) * 100}%` }}
                        title={`${b.label}: ${n}`}
                    />
                );
            })}
        </div>
    );
}

function NodeTypeBadge({ type }: { type: MockStepType }) {
    if (type === "TASK" || type === "START") return null;
    // Single outline variant — the label carries the meaning. Destructive
    // variant for ESCALATION so "something went wrong" reads at a glance.
    const variant = type === "ESCALATION" ? "destructive" : "outline";
    return (
        <Badge variant={variant} className="px-1.5 py-0 text-[10px]">
            {type.charAt(0) + type.slice(1).toLowerCase()}
        </Badge>
    );
}

function formatAge(hours: number) {
    if (hours < 1) return "<1h";
    if (hours < 48) return `${Math.round(hours)}h`;
    return `${Math.round(hours / 24)}d`;
}

type StepRow = {
    step: MockStep;
    parts: MockPart[];
    readyCount: number;
    qaCount: number;
    oldestHours: number | null;
    nextSteps: MockStep[];
    hasIncomingRework: boolean;
};

type StepSort = "order" | "count" | "oldest" | "ready";

type StepLayout = "compact" | "strip";

function StepStatusList({
    steps,
    edges,
    parts,
    activeStepFilter,
    onFilterStep,
    onAdvanceReady,
    onShowFlow,
}: {
    steps: MockStep[];
    edges: MockStepEdge[];
    parts: MockPart[];
    activeStepFilter: string | null;
    onFilterStep: (stepId: string | null) => void;
    onAdvanceReady: (stepId: string) => void;
    onShowFlow: () => void;
}) {
    const [sort, setSort] = useState<StepSort>("order");
    const [showEmpty, setShowEmpty] = useState(false);
    const [layout, setLayout] = useState<StepLayout>("strip");

    const rows = useMemo<StepRow[]>(() => {
        const stepById = new Map(steps.map((s) => [s.id, s]));
        return steps.map((step) => {
            const stepParts = parts.filter((p) => p.step_id === step.id);
            const readyCount = stepParts.filter(
                (p) => p.status === "READY_FOR_NEXT_STEP" || p.status === "COMPLETED",
            ).length;
            const qaCount = stepParts.filter((p) => p.status === "AWAITING_QA").length;
            const oldestHours = stepParts.length
                ? Math.max(...stepParts.map((p) => (Date.now() - new Date(p.updated_at).getTime()) / 3600_000))
                : null;
            const nextSteps = edges
                .filter((e) => e.from_step === step.id)
                .map((e) => stepById.get(e.to_step))
                .filter((s): s is MockStep => !!s);
            const hasIncomingRework = edges.some((e) => e.to_step === step.id && e.edge_type === "rework");
            return { step, parts: stepParts, readyCount, qaCount, oldestHours, nextSteps, hasIncomingRework };
        });
    }, [steps, edges, parts]);

    const sorted = useMemo(() => {
        const visible = showEmpty ? rows : rows.filter((r) => r.parts.length > 0);
        const arr = [...visible];
        switch (sort) {
            case "count":
                arr.sort((a, b) => b.parts.length - a.parts.length);
                break;
            case "oldest":
                arr.sort((a, b) => (b.oldestHours ?? -1) - (a.oldestHours ?? -1));
                break;
            case "ready":
                arr.sort((a, b) => b.readyCount - a.readyCount);
                break;
            default:
                arr.sort((a, b) => a.step.order - b.step.order);
        }
        return arr;
    }, [rows, sort, showEmpty]);

    const totalActive = rows.filter((r) => r.parts.length > 0).length;

    return (
        <Card className="py-0">
            <CardContent className="p-3">
                <div className="mb-2 flex flex-wrap items-center gap-2">
                    <div className="text-xs">
                        <span className="font-medium">Step status</span>
                        <span className="ml-1.5 text-muted-foreground">
                            {parts.length} part{parts.length === 1 ? "" : "s"} · {totalActive} active
                        </span>
                    </div>
                    <div className="ml-auto flex items-center gap-1">
                        <Select value={sort} onValueChange={(v) => setSort(v as StepSort)}>
                            <SelectTrigger className="h-7 w-36 text-xs">
                                <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                                <SelectItem value="order">Process order</SelectItem>
                                <SelectItem value="count">Most parts first</SelectItem>
                                <SelectItem value="oldest">Oldest first</SelectItem>
                                <SelectItem value="ready">Most ready first</SelectItem>
                            </SelectContent>
                        </Select>
                        <div className="flex h-7 overflow-hidden rounded-md border">
                            <button
                                onClick={() => setLayout("compact")}
                                className={cn(
                                    "px-2 text-xs transition-colors",
                                    layout === "compact" ? "bg-accent" : "hover:bg-accent/50",
                                )}
                                title="One row per step"
                            >
                                Rows
                            </button>
                            <button
                                onClick={() => setLayout("strip")}
                                className={cn(
                                    "px-2 text-xs transition-colors border-l",
                                    layout === "strip" ? "bg-accent" : "hover:bg-accent/50",
                                )}
                                title="Single-row stage tape"
                            >
                                Strip
                            </button>
                        </div>
                        <Button
                            size="sm"
                            variant="ghost"
                            className="h-7 text-xs"
                            onClick={() => setShowEmpty((v) => !v)}
                        >
                            {showEmpty ? "Hide empty" : "Show empty"}
                        </Button>
                        <Button size="sm" variant="ghost" className="h-7 text-xs" onClick={onShowFlow}>
                            <GitBranch className="mr-1 h-3 w-3" />
                            Flow
                        </Button>
                        {activeStepFilter !== null && (
                            <Button size="sm" variant="ghost" className="h-7 text-xs" onClick={() => onFilterStep(null)}>
                                <X className="mr-1 h-3 w-3" />
                                Clear
                            </Button>
                        )}
                    </div>
                </div>

                {layout === "strip" ? (
                    <StepStrip
                        rows={sorted}
                        activeStepFilter={activeStepFilter}
                        onFilterStep={onFilterStep}
                        onAdvanceReady={onAdvanceReady}
                    />
                ) : (
                    <div className="divide-y rounded-md border">
                        {sorted.map((row) => (
                            <StepRow
                                key={row.step.id}
                                row={row}
                                active={activeStepFilter === row.step.id}
                                onFilterStep={onFilterStep}
                                onAdvanceReady={onAdvanceReady}
                            />
                        ))}
                        {sorted.length === 0 && (
                            <div className="py-4 text-center text-xs text-muted-foreground">
                                No active steps. Toggle "Show empty" to see the full process.
                            </div>
                        )}
                    </div>
                )}
            </CardContent>
        </Card>
    );
}

function StepRow({
    row,
    active,
    onFilterStep,
    onAdvanceReady,
}: {
    row: StepRow;
    active: boolean;
    onFilterStep: (stepId: string | null) => void;
    onAdvanceReady: (stepId: string) => void;
}) {
    const { step, parts: stepParts, readyCount, qaCount, oldestHours, nextSteps, hasIncomingRework } = row;
    const isEmpty = stepParts.length === 0;
    const stale = oldestHours !== null && oldestHours > 24;
    return (
        <div
            onClick={() => onFilterStep(active ? null : step.id)}
            className={cn(
                "grid h-9 cursor-pointer grid-cols-[auto_minmax(160px,240px)_1fr_auto_auto] items-center gap-3 px-3 text-sm transition-colors",
                active && "bg-accent",
                !active && "hover:bg-accent/40",
                isEmpty && "opacity-55",
            )}
            title={
                nextSteps.length
                    ? `Next: ${nextSteps.map((n) => `${n.order}. ${n.name}`).join(" or ")}`
                    : undefined
            }
        >
            {/* Order chip */}
            <div
                className={cn(
                    "flex h-6 w-6 items-center justify-center rounded-full text-[11px] font-semibold",
                    active ? "bg-primary text-primary-foreground" : "bg-muted",
                )}
            >
                {step.order}
            </div>

            {/* Name + badges */}
            <div className="flex min-w-0 items-center gap-1.5">
                <span className="truncate font-medium">{step.name}</span>
                {step.requires_qa && (
                    <Badge variant="outline" className="px-1 py-0 text-[9px]">
                        QA
                    </Badge>
                )}
                <NodeTypeBadge type={step.node_type} />
                {hasIncomingRework && (
                    <span className="text-[11px] text-destructive" title="Rework edge feeds into this step">
                        ↺
                    </span>
                )}
                {nextSteps.length > 1 && (
                    <span className="text-[11px] text-muted-foreground" title="Branches downstream">
                        ⑂
                    </span>
                )}
            </div>

            {/* Composition bar fills middle */}
            <div className="min-w-0">
                <StepDistributionBar parts={stepParts} />
            </div>

            {/* Metrics cluster */}
            <div className="flex items-center gap-2 whitespace-nowrap text-xs">
                <span className="tabular-nums font-semibold">{stepParts.length}</span>
                {qaCount > 0 && (
                    <span className="rounded bg-secondary px-1 py-0 text-[10px] font-medium text-secondary-foreground">
                        QA {qaCount}
                    </span>
                )}
                {oldestHours !== null && (
                    <span
                        className={cn(
                            "text-[10px]",
                            stale ? "font-medium text-destructive" : "text-muted-foreground",
                        )}
                    >
                        {formatAge(oldestHours)}
                    </span>
                )}
            </div>

            {/* Ready indicator. The Force-advance button only renders for
                privileged users; default flow is event-driven. */}
            <ReadyIndicator readyCount={readyCount} stepId={step.id} onAdvanceReady={onAdvanceReady} />
        </div>
    );
}

function StepStripReadyChip({
    readyCount,
    stepId,
    onAdvanceReady,
}: {
    readyCount: number;
    stepId: string;
    onAdvanceReady: (stepId: string) => void;
}) {
    const canForceAdvance = useCanForceAdvance();
    if (!canForceAdvance) {
        return <span className="text-[10px] text-muted-foreground">{readyCount} ready</span>;
    }
    return (
        <span
            className="cursor-pointer font-medium text-primary"
            onClick={(e) => {
                e.stopPropagation();
                onAdvanceReady(stepId);
            }}
            title="Force advance — emergency only."
        >
            ▶ {readyCount}
        </span>
    );
}

function ReadyIndicator({
    readyCount,
    stepId,
    onAdvanceReady,
}: {
    readyCount: number;
    stepId: string;
    onAdvanceReady: (stepId: string) => void;
}) {
    const canForceAdvance = useCanForceAdvance();
    return (
        <div onClick={(e) => e.stopPropagation()} className="w-[120px] text-right">
            {readyCount === 0 ? (
                <span className="text-[10px] text-muted-foreground">—</span>
            ) : canForceAdvance ? (
                <Button
                    size="sm"
                    variant="ghost"
                    className="h-7 px-2 text-xs"
                    onClick={() => onAdvanceReady(stepId)}
                    title="Force advance — emergency only."
                >
                    Force advance {readyCount}
                    <ChevronRight className="ml-0.5 h-3 w-3" />
                </Button>
            ) : (
                <span className="text-[10px] text-muted-foreground">{readyCount} ready</span>
            )}
        </div>
    );
}

function StepStrip({
    rows,
    activeStepFilter,
    onFilterStep,
    onAdvanceReady,
}: {
    rows: StepRow[];
    activeStepFilter: string | null;
    onFilterStep: (stepId: string | null) => void;
    onAdvanceReady: (stepId: string) => void;
}) {
    return (
        <div className="flex gap-1 overflow-x-auto rounded-md border p-1">
            {rows.map((row) => {
                const active = activeStepFilter === row.step.id;
                const stale = row.oldestHours !== null && row.oldestHours > 24;
                return (
                    <button
                        key={row.step.id}
                        onClick={() => onFilterStep(active ? null : row.step.id)}
                        className={cn(
                            "flex min-w-[140px] flex-1 flex-col gap-1 rounded px-2 py-1.5 text-left transition-colors",
                            active && "bg-accent ring-1 ring-primary",
                            !active && "hover:bg-accent/50",
                            row.parts.length === 0 && "opacity-55",
                        )}
                        title={
                            row.nextSteps.length
                                ? `Next: ${row.nextSteps.map((n) => `${n.order}. ${n.name}`).join(" or ")}`
                                : undefined
                        }
                    >
                        <div className="flex items-center justify-between gap-1">
                            <div className="flex min-w-0 items-center gap-1">
                                <span className="text-[10px] text-muted-foreground">{row.step.order}.</span>
                                <span className="truncate text-xs font-medium">{row.step.name}</span>
                                {row.step.node_type === "DECISION" && (
                                    <span
                                        className="text-[10px] text-muted-foreground"
                                        title="Decision step — routing branches from here"
                                    >
                                        ◆
                                    </span>
                                )}
                                {row.step.node_type === "REWORK" && (
                                    <span
                                        className="text-[10px] text-destructive"
                                        title="Rework step"
                                    >
                                        ↺
                                    </span>
                                )}
                            </div>
                            <span className="text-sm font-semibold tabular-nums">{row.parts.length}</span>
                        </div>
                        <StepDistributionBar parts={row.parts} />
                        <div className="flex items-center justify-between text-[10px]">
                            <span className={cn(stale ? "font-medium text-destructive" : "text-muted-foreground")}>
                                {row.oldestHours !== null ? formatAge(row.oldestHours) : "—"}
                            </span>
                            {row.readyCount > 0 && (
                                <StepStripReadyChip
                                    readyCount={row.readyCount}
                                    stepId={row.step.id}
                                    onAdvanceReady={onAdvanceReady}
                                />
                            )}
                        </div>
                    </button>
                );
            })}
        </div>
    );
}

function StepHistoryPanel({ part }: { part: MockPart }) {
    // Which traveler rows have their completions open. Keyed by step order,
    // which is unique within a traveler (one row per step).
    const [openSteps, setOpenSteps] = useState<Set<number>>(new Set());
    const toggleStep = (order: number) => {
        setOpenSteps((prev) => {
            const next = new Set(prev);
            if (next.has(order)) {
                next.delete(order);
            } else {
                next.add(order);
            }
            return next;
        });
    };

    return (
        <div className="space-y-2 rounded-md border bg-muted/30 p-3">
            <div className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
                <FileText className="h-3 w-3" />
                Traveler · {part.serial}
            </div>
            <Table>
                <TableHeader>
                    <TableRow className="hover:bg-transparent">
                        <TableHead className="h-8 text-xs">Step</TableHead>
                        <TableHead className="h-8 text-xs">Visit</TableHead>
                        <TableHead className="h-8 text-xs">Operator</TableHead>
                        <TableHead className="h-8 text-xs">Equipment</TableHead>
                        <TableHead className="h-8 text-xs">Started</TableHead>
                        <TableHead className="h-8 text-xs">Ended</TableHead>
                        <TableHead className="h-8 text-xs">QA</TableHead>
                        <TableHead className="h-8 w-8 text-xs sr-only">Completions</TableHead>
                    </TableRow>
                </TableHeader>
                <TableBody>
                    {part.traveler.map((v, i) => {
                    const execIds = v.step_execution_ids ?? [];
                    const completionCount = v.completion_count ?? 0;
                    const voidedCount = v.voided_completion_count ?? 0;
                    const isOpen = openSteps.has(v.step_order);
                    // A step the part never reached has no visit to number;
                    // "#1" there read as though it had been run once.
                    const hasRun = execIds.length > 0;
                    return (
                        <Fragment key={i}>
                        <TableRow className="hover:bg-transparent">
                            <TableCell className="py-1.5 text-xs">
                                {v.step_order}. {v.step_name}
                            </TableCell>
                            <TableCell className="py-1.5 text-xs">
                                {hasRun ? `#${v.visit_number}` : "—"}
                            </TableCell>
                            <TableCell className="py-1.5 text-xs">{v.operator ?? "—"}</TableCell>
                            <TableCell className="py-1.5 text-xs">{v.equipment ?? "—"}</TableCell>
                            <TableCell className="py-1.5 text-xs">
                                {formatTravelerTime(v.started_at)}
                            </TableCell>
                            <TableCell className="py-1.5 text-xs">
                                {formatTravelerTime(v.ended_at)}
                            </TableCell>
                            <TableCell className="py-1.5 text-xs">
                                {v.quality_status === "REPAIR" ? (
                                    <QualityResultBadge status="REPAIR" className="text-[10px]" />
                                ) : v.quality_status ? (
                                    <PartStatusBadge status={v.quality_status} size="sm" showIcon={false} />
                                ) : (
                                    <span className="text-muted-foreground">—</span>
                                )}
                            </TableCell>
                            <TableCell className="py-1.5 text-xs">
                                {/* Offered only where there is something to
                                    open. Keyed on the count, not on the step
                                    having run: an executed step with no
                                    substeps has nothing behind the expander,
                                    and a control that opens onto "nothing
                                    recorded" teaches people to stop clicking
                                    it. */}
                                {completionCount > 0 && (
                                    <div className="flex items-center gap-1">
                                        <Button
                                            size="sm"
                                            variant="ghost"
                                            className="h-6 px-1.5 text-[10px] text-muted-foreground"
                                            onClick={() => toggleStep(v.step_order)}
                                            aria-expanded={isOpen}
                                        >
                                            {isOpen ? (
                                                <ChevronDown className="h-3 w-3" />
                                            ) : (
                                                <ChevronRight className="h-3 w-3" />
                                            )}
                                            Checks ({completionCount})
                                        </Button>
                                        {/* Retracted work is the thing QA most
                                            needs to notice, so it shows on the
                                            collapsed row rather than only to
                                            someone who expands every step. */}
                                        {voidedCount > 0 && (
                                            <Badge
                                                variant="destructive"
                                                className="h-4 px-1 text-[10px]"
                                            >
                                                {voidedCount} voided
                                            </Badge>
                                        )}
                                    </div>
                                )}
                            </TableCell>
                        </TableRow>
                        {/* Always shown, not behind the expander: an override is
                            the competence evidence for this step (who worked it
                            unqualified, who let them, and why). */}
                        {(v.training_overrides ?? []).map((o) => (
                            <TableRow key={`ovr-${o.visit_number}`} className="hover:bg-transparent">
                                <TableCell colSpan={8} className="py-1 pl-6 text-[11px] text-warning">
                                    <ShieldAlert className="mr-1 inline h-3 w-3 align-[-2px]" />
                                    Training override{(v.training_overrides?.length ?? 0) > 1 ? ` (visit #${o.visit_number})` : ""}:{" "}
                                    {o.worker_name || "the operator"} worked this step unqualified
                                    {o.missing_training.length > 0 && ` (missing ${o.missing_training.join(", ")})`}
                                    , authorized by {o.authorized_by_name || "a supervisor"}
                                    {o.at ? ` on ${formatDateTime(o.at)}` : ""}
                                    {o.reason ? ` — “${o.reason}”` : ""}
                                    {o.flagged
                                        ? <span className="ml-2 font-medium">Flagged for QA review{o.flagged_by_name ? ` by ${o.flagged_by_name}` : ""}{o.flag_reason ? ` — “${o.flag_reason}”` : ""}</span>
                                        : o.execution_id
                                            ? <FlagOverrideButton executionId={o.execution_id} flagged={false} />
                                            : null}
                                </TableCell>
                            </TableRow>
                        ))}
                        {isOpen && (
                            <TableRow className="hover:bg-transparent">
                                <TableCell colSpan={8} className="bg-muted/40 p-0">
                                    <StepCompletionsList
                                        stepExecutionIds={execIds}
                                        batchCycles={v.batch_cycles ?? []}
                                        stepName={v.step_name}
                                        partId={part.id}
                                        partLabel={part.serial}
                                    />
                                </TableCell>
                            </TableRow>
                        )}
                        </Fragment>
                    );
                    })}
                </TableBody>
            </Table>
        </div>
    );
}

type Action =
    | { kind: "advance" }
    | { kind: "rewind"; reason: string }
    // A status changes by hand only through its own action, with a reason (user rulings
    // 2026-11-30): scrap, hold, release, a lead's correction.
    | { kind: "scrap"; reason: string; core?: Record<string, unknown> }
    | { kind: "hold"; reason: string }
    | { kind: "release"; reason: string }
    | { kind: "correct"; status: CorrectableStatus; reason: string }
    | { kind: "split"; reason: PartSplitReason; reworkTargetStepId?: string; notes?: string }
    | { kind: "rejoin" };

/** Group names that grant the privileged "Force advance" emergency action.
 *  Default operator flow is event-driven; this button only appears for
 *  Production Managers and QA Managers who need to intervene when normal
 *  advancement is stuck. */
/** Force advance: the server's gate on bulk_increment (force_advance_part — Shift Lead,
 *  Production Manager, QA Manager, Tenant Admin). It read group names that don't exist,
 *  so only staff ever saw the button (walk 2026-11-30). */
function useCanForceAdvance(): boolean {
    return usePermissionSet().has("force_advance_part");
}

function applyAction(part: MockPart, steps: MockStep[], action: Action): MockPart {
    const stepIdx = steps.findIndex((s) => s.id === part.step_id);
    if (action.kind === "advance") {
        const next = Math.min(steps.length - 1, stepIdx + 1);
        return {
            ...part,
            step_id: steps[next].id,
            status: next === steps.length - 1 ? "COMPLETED" : "IN_PROGRESS",
            updated_at: new Date().toISOString(),
        };
    }
    if (action.kind === "rewind") {
        const prev = Math.max(0, stepIdx - 1);
        return { ...part, step_id: steps[prev].id, status: "IN_PROGRESS", updated_at: new Date().toISOString() };
    }
    if (action.kind === "split") {
        // Local visual hint while the API call resolves. The real
        // split_from_cohort + split_reason fields land on refetch.
        const statusByReason: Record<PartSplitReason, MockPartStatus> = {
            quarantine: "QUARANTINED",
            scrap: "SCRAPPED",
            rework: "REWORK_NEEDED",
        };
        return {
            ...part,
            status: statusByReason[action.reason] ?? part.status,
            updated_at: new Date().toISOString(),
        };
    }
    return part;
}

export function WorkOrderControlPage() {
    const navigate = useNavigate();
    const params = useParams({ strict: false }) as { workOrderId?: string };
    const workOrderId = params.workOrderId ?? "";

    const { data: realWo, error: realWoError } = useRetrieveWorkOrder(workOrderId, {
        enabled: !!workOrderId,
    });
    const { data: realPartsData } = useRetrieveParts(
        { work_order: workOrderId, limit: 500 },
        undefined,
        { enabled: !!workOrderId },
    );
    // The part list caps at 500 (§3.10). A larger WO renders an incomplete
    // view — surface it so counts/actions aren't read as the whole lot.
    const partsTruncated =
        (realPartsData?.count ?? 0) > (realPartsData?.results?.length ?? 0);

    // 4c — live per-step part distribution for the flow-map overlay (accurate
    // via a grouped query, independent of the 500-part list cap above).
    const { data: stepMetricsData } = useWorkOrderStepMetrics(workOrderId, { enabled: !!workOrderId });
    const stepMetricsById = useMemo(() => {
        const m = new Map<string, StepLiveMetrics>();
        (stepMetricsData?.steps ?? []).forEach((s) => m.set(String(s.step_id), s));
        return m;
    }, [stepMetricsData]);
    const processId = realWo?.process ?? null;
    const { data: realProcess } = useRetrieveProcessWithSteps(
        { params: { id: processId ?? "" } },
        { enabled: !!processId },
    );

    const [wo, setWo] = useState<MockWorkOrder | null>(null);
    const [parts, setParts] = useState<MockPart[]>([]);

    useEffect(() => {
        if (realWo) {
            setWo((prev) => ({
                ...adaptWorkOrderDetail(realWo),
                steps: prev?.steps ?? adaptWorkOrderDetail(realWo).steps,
                edges: prev?.edges ?? adaptWorkOrderDetail(realWo).edges,
            }));
            const h = realWo.current_hold as {
                reason?: string;
                placed_at?: string;
                placed_by_name?: string | null;
                notes?: string | null;
                hours_open?: number;
                expected_clear_at?: string | null;
            } | null | undefined;
            setCurrentHold(
                h && h.reason && h.placed_at
                    ? {
                          reason: h.reason,
                          placed_at: h.placed_at,
                          placed_by_name: h.placed_by_name ?? null,
                          notes: h.notes ?? null,
                          hours_open: h.hours_open ?? 0,
                          expected_clear_at: h.expected_clear_at ?? null,
                      }
                    : null,
            );
        }
    }, [realWo]);
    useEffect(() => {
        if (realPartsData?.results) {
            setParts(realPartsData.results.map(adaptPart));
        }
    }, [realPartsData]);
    useEffect(() => {
        if (realProcess) {
            const { steps, edges } = adaptProcessSteps(realProcess);
            if (steps.length > 0) {
                setWo((prev) => (prev ? { ...prev, steps, edges } : prev));
            }
        }
    }, [realProcess]);
    const [selected, setSelected] = useState<Set<string>>(new Set());
    const [expanded, setExpanded] = useState<Set<string>>(new Set());
    // `?step=` (from the QA inbox) opens the page filtered to that step's parts.
    const initialStep = (useSearch({ strict: false }) as { step?: string }).step ?? null;
    const [stepFilter, setStepFilter] = useState<string | null>(initialStep);
    const [statusFilter, setStatusFilter] = useState<string>("all");
    const [search, setSearch] = useState("");

    const [partAction, setPartAction] = useState<"hold" | "release" | "correct" | null>(null);
    const [partActionReason, setPartActionReason] = useState("");
    // Empty on every opening: a remembered target re-offered "Cancelled", which is final.
    const [correctTarget, setCorrectTarget] = useState<CorrectableStatus | "">("");
    const [scrapDialogOpen, setScrapDialogOpen] = useState(false);
    const [scrapIds, setScrapIds] = useState<string[]>([]);
    const [reworkDialogOpen, setReworkDialogOpen] = useState(false);
    const [reworkDialogIds, setReworkDialogIds] = useState<string[]>([]);
    const [reworkTargetStep, setReworkTargetStep] = useState<string | null>(null);
    const [scrapReason, setScrapReason] = useState("");
    const [coreScrap, setCoreScrap] = useState<CoreScrapValue>(emptyCoreScrap);
    // Cores among the parts picked to scrap, and whether any must be destroyed.
    const scrapCores = useMemo(() => {
        const picked = new Set(scrapIds);
        const rows = (realPartsData?.results ?? []).filter((p) => picked.has(String(p.id)) && p.core_role);
        return { any: rows.length > 0, destroy: rows.some((p) => p.core_destroy_required) };
    }, [realPartsData, scrapIds]);

    const [holdDialogOpen, setHoldDialogOpen] = useState(false);
    const [holdReason, setHoldReason] = useState<HoldReason>("MATERIAL");
    const [holdNotes, setHoldNotes] = useState("");
    const [bulkErrorBanner, setBulkErrorBanner] = useState<string | null>(null);
    const [currentHold, setCurrentHold] = useState<{
        reason: string;
        placed_at: string;
        placed_by_name: string | null;
        notes: string | null;
        hours_open: number;
        expected_clear_at: string | null;
    } | null>(null);
    const [flowDrawerOpen, setFlowDrawerOpen] = useState(false);
    const [splitMode, setSplitMode] = useState<SplitMode | null>(null);
    const [reworkWhy, setReworkWhy] = useState("");
    const [splitQuantity, setSplitQuantity] = useState<number>(1);
    const [splitNewErpId, setSplitNewErpId] = useState<string>("");
    const [splitReworkProcessId, setSplitReworkProcessId] = useState<string>("");
    const [splitNotes, setSplitNotes] = useState<string>("");
    const [splitBanner, setSplitBanner] = useState<string | null>(null);

    function enterSplitMode(mode: SplitMode) {
        setSplitMode(mode);
        setSplitNewErpId(`${wo?.erp_id ?? workOrderId}-${mode === "REWORK" ? "R1" : "A"}`);
        setSplitQuantity(Math.min(1, parts.length - 1));
        setSplitReworkProcessId("");
        setSplitNotes("");
    }
    function exitSplitMode() {
        setSplitMode(null);
    }
    // The panel renders above the parts table, while "Split selection…" is in the bulk
    // bar at the bottom: with the table scrolled it opened out of sight (walk 2026-11-30).
    const splitPanelRef = useRef<HTMLDivElement>(null);
    useEffect(() => {
        if (splitMode) splitPanelRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    }, [splitMode]);

    // Parent WO — only fetched when this WO is a child (has parent_workorder_id).
    const parentWoId = wo?.parent_workorder_id ?? null;
    const { data: parentWoData } = useRetrieveWorkOrder(parentWoId ?? "", {
        enabled: !!parentWoId,
    });
    const parentErpId = parentWoData?.ERP_id ?? null;

    // childCount requires either a `parent_workorder` filter on the list
    // endpoint or a `child_count`/`child_ids` field on the detail serializer.
    // Chip is hidden until one ships.
    const childCount: number = 0;

    const splitMutation = useSplitWorkOrder();
    const undoSplitMutation = useUndoSplitWorkOrder();

    function handleSplit() {
        if (!splitMode) return;
        // Optimistic: remove the parts that are moving to the child WO so the
        // parent list updates immediately. Reverted in onError.
        const moveIds =
            splitMode === "QUANTITY"
                ? parts.slice(0, splitQuantity).map((p) => p.id)
                : Array.from(selected);
        const restoredParts = parts;
        setParts((prev) => prev.filter((p) => !moveIds.includes(p.id)));
        setSelected(new Set());
        const body = {
            id: workOrderId,
            reason: splitMode,
            new_erp_id: splitNewErpId,
            notes: splitNotes || undefined,
            ...(splitMode === "QUANTITY"
                ? { quantity: splitQuantity }
                : { part_ids: moveIds }),
            ...(splitMode === "REWORK" && splitReworkProcessId
                ? { target_process_id: splitReworkProcessId }
                : {}),
        };
        splitMutation.mutate(body, {
            onSuccess: (data) => {
                const res = data as { child_erp_id?: string; moved_on?: { part: string; to_step: string }[] };
                const childErpId = res.child_erp_id ?? splitNewErpId;
                // The parts left behind that were waiting only on what moved out have
                // moved on — say so, or "split it to let the rest move" reads as untrue.
                const movedOn = (res.moved_on ?? [])
                    .map((m) => `${m.part} moved on to ${m.to_step}`).join("; ");
                setSplitBanner(`Child WO ${childErpId} created · parts moved${movedOn ? `; ${movedOn}` : ""}`);
                queryClient.invalidateQueries({ predicate: (q) => q.queryKey[0] === "parts" });
                setSplitMode(null);
            },
            onError: (err: unknown) => {
                setParts(restoredParts);
                const msg = err instanceof Error ? err.message : String(err);
                setSplitBanner(`Split failed: ${msg}`);
            },
        });
    }

    function handleUndoSplit() {
        undoSplitMutation.mutate(
            { id: workOrderId },
            {
                onSuccess: () => {
                    if (parentWoId) {
                        void navigate({ to: `/workorder/${parentWoId}/control` });
                    }
                },
                onError: (err: unknown) => {
                    const msg = err instanceof Error ? err.message : String(err);
                    setSplitBanner(`Undo split failed: ${msg}`);
                },
            },
        );
    }

    function advanceReadyAtStep(stepId: string) {
        const ids = parts
            .filter(
                (p) =>
                    p.step_id === stepId &&
                    (p.status === "READY_FOR_NEXT_STEP" || p.status === "COMPLETED"),
            )
            .map((p) => p.id);
        if (ids.length > 0) applyToIds(ids, { kind: "advance" });
    }

    const priorityCfg = wo ? WO_PRIORITY_LABELS[wo.priority] : WO_PRIORITY_LABELS[3];
    const isOverdue = wo
        ? parseDateOnly(wo.expected_completion) < new Date() && wo.status !== "COMPLETED" && wo.status !== "CANCELLED"
        : false;

    const filtered = useMemo(() => {
        return parts.filter((p) => {
            if (stepFilter && p.step_id !== stepFilter) return false;
            if (statusFilter !== "all" && p.status !== statusFilter) return false;
            if (search && !p.serial.toLowerCase().includes(search.toLowerCase())) return false;
            return true;
        });
    }, [parts, stepFilter, statusFilter, search]);

    const allVisibleSelected = filtered.length > 0 && filtered.every((p) => selected.has(p.id));
    const someVisibleSelected = filtered.some((p) => selected.has(p.id));

    function toggleAllVisible() {
        setSelected((prev) => {
            const next = new Set(prev);
            if (allVisibleSelected) filtered.forEach((p) => next.delete(p.id));
            else filtered.forEach((p) => next.add(p.id));
            return next;
        });
    }
    function toggleOne(id: string) {
        setSelected((prev) => {
            const next = new Set(prev);
            if (next.has(id)) next.delete(id);
            else next.add(id);
            return next;
        });
    }
    function toggleExpanded(id: string) {
        setExpanded((prev) => {
            const next = new Set(prev);
            if (next.has(id)) next.delete(id);
            else next.add(id);
            return next;
        });
    }
    const queryClient = useQueryClient();
    const bulkIncrementMutation = useBulkIncrementParts();
    const bulkRollbackMutation = useBulkRollbackParts();
    // Parts waiting on a reason before they're rolled back (null = no prompt open).
    const [rewindIds, setRewindIds] = useState<string[] | null>(null);
    const statusActionMutation = usePartStatusAction();
    const splitPart = useSplitPartFromLot();
    const rejoinPart = useRejoinPartToLot();
    const canForceAdvance = useCanForceAdvance();
    // Rework-split targets: real, tenant-scoped remanufacturing processes
    // (replaces the old hardcoded MOCK_REWORK_PROCESSES). The backend requires a
    // valid target_process_id for a REWORK split, so the picker must be real.
    // Only processes for this order's part type: the server refuses another (split_work_order).
    const woPartType = (realWo?.process_info as { part_type?: string } | null | undefined)?.part_type;
    const { data: reworkProcessesData } = useRetrieveProcesses(
        { is_remanufactured: true, for_new_work: true, ...(woPartType ? { part_type: String(woPartType) } : {}) },
        undefined, { enabled: !!woPartType });
    const reworkProcesses = reworkProcessesData?.results ?? [];
    // In-process rework steps for the "send to rework" picker (2c).
    const reworkSteps = (wo?.steps ?? []).filter((s) => s.node_type === "REWORK");

    // These endpoints answer 200 with a per-id result list, so a wholly failed bulk
    // action still looks like success unless someone reads `results`. Advance did;
    // set-status and scrap did not, which is how a string-vs-UUID bug that made every
    // bulk write a no-op stayed invisible — the row showed the new status, the server
    // had written nothing. Dedupe identical reasons so a cohort blocked on the same
    // thing doesn't repeat itself.
    function reportBulkFailures(
        data: { results?: { ok?: boolean; error?: string; id?: string }[] },
        fallback: string,
    ) {
        const failures = (data.results ?? []).filter((r) => !r.ok);
        if (failures.length === 0) return;
        const reasons = new Set<string>();
        failures.forEach((f) => { if (f.error) reasons.add(f.error); });
        setBulkErrorBanner(reasons.size > 0
            ? `${plural(failures.length, "part")} ${fallback}: ${[...reasons].join("; ")}`
            : `${plural(failures.length, "part")} ${fallback}.`);
    }

    function applyToIds(ids: string[], action: Action) {
        // No optimistic change where the server may refuse: a rollback (it may wait on
        // approval) and the status actions (an open disposition, a core…). A refused row
        // kept its optimistic status, since the refetch returned identical data and the
        // rows were never reset (walk 2026-11-30). Those rows update from the refetch.
        const serverDecides = ["rewind", "scrap", "hold", "release", "correct", "split"].includes(action.kind);
        if (!serverDecides) {
            setParts((prev) => prev.map((p) => (ids.includes(p.id) ? applyAction(p, wo?.steps ?? [], action) : p)));
        }
        if (action.kind === "advance") {
            // Privileged emergency action; the engine is event-driven for the
            // default operator flow. Guarded at the UI by `canForceAdvance` and
            // by tenant permissions on the API.
            // Surfaces the engine's own blocker reasons (substep gate, FPI,
            // quarantine, …) so supervisors know what to resolve.
            bulkIncrementMutation.mutate(ids, {
                onSuccess: (data) => reportBulkFailures(data, "blocked"),
            });
        } else if (action.kind === "split") {
            // Lot-cohesion engine: pull part(s) off the cohort so they advance solo —
            // Send to rework and Split selection. (Quarantine is Raise NCR…, scrap is
            // Scrap…; the server refuses either as a split.)
            void Promise.all(
                ids.map((id) =>
                    splitPart.mutateAsync({
                        id,
                        reason: action.reason,
                        ...(action.reworkTargetStepId
                            ? { rework_target_step_id: action.reworkTargetStepId }
                            : {}),
                        ...(action.notes ? { notes: action.notes } : {}),
                    }),
                ),
            ).catch((err: unknown) => {
                // The server's reason (on hold, open disposition…), not a generic line.
                const why = apiErrorMessage(err);
                setBulkErrorBanner(why ? `Couldn't split: ${why}` : `One or more parts failed to split.`);
            });
        } else if (action.kind === "rejoin") {
            // Inverse of split: re-converge a reworked/cleared part with its
            // cohort. The API requires a sibling at the part's current step.
            void Promise.all(
                ids.map((id) => rejoinPart.mutateAsync({ id })),
            ).catch(() => {
                setBulkErrorBanner(`One or more parts couldn't rejoin their lot (no cohort siblings at their step yet).`);
            });
        } else if (action.kind === "rewind") {
            bulkRollbackMutation.mutate({ ids, reason: action.reason }, {
                onSuccess: (data) => {
                    // Say what actually happened: rolled back, sent for approval, or refused
                    // — a 200 alone used to read as success beside a failure banner.
                    const rows = (data.results ?? []) as { ok?: boolean; error?: string }[];
                    const done = rows.filter((r) => r.ok).length;
                    const pendingApproval = rows.filter((r) => !r.ok && /approval/i.test(r.error ?? "") && !/expired/i.test(r.error ?? "")).length;
                    if (done > 0) toast.success(`${plural(done, "part")} rolled back.`);
                    if (pendingApproval > 0) toast.info(`${plural(pendingApproval, "rollback")} sent for approval.`, {
                        description: "QA approves it under Bypass requests, and the part steps back then.",
                    });
                    const refused = rows.filter((r) => !r.ok && !(/approval/i.test(r.error ?? "") && !/expired/i.test(r.error ?? "")));
                    if (refused.length > 0) {
                        reportBulkFailures({ results: refused }, "could not be rolled back");
                        // Said where the user is looking — the banner alone sat above the
                        // fold while the dialog closed as if it had worked (walk 2026-10-26).
                        const why = [...new Set(refused.map((r) => r.error).filter(Boolean))].join("; ");
                        toast.error(`${plural(refused.length, "part")} not rolled back${why ? `: ${why}` : ""}`, {
                            description: /undo window/i.test(why)
                                ? "Past the step's undo window it can't be stepped back here. Ask a lead how to put it right."
                                : undefined,
                        });
                    }
                },
            });
        } else if (action.kind === "scrap") {
            statusActionMutation.mutate({ action: "scrap", ids, reason: action.reason, core: action.core }, {
                onSuccess: (data) => reportBulkFailures(data, "could not be scrapped"),
            });
        } else if (action.kind === "hold") {
            statusActionMutation.mutate({ action: "hold", ids, reason: action.reason }, {
                onSuccess: (data) => reportBulkFailures(data, "could not be put on hold"),
            });
        } else if (action.kind === "release") {
            statusActionMutation.mutate({ action: "release", ids, reason: action.reason }, {
                onSuccess: (data) => reportBulkFailures(data, "could not be released"),
            });
        } else if (action.kind === "correct") {
            statusActionMutation.mutate({ action: "correct_status", ids, status: action.status, reason: action.reason }, {
                onSuccess: (data) => reportBulkFailures(data, "could not be corrected"),
            });
        }
    }
    function applyToSelected(action: Action) {
        applyToIds(Array.from(selected), action);
    }

    const placeOnHoldMutation = usePlaceOnHoldWorkOrder();
    const clearHoldMutation = useClearHoldWorkOrder();

    function placeOnHold() {
        placeOnHoldMutation.mutate(
            { id: workOrderId, reason: holdReason, notes: holdNotes || undefined },
            {
                onSuccess: () => {
                    setHoldDialogOpen(false);
                    setHoldNotes("");
                },
            },
        );
    }
    const [clearHoldOpen, setClearHoldOpen] = useState(false);
    // Without clear_workorder_hold, a supervisor who holds it signs in on this screen
    // (user ruling 2026-11-16).
    const mayClearHold = usePermissionSet().has("clear_workorder_hold");
    const perms = usePermissionSet();
    const mayRaiseNcr = perms.has("add_ncr");
    // Scrapping from the toolbar is a lead's or QA's call — the same people who write an
    // NCR's header (change_ncr). An operator stops a part (Quarantine) or raises an NCR
    // (user ruling 2026-11-18, R4).
    const mayScrap = perms.has("change_ncr");
    const mayHoldPart = perms.has("change_parts");
    const mayCorrectStatus = perms.has("correct_part_status");
    function clearHold(notes: string, supervisor?: HoldSupervisor) {
        clearHoldMutation.mutate({ id: workOrderId, notes, supervisor }, {
            onSuccess: () => setClearHoldOpen(false),
            onError: (e) => {
                const detail = (apiErrorBody(e) as { detail?: unknown } | undefined)?.detail;
                toast.error("Couldn't clear the hold", {
                    description: typeof detail === "string" ? detail : undefined,
                });
            },
        });
    }

    const stepById = useMemo(() => {
        const m = new Map<string, MockStep>();
        wo?.steps.forEach((s) => m.set(s.id, s));
        return m;
    }, [wo?.steps]);

    // Finished its route, by the same set as the WO detail's progress.
    const completedCount = parts.filter((p) => DONE_STATUSES.has(p.status ?? "")).length;
    const progressPct = parts.length > 0 ? Math.round((completedCount / parts.length) * 100) : 0;

    // Which of the pending-work panels currently have content — each reports up
    // via onActivity so the shared "Needs attention" heading (and its count)
    // shows only when at least one is active, instead of leaving three stacked
    // cards / an empty heading. Panels stay the source of truth for their own
    // emptiness; they always mount so they can report.
    const [attention, setAttention] = useState({ sampling: false, fpi: false });

    const { data: exceptionsData, resolveException: resolveExceptionMutation } = useExceptions();
    const [resolvedExceptionIds, setResolvedExceptionIds] = useState<Set<string>>(new Set());
    const [reportOpen, setReportOpen] = useState(false);

    const woExceptions: ExceptionItem[] = useMemo(() => {
        return exceptionsData.filter((e) => {
            if (resolvedExceptionIds.has(e.id)) return false;
            if (e.closed_at) return false;
            return wo ? e.work_order_ids.includes(wo.id) : false;
        });
    }, [exceptionsData, resolvedExceptionIds, wo]);

    // Open exceptions (quarantine / downtime / CAPA) are the most urgent thing on
    // a WO, so they belong in the same "Needs attention" gate as the pending-work
    // panels — otherwise a WO with an open Major quarantine would present as clear
    // while a red HIGH exception sits below the fold. Counted as one area, like
    // each panel, and rendered first (an open disposition outranks a buy-off).
    // Outside processing is deliberately NOT here — it's a shipping/materials job,
    // demoted to its own section below the parts table.
    const hasOpenExceptions = woExceptions.length > 0;
    const attentionCount =
        Number(attention.sampling) + Number(attention.fpi) + Number(hasOpenExceptions);

    function resolveException(id: string) {
        const e = exceptionsData.find((x) => x.id === id);
        setResolvedExceptionIds((prev) => {
            const next = new Set(prev);
            next.add(id);
            return next;
        });
        if (e) resolveExceptionMutation(e.id, e.kind);
    }

    if (realWoError && !realWo) {
        return (
            <div className="space-y-4 p-6">
                <Button variant="ghost" onClick={() => navigate({ to: "/workorders" })}>
                    <ArrowLeft className="mr-2 h-4 w-4" />
                    Back
                </Button>
                <Alert variant="destructive">
                    <AlertTitle>Work order not found</AlertTitle>
                    <AlertDescription>
                        No work order with id <span className="font-mono">{workOrderId}</span> exists.
                    </AlertDescription>
                </Alert>
            </div>
        );
    }

    if (!wo) {
        return (
            <div className="space-y-4 p-6">
                <Card>
                    <CardContent className="space-y-3 p-4">
                        <Skeleton className="h-8 w-48" />
                        <Skeleton className="h-4 w-72" />
                        <Skeleton className="h-4 w-56" />
                    </CardContent>
                </Card>
            </div>
        );
    }

    // The WO exceptions surface (downtime / quarantine / CAPA), rendered once and
    // placed adaptively: hoisted into "Needs attention" when something is open,
    // and demoted to a slim "None open · Report…" footer when the WO is clear
    // (so the clear state stays decluttered).
    const exceptionsCard = (
        <Card className="py-0">
            <CardContent className="space-y-2 p-3">
                <div className="flex items-center gap-2 text-sm">
                    <CircleAlert
                        className={cn("h-4 w-4", woExceptions.length > 0 ? "text-destructive" : "text-muted-foreground")}
                    />
                    <span className="font-medium">Exceptions on this WO</span>
                    {woExceptions.length > 0 ? (
                        <Badge variant="destructive" className="text-[10px]">
                            {woExceptions.length} open
                        </Badge>
                    ) : (
                        <Badge variant="outline" className="text-[10px]">
                            None open
                        </Badge>
                    )}
                    <span className="ml-auto text-[11px] text-muted-foreground">
                        Machine downtime, quarantined parts and CAPAs
                    </span>
                    <Button aria-haspopup="dialog" size="sm" variant="outline" className="h-7 text-xs" onClick={() => setReportOpen(true)}>
                        <CircleAlert className="mr-1 h-3 w-3" />
                        Report…
                    </Button>
                </div>
                {woExceptions.length > 0 && (
                    <div className="divide-y rounded-md border">
                        {woExceptions.map((e) => {
                            const KindIcon =
                                e.kind === "DOWNTIME" ? Wrench : e.kind === "QUARANTINE" ? ShieldAlert : CircleAlert;
                            return (
                                <div key={e.id} className="flex items-center gap-3 p-2 text-sm">
                                    <KindIcon className="h-4 w-4 text-muted-foreground" />
                                    <div className="min-w-0 flex-1">
                                        <div className="flex items-center gap-2">
                                            <Badge variant="outline" className="text-[10px]">
                                                {e.kind === "CAPA" ? "CAPA" : enumLabel(e.kind)}
                                            </Badge>
                                            <PartStatusBadge status={e.severity} showIcon={false} size="sm" />
                                            <span className="truncate font-medium">{e.title}</span>
                                        </div>
                                        <div className="truncate text-xs text-muted-foreground">{e.description}</div>
                                    </div>
                                    <span className="whitespace-nowrap text-[11px] text-muted-foreground">
                                        {hoursSince(e.opened_at)}h · {e.reported_by}
                                        {e.resolved_by ? ` · resolved by ${e.resolved_by}` : ""}
                                    </span>
                                    {e.kind === "DOWNTIME" && (
                                        <Button
                                            size="sm"
                                            variant="outline"
                                            className="h-7 text-xs"
                                            onClick={() => resolveException(e.id)}
                                        >
                                            <Wrench className="mr-1 h-3 w-3" />
                                            Resolve
                                        </Button>
                                    )}
                                    {e.kind === "QUARANTINE" && (
                                        <Button
                                            size="sm"
                                            variant="outline"
                                            className="h-7 text-xs"
                                            onClick={() => navigate({ to: `/production/dispositions/${e.id}/edit` })}
                                        >
                                            Open disposition
                                        </Button>
                                    )}
                                    {e.kind === "CAPA" && (
                                        <Button
                                            size="sm"
                                            variant="outline"
                                            className="h-7 text-xs"
                                            onClick={() => navigate({ to: `/quality/capas/${e.id}` })}
                                        >
                                            Open CAPA
                                        </Button>
                                    )}
                                </div>
                            );
                        })}
                    </div>
                )}
            </CardContent>
        </Card>
    );

    return (
        <div className="space-y-4 p-6 pb-24">
            {/* Header mirrors WorkOrderDetailPage layout */}
            <div className="flex flex-col justify-between gap-4 sm:flex-row sm:items-center">
                <div className="flex items-center gap-4">
                    <Button variant="ghost" onClick={() => navigate({ to: "/workorders" })}>
                        <ArrowLeft className="mr-2 h-4 w-4" />
                        Back
                    </Button>
                    <div className="flex flex-wrap items-center gap-3">
                        <h1 className="text-2xl font-semibold">{wo.erp_id}</h1>
                        <WoStatusBadge status={wo.status} />
                        <Badge className={cn("text-xs", priorityCfg.className)}>{priorityCfg.label}</Badge>
                        {isOverdue && (
                            <Badge variant="destructive" className="flex items-center gap-1 text-xs">
                                <AlertTriangle className="h-3 w-3" />
                                Overdue
                            </Badge>
                        )}
                        {parentWoId && (
                            <Badge
                                variant="outline"
                                className="flex cursor-pointer items-center gap-1 text-xs"
                                onClick={() => navigate({ to: `/workorder/${parentWoId}/control` })}
                                title={`Split from ${parentErpId ?? parentWoId}`}
                            >
                                <GitBranch className="h-3 w-3" />
                                Split from {parentErpId ?? parentWoId}
                            </Badge>
                        )}
                        {childCount > 0 && (
                            <Badge variant="secondary" className="flex items-center gap-1 text-xs">
                                <Split className="h-3 w-3" />
                                {childCount} split{childCount === 1 ? "" : "s"}
                            </Badge>
                        )}
                    </div>
                </div>
                <div className="flex items-center gap-2">
                    <WorkOrderDocuments workOrderId={workOrderId} />
                    <Button
                        variant={splitMode ? "default" : "outline"}
                        onClick={() => (splitMode ? exitSplitMode() : enterSplitMode("QUANTITY"))}
                    >
                        <Split className="mr-1 h-4 w-4" />
                        {splitMode ? "Exit split mode" : "Split…"}
                    </Button>
                    {parentWoId && (
                        <UndoSplitButton
                            onUndo={handleUndoSplit}
                            isPending={undoSplitMutation.isPending}
                        />
                    )}
                    {currentHold != null ? (
                        <>
                            <Button aria-haspopup="dialog" variant="outline" onClick={() => setClearHoldOpen(true)}>
                                Clear hold
                            </Button>
                            <ClearHoldDialog open={clearHoldOpen} onOpenChange={setClearHoldOpen}
                                             hold={currentHold} pending={clearHoldMutation.isPending}
                                             onConfirm={clearHold} needsSupervisor={!mayClearHold} />
                        </>
                    ) : (
                        <Button aria-haspopup="dialog" variant="outline" onClick={() => setHoldDialogOpen(true)}>
                            <PauseCircle className="mr-1 h-4 w-4" />
                            Place on hold…
                        </Button>
                    )}
                </div>
            </div>

            {/* WO identity/context under the title. Empty fields (a bare "—") and
                exact-duplicate bits are dropped so the line reads clean. */}
            <p className="text-sm text-muted-foreground">
                {[wo.process_name, wo.customer, wo.part_type]
                    .map((s) => (s ?? "").trim())
                    .filter((s, i, a) => Boolean(s) && s !== "—" && s !== "-" && a.indexOf(s) === i)
                    .join(" · ")}
                {wo.expected_completion ? ` · Due ${formatDate(wo.expected_completion)}` : ""}
            </p>

            {partsTruncated && (
                <div className="flex items-center gap-2 rounded-md border border-destructive bg-destructive/10 px-3 py-2 text-sm text-destructive">
                    <AlertTriangle className="h-4 w-4 shrink-0" />
                    <span className="flex-1">
                        Showing {realPartsData?.results?.length ?? 0} of{" "}
                        {realPartsData?.count ?? 0} parts — this view is incomplete.
                        Counts and bulk actions below cover only the loaded parts.
                    </span>
                </div>
            )}

            {splitBanner && (
                <div className="flex items-center gap-2 rounded-md border bg-accent/40 px-3 py-2 text-sm">
                    <Split className="h-4 w-4 text-muted-foreground" />
                    <span className="flex-1">{splitBanner}</span>
                    <Button size="sm" variant="ghost" onClick={() => setSplitBanner(null)}>
                        <X className="h-4 w-4" />
                    </Button>
                </div>
            )}

            {/* A rollback undoes a recorded completion, so it says why — and a step set
                to need approval sends the request with this reason. */}
            <ReasonPromptDialog
                open={rewindIds !== null}
                onOpenChange={(o) => { if (!o) setRewindIds(null); }}
                title={`Roll back ${plural(rewindIds?.length ?? 0, "part")} to the previous step?`}
                description="The completed step is reopened. If the step needs approval for a rollback, this sends the request instead."
                placeholder="What went wrong — e.g. advanced the wrong unit (at least 10 characters)"
                confirmLabel="Roll back"
                pending={bulkRollbackMutation.isPending}
                onSubmit={(reason) => {
                    if (reason.trim().length < 10) {
                        toast.error("Give a reason of at least 10 characters.");
                        return;
                    }
                    const ids = rewindIds ?? [];
                    setRewindIds(null);
                    applyToIds(ids, { kind: "rewind", reason: reason.trim() });
                }}
            />

            {bulkErrorBanner && (
                <div className="flex items-center gap-2 rounded-md border border-destructive bg-destructive/10 px-3 py-2 text-sm text-destructive">
                    <AlertTriangle className="h-4 w-4 shrink-0" />
                    <span className="flex-1">{bulkErrorBanner}</span>
                    <Button size="sm" variant="ghost" onClick={() => setBulkErrorBanner(null)}>
                        <X className="h-4 w-4" />
                    </Button>
                </div>
            )}

            {/* One "Needs attention" group over the pending-work panels —
                sampling reconciliation, first-piece buy-offs, outside processing.
                Each panel self-hides when empty and reports its state via
                onActivity; the heading (with a count) shows only when at least
                one has something, so a clear WO shows nothing here at all
                instead of three stacked cards. The panels always mount so they
                can fetch + report. */}
            {workOrderId && (
                <div className="space-y-3">
                    {attentionCount > 0 && (
                        <div className="flex items-center gap-2 pt-1">
                            <AlertTriangle className="h-4 w-4 text-warning" />
                            <span className="text-sm font-semibold">Needs attention</span>
                            <Badge variant="warning">
                                {attentionCount}
                            </Badge>
                        </div>
                    )}
                    {hasOpenExceptions && exceptionsCard}
                    <PendingDecisionsPanel
                        workOrderId={workOrderId}
                        onActivity={(a) => setAttention((s) => ({ ...s, sampling: a }))}
                    />
                    <PendingFpiPanel
                        workOrderId={workOrderId}
                        onActivity={(a) => setAttention((s) => ({ ...s, fpi: a }))}
                    />
                </div>
            )}

            {/* Compact KPI strip — replaces four oversized stat cards. Progress plus
                colour-coded exception counts (shared status colours, so the chips
                match the part-status badges in the table). Kept above the step
                strip and parts table as a one-line status read. */}
            {(() => {
                const quarantinedCount = parts.filter((p) => p.status === "QUARANTINED").length;
                const reworkCount = parts.filter(
                    (p) => p.status === "REWORK_NEEDED" || p.status === "REWORK_IN_PROGRESS",
                ).length;
                const scrapCount = parts.filter((p) => p.status === "SCRAPPED").length;
                const dispositionsSearch = { work_order: wo.id } as const;
                return (
                    <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 rounded-lg border bg-card px-4 py-2.5 text-sm">
                        <span className="text-muted-foreground">
                            Progress{" "}
                            <span className="font-semibold text-foreground tabular-nums">{progressPct}%</span>
                            <span className="ml-1 text-xs">
                                ({completedCount}/{parts.length} complete)
                            </span>
                        </span>
                        <span className="h-4 w-px bg-border" aria-hidden />
                        <KpiChip
                            count={quarantinedCount}
                            status="QUARANTINED"
                            label="quarantined"
                            to="/production/dispositions"
                            search={dispositionsSearch}
                        />
                        <KpiChip
                            count={reworkCount}
                            status="REWORK_NEEDED"
                            label="rework"
                            to="/production/dispositions"
                            search={dispositionsSearch}
                        />
                        <KpiChip
                            count={scrapCount}
                            status="SCRAPPED"
                            label="scrap"
                            to="/production/dispositions"
                            search={dispositionsSearch}
                        />
                    </div>
                );
            })()}

            {/* The working surface — parts and their per-step controls. Lifted
                above the hold / summary / exceptions cards so a lead reaches the
                actual work without scrolling past status context. */}
            <StepStatusList
                steps={wo.steps}
                edges={wo.edges}
                parts={parts}
                activeStepFilter={stepFilter}
                onFilterStep={setStepFilter}
                onAdvanceReady={advanceReadyAtStep}
                onShowFlow={() => setFlowDrawerOpen(true)}
            />

            {currentHold && <WorkOrderHoldBanner hold={currentHold} />}

            {splitMode && (
                <Card className="border-primary" ref={splitPanelRef}>
                    <CardContent className="space-y-3 p-4">
                        <div className="flex items-center gap-2">
                            <Split className="h-4 w-4 text-primary" />
                            <span className="text-sm font-medium">Split mode</span>
                            <span className="text-xs text-muted-foreground">
                                {splitMode === "QUANTITY"
                                    ? "Move N parts to a new WO"
                                    : splitMode === "OPERATION"
                                      ? "Pick parts in the table below; selection updates here"
                                      : "Pick parts in the table below; choose a rework process"}
                            </span>
                            <div className="ml-auto flex gap-1 rounded-md border p-0.5">
                                {(["QUANTITY", "OPERATION", "REWORK"] as const).map((m) => (
                                    <button
                                        key={m}
                                        onClick={() => setSplitMode(m)}
                                        className={cn(
                                            "rounded px-2 py-0.5 text-xs transition-colors",
                                            splitMode === m
                                                ? "bg-primary text-primary-foreground"
                                                : "hover:bg-accent",
                                        )}
                                    >
                                        {m === "QUANTITY" ? "Quantity" : m === "OPERATION" ? "Selected parts" : "Rework"}
                                    </button>
                                ))}
                            </div>
                        </div>

                        <div className="grid gap-3 sm:grid-cols-2">
                            {splitMode === "QUANTITY" ? (
                                <div className="space-y-1">
                                    <label className="text-xs text-muted-foreground">Quantity in new WO</label>
                                    <Input
                                        type="number"
                                        min={1}
                                        max={Math.max(1, parts.length - 1)}
                                        value={splitQuantity}
                                        onChange={(e) => setSplitQuantity(Number(e.target.value))}
                                    />
                                    <p className="text-xs text-muted-foreground">
                                        Parent keeps {Math.max(0, parts.length - splitQuantity)} of {parts.length}.
                                    </p>
                                </div>
                            ) : (
                                <div className="space-y-1">
                                    <label className="text-xs text-muted-foreground">Selected parts</label>
                                    <div className="flex h-9 items-center rounded-md border bg-muted/30 px-3 text-sm">
                                        <span className="tabular-nums font-semibold">{selected.size}</span>
                                        <span className="ml-1 text-muted-foreground">
                                            of {parts.length} selected
                                        </span>
                                        {selected.size === 0 && (
                                            <span className="ml-auto text-xs text-destructive">
                                                select in parts table ↓
                                            </span>
                                        )}
                                    </div>
                                </div>
                            )}

                            {splitMode === "REWORK" && (
                                <div className="space-y-1">
                                    <label className="text-xs text-muted-foreground">Rework process</label>
                                    <Select value={splitReworkProcessId} onValueChange={setSplitReworkProcessId}>
                                        <SelectTrigger>
                                            <SelectValue placeholder="Select rework process…" />
                                        </SelectTrigger>
                                        <SelectContent>
                                            {reworkProcesses.map((p) => (
                                                <SelectItem key={p.id} value={p.id}>
                                                    {p.name}
                                                </SelectItem>
                                            ))}
                                        </SelectContent>
                                    </Select>
                                    {reworkProcesses.length === 0 && (
                                        <p className="text-xs text-destructive">
                                            No remanufacturing processes exist to rework into — create one first.
                                        </p>
                                    )}
                                </div>
                            )}

                            <div className="space-y-1">
                                <label className="text-xs text-muted-foreground">New ERP id</label>
                                <Input
                                    value={splitNewErpId}
                                    onChange={(e) => setSplitNewErpId(e.target.value)}
                                    className="font-mono"
                                />
                            </div>

                            <div className="space-y-1 sm:col-span-2">
                                <label className="text-xs text-muted-foreground">
                                    {wo.status === "ON_HOLD" ? "Reason (required — this order is on hold)" : "Notes"}
                                </label>
                                <Textarea
                                    value={splitNotes}
                                    onChange={(e) => setSplitNotes(e.target.value)}
                                    placeholder={
                                        wo.status === "ON_HOLD"
                                            ? "e.g. split off 40 verified good, per CAPA-0123"
                                            : "Why is this being split?"
                                    }
                                    className="min-h-[60px]"
                                />
                                {wo.status === "ON_HOLD" && (
                                    <p className="text-xs text-muted-foreground">
                                        The new work order starts workable; this one stays on hold with the
                                        rest. Only someone who can clear the hold can split it.
                                    </p>
                                )}
                            </div>
                        </div>

                        <div className="flex items-center justify-end gap-2 border-t pt-3">
                            <Button variant="ghost" onClick={exitSplitMode}>
                                Cancel
                            </Button>
                            <Button
                                onClick={handleSplit}
                                disabled={
                                    splitMutation.isPending ||
                                    !splitNewErpId.trim() ||
                                    (splitMode === "QUANTITY"
                                        ? splitQuantity < 1 || splitQuantity >= parts.length
                                        : selected.size === 0) ||
                                    (splitMode === "REWORK" && !splitReworkProcessId) ||
                                    (wo.status === "ON_HOLD" && !splitNotes.trim())
                                }
                            >
                                {splitMutation.isPending ? "Creating…" : "Create child WO"}
                            </Button>
                        </div>
                    </CardContent>
                </Card>
            )}

            <Sheet open={flowDrawerOpen} onOpenChange={setFlowDrawerOpen}>
                <SheetContent side="right" className="w-[min(900px,90vw)] sm:max-w-none">
                    <SheetHeader>
                        <SheetTitle>Process flow · {wo.process_name}</SheetTitle>
                        <SheetDescription>
                            Full DAG with decision, rework, and escalation edges. Read-only view.
                        </SheetDescription>
                    </SheetHeader>
                    <div className="mt-4 h-[calc(100vh-140px)] overflow-hidden rounded-md border">
                        <ReactFlowProvider>
                            <FlowCanvas
                                steps={wo.steps.map<FlowStepData>((s) => ({
                                    id: s.id,
                                    name: s.name,
                                    order: s.order,
                                    // eslint-disable-next-line local/no-double-cast-via-unknown -- MockStepType is a superset of StepTypeEnum (adds ESCALATION); narrow at the FlowCanvas boundary
                                    step_type: s.node_type as unknown as FlowStepData["step_type"],
                                    requires_qa_signoff: s.requires_qa,
                                    is_decision_point: s.node_type === "DECISION",
                                    // 4c — live part distribution overlay per node.
                                    // String() to match the map key — step ids arrive as numeric PKs at runtime.
                                    liveMetrics: stepMetricsById.get(String(s.id)),
                                }))}
                                stepEdges={wo.edges.map((e) => ({
                                    from_step: e.from_step,
                                    to_step: e.to_step,
                                    edge_type: e.edge_type,
                                }))}
                                editable={false}
                            />
                        </ReactFlowProvider>
                    </div>
                </SheetContent>
            </Sheet>

            <Card>
                <CardContent className="space-y-3 p-4">
                    <div className="flex flex-wrap items-center gap-2">
                        <div className="relative">
                            <Search className="absolute left-2 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                            <Input
                                placeholder="Search serial…"
                                value={search}
                                onChange={(e) => setSearch(e.target.value)}
                                className="w-60 pl-8"
                            />
                        </div>
                        <Select value={statusFilter} onValueChange={setStatusFilter}>
                            <SelectTrigger className="w-48">
                                <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                                <SelectItem value="all">All statuses</SelectItem>
                                {STATUS_OPTIONS.map((s) => (
                                    <SelectItem key={s} value={s}>
                                        {prettyStatus(s)}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                        <div className="ml-auto text-sm text-muted-foreground">
                            Showing {filtered.length} of {parts.length}
                        </div>
                    </div>

                    {/* Docked over the table it acts on, and sticky as the list scrolls; a
                        floating bar at the page bottom covered the last rows. Always there,
                        its actions disabled until a part is ticked: inserting it on the
                        first tick pushed the table down and the ticked row off-screen. */}
                    <div className={cn(
                        "sticky top-0 z-20 flex flex-wrap items-center gap-2 rounded-md border bg-background p-2",
                        selected.size > 0 && "border-primary/40 shadow-sm",
                    )}>
                        <div className="mr-2 whitespace-nowrap border-r pr-2 text-sm font-medium">
                            {selected.size > 0
                                ? `${selected.size} selected`
                                : <span className="font-normal text-muted-foreground">Select parts to act on</span>}
                        </div>
                        {/* A disabled fieldset disables every button inside; `contents`
                            keeps them in the bar's own flex row. */}
                        <fieldset disabled={selected.size === 0} className="contents">
                            <Button size="sm" variant="outline" onClick={() => setRewindIds(Array.from(selected))}>
                                <ChevronLeft className="mr-1 h-4 w-4" />
                                Previous step
                            </Button>
                            {mayHoldPart && (
                                <Button size="sm" variant="outline" onClick={() => setPartAction("hold")}>
                                    <PauseCircle className="mr-1 h-4 w-4" />
                                    Hold…
                                </Button>
                            )}
                            {mayClearHold && (
                                <Button size="sm" variant="outline" onClick={() => setPartAction("release")}>
                                    Release…
                                </Button>
                            )}
                            <Button
                                size="sm"
                                variant="outline"
                                onClick={() => {
                                    setReworkDialogIds(Array.from(selected));
                                    setReworkTargetStep(null);
                                    setReworkDialogOpen(true);
                                }}
                            >
                                <Undo2 className="mr-1 h-4 w-4" />
                                Rework
                            </Button>
                            {/* One nonconformance over the chosen parts: each held, with its
                                own decision under the NCR. */}
                            {mayRaiseNcr && (
                                <Button
                                    size="sm"
                                    variant="outline"
                                    onClick={() => navigate({
                                        to: "/quality/ncrs/new",
                                        // Cancel comes back here.
                                        search: { parts: Array.from(selected).join(","), from: `/workorder/${workOrderId}/control` },
                                    })}
                                >
                                    <FileWarning className="mr-1 h-4 w-4" />
                                    Raise NCR…
                                </Button>
                            )}
                            {mayScrap && (
                                <Button size="sm" variant="destructive" onClick={() => {
                                    setScrapIds(Array.from(selected));
                                    setScrapReason("");
                                    setScrapDialogOpen(true);
                                }}>
                                    <XCircle className="mr-1 h-4 w-4" />
                                    Scrap…
                                </Button>
                            )}
                            {/* The rarer actions, so the bar holds one line at 1440. */}
                            <DropdownMenu>
                                <DropdownMenuTrigger asChild>
                                    <Button size="sm" variant="outline">
                                        <MoreHorizontal className="mr-1 h-4 w-4" />
                                        More
                                    </Button>
                                </DropdownMenuTrigger>
                                <DropdownMenuContent align="start">
                                    <DropdownMenuItem onSelect={() => enterSplitMode("OPERATION")}>
                                        <Split className="h-4 w-4" />
                                        Split selection…
                                    </DropdownMenuItem>
                                    {mayCorrectStatus && (
                                        <DropdownMenuItem onSelect={() => { setCorrectTarget(""); setPartAction("correct"); }}>
                                            Correct status…
                                        </DropdownMenuItem>
                                    )}
                                    {canForceAdvance && (
                                        <>
                                            <DropdownMenuSeparator />
                                            {/* A warning, not destructive: Scrap is the bar's one red action. */}
                                            <DropdownMenuItem className="text-warning focus:text-warning"
                                                onSelect={() => applyToSelected({ kind: "advance" })}
                                                title="Force advance — emergency only. Default flow advances on captured work.">
                                                <ChevronRight className="h-4 w-4" />
                                                Force advance
                                            </DropdownMenuItem>
                                        </>
                                    )}
                                </DropdownMenuContent>
                            </DropdownMenu>
                            <Button size="icon" variant="ghost" className="ml-auto" aria-label="Clear selection" onClick={() => setSelected(new Set())}>
                                <X className="h-4 w-4" />
                            </Button>
                        </fieldset>
                    </div>

                    <Table>
                        <TableHeader>
                            <TableRow>
                                <TableHead className="w-10">
                                    <Checkbox
                                        checked={allVisibleSelected ? true : someVisibleSelected ? "indeterminate" : false}
                                        onCheckedChange={toggleAllVisible}
                                    />
                                </TableHead>
                                <TableHead className="w-8" />
                                <TableHead>Serial</TableHead>
                                <TableHead>Current step</TableHead>
                                <TableHead>Status</TableHead>
                                <TableHead>Operator</TableHead>
                                <TableHead>Flags</TableHead>
                                <TableHead className="text-right">Step control</TableHead>
                                <TableHead className="w-10" />
                            </TableRow>
                        </TableHeader>
                        <TableBody>
                            {filtered.map((p) => {
                                const step = stepById.get(p.step_id);
                                const stepIdx = wo.steps.findIndex((s) => s.id === p.step_id);
                                const isFirst = stepIdx === 0;
                                const isLast = stepIdx === wo.steps.length - 1;
                                const isExpanded = expanded.has(p.id);
                                return (
                                    <Fragment key={p.id}>
                                        {/* A quarantined part's row is tinted, not only badged (walk 2026-12-02);
                                            selection still shows over it. */}
                                        <TableRow className={cn(
                                            p.status === "QUARANTINED" && "bg-warning/10",
                                            selected.has(p.id) && "bg-accent/50")}>
                                            <TableCell>
                                                <Checkbox
                                                    checked={selected.has(p.id)}
                                                    onCheckedChange={() => toggleOne(p.id)}
                                                />
                                            </TableCell>
                                            <TableCell>
                                                <Button
                                                    size="icon"
                                                    variant="ghost"
                                                    className="h-7 w-7"
                                                    aria-label={`${isExpanded ? "Hide" : "Show"} history for ${p.serial}`}
                                                    aria-expanded={isExpanded}
                                                    onClick={() => toggleExpanded(p.id)}
                                                >
                                                    {isExpanded ? (
                                                        <ChevronDown className="h-4 w-4" />
                                                    ) : (
                                                        <ChevronRight className="h-4 w-4" />
                                                    )}
                                                </Button>
                                            </TableCell>
                                            <TableCell className="font-mono text-sm">
                                                <span className="inline-flex items-center gap-1.5">
                                                    {/* The unit's own page: its history, its returns (walk 2026-11-30). */}
                                                    <Link to="/details/$model/$id" params={{ model: "Parts", id: String(p.id) }}
                                                          className="link">
                                                        {p.serial}
                                                    </Link>
                                                    {p.split_from_lot && (
                                                        <Badge
                                                            variant="outline"
                                                            className="px-1 py-0 text-[9px] uppercase text-warning border-warning/40"
                                                            title="Pulled off the lot cohort — advancing solo until it reconverges"
                                                        >
                                                            {p.lot_split_reason ? `split · ${p.lot_split_reason}` : "split"}
                                                        </Badge>
                                                    )}
                                                </span>
                                            </TableCell>
                                            <TableCell>
                                                {/* A part off the routing (scrapped, shipped) has no step: a
                                                    dash, not a lone "." */}
                                                <div className="flex items-center gap-2">
                                                    {step ? (
                                                        <>
                                                            <span className="text-xs text-muted-foreground">{step.order}.</span>
                                                            <span className="text-sm">{step.name}</span>
                                                        </>
                                                    ) : <span className="text-muted-foreground">—</span>}
                                                    {step?.requires_qa && (
                                                        <Badge variant="outline" className="px-1 py-0 text-[10px]">
                                                            QA
                                                        </Badge>
                                                    )}
                                                </div>
                                            </TableCell>
                                            <TableCell>
                                                <PartStatusBadge status={p.status} size="sm" />
                                            </TableCell>
                                            <TableCell className="text-sm text-muted-foreground">
                                                {p.operator ?? "—"}
                                            </TableCell>
                                            <TableCell>
                                                <div className="flex flex-wrap gap-1">
                                                    {p.requires_sampling && (
                                                        <Badge variant="outline" className="text-[10px]">
                                                            Sample
                                                        </Badge>
                                                    )}
                                                    {p.rework_count > 0 && (
                                                        <Badge variant="destructive" className="text-[10px]">
                                                            Rework ×{p.rework_count}
                                                        </Badge>
                                                    )}
                                                </div>
                                            </TableCell>
                                            <TableCell className="text-right">
                                                <div className="inline-flex items-center gap-1">
                                                    <Button
                                                        size="icon"
                                                        variant="ghost"
                                                        disabled={isFirst}
                                                        onClick={() => setRewindIds([p.id])}
                                                        title="Previous step"
                                                    >
                                                        <ChevronLeft className="h-4 w-4" />
                                                    </Button>
                                                    {/* Read-only: a unit moves by its work (or the
                                                        gated Force advance), never by picking a step. */}
                                                    <span className="w-36 truncate text-sm">
                                                        {(() => {
                                                            const s = wo.steps.find((x) => x.id === p.step_id);
                                                            return s ? `${s.order}. ${s.name}` : "—";
                                                        })()}
                                                    </span>
                                                    {canForceAdvance && !GONE_STATUSES.has(String(p.status)) && (
                                                        <Button
                                                            size="icon"
                                                            variant="ghost"
                                                            disabled={isLast}
                                                            onClick={() => applyToIds([p.id], { kind: "advance" })}
                                                            title="Force advance step (emergency; default flow is event-driven)"
                                                        >
                                                            <ChevronRight className="h-4 w-4" />
                                                        </Button>
                                                    )}
                                                </div>
                                            </TableCell>
                                            <TableCell>
                                                <DropdownMenu>
                                                    <DropdownMenuTrigger asChild>
                                                        <Button size="icon" variant="ghost">
                                                            <MoreHorizontal className="h-4 w-4" />
                                                        </Button>
                                                    </DropdownMenuTrigger>
                                                    <DropdownMenuContent align="end">
                                                        {/* Splits: pull the part off the WO cohort so it advances solo.
                                                            The engine treats these as the only sanctioned exception
                                                            actions; status changes don't move the part out of the lot. */}
                                                        {p.split_from_lot && (
                                                            <DropdownMenuItem
                                                                onClick={() => applyToIds([p.id], { kind: "rejoin" })}
                                                            >
                                                                Rejoin lot
                                                            </DropdownMenuItem>
                                                        )}
                                                        {/* A unit that has left (shipped, scrapped…) comes back
                                                            through Receive return…, not rework; the server refuses it. */}
                                                        {!GONE_STATUSES.has(String(p.status)) && (
                                                        <DropdownMenuItem
                                                            onClick={() => {
                                                                setReworkDialogIds([p.id]);
                                                                setReworkTargetStep(null);
                                                                setReworkDialogOpen(true);
                                                            }}
                                                        >
                                                            Send to rework…
                                                        </DropdownMenuItem>
                                                        )}
                                                        {/* Quarantine is Raise NCR…, scrap is Scrap… with its
                                                            reason: no split shortcut round either (2026-11-30). */}
                                                        {mayScrap && !GONE_STATUSES.has(String(p.status)) && (
                                                            <>
                                                                <DropdownMenuSeparator />
                                                                <DropdownMenuItem
                                                                    variant="destructive"
                                                                    onClick={() => {
                                                                        setScrapIds([p.id]);
                                                                        setScrapReason("");
                                                                        setScrapDialogOpen(true);
                                                                    }}
                                                                >
                                                                    Scrap…
                                                                </DropdownMenuItem>
                                                            </>
                                                        )}
                                                    </DropdownMenuContent>
                                                </DropdownMenu>
                                            </TableCell>
                                        </TableRow>
                                        {isExpanded && (
                                            <TableRow className="hover:bg-transparent">
                                                <TableCell colSpan={9} className="p-2">
                                                    <StepHistoryPanelLive partId={p.id} />
                                                </TableCell>
                                            </TableRow>
                                        )}
                                    </Fragment>
                                );
                            })}
                            {filtered.length === 0 && (
                                <TableRow>
                                    <TableCell colSpan={9} className="py-8 text-center text-muted-foreground">
                                        No parts match these filters.
                                    </TableCell>
                                </TableRow>
                            )}
                        </TableBody>
                    </Table>
                </CardContent>
            </Card>

            {/* Secondary surface, below the working table. Outside processing is a
                shipping/materials job — not a QA-lead action — so it sits here
                rather than in "Needs attention" and self-hides when there's nothing
                to ship or receive. (Could graduate to its own tab once there's more
                supply-side content to pair with it.) The exceptions "None open"
                footer keeps the Report entry point on a clear WO; open exceptions
                are hoisted up into "Needs attention" instead. */}
            {workOrderId && <OutsideProcessPanel workOrderId={workOrderId} processId={processId} />}
            {/* A teardown WO's subjects are cores, not parts — without this the page
                renders an empty job. Placed above the exceptions footer because
                releasing a core is the terminal act of the job, not an aside. */}
            <WorkOrderCoresCard cores={realWo?.cores ?? []} workOrderId={realWo?.id ? String(realWo.id) : undefined} />

            {!hasOpenExceptions && exceptionsCard}

            <Dialog open={reworkDialogOpen} onOpenChange={setReworkDialogOpen}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>Send {plural(reworkDialogIds.length, "part")} to rework</DialogTitle>
                        <DialogDescription>
                            Pick the in-process rework step and say why. The part is split from the lot and
                            routed there now; the reason is recorded as a quality report and opens a
                            disposition QA reviews.
                        </DialogDescription>
                    </DialogHeader>
                    <div className="space-y-1">
                        <Label htmlFor="rework-why">Why is it going to rework?<RequiredMark /></Label>
                        <Textarea id="rework-why" rows={2} value={reworkWhy}
                            onChange={(e) => setReworkWhy(e.target.value)}
                            placeholder="What's wrong with it — e.g. burr on the seat face after machining" />
                    </div>
                    {reworkSteps.length > 0 ? (
                        <Select value={reworkTargetStep ?? ""} onValueChange={setReworkTargetStep}>
                            <SelectTrigger>
                                <SelectValue placeholder="Select a rework step" />
                            </SelectTrigger>
                            <SelectContent>
                                {reworkSteps.map((s) => (
                                    <SelectItem key={s.id} value={s.id}>
                                        {s.order}. {s.name}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    ) : (
                        <p className="text-sm text-destructive">
                            This process has no rework step (a step of type REWORK). Add one in the flow editor first.
                        </p>
                    )}
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setReworkDialogOpen(false)}>
                            Cancel
                        </Button>
                        <Button
                            disabled={!reworkTargetStep || !reworkWhy.trim()}
                            onClick={() => {
                                if (reworkTargetStep && reworkWhy.trim()) {
                                    applyToIds(reworkDialogIds, {
                                        kind: "split",
                                        reason: "rework",
                                        reworkTargetStepId: reworkTargetStep,
                                        notes: reworkWhy.trim(),
                                    });
                                }
                                setReworkWhy("");
                                setReworkDialogOpen(false);
                            }}
                        >
                            Send to rework
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>

            {/* Hold / Release / Correct status: each a dedicated action whose reason is
                recorded against every part. Everything else about a part's status is set
                by the work itself (a step, an NCR's disposition, a shipment). */}
            <Dialog open={partAction !== null} onOpenChange={(o) => { if (!o) setPartAction(null); }}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>
                            {partAction === "hold" && `Hold ${plural(selected.size, "part")}`}
                            {partAction === "release" && `Release ${plural(selected.size, "part")}`}
                            {partAction === "correct" && `Correct the status of ${plural(selected.size, "part")}`}
                        </DialogTitle>
                        <DialogDescription>
                            {partAction === "hold" && "Held parts stop where they are until a lead releases them."}
                            {partAction === "release" && "Each part goes back to the status it had before its hold."}
                            {partAction === "correct" &&
                                "For a status recorded wrong. Cancelled is final. Statuses set by their own action (a step, an NCR, a shipment) can't be corrected here."}
                        </DialogDescription>
                    </DialogHeader>
                    {partAction === "correct" && (
                        <Select value={correctTarget} onValueChange={(v) => { if (v) setCorrectTarget(v as CorrectableStatus); }}>
                            <SelectTrigger>
                                <SelectValue placeholder="Choose the status it should have" />
                            </SelectTrigger>
                            <SelectContent>
                                {CORRECTABLE_STATUSES.map((s) => (
                                    <SelectItem key={s} value={s}>
                                        {prettyStatus(s)}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    )}
                    <div className="space-y-1">
                        <Label htmlFor="part-action-reason">
                            {partAction === "hold" && "Why is it held?"}
                            {partAction === "release" && "Why can it go on?"}
                            {partAction === "correct" && "What's wrong with the recorded status?"}
                            <RequiredMark />
                        </Label>
                        <Textarea id="part-action-reason" rows={2} value={partActionReason}
                            onChange={(e) => setPartActionReason(e.target.value)} />
                    </div>
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setPartAction(null)}>
                            Cancel
                        </Button>
                        <Button
                            disabled={!partActionReason.trim() || (partAction === "correct" && !correctTarget)}
                            onClick={() => {
                                const reason = partActionReason.trim();
                                if (partAction === "correct") {
                                    if (!correctTarget) return;
                                    applyToSelected({ kind: "correct", status: correctTarget, reason });
                                } else if (partAction) {
                                    applyToSelected({ kind: partAction, reason });
                                }
                                setPartAction(null);
                                setPartActionReason("");
                            }}
                        >
                            {partAction === "hold" ? "Hold" : partAction === "release" ? "Release" : "Correct"}
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>

            <Dialog open={scrapDialogOpen} onOpenChange={setScrapDialogOpen}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>Scrap {plural(scrapIds.length, "part")}</DialogTitle>
                        <DialogDescription>
                            This is final. A part with an open disposition is scrapped by that decision instead.
                        </DialogDescription>
                    </DialogHeader>
                    <div className="space-y-1">
                        <Label htmlFor="scrap-why">Why is it scrapped?<RequiredMark /></Label>
                        <Textarea id="scrap-why" rows={2} value={scrapReason}
                            onChange={(e) => setScrapReason(e.target.value)}
                            placeholder="e.g. dimensional OOS at step 3" />
                    </div>
                    {/* A core among them says why, as its own Scrap does — and on a destroy
                        order, how it was destroyed (user ruling 2026-12-15). */}
                    {scrapCores.any && (
                        <CoreScrapFields value={coreScrap} onChange={setCoreScrap}
                                         destruction={scrapCores.destroy} idPrefix="wo-scrap" />
                    )}
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setScrapDialogOpen(false)}>
                            Cancel
                        </Button>
                        <Button
                            variant="destructive"
                            disabled={!scrapReason.trim() || (scrapCores.any && !coreScrapReady(
                                coreScrap, { destruction: scrapCores.destroy, note: scrapReason }))}
                            onClick={() => {
                                applyToIds(scrapIds, {
                                    kind: "scrap", reason: scrapReason,
                                    core: scrapCores.any ? coreScrapBody(coreScrap, { destruction: scrapCores.destroy }) : undefined,
                                });
                                setScrapDialogOpen(false);
                                setScrapReason("");
                                setCoreScrap(emptyCoreScrap());
                            }}
                        >
                            Scrap
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>

            <Dialog open={holdDialogOpen} onOpenChange={setHoldDialogOpen}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>Place {wo.erp_id} on hold</DialogTitle>
                    </DialogHeader>
                    <div className="space-y-3">
                        <div>
                            <label className="text-sm">Reason</label>
                            <Select value={holdReason} onValueChange={(v) => setHoldReason(v as HoldReason)}>
                                <SelectTrigger>
                                    <SelectValue />
                                </SelectTrigger>
                                <SelectContent>
                                    {HOLD_REASONS.map((r) => (
                                        <SelectItem key={r.value} value={r.value}>
                                            {r.label}
                                        </SelectItem>
                                    ))}
                                </SelectContent>
                            </Select>
                        </div>
                        <div>
                            <label className="text-sm">Notes</label>
                            <Textarea
                                value={holdNotes}
                                onChange={(e) => setHoldNotes(e.target.value)}
                                placeholder="What are we waiting on?"
                            />
                        </div>
                    </div>
                    <DialogFooter>
                        <Button variant="ghost" onClick={() => setHoldDialogOpen(false)}>
                            Cancel
                        </Button>
                        <Button onClick={placeOnHold}>Place on hold</Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>

            <ReportExceptionDialog
                open={reportOpen}
                onOpenChange={setReportOpen}
                scopedWorkOrderId={wo.id}
                scopedWorkOrderErpId={wo.erp_id}
            />
        </div>
    );
}

export default WorkOrderControlPage;
