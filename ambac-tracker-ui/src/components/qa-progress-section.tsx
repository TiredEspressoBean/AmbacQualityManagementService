import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { QualityResultBadge } from "@/components/quality/QualityResultBadge";
import { Separator } from "@/components/ui/separator";
import { Badge } from "@/components/ui/badge";
import { FileText, Calendar, Package, CheckCircle2, Circle, Clock, User, Gauge, AlertTriangle, Paperclip, Truck } from "lucide-react";
import { Link } from "@tanstack/react-router";
import { useWorkOrderStepHistory } from "@/hooks/useWorkOrderStepHistory";
import { OspShipmentsCard } from "@/components/workorder/OspShipmentsCard";
import { memo, useState } from "react";
import { useQaSignoffs } from "@/hooks/useInspectionInbox";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { QaSignOffDialog, type SignOffTarget } from "@/components/qa/QaSignOffDialog";
import { formatDate as appDate, formatMinutes } from "@/lib/date-only";

// Guard against null / invalid dates so a missing timestamp renders nothing
// rather than "Invalid Date".
function formatDate(value: string | null | undefined): string | null {
    const shown = appDate(value, "");
    return shown || null;
}

type QaProgressSectionProps = {
    workOrder: any;
    parts: any[];
    isLoadingParts: boolean;
    onJumpToStatus?: (status: string) => void;
};

/** A part that has finished its route: the server's PROGRESS_DONE_STATUSES. One set for
 *  the WO detail and WO Control, which read 17% and 0% for one work order when Control
 *  counted Completed alone (walk 2026-12-03). */
export const DONE_STATUSES = new Set(['COMPLETED', 'DISMANTLED', 'SHIPPED', 'IN_STOCK', 'AWAITING_PICKUP']);

export const QaProgressSection = memo(function QaProgressSection({ workOrder, parts, isLoadingParts, onJumpToStatus }: QaProgressSectionProps) {
    // Calculate progress stats
    const totalParts = parts.length;
    // Done is the server's PROGRESS_DONE_STATUSES: a route can end in Shipped, In stock
    // or Awaiting pickup, not only Completed — a shipped work order read 0% complete.
    // ("PASSED" / "FAILED" aren't part statuses.)
    const completedParts = parts.filter(p => DONE_STATUSES.has(p.part_status ?? '')).length;
    const failedParts = parts.filter(p => p.part_status === 'REWORK_NEEDED').length;
    const progressPercentage = totalParts > 0 ? Math.round((completedParts / totalParts) * 100) : 0;

    // Exception counts — derived from parts already loaded (no extra query).
    // Same categories as the Control page's status pills at the top of Step
    // Status ("In quarantine / Rework / Scrap") plus "Awaiting QA" for the
    // parts sitting in the inspector's queue right now. Everyone sees the
    // counts; QA gets the click-through into Control's exceptions panel.
    const quarantinedCount = parts.filter(p => p.part_status === 'QUARANTINED').length;
    const reworkCount = parts.filter(p => p.part_status === 'REWORK_IN_PROGRESS' || p.part_status === 'REWORK_NEEDED').length;
    const scrappedCount = parts.filter(p => p.part_status === 'SCRAPPED').length;
    const awaitingQaCount = parts.filter(p => p.part_status === 'AWAITING_QA').length;
    // Units parked at a QA-gated step until someone signs it off. Their status stays
    // IN_PROGRESS, so the counts above can't see them (services/qms/step_signoff).
    const { data: pendingSignoffs = [] } = useQaSignoffs(workOrder?.id ?? "");
    const { has } = usePermissionSet();
    const canSignOff = has("sign_off_fpi");
    const [signOff, setSignOff] = useState<SignOffTarget | null>(null);
    const awaitingSignoffCount = pendingSignoffs.reduce((n, g) => n + g.units, 0);
    const totalExceptions = quarantinedCount + reworkCount + scrappedCount + awaitingQaCount + awaitingSignoffCount;

    // Fetch step history for digital traveler
    const { data: stepHistoryData, isLoading: stepHistoryLoading } = useWorkOrderStepHistory(
        workOrder?.id,
        { enabled: !!workOrder?.id }
    );

    const stepHistory = stepHistoryData?.step_history || [];

    return (
        <div className="space-y-6">
            {/* Work order summary — the page header already names it. */}
            <Card>
                <CardHeader className="pb-3">
                    <CardTitle className="text-lg flex items-center gap-2">
                        Summary
                    </CardTitle>
                </CardHeader>
                <CardContent className="space-y-4">
                    {/* Customer */}
                    <div className="flex items-start gap-3">
                        <FileText className="h-4 w-4 text-muted-foreground mt-0.5" />
                        <div className="space-y-1">
                            <p className="text-sm font-medium">Customer</p>
                            <p className="text-sm text-muted-foreground">
                                {workOrder.related_order_detail?.company_name || 
                                 workOrder.related_order_detail?.name || 
                                 "Not specified"}
                            </p>
                        </div>
                    </div>

                    {/* Due Date */}
                    <div className="flex items-start gap-3">
                        <Calendar className="h-4 w-4 text-muted-foreground mt-0.5" />
                        <div className="space-y-1">
                            <p className="text-sm font-medium">Due date</p>
                            <p className="text-sm text-muted-foreground">
                                {appDate(workOrder.expected_completion, "Not set")}
                            </p>
                        </div>
                    </div>

                    {/* Order quantity (good parts owed, set when planned) vs parts started
                        (moves as parts are added, made up or cancelled). */}
                    <div className="flex items-start gap-3">
                        <Package className="h-4 w-4 text-muted-foreground mt-0.5" />
                        <div className="space-y-1">
                            <p className="text-sm font-medium">Order quantity</p>
                            <p className="text-sm text-muted-foreground">
                                {workOrder.target_good_quantity ?? workOrder.quantity ?? "Not specified"}
                                {/* The units that exist, not the planned quantity: it read "8
                                    parts started" on an order with none created (walk 2026-12-02). */}
                                {(() => {
                                    const started = workOrder.parts_count ?? parts.length;
                                    return <span> · {started === 0 ? "no parts started yet" : `${started} part${started === 1 ? "" : "s"} started`}</span>;
                                })()}
                            </p>
                        </div>
                    </div>
                </CardContent>
            </Card>

            {/* QA Progress */}
            <Card>
                <CardHeader className="pb-3">
                    {/* Parts that finished their route, as Control's "Progress" counts them. */}
                    <CardTitle className="text-lg">Progress</CardTitle>
                </CardHeader>
                <CardContent className="space-y-4">
                    {/* Progress Bar */}
                    <div className="space-y-2">
                        <div className="flex justify-between text-sm">
                            <span>Completed</span>
                            <span>{progressPercentage}%</span>
                        </div>
                        <div className="w-full bg-muted rounded-full h-2">
                            <div 
                                className="bg-primary rounded-full h-2 transition-all duration-300"
                                style={{ width: `${progressPercentage}%` }}
                            />
                        </div>
                    </div>

                    <Separator />

                    {/* Stats */}
                    <div className="grid grid-cols-2 gap-4 text-center">
                        <div>
                            <p className="text-2xl font-semibold">{totalParts}</p>
                            <p className="text-xs text-muted-foreground">Total Parts</p>
                        </div>
                        <div>
                            <p className="text-2xl font-semibold text-green-600">{completedParts}</p>
                            <p className="text-xs text-muted-foreground">Completed</p>
                        </div>
                        {failedParts > 0 && (
                            <>
                                <div className="col-span-2">
                                    <p className="text-2xl font-semibold text-red-600">{failedParts}</p>
                                    <p className="text-xs text-muted-foreground">Need Rework</p>
                                </div>
                            </>
                        )}
                    </div>

                    {totalParts === 0 && !isLoadingParts && (
                        <p className="text-center text-sm text-muted-foreground py-4">
                            No parts requiring QA
                        </p>
                    )}
                </CardContent>
            </Card>

            {/* Exceptions — quick counts + link to Control's exceptions panel.
                Rendered whether or not there are exceptions so the "clean lot"
                state is visible too. */}
            <Card>
                <CardHeader className="pb-3">
                    <CardTitle className="text-lg flex items-center gap-2">
                        <AlertTriangle className="h-4 w-4" />
                        Exceptions on this WO
                    </CardTitle>
                </CardHeader>
                <CardContent className="space-y-3">
                    {totalExceptions === 0 ? (
                        <p className="text-sm text-muted-foreground">
                            No open exceptions — nothing quarantined, in rework, scrapped, or awaiting QA.
                        </p>
                    ) : (
                        <div className="flex flex-wrap gap-2">
                            {pendingSignoffs.map((g) => (
                                <button
                                    key={g.step_id}
                                    type="button"
                                    disabled={!canSignOff}
                                    title={canSignOff ? "Sign off this step" : "Waiting for a QA inspector to sign off"}
                                    onClick={() => setSignOff({ workOrderId: g.work_order_id, stepId: g.step_id, step: g.step,
                                                               workOrder: g.work_order, units: g.units,
                                                               assurance: g.assurance })}
                                    className="focus:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
                                >
                                    <Badge className={`bg-orange-100 text-orange-800 dark:bg-orange-900 dark:text-orange-200 text-sm ${canSignOff ? "cursor-pointer hover:opacity-90" : ""}`}>
                                        Awaiting QA sign-off · {g.step} · {g.units}
                                    </Badge>
                                </button>
                            ))}
                            {awaitingQaCount > 0 && (
                                <button
                                    type="button"
                                    onClick={() => onJumpToStatus?.("AWAITING_QA")}
                                    disabled={!onJumpToStatus}
                                    className="focus:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
                                >
                                    <Badge
                                        variant="secondary"
                                        className={`text-sm ${onJumpToStatus ? "cursor-pointer hover:bg-secondary/80" : ""}`}
                                    >
                                        Awaiting QA · {awaitingQaCount}
                                    </Badge>
                                </button>
                            )}
                            {quarantinedCount > 0 && (
                                <button
                                    type="button"
                                    onClick={() => onJumpToStatus?.("QUARANTINED")}
                                    disabled={!onJumpToStatus}
                                    className="focus:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
                                >
                                    <Badge
                                        variant="destructive"
                                        className={`text-sm ${onJumpToStatus ? "cursor-pointer hover:opacity-90" : ""}`}
                                    >
                                        Quarantined · {quarantinedCount}
                                    </Badge>
                                </button>
                            )}
                            {reworkCount > 0 && (
                                <button
                                    type="button"
                                    onClick={() => onJumpToStatus?.("REWORK_NEEDED")}
                                    disabled={!onJumpToStatus}
                                    className="focus:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
                                >
                                    <Badge
                                        className={`bg-amber-100 text-amber-700 dark:bg-amber-900 dark:text-amber-300 text-sm ${onJumpToStatus ? "cursor-pointer hover:opacity-90" : ""}`}
                                    >
                                        Rework · {reworkCount}
                                    </Badge>
                                </button>
                            )}
                            {scrappedCount > 0 && (
                                <button
                                    type="button"
                                    onClick={() => onJumpToStatus?.("SCRAPPED")}
                                    disabled={!onJumpToStatus}
                                    className="focus:outline-none focus-visible:ring-2 focus-visible:ring-ring rounded"
                                >
                                    <Badge
                                        variant="outline"
                                        className={`text-sm ${onJumpToStatus ? "cursor-pointer hover:bg-accent" : ""}`}
                                    >
                                        Scrapped · {scrappedCount}
                                    </Badge>
                                </button>
                            )}
                        </div>
                    )}
                    <Link
                        to="/workorder/$workOrderId/control"
                        params={{ workOrderId: workOrder.id }}
                        className="inline-flex items-center gap-1 text-xs text-primary hover:underline"
                    >
                        View in Control Center →
                    </Link>
                    <QaSignOffDialog target={signOff} onOpenChange={(o) => { if (!o) setSignOff(null); }} />
                </CardContent>
            </Card>

            {/* OSP shipments — only renders if this WO has any Flow B shipments.
                Non-lead QA gets the entry point into a returned shipment's
                return inspection here without touching the Control page. */}
            <OspShipmentsCard workOrderId={workOrder.id} />

            {/* Digital Traveler - Step History */}
            <Card>
                <CardHeader className="pb-3">
                    <CardTitle className="text-lg">Digital Traveler</CardTitle>
                    {stepHistoryData?.process_name && (
                        <p className="text-sm text-muted-foreground">{stepHistoryData.process_name}</p>
                    )}
                </CardHeader>
                <CardContent>
                    {stepHistoryLoading ? (
                        <p className="text-sm text-muted-foreground text-center py-4">
                            Loading step history...
                        </p>
                    ) : stepHistory.length === 0 ? (
                        <p className="text-sm text-muted-foreground text-center py-4">
                            No step history available
                        </p>
                    ) : (
                        <div className="space-y-2">
                            {stepHistory
                                .sort((a, b) => a.step_order - b.step_order)
                                .map((step) => {
                                    const isCompleted = step.status === 'COMPLETED';
                                    const isInProgress = step.status === 'IN_PROGRESS';
                                    const isSkipped = step.status === 'SKIPPED';
                                    // Parts on an outside-process step are physically at a
                                    // vendor — "In Progress" reads as on-the-floor work and
                                    // misleads operators and QA alike.
                                    const isAtSupplier =
                                        step.is_outside_process && step.parts_at_supplier > 0;

                                    const hasDefects = step.defect_count > 0;
                                    const hasMeasurements = step.measurement_count > 0;
                                    const hasAttachments = step.attachment_count > 0;

                                    // A step only has a real "visit" to show when it's
                                    // active (completed/in-progress) AND has actual
                                    // activity — a start time, an operator, or parts.
                                    // PENDING / never-reached steps render name + status
                                    // only, no ghost visit block.
                                    const hasActivity =
                                        (isCompleted || isInProgress) &&
                                        (!!step.started_at ||
                                            !!step.operator_name ||
                                            step.parts_at_step > 0 ||
                                            step.parts_completed > 0);

                                    const completedDate = formatDate(step.completed_at);

                                    return (
                                        <div
                                            key={step.step_id}
                                            className={`p-3 rounded-lg border transition-colors ${
                                                isAtSupplier
                                                    ? 'bg-amber-500/10 border-amber-500/50 dark:bg-amber-500/20 dark:border-amber-500/60'
                                                    : isInProgress
                                                    ? 'bg-blue-500/10 border-blue-500/50 dark:bg-blue-500/20 dark:border-blue-500/60'
                                                    : isCompleted
                                                    ? 'bg-green-500/10 border-green-500/50 dark:bg-green-500/20 dark:border-green-500/60'
                                                    : isSkipped
                                                    ? 'bg-yellow-500/10 border-yellow-500/50 dark:bg-yellow-500/20 dark:border-yellow-500/60'
                                                    : 'bg-muted/30 border-muted'
                                            }`}
                                        >
                                            <div className="flex items-start gap-3">
                                                <div className="flex-shrink-0 mt-0.5">
                                                    {isAtSupplier ? (
                                                        <Truck className="h-5 w-5 text-amber-600 dark:text-amber-400" />
                                                    ) : isCompleted ? (
                                                        <CheckCircle2 className="h-5 w-5 text-green-600 dark:text-green-400" />
                                                    ) : isInProgress ? (
                                                        <Clock className="h-5 w-5 text-blue-600 dark:text-blue-400" />
                                                    ) : (
                                                        <Circle className="h-5 w-5 text-muted-foreground" />
                                                    )}
                                                </div>
                                                <div className="flex-1 min-w-0">
                                                    <div className="flex items-center gap-2 flex-wrap">
                                                        <p className="font-medium text-sm">
                                                            {step.step_name}
                                                        </p>
                                                        {isAtSupplier ? (
                                                            <Badge
                                                                variant="outline"
                                                                className="text-xs gap-1 border-amber-500/60 text-amber-700 dark:text-amber-300"
                                                            >
                                                                <Truck className="h-3 w-3" />
                                                                At supplier · {step.parts_at_supplier}
                                                            </Badge>
                                                        ) : isInProgress && (
                                                            <Badge variant="default" className="text-xs">
                                                                In Progress
                                                            </Badge>
                                                        )}
                                                        {isCompleted && step.quality_status && (
                                                            <QualityResultBadge status={step.quality_status} className="text-xs" />
                                                        )}
                                                        {isSkipped && (
                                                            <Badge variant="secondary" className="text-xs">
                                                                Skipped
                                                            </Badge>
                                                        )}
                                                    </div>

                                                    {/* Step details for visited steps only */}
                                                    {hasActivity && (
                                                        <div className="mt-2 space-y-1">
                                                            {/* Operator & Timing */}
                                                            <div className="flex items-center gap-4 text-xs text-muted-foreground">
                                                                {step.operator_name && (
                                                                    <span className="flex items-center gap-1">
                                                                        <User className="h-3 w-3" />
                                                                        {step.operator_name}
                                                                    </span>
                                                                )}
                                                                {completedDate && (
                                                                    <span>
                                                                        {completedDate}
                                                                    </span>
                                                                )}
                                                                {step.duration_seconds && (
                                                                    <span>
                                                                        {formatMinutes(step.duration_seconds / 60)}
                                                                    </span>
                                                                )}
                                                            </div>

                                                            {/* Parts progress */}
                                                            {(step.parts_at_step > 0 || step.parts_completed > 0) && (
                                                                <div className="flex items-center gap-1 text-xs text-muted-foreground">
                                                                    <Package className="h-3 w-3" />
                                                                    <span>{step.parts_completed}/{step.parts_at_step + step.parts_completed} parts</span>
                                                                </div>
                                                            )}

                                                            {/* Counts */}
                                                            <div className="flex items-center gap-3 text-xs">
                                                                {hasMeasurements && (
                                                                    <span className="flex items-center gap-1 text-muted-foreground">
                                                                        <Gauge className="h-3 w-3" />
                                                                        {step.measurement_count}
                                                                    </span>
                                                                )}
                                                                {hasDefects && (
                                                                    <span className="flex items-center gap-1 text-red-600 dark:text-red-400">
                                                                        <AlertTriangle className="h-3 w-3" />
                                                                        {step.defect_count}
                                                                    </span>
                                                                )}
                                                                {hasAttachments && (
                                                                    <span className="flex items-center gap-1 text-muted-foreground">
                                                                        <Paperclip className="h-3 w-3" />
                                                                        {step.attachment_count}
                                                                    </span>
                                                                )}
                                                            </div>
                                                        </div>
                                                    )}
                                                </div>
                                            </div>
                                        </div>
                                    );
                                })}
                        </div>
                    )}
                </CardContent>
            </Card>

            {/* Notes */}
            {workOrder.notes && (
                <Card>
                    <CardHeader className="pb-3">
                        <CardTitle className="text-lg">Notes</CardTitle>
                    </CardHeader>
                    <CardContent>
                        <p className="text-sm text-muted-foreground whitespace-pre-wrap">
                            {workOrder.notes}
                        </p>
                    </CardContent>
                </Card>
            )}
        </div>
    );
});