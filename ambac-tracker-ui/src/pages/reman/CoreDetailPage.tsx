import { RecordHistoryCard } from "@/components/data-management/RecordHistoryCard";
import { RequestAuthorisationButton } from "@/components/reman/RequestAuthorisationButton";
import { ReportButton } from "@/components/reports/ReportButton";
import { useParams, Link, useNavigate } from "@tanstack/react-router";
import { useRetrieveCore } from "@/hooks/useRetrieveCore";
import { useState, type ReactNode } from "react";
import { toast } from "sonner";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { Checkbox } from "@/components/ui/checkbox";
import { AsBuiltCard } from "@/components/reman/AsBuiltCard";
import { CorrectCoreReceiptDialog } from "@/components/reman/CorrectCoreReceiptButton";
import { useCoreLifecycleAction } from "@/hooks/useReleaseCore";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { CustomerAnswerDialog } from "@/components/WorkOrderCoresCard";
import { WorkThisUnit } from "@/components/reman/WorkThisUnit";
import {
    CustomerReleaseDialog, IssueCreditDialog, ReleasedUnitExit, ReopenCoreDialog, ScrapCoreDialog,
    canIssueCredit, canRecordCustomerRelease, canReopenCore, canScrapCore,
} from "@/components/reman/CoreLifecycleActions";
import { ReasonActionButton } from "@/components/common/ReasonActionButton";
import { api } from "@/lib/api/generated";
import { useRetrieveHarvestedComponents } from "@/hooks/useRetrieveHarvestedComponents";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import {
    DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
    SCRAP_REASON_LABEL, coreStageClassName, coreStageLabel, coreStageVariant, scrapsByNonconformance,
} from "@/lib/reman/core-stages";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
} from "@/components/ui/table";
import { enumLabel, formatDate, formatDateTime } from "@/lib/date-only";
import {
    AlertTriangle, ArrowLeft, ChevronDown, DollarSign, HandHeart, Package, PencilLine, RotateCcw, Trash2,
    Undo2, Wrench,
} from "lucide-react";

type MoreKey = "receipt" | "answer" | "credit" | "undoCredit" | "reopen" | "scrap" | "release";

function getConditionVariant(grade: string): "default" | "secondary" | "destructive" | "outline" {
    switch (grade) {
        case 'A': return 'default';
        case 'B': return 'secondary';
        case 'C': return 'outline';
        case 'SCRAP': return 'destructive';
        default: return 'outline';
    }
}


// Keys match the API's casing (upper-case enums).
const conditionLabels: Record<string, string> = {
    'A': 'Grade A — Excellent',
    'B': 'Grade B — Good',
    'C': 'Grade C — Fair',
    'SCRAP': 'Scrap — Not usable',
};

const sourceLabels: Record<string, string> = {
    'CUSTOMER_RETURN': 'Customer Return',
    'PURCHASED': 'Purchased Core',
    'WARRANTY': 'Warranty Return',
    'TRADE_IN': 'Trade-In',
};

export function CoreDetailPage() {
    const { id } = useParams({ from: '/reman/cores/$id' });
    const navigate = useNavigate();
    const { data: core, isLoading, error } = useRetrieveCore(id);
    const { data: componentsData } = useRetrieveHarvestedComponents({ core: id });
    const { has } = usePermissionSet();
    const [dialog, setDialog] = useState<MoreKey | null>(null);
    // A dialog's onOpenChange: closing it clears the page's open dialog.
    const closeUnless = (key: MoreKey) => (open: boolean) => setDialog(open ? key : null);

    if (isLoading) {
        return (
            <div className="container mx-auto space-y-4 p-6">
                <Skeleton className="h-8 w-64" />
                <Skeleton className="h-32 w-full" />
            </div>
        );
    }

    if (error || !core) {
        return (
            <div className="container mx-auto p-6 text-center">
                <p className="text-destructive">Failed to load core details</p>
                <Button variant="outline" className="mt-4" asChild>
                    <Link to="/reman/cores">Back to Cores</Link>
                </Button>
            </div>
        );
    }

    const components = componentsData?.results ?? [];

    // The rarer actions, each offered only where its dialog would be accepted.
    // A released unit's scrap is offered beside Harvest (ReleasedUnitExit), not here.
    const offerScrap = canScrapCore(core, has) && !core.customer_released_at;
    const moreItems: { key: MoreKey; label: string; icon?: ReactNode }[] = [
        ...(core.status === "RECEIVED"
            ? [{ key: "receipt" as const, label: "Correct receipt…", icon: <PencilLine /> }] : []),
        ...(core.returns_to_customer && core.authorisation_answered_at
            && (core.status === "IN_REBUILD" || core.status === "DECLINED")
            ? [{ key: "answer" as const, label: "Correct customer’s answer…", icon: <PencilLine /> }] : []),
        ...(canIssueCredit(core)
            ? [{ key: "credit" as const, label: "Issue credit…", icon: <DollarSign /> }] : []),
        ...(core.core_credit_issued
            ? [{ key: "undoCredit" as const, label: "Undo credit issued…", icon: <Undo2 /> }] : []),
        ...(canReopenCore(core.status, has)
            ? [{ key: "reopen" as const, label: "Reopen core…", icon: <RotateCcw /> }] : []),
        ...(canRecordCustomerRelease(core, has)
            ? [{ key: "release" as const, label: "Customer released it…", icon: <HandHeart /> }] : []),
        ...(offerScrap ? [{ key: "scrap" as const, label: "Scrap…" }] : []),
    ];

    return (
        <div className="container mx-auto space-y-6 p-6">
            {/* Header: the title on one line with the stage under it; the stage's own
                actions beside it, one primary, and the rarer ones under More. */}
            <div className="flex items-start justify-between gap-4">
                <div className="flex shrink-0 items-start gap-3">
                    <Button variant="ghost" size="icon" asChild>
                        <Link to="/reman/cores" aria-label="Back to cores">
                            <ArrowLeft className="h-4 w-4" />
                        </Link>
                    </Button>
                    <div>
                        <h1 className="whitespace-nowrap text-2xl font-bold">Core {core.core_number}</h1>
                        <div className="mt-1 flex flex-wrap items-center gap-2">
                            <span className="text-muted-foreground">{core.core_type_name}</span>
                            <Badge variant={coreStageVariant(core.status)} className={coreStageClassName(core.status)}>
                                {coreStageLabel(core.status)}
                            </Badge>
                            {/* Only repair-and-return is flagged here. Exchange is the
                                mode with no extra obligations, and badging both would
                                make the one that constrains the bench read as routine. */}
                            {core.returns_to_customer && (
                                <Badge variant="outline">Returns to customer</Badge>
                            )}
                        </div>
                    </div>
                </div>
                <div className="flex flex-1 flex-wrap justify-end gap-2">
                    {/* The rebuild plan is the next thing that happens to a torn-down
                        core. Primary unless the release buttons beside it are shown,
                        which then carry the decision. */}
                    {core.status === 'DISASSEMBLED' && (
                        <Button
                            variant={has("release_core") ? "outline" : "default"}
                            onClick={() => navigate({ to: `/reman/cores/${id}/rebuild` })}
                        >
                            <Wrench className="mr-2 h-4 w-4" />
                            Plan rebuild
                        </Button>
                    )}
                    {core.status === 'IN_REBUILD' && core.returns_to_customer && (
                        <RequestAuthorisationButton coreId={id!} coreNumber={core.core_number} variant="outline" size="default" />
                    )}
                    {/* The over-and-above scope sheet for the customer: what work, what
                        parts, and the finding behind each — before sending, and while
                        their answer is awaited. Scope only; pricing is not UQMES's. */}
                    {core.returns_to_customer && (core.status === 'AWAITING_AUTHORISATION'
                        || (core.status === 'IN_REBUILD' && (core.authorisation_needed?.length ?? 0) > 0)) && (
                        <ReportButton reportType="over_and_above_scope" params={{ core_id: id! }}
                            label="Scope for customer" size="default" />
                    )}
                    {core.status === 'AWAITING_AUTHORISATION' && (
                        <>
                            {/* What the customer is being asked to approve, and the finding
                                behind each, is on the plan — beside the answer buttons. */}
                            <Button variant="outline" asChild>
                                <Link to="/reman/cores/$id/rebuild" params={{ id: id! }}>
                                    <Wrench className="mr-2 h-4 w-4" />
                                    Rebuild plan
                                </Link>
                            </Button>
                            <CustomerAnswerActions core={core} />
                        </>
                    )}
                    <WorkThisUnit core={core} />
                    {/* Released by its customer: harvest it (the default) or scrap it whole —
                        only destroy, when its order requires destruction. */}
                    <ReleasedUnitExit core={core} onScrap={() => setDialog("scrap")} />
                    {/* A finished unit is scrapped only through a nonconformance whose SCRAP
                        disposition scraps it (batch 34b). */}
                    {scrapsByNonconformance(core) && core.part && (
                        <Button variant="outline" asChild>
                            <Link to="/quality/ncrs/new" search={{ parts: String(core.part) }}>
                                <AlertTriangle className="mr-2 h-4 w-4" />
                                Raise nonconformance
                            </Link>
                        </Button>
                    )}
                    {core.status === "SCRAPPED" && core.destruction_method && (
                        <ReportButton reportType="certificate_of_destruction" params={{ core_id: id! }}
                            label="Certificate of destruction" size="default" />
                    )}
                    {moreItems.length > 0 && (
                        <DropdownMenu>
                            <DropdownMenuTrigger asChild>
                                <Button variant="outline">
                                    More <ChevronDown className="ml-1 h-3.5 w-3.5 opacity-60" />
                                </Button>
                            </DropdownMenuTrigger>
                            {/* The dialogs render outside the menu, which closes when one opens. */}
                            <DropdownMenuContent align="end" className="w-56">
                                {moreItems.filter((m) => m.key !== "scrap").map((m) => (
                                    <DropdownMenuItem key={m.key} onSelect={() => setDialog(m.key)}>
                                        {m.icon}
                                        {m.label}
                                    </DropdownMenuItem>
                                ))}
                                {offerScrap && (
                                    <>
                                        {moreItems.length > 1 && <DropdownMenuSeparator />}
                                        <DropdownMenuItem variant="destructive" onSelect={() => setDialog("scrap")}>
                                            <Trash2 />
                                            Scrap…
                                        </DropdownMenuItem>
                                    </>
                                )}
                            </DropdownMenuContent>
                        </DropdownMenu>
                    )}
                </div>
            </div>
            <CorrectCoreReceiptDialog core={core} open={dialog === "receipt"} onOpenChange={closeUnless("receipt")} />
            <CorrectAnswerDialog core={core} open={dialog === "answer"} onOpenChange={closeUnless("answer")} />
            <IssueCreditDialog core={core} open={dialog === "credit"} onOpenChange={closeUnless("credit")} />
            {/* A credit recorded by mistake is taken back, with why. */}
            <ReasonActionButton
                open={dialog === "undoCredit"}
                onOpenChange={closeUnless("undoCredit")}
                label="Undo credit issued…"
                title={`Take back the credit recorded for ${core.core_number}?`}
                description="It goes back to not issued. Say why; the reason and your name are kept on the core."
                placeholder="Why — e.g. recorded by mistake, the credit wasn't given"
                confirmLabel="Undo credit issued"
                done="Credit no longer recorded as issued"
                run={(reason) => api.api_Cores_undo_credit_create({ reason }, { params: { id: String(core.id) } })}
            />
            <ReopenCoreDialog core={core} open={dialog === "reopen"} onOpenChange={closeUnless("reopen")} />
            <ScrapCoreDialog core={core} open={dialog === "scrap"} onOpenChange={closeUnless("scrap")} />
            <CustomerReleaseDialog core={core} open={dialog === "release"} onOpenChange={closeUnless("release")} />

            {/* How it ended, when it was scrapped or its customer released it: the
                reason, the release and the destruction record. */}
            {(core.status === "SCRAPPED" || core.customer_released_at) && (
                <Card>
                    <CardHeader>
                        <CardTitle>{core.customer_released_at ? "Released by customer" : "Scrapped"}</CardTitle>
                        {core.customer_released_at && (
                            <CardDescription>
                                Released by {core.customer_release_contact} on {formatDate(core.customer_released_at)}{" "}
                                ({core.customer_release_reference}) — {core.customer_release_outcome}.
                                {core.must_destroy && " Its order requires units not returned to be destroyed."}
                            </CardDescription>
                        )}
                    </CardHeader>
                    <CardContent className="grid gap-4 sm:grid-cols-3">
                        {core.scrap_reason_category && (
                            <div>
                                <p className="text-sm text-muted-foreground">Scrap reason</p>
                                <p>{SCRAP_REASON_LABEL[core.scrap_reason_category] ?? core.scrap_reason_category}</p>
                                {core.scrap_ncr && (
                                    <Link to="/quality/ncrs/$ncrId" params={{ ncrId: String(core.scrap_ncr) }} className="link text-sm">
                                        {core.scrap_ncr_number ?? "View NCR"}
                                    </Link>
                                )}
                            </div>
                        )}
                        {core.scrap_note && (
                            <div className="sm:col-span-2">
                                <p className="text-sm text-muted-foreground">Note</p>
                                <p className="text-sm">{core.scrap_note}</p>
                            </div>
                        )}
                        {core.destruction_method && (
                            <div className="sm:col-span-3">
                                <p className="text-sm text-muted-foreground">Destruction</p>
                                <p className="text-sm">
                                    {enumLabel(core.destruction_method)} on {formatDate(core.destroyed_on)}
                                    {core.destroyed_by_name && ` by ${core.destroyed_by_name}`}
                                    {core.destruction_witness && `, witnessed by ${core.destruction_witness}`}.
                                    {" "}Photos go on the core's attachments.
                                </p>
                            </div>
                        )}
                    </CardContent>
                </Card>
            )}

            <div className="grid gap-6 md:grid-cols-2">
                {/* Core Information */}
                <Card>
                    <CardHeader>
                        <CardTitle>Core Information</CardTitle>
                    </CardHeader>
                    <CardContent className="space-y-4">
                        <div className="grid grid-cols-2 gap-4">
                            <div>
                                <p className="text-sm text-muted-foreground">Core Number</p>
                                <p className="font-mono font-medium">{core.core_number}</p>
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">Serial Number</p>
                                <p className="font-mono">{core.serial_number || "—"}</p>
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">Core Type</p>
                                <p>{core.core_type_name}</p>
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">Condition</p>
                                <Badge variant={getConditionVariant(core.condition_grade)}>
                                    {conditionLabels[core.condition_grade] || core.condition_grade}
                                </Badge>
                            </div>
                        </div>
                        {core.condition_notes && (
                            <div>
                                <p className="text-sm text-muted-foreground">Condition Notes</p>
                                <p className="text-sm">{core.condition_notes}</p>
                            </div>
                        )}
                    </CardContent>
                </Card>

                {/* Source Information */}
                <Card>
                    <CardHeader>
                        <CardTitle>Source & Receipt</CardTitle>
                    </CardHeader>
                    <CardContent className="space-y-4">
                        <div className="grid grid-cols-2 gap-4">
                            <div>
                                <p className="text-sm text-muted-foreground">Source Type</p>
                                <p>{sourceLabels[core.source_type || ''] || core.source_type}</p>
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">Reference</p>
                                <p>{core.source_reference || "—"}</p>
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">Customer</p>
                                <p>{core.customer_name || "—"}</p>
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">For order</p>
                                {core.order ? (
                                    <Link to="/production/orders/$orderId" params={{ orderId: String(core.order) }}
                                          className="link">
                                        {core.order_number ?? "View order"}
                                    </Link>
                                ) : (
                                    <p>—</p>
                                )}
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">Fulfilment</p>
                                <p>
                                    {core.returns_to_customer
                                        ? "Repair & return — this unit goes back"
                                        : "Exchange — a unit from stock"}
                                </p>
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">Received Date</p>
                                <p>{formatDate(core.received_date)}</p>
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">Received By</p>
                                <p>{core.received_by_name || "—"}</p>
                            </div>
                        </div>
                    </CardContent>
                </Card>

                {/* Credit Information */}
                <Card>
                    <CardHeader>
                        <CardTitle>Core Credit</CardTitle>
                    </CardHeader>
                    <CardContent className="space-y-4">
                        <div className="grid grid-cols-2 gap-4">
                            <div>
                                <p className="text-sm text-muted-foreground">Credit Value</p>
                                {core.core_credit_value ? (
                                    <p className="text-xl font-bold">
                                        ${parseFloat(core.core_credit_value).toFixed(2)}
                                    </p>
                                ) : (
                                    <p className="text-muted-foreground">Not set</p>
                                )}
                            </div>
                            <div>
                                <p className="text-sm text-muted-foreground">Credit Status</p>
                                <Badge variant={core.core_credit_issued ? "default" : "secondary"}>
                                    {core.core_credit_issued ? "Issued" : "Pending"}
                                </Badge>
                            </div>
                            {core.core_credit_issued_at && (
                                <div>
                                    <p className="text-sm text-muted-foreground">Issued At</p>
                                    <p>{formatDateTime(core.core_credit_issued_at)}</p>
                                </div>
                            )}
                        </div>
                    </CardContent>
                </Card>

                {/* Work order */}
                <Card>
                    <CardHeader>
                        <CardTitle>Work Order</CardTitle>
                        <CardDescription>
                            The job this unit is on, from teardown through rebuild and back.
                        </CardDescription>
                    </CardHeader>
                    <CardContent>
                        {(core.status === 'RETURNED' || core.status === 'RETURNED_UNREPAIRED') && (
                            <p className="mb-3 text-sm">
                                <span className="text-muted-foreground">Returned </span>
                                {formatDate(core.returned_at)}
                                {core.return_reference && (
                                    <span className="font-mono"> · {core.return_reference}</span>
                                )}
                            </p>
                        )}
                        {core.work_order ? (
                            <div className="flex flex-wrap items-center gap-3">
                                <Link
                                    to="/workorder/$workOrderId/control"
                                    params={{ workOrderId: String(core.work_order) }}
                                    className="font-mono font-medium underline decoration-dotted underline-offset-4"
                                >
                                    {core.work_order_erp_id ?? "View work order"}
                                </Link>
                                {core.work_order_status && (
                                    <Badge variant="secondary">{enumLabel(core.work_order_status)}</Badge>
                                )}
                                {core.status === 'IN_REBUILD' && (
                                    <Button size="sm" variant="outline" asChild>
                                        <Link to="/reman/cores/$id/rebuild" params={{ id: id! }}>
                                            <Wrench className="mr-1 h-4 w-4" />
                                            Rebuild plan
                                        </Link>
                                    </Button>
                                )}
                            </div>
                        ) : (
                            <p className="text-muted-foreground">
                                Not on a work order. Cores join one when teardown starts.
                            </p>
                        )}
                    </CardContent>
                </Card>

                {/* The fifth card spans both columns, so the grid has no empty half.
                    The stage is in the header; this card is the teardown's facts. */}
                <Card className="md:col-span-2">
                    <CardHeader>
                        <CardTitle>Disassembly</CardTitle>
                    </CardHeader>
                    <CardContent>
                        <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
                            <div>
                                <p className="text-sm text-muted-foreground">Components Harvested</p>
                                <p className="text-xl font-bold">{components.length}</p>
                            </div>
                            {core.disassembly_started_at && (
                                <div>
                                    <p className="text-sm text-muted-foreground">Started</p>
                                    <p>{formatDateTime(core.disassembly_started_at)}</p>
                                </div>
                            )}
                            {core.disassembly_completed_at && (
                                <div>
                                    <p className="text-sm text-muted-foreground">Completed</p>
                                    <p>{formatDateTime(core.disassembly_completed_at)}</p>
                                </div>
                            )}
                            {core.disassembled_by_name && (
                                <div>
                                    <p className="text-sm text-muted-foreground">Disassembled By</p>
                                    <p>{core.disassembled_by_name}</p>
                                </div>
                            )}
                        </div>
                    </CardContent>
                </Card>
            </div>

            {/* Harvested Components */}
            <Card>
                <CardHeader>
                    <CardTitle className="flex items-center gap-2">
                        <Package className="h-5 w-5" />
                        Harvested Components ({components.length})
                    </CardTitle>
                    <CardDescription>
                        Components extracted during disassembly
                        {core.returns_to_customer && (
                            // Every component accepted from this core is reserved to it
                            // by construction, so this is derived from the core's own
                            // mode rather than read per-part. Said here because the
                            // parts list is where someone would otherwise assume these
                            // are stock.
                            <>
                                {" — "}
                                <span className="font-medium text-foreground">
                                    reserved to this core
                                </span>
                                , and not available to other work. This unit goes back to
                                its customer, so its parts are theirs.
                            </>
                        )}
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    {components.length === 0 ? (
                        <p className="text-center py-8 text-muted-foreground">
                            No components harvested yet
                        </p>
                    ) : (
                        <Table>
                            <TableHeader>
                                <TableRow>
                                    <TableHead>Component Type</TableHead>
                                    <TableHead>Position</TableHead>
                                    <TableHead>Condition</TableHead>
                                    <TableHead>Status</TableHead>
                                    <TableHead>Part ID</TableHead>
                                    <TableHead>Harvested</TableHead>
                                </TableRow>
                            </TableHeader>
                            <TableBody>
                                {components.map((component: any) => (
                                    <TableRow key={component.id}>
                                        <TableCell className="font-medium">
                                            {component.component_type_name}
                                        </TableCell>
                                        <TableCell>{component.position || "—"}</TableCell>
                                        <TableCell>
                                            <Badge variant={getConditionVariant(component.condition_grade)}>
                                                {enumLabel(component.condition_grade)}
                                            </Badge>
                                        </TableCell>
                                        <TableCell>
                                            {component.is_scrapped ? (
                                                <Badge variant="destructive">Scrapped</Badge>
                                            ) : component.component_part ? (
                                                <Badge variant="default">In Inventory</Badge>
                                            ) : (
                                                <Badge variant="secondary">Pending</Badge>
                                            )}
                                        </TableCell>
                                        <TableCell>
                                            {component.component_part_erp_id ? (
                                                <Link
                                                    to="/details/$model/$id"
                                                    params={{ model: "Parts", id: String(component.component_part) }}
                                                    className="font-mono link"
                                                >
                                                    {component.component_part_erp_id}
                                                </Link>
                                            ) : (
                                                "—"
                                            )}
                                        </TableCell>
                                        <TableCell>
                                            {formatDate(component.disassembled_at)}
                                        </TableCell>
                                    </TableRow>
                                ))}
                            </TableBody>
                        </Table>
                    )}
                </CardContent>
            </Card>
            {core.part && <AsBuiltCard partId={String(core.part)} coreStatus={core.status} />}
            {id && <RecordHistoryCard endpoint="Cores" id={id} model="core" />}
        </div>
    );
}

export default CoreDetailPage;


/** The customer's answer was recorded wrong: put the right one on record, with a reason.
 *  The server refuses once the repair it authorised has started, or a declined unit has
 *  gone back. Both answers stay in the core's notes. */
function CorrectAnswerDialog({ core, open, onOpenChange: setOpen }: {
    core: {
        id: string; core_number?: string; status?: string;
        authorisation_codes?: string[]; declined_repair_codes?: string[];
    };
    open: boolean;
    onOpenChange: (open: boolean) => void;
}) {
    const [reason, setReason] = useState("");
    const lifecycle = useCoreLifecycleAction();
    const wasApproved = core.status === "IN_REBUILD";
    const name = core.core_number ?? "Core";
    // An approval is corrected item by item: the repairs it covered, as recorded.
    const covered = [...new Set([...(core.authorisation_codes ?? []), ...(core.declined_repair_codes ?? [])])].sort();
    const recordedDeclined = (core.declined_repair_codes ?? []).filter((c) => covered.includes(c)).sort();
    const [declined, setDeclined] = useState<string[]>(recordedDeclined);
    const changed = declined.slice().sort().join() !== recordedDeclined.join();
    async function correct(approved: boolean, declinedCodes: string[], said: string) {
        try {
            await lifecycle.mutateAsync({ id: String(core.id), action: "correct_authorisation",
                                          approved, declinedCodes, reason: reason.trim() });
            toast.success(`${name} — answer corrected: ${said}`);
            setOpen(false);
            setReason("");
        } catch {
            // the global mutation handler shows the server's reason
        }
    }
    return (
        <>
            <Dialog open={open} onOpenChange={setOpen}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>Correct the customer&rsquo;s answer · {name}</DialogTitle>
                        <DialogDescription>
                            Recorded as <strong>{wasApproved ? "approved" : "declined"}</strong>. Correcting it to{" "}
                            <strong>{wasApproved ? "declined" : "approved"}</strong>{" "}
                            {wasApproved
                                ? "takes back the repairs that answer approved and sends the unit to Declined."
                                : "resumes the rebuild and approves the repairs that were waiting."}{" "}
                            Both answers stay in the core&rsquo;s notes. Not possible once the authorised repair has started.
                        </DialogDescription>
                    </DialogHeader>
                    {wasApproved && covered.length > 0 && (
                        <div className="space-y-1.5 rounded-md border p-2 text-sm">
                            <p className="text-xs text-muted-foreground">What they approved — untick what they actually declined:</p>
                            {covered.map((code) => (
                                <label key={code} className="flex items-center gap-2">
                                    <Checkbox
                                        aria-label={`Approve ${code}`}
                                        checked={!declined.includes(code)}
                                        onCheckedChange={(v) => setDeclined((d) =>
                                            v === true ? d.filter((c) => c !== code) : [...d, code])}
                                    />
                                    <span className="font-mono text-xs">{code}</span>
                                </label>
                            ))}
                        </div>
                    )}
                    <Textarea rows={3} value={reason} onChange={(e) => setReason(e.target.value)} aria-label="Reason"
                        placeholder="Why — e.g. keyed approved; the customer's email says decline" />
                    <DialogFooter>
                        <Button variant="outline" onClick={() => setOpen(false)} disabled={lifecycle.isPending}>Cancel</Button>
                        {wasApproved && covered.length > 0 && (
                            <Button variant="secondary" disabled={!reason.trim() || !changed || lifecycle.isPending}
                                onClick={() => correct(true, declined, "items changed")}>
                                Correct the items
                            </Button>
                        )}
                        <Button disabled={!reason.trim() || lifecycle.isPending}
                            onClick={() => correct(!wasApproved, [], wasApproved ? "declined" : "approved")}>
                            Correct to {wasApproved ? "declined" : "approved"}
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>
        </>
    );
}

/** Record the customer's answer from the core itself — it waits here, so the action
 *  belongs here as well as on the teardown work order's card. */
function CustomerAnswerActions({ core }: { core: { id: string; core_number?: string } }) {
    const [answering, setAnswering] = useState<boolean | null>(null);
    const lifecycle = useCoreLifecycleAction();
    return (
        <>
            <Button onClick={() => setAnswering(true)} disabled={lifecycle.isPending}>Approved…</Button>
            <Button variant="outline" onClick={() => setAnswering(false)} disabled={lifecycle.isPending}>Declined…</Button>
            {answering !== null && (
                <CustomerAnswerDialog
                    coreIds={[String(core.id)]}
                    title={core.core_number ?? "Core"}
                    approved={answering}
                    pending={lifecycle.isPending}
                    onCancel={() => setAnswering(null)}
                    onConfirm={async ({ declinedByCore, coversLaterByCore, ...fields }) => {
                        try {
                            await lifecycle.mutateAsync({ id: String(core.id), action: "record_authorisation",
                                                          approved: answering,
                                                          declinedCodes: declinedByCore[String(core.id)] ?? [],
                                                          coversLaterCodes: coversLaterByCore[String(core.id)] ?? [],
                                                          ...fields });
                            toast.success(`${core.core_number ?? "Core"} — ${answering ? "answer recorded" : "declined"}`);
                            setAnswering(null);
                        } catch {
                            // the global mutation handler shows the server's reason
                        }
                    }}
                />
            )}
        </>
    );
}
