import { useParams, useSearch, Link } from "@tanstack/react-router";
import { WorkOrderHoldBanner, WorkOrderHoldHistory, type WorkOrderHold } from "@/components/workorders/WorkOrderHoldBanner";
import { MakeupPanel } from "@/components/workorders/MakeupPanel";
import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { useState } from "react";
import { useRetrieveWorkOrder } from "@/hooks/useRetrieveWorkOrder";
import { useRetrieveParts } from "@/hooks/parts";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { ResizableHandle, ResizablePanel, ResizablePanelGroup } from "@/components/ui/resizable";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { ArrowLeft, AlertTriangle, Truck, X } from "lucide-react";
import { QaProgressSection } from "@/components/qa-progress-section";
import { QaRightPanel } from "@/components/qa-right-panel";
import { QaDocumentsSection } from "@/components/qa-documents-section";
import { WorkOrderStatusActions } from "@/components/work-order-status-actions";
import { StartWorkDialog } from "@/components/workorder/StartWorkDialog";
import { ContinueWorkButton } from "@/components/operator/InFlightPicker";
import { WorkOrderPartsTable } from "@/components/work-order-parts-table";
import { WorkOrderMaterialsPanel } from "@/components/workorder/WorkOrderMaterialsPanel";
import { WorkOrderLaborPanel } from "@/components/workorder/WorkOrderLaborPanel";
import { WorkOrderDocuments } from "@/components/reports/WorkOrderDocuments";
import { StatusBadge } from "@/components/flow/overlays/StatusBadge";
import { cn } from "@/lib/utils";
import { api, type WorkOrderStatusEnum } from "@/lib/api/generated";
import { ReasonActionButton } from "@/components/common/ReasonActionButton";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { todayLocal } from "@/lib/date-only";

const PRIORITY_LABELS: Record<number, { label: string; className: string }> = {
    1: { label: "Urgent", className: "bg-red-100 text-red-700 dark:bg-red-900 dark:text-red-300" },
    2: { label: "High", className: "bg-orange-100 text-orange-700 dark:bg-orange-900 dark:text-orange-300" },
    3: { label: "Normal", className: "bg-blue-100 text-blue-700 dark:bg-blue-900 dark:text-blue-300" },
    4: { label: "Low", className: "bg-gray-100 text-gray-700 dark:bg-gray-800 dark:text-gray-300" },
};

export function WorkOrderDetailPage() {
    // `?start=<part>` (a scanned part serial) opens Start Work with that part ticked.
    const startPartId = (useSearch({ strict: false }) as { start?: string }).start;
    const { workOrderId } = useParams({ from: "/workorder/$workOrderId" });
    const { has: hasPerm } = usePermissionSet();
    const [activeTab, setActiveTab] = useState("overview");
    const [selectedPart, setSelectedPart] = useState<any | null>(null);
    const [partsStatusFilter, setPartsStatusFilter] = useState<string>("all");

    // Jump from an Exceptions badge into the Parts tab pre-filtered to that
    // status. Non-lead QA reaches the actionable Awaiting QA queue with one
    // click instead of hunting through the Control Center.
    const handleJumpToStatus = (status: string) => {
        setPartsStatusFilter(status);
        setActiveTab("parts");
    };

    // Fetch work order details
    const {
        data: workOrder,
        isLoading: isLoadingWorkOrder,
        error: workOrderError,
        refetch: refetchWorkOrder,
    } = useRetrieveWorkOrder(workOrderId);

    // Fetch all parts for overview stats
    const { data: allPartsData, isLoading: isLoadingAllParts } = useRetrieveParts({
        work_order: workOrderId,
        limit: 200,
    });

    const allParts = allPartsData?.results || [];

    // Parts currently out at a subcontract vendor (Flow B). The send-out /
    // receive-back actions live on the Control page — this is a link there.
    const atOspCount = allParts.filter((p) => p.part_status === "AT_OUTSIDE_PROCESS").length;

    // Overdue once the due date has passed — not on the day itself. The date parses as
    // local midnight, so comparing it with now flagged a job overdue all of its due day.
    const isOverdue = workOrder?.expected_completion
        ? workOrder.expected_completion < todayLocal()
        : false;

    if (isLoadingWorkOrder) {
        return (
            <div className="space-y-6 p-6">
                <div className="flex items-center gap-4">
                    <Skeleton className="h-10 w-32" />
                    <Skeleton className="h-8 w-64" />
                </div>
                <Card>
                    <CardHeader>
                        <Skeleton className="h-6 w-48" />
                    </CardHeader>
                    <CardContent>
                        <Skeleton className="h-32 w-full" />
                    </CardContent>
                </Card>
            </div>
        );
    }

    if (workOrderError || !workOrder) {
        return (
            <div className="space-y-6 p-6">
                <Button
                    variant="ghost"
                    onClick={() => window.history.back()}
                >
                    <ArrowLeft className="h-4 w-4 mr-2" />
                    Back to Work Orders
                </Button>
                <Card>
                    <CardContent className="pt-6">
                        <p className="text-muted-foreground text-center">
                            Work order not found or access denied.
                        </p>
                    </CardContent>
                </Card>
            </div>
        );
    }

    const currentStatus = (workOrder.workorder_status || "PENDING") as WorkOrderStatusEnum;
    const priority = workOrder.priority || 3;
    const priorityConfig = PRIORITY_LABELS[priority] || PRIORITY_LABELS[3];

    const tabs = (
        <Tabs value={activeTab} onValueChange={setActiveTab} className="h-full">
            <TabsList>
                <TabsTrigger value="overview">Overview</TabsTrigger>
                <TabsTrigger value="parts">Parts</TabsTrigger>
                <TabsTrigger value="materials">Materials</TabsTrigger>
                <TabsTrigger value="labor">Labor</TabsTrigger>
                <TabsTrigger value="history">History</TabsTrigger>
                <TabsTrigger value="documents">Documents</TabsTrigger>
            </TabsList>

            <TabsContent value="overview" className="mt-6 h-full overflow-auto">
                <QaProgressSection
                    workOrder={workOrder}
                    parts={allParts}
                    isLoadingParts={isLoadingAllParts}
                    onJumpToStatus={handleJumpToStatus}
                />
            </TabsContent>

            <TabsContent value="parts" className="mt-6 h-full overflow-auto">
                <WorkOrderPartsTable
                    workOrderId={workOrderId}
                    onPartSelect={setSelectedPart}
                    selectedPartId={selectedPart?.id}
                    statusFilter={partsStatusFilter}
                    onStatusFilterChange={setPartsStatusFilter}
                />
            </TabsContent>

            <TabsContent value="materials" className="mt-6 h-full overflow-auto">
                <WorkOrderMaterialsPanel workOrderId={workOrderId} />
            </TabsContent>

            <TabsContent value="labor" className="mt-6 h-full overflow-auto">
                <WorkOrderLaborPanel workOrderId={workOrderId} />
            </TabsContent>

            {/* Every change, with the reasons on record — an automatic close and
                what reopened it among them (walk 2026-12-01). */}
            <TabsContent value="history" className="mt-6 h-full overflow-auto">
                <RecordHistoryCard endpoint="WorkOrders" id={workOrderId} model="workorder" />
            </TabsContent>
            <TabsContent value="documents" className="mt-6">
                <QaDocumentsSection workOrder={workOrder} />
            </TabsContent>
        </Tabs>
    );

    return (
        <div className="space-y-4 p-6">
            {/* Header: the order and its state on one line, its actions on the next —
                in one row they ran off the page, with Hold and Cancel out of reach
                (walk 2026-12-02). */}
            <div className="space-y-3">
                <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
                    <Button
                        variant="ghost"
                        onClick={() => window.history.back()}
                    >
                        <ArrowLeft className="h-4 w-4 mr-2" />
                        Back
                    </Button>
                    <div className="flex flex-wrap items-center gap-2">
                        <h1 className="whitespace-nowrap text-2xl font-semibold">
                            {workOrder.ERP_id}
                        </h1>
                        <StatusBadge status={currentStatus} />
                        {workOrder.short_closed && (
                            <Badge variant="outline" className="text-xs" title={workOrder.short_close_reason || undefined}>
                                Short-closed
                            </Badge>
                        )}
                        {workOrder.short_closed && currentStatus === "COMPLETED" && hasPerm("cancel_workorder") && (
                            <ReasonActionButton
                                label="Reopen"
                                title={`Reopen ${workOrder.ERP_id}`}
                                description={<>Short-closed by mistake: it goes back to In progress, and its order with it.
                                    Units the close scrapped stay scrapped and units it moved stay where they went.
                                    Your reason is kept on the work order.</>}
                                placeholder="Why — e.g. short-closed the wrong work order"
                                done={`${workOrder.ERP_id} reopened.`}
                                run={(reason) => api.api_WorkOrders_reopen_create({ reason }, { params: { id: workOrderId } })}
                            />
                        )}
                        <Badge className={cn("text-xs", priorityConfig.className)}>
                            {priorityConfig.label}
                        </Badge>
                        {isOverdue && currentStatus !== "COMPLETED" && currentStatus !== "CANCELLED" && (
                            <Badge variant="destructive" className="text-xs flex items-center gap-1">
                                <AlertTriangle className="h-3 w-3" />
                                Overdue
                            </Badge>
                        )}
                        {atOspCount > 0 && (
                            <Link
                                to="/workorder/$workOrderId/control"
                                params={{ workOrderId }}
                                title="Manage send-out / receive-back on the Control page"
                            >
                                <Badge variant="outline" className="text-xs flex items-center gap-1 hover:bg-accent">
                                    <Truck className="h-3 w-3" />
                                    {atOspCount} at outside process
                                </Badge>
                            </Link>
                        )}
                    </div>
                </div>

                {/* Actions: the work itself first (Start Work is the one primary), then
                    the order's state, then its paperwork. */}
                <div className="flex flex-wrap items-center gap-2">
                    <StartWorkDialog workOrderId={workOrderId} blockedReason={workOrder.start_refusal}
                                     initialPartId={startPartId} />
                    <ContinueWorkButton workOrderId={workOrderId} />
                    <WorkOrderStatusActions
                        workOrderId={workOrderId}
                        currentStatus={currentStatus}
                        releasedAt={workOrder.released_at}
                        currentHold={(workOrder.current_hold as WorkOrderHold | null) ?? null}
                        onStatusChange={() => refetchWorkOrder()}
                    />
                    <WorkOrderDocuments workOrderId={workOrderId} />
                </div>
            </div>

            {/* Why it stopped — the lead deciding whether to resume needs it here. */}
            {workOrder.current_hold && <WorkOrderHoldBanner hold={workOrder.current_hold as WorkOrderHold} />}
            <WorkOrderHoldHistory holds={workOrder.hold_history ?? []} />

            {/* Make-up: replace scrap so the order still delivers its good count. Only
                shown when there's a shortfall (the schedule's WO dialog always shows it). */}
            <MakeupPanel workOrderId={workOrderId} onlyWhenShort />

            {/* Process Info */}
            {workOrder.process_info?.name && (
                <p className="text-muted-foreground">
                    Process: {workOrder.process_info.name}
                </p>
            )}

            {/* The tabs get the page's width; documents are a tab. A part picked in the
                Parts tab opens its traveler / documents / 3D beside the list, closable
                (an always-on half-width panel crushed Materials and mostly read "No
                documents found", walk 2026-12-02). */}
            {selectedPart ? (
                <ResizablePanelGroup
                    direction="horizontal"
                    className="w-full rounded-lg border min-h-[calc(100vh-220px)]"
                >
                    <ResizablePanel defaultSize={55} minSize={35} className="p-6">
                        {tabs}
                    </ResizablePanel>
                    <ResizableHandle />
                    <ResizablePanel defaultSize={45} minSize={30} className="p-6">
                        <div className="mb-2 flex justify-end">
                            <Button size="sm" variant="ghost" onClick={() => setSelectedPart(null)}>
                                <X className="mr-1 h-4 w-4" /> Close {selectedPart.ERP_id ?? "part"}
                            </Button>
                        </div>
                        <QaRightPanel workOrder={workOrder} selectedPart={selectedPart} />
                    </ResizablePanel>
                </ResizablePanelGroup>
            ) : (
                <div className="w-full rounded-lg border p-6">
                        {tabs}
                </div>
            )}
        </div>
    );
}
