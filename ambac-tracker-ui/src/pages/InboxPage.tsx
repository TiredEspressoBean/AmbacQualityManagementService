import { useState, useCallback, type ComponentType, type SVGProps } from "react";
import { Link } from "@tanstack/react-router";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
    Dialog,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
} from "@/components/ui/dialog";
import {
    ArrowRight,
    CheckSquare,
    ClipboardList,
    FileSignature,
    PackageSearch,
    Calendar,
    AlertTriangle,
    Clock,
    CalendarDays,
    ChevronDown,
    ChevronRight,
    Check,
    ExternalLink,
    Paperclip,
    FileText,
} from "lucide-react";
import {
    Collapsible,
    CollapsibleContent,
    CollapsibleTrigger,
} from "@/components/ui/collapsible";
import { cn } from "@/lib/utils";
import { toast } from "sonner";

// Hooks
import type { CapaTask } from "@/hooks/useMyCapaTasks";
import type { MyDisposition } from "@/hooks/useMyDispositions";
import type { PendingApproval } from "@/hooks/useMyPendingApprovals";
import { useNeedsYou, type AttentionItem, type AttentionBucket } from "@/hooks/useNeedsYou";
import { getApprovalReferenceUrl } from "@/lib/inbox/approvalLink";
import { Bell } from "lucide-react";
import { useClaimableApprovals } from "@/hooks/useClaimableApprovals";
import { useClaimApproval } from "@/hooks/useClaimApproval";
import { useCompleteCapaTask } from "@/hooks/useCompleteCapaTask";
import { useRetrieveContentTypes } from "@/hooks/useRetrieveContentTypes";
import { useQueryClient } from "@tanstack/react-query";

// Components
import { DocumentUploader } from "@/pages/editors/forms/DocumentUploader";
import {
    SignatureVerification,
    validateSignatureVerification,
    type SignatureVerificationData,
} from "@/components/approval/SignatureVerification";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { formatDate, parseDateOnly } from "@/lib/date-only";
import { matchKey } from "@/lib/query-filters";

// ============================================================================
// TYPES
// ============================================================================

// "attention": any other "Needs you" kind (held lots, late deliveries, your training…) —
// a link to where it's acted on.
type InboxItemType = "capa_task" | "approval" | "disposition" | "attention";
type UrgencyLevel = "overdue" | "due_today" | "due_this_week" | "upcoming";

interface InboxItem {
    id: string;
    numericId: string;
    type: InboxItemType;
    title: string;
    subtitle?: string;  // Secondary info like task type or content object
    description?: string;
    reference: string;
    referenceUrl: string;
    dueDate?: Date;
    assignedTo?: string;  // Who the task is assigned to (for tasks)
    requestedBy?: string; // Who requested approval (for approvals)
    status: string;
    statusDisplay: string;
    isOverdue: boolean;
    createdAt: Date;
    // Original data for mutations
    originalTask?: CapaTask;
    originalApproval?: PendingApproval;
}

// ============================================================================
// DATA TRANSFORMATION
// ============================================================================

function transformCapaTask(task: CapaTask): InboxItem {
    return {
        id: `task-${task.id}`,
        numericId: task.id,
        type: "capa_task",
        title: task.description || "Untitled Task",
        subtitle: task.task_type_display,  // "Corrective Action", "Preventive Action"
        description: task.capa_info?.description,
        reference: task.capa_info?.capa_number || `CAPA #${task.capa}`,
        referenceUrl: `/quality/capas/${task.capa}`,
        dueDate: task.due_date ? parseDateOnly(task.due_date) : undefined,
        assignedTo: task.assigned_to_info?.full_name || task.assigned_to_info?.username,
        status: task.status,
        statusDisplay: task.status_display,
        isOverdue: task.is_overdue,
        createdAt: new Date(task.created_at),
        originalTask: task,
    };
}

function transformApproval(approval: PendingApproval): InboxItem {
    // Calculate is_overdue from due_date
    const isOverdue = approval.due_date
        ? new Date(approval.due_date) < new Date()
        : false;

    return {
        id: `approval-${approval.id}`,
        numericId: approval.id,
        type: "approval",
        title: approval.content_object_info?.str || approval.reason || "Approval Request",
        subtitle: approval.approval_type_display,  // "CAPA Approval", "Document Approval"
        reference: approval.approval_number,
        referenceUrl: getApprovalReferenceUrl(approval),
        dueDate: approval.due_date ? new Date(approval.due_date) : undefined,
        requestedBy: approval.requested_by_info?.full_name || approval.requested_by_info?.username,
        status: approval.status,
        statusDisplay: approval.status_display,
        isOverdue,
        createdAt: new Date(approval.requested_at),
        originalApproval: approval,
    };
}

function transformDisposition(disp: MyDisposition): InboxItem {
    const dueDate = disp.due_date ? parseDateOnly(disp.due_date) : undefined;
    const isOverdue = dueDate ? dueDate < new Date() : false;
    return {
        id: `disposition-${disp.id}`,
        numericId: disp.id,
        type: "disposition",
        title: disp.description || "Quarantine disposition",
        // Its NCR first: several rows can be one NCR's parts.
        subtitle: [disp.ncr_number, disp.severity_display || disp.severity].filter(Boolean).join(" · ") || undefined,
        reference: disp.disposition_number ?? "",
        referenceUrl: `/production/dispositions/${disp.id}/edit`,
        dueDate,
        status: disp.current_state ?? "OPEN",
        statusDisplay: disp.current_state === "IN_PROGRESS" ? "In Progress" : "Open",
        isOverdue,
        // The serializer doesn't expose created_at; unused for dispositions
        // (grouping/sorting run on dueDate).
        createdAt: new Date(0),
    };
}

// ============================================================================
// HELPERS
// ============================================================================

/** Any other "Needs you" kind: a row that links to where it's acted on. */
function transformAttention(item: AttentionItem): InboxItem {
    const dueDate = item.due ? parseDateOnly(item.due) : undefined;
    return {
        id: `${item.kind}-${item.object_id}`,
        numericId: item.object_id,
        type: "attention",
        title: item.title,
        description: item.detail || undefined,
        reference: "",
        referenceUrl: item.link,
        dueDate,
        status: "",
        statusDisplay: ATTENTION_LABELS[item.kind] ?? "Needs you",
        isOverdue: dueDate ? dueDate < new Date(new Date().toDateString()) : false,
        createdAt: new Date(),
    };
}

const ATTENTION_LABELS: Record<string, string> = {
    held_lot: "Lot on hold",
    awaiting_inspection: "To inspect",
    late_delivery: "Late delivery",
    training_due: "Your training",
};

/** One "Needs you" item as an Inbox row: the three kinds the Inbox always had keep
 *  their full rows (record = the same object their own endpoints return). */
function toInboxItem(item: AttentionItem): InboxItem {
    if (item.kind === "capa_task" && item.record) return transformCapaTask(item.record as unknown as CapaTask);
    if (item.kind === "approval" && item.record) return transformApproval(item.record as unknown as PendingApproval);
    if (item.kind === "disposition" && item.record) return transformDisposition(item.record as unknown as MyDisposition);
    return transformAttention(item);
}

const BUCKET_TO_URGENCY: Record<AttentionBucket, UrgencyLevel> = {
    overdue: "overdue", due_today: "due_today", this_week: "due_this_week", upcoming: "upcoming",
};

function formatDueDate(dueDate?: Date, isOverdue?: boolean): string {
    if (!dueDate) return "No due date";

    const now = new Date();
    const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const diffDays = Math.floor((dueDate.getTime() - startOfToday.getTime()) / (24 * 60 * 60 * 1000));

    if (isOverdue || diffDays < 0) {
        const overdueDays = Math.abs(diffDays);
        return overdueDays === 1 ? "1 day overdue" : `${overdueDays} days overdue`;
    }
    if (diffDays === 0) return "Due today";
    if (diffDays === 1) return "Due tomorrow";
    if (diffDays <= 7) return `Due in ${diffDays} days`;
    return `Due ${formatDate(dueDate)}`;
}

// ============================================================================
// CONFIG
// ============================================================================

type IconComponent = ComponentType<SVGProps<SVGSVGElement> & { className?: string }>;

const urgencyConfig: Record<UrgencyLevel, { label: string; icon: IconComponent; className: string }> = {
    overdue: { label: "Overdue", icon: AlertTriangle, className: "text-destructive" },
    due_today: { label: "Due Today", icon: Clock, className: "text-amber-600" },
    due_this_week: { label: "This Week", icon: CalendarDays, className: "text-blue-600" },
    upcoming: { label: "Upcoming", icon: Calendar, className: "text-muted-foreground" },
};

const typeConfig: Record<InboxItemType, { icon: IconComponent; bgColor: string; iconColor: string }> = {
    capa_task: { icon: ClipboardList, bgColor: "bg-primary/10", iconColor: "text-primary" },
    approval: { icon: FileSignature, bgColor: "bg-amber-100 dark:bg-amber-900/30", iconColor: "text-amber-700 dark:text-amber-400" },
    disposition: { icon: PackageSearch, bgColor: "bg-red-100 dark:bg-red-900/30", iconColor: "text-red-700 dark:text-red-400" },
    attention: { icon: Bell, bgColor: "bg-muted", iconColor: "text-muted-foreground" },
};

// ============================================================================
// MODALS
// ============================================================================

function CompleteTaskModal({
    open,
    onOpenChange,
    item,
    onComplete,
    isSubmitting,
}: {
    open: boolean;
    onOpenChange: (open: boolean) => void;
    item: InboxItem;
    onComplete: (data: { notes: string; signature_data?: string; password?: string }) => void;
    isSubmitting: boolean;
}) {
    const [notes, setNotes] = useState("");
    const [showUploader, setShowUploader] = useState(false);
    const [signatureVerification, setSignatureVerification] = useState<SignatureVerificationData>({
        signature_data: "",
        password: "",
        confirmed: false,
    });
    const [error, setError] = useState<string | null>(null);

    // Get content type ID for CapaTasks
    const { data: contentTypes } = useRetrieveContentTypes({});
    const contentTypesList = Array.isArray(contentTypes) ? contentTypes : [];
    const capaTasksContentType = contentTypesList?.find(
        (ct: any) => ct.model === "capatasks" && ct.app_label === "Tracker"
    );

    const existingDocs = item.originalTask?.documents_info;
    const requiresSignature = item.originalTask?.requires_signature ?? false;

    const handleSignatureChange = useCallback((data: SignatureVerificationData) => {
        setSignatureVerification(data);
    }, []);

    const handleSubmit = () => {
        setError(null);

        // Validate signature requirements
        if (requiresSignature) {
            const validationError = validateSignatureVerification(signatureVerification);
            if (validationError) {
                setError(validationError);
                return;
            }
        }

        onComplete({
            notes,
            signature_data: requiresSignature ? signatureVerification.signature_data : undefined,
            password: requiresSignature ? signatureVerification.password : undefined,
        });

        // Reset form
        setNotes("");
        setSignatureVerification({ signature_data: "", password: "", confirmed: false });
        setShowUploader(false);
        setError(null);
    };

    const handleClose = () => {
        setNotes("");
        setSignatureVerification({ signature_data: "", password: "", confirmed: false });
        setShowUploader(false);
        setError(null);
        onOpenChange(false);
    };

    return (
        <Dialog open={open} onOpenChange={(open) => !open && handleClose()}>
            <DialogContent className="max-w-lg max-h-[90vh] overflow-y-auto">
                <DialogHeader>
                    <DialogTitle>Complete Task</DialogTitle>
                    <DialogDescription>
                        Mark this task as complete and add any notes about what was done.
                        {requiresSignature && (
                            <span className="block mt-1 text-amber-600">
                                This task requires signature verification.
                            </span>
                        )}
                    </DialogDescription>
                </DialogHeader>

                <div className="space-y-4 py-4">
                    <div className="space-y-2">
                        <Label className="text-muted-foreground">Task</Label>
                        <p className="font-medium">{item.title}</p>
                        <p className="text-sm text-muted-foreground">{item.reference}</p>
                    </div>

                    <div className="space-y-2">
                        <Label htmlFor="completion-notes">Completion Notes</Label>
                        <Textarea
                            id="completion-notes"
                            placeholder="Describe what was done to complete this task..."
                            value={notes}
                            onChange={(e) => setNotes(e.target.value)}
                            rows={4}
                        />
                    </div>

                    {/* Existing Documents */}
                    {existingDocs && existingDocs.count > 0 && (
                        <div className="space-y-2">
                            <Label className="flex items-center gap-2">
                                <Paperclip className="h-4 w-4" />
                                Attached Evidence ({existingDocs.count})
                            </Label>
                            <div className="space-y-1">
                                {existingDocs.items.map((doc) => (
                                    <a
                                        key={doc.id}
                                        href={doc.file_url}
                                        target="_blank"
                                        rel="noopener noreferrer"
                                        className="flex items-center gap-2 text-sm text-primary hover:underline"
                                    >
                                        <FileText className="h-3 w-3" />
                                        {doc.file_name}
                                    </a>
                                ))}
                            </div>
                        </div>
                    )}

                    {/* Document Upload Section */}
                    <div className="space-y-2 border-t pt-4">
                        {!showUploader ? (
                            <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                onClick={() => setShowUploader(true)}
                                className="gap-2"
                            >
                                <Paperclip className="h-4 w-4" />
                                Attach Evidence
                            </Button>
                        ) : capaTasksContentType ? (
                            <div className="space-y-2">
                                <div className="flex items-center justify-between">
                                    <Label>Upload Evidence</Label>
                                    <Button
                                        type="button"
                                        variant="ghost"
                                        size="sm"
                                        onClick={() => setShowUploader(false)}
                                    >
                                        Cancel
                                    </Button>
                                </div>
                                <DocumentUploader
                                    objectId={item.numericId}
                                    contentType={capaTasksContentType.id.toString()}
                                />
                            </div>
                        ) : (
                            <p className="text-sm text-muted-foreground">
                                Loading document upload...
                            </p>
                        )}
                    </div>

                    {/* Signature Verification Section (only if required) */}
                    {requiresSignature && (
                        <div className="border-t pt-4">
                            <SignatureVerification
                                onChange={handleSignatureChange}
                                confirmationText="I confirm this is my signature and I have completed all required actions for this task."
                                passwordHelpText="Your password is required to verify your identity for this completion."
                                error={error}
                            />
                        </div>
                    )}

                    {/* Error message (only show if no signature section, otherwise it shows in SignatureVerification) */}
                    {!requiresSignature && error && (
                        <Alert variant="destructive">
                            <AlertDescription>{error}</AlertDescription>
                        </Alert>
                    )}
                </div>

                <DialogFooter>
                    <Button variant="outline" onClick={handleClose} disabled={isSubmitting}>
                        Cancel
                    </Button>
                    <Button onClick={handleSubmit} disabled={isSubmitting}>
                        {isSubmitting ? "Completing..." : "Complete Task"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

// ============================================================================
// INBOX ITEM CARD
// ============================================================================

function InboxItemCard({ item }: { item: InboxItem }) {
    const [showCompleteModal, setShowCompleteModal] = useState(false);

    const queryClient = useQueryClient();
    const completeTask = useCompleteCapaTask();

    const typeInfo = typeConfig[item.type];
    const TypeIcon = typeInfo.icon;

    const handleCompleteTask = (data: { notes: string; signature_data?: string; password?: string }) => {
        completeTask.mutate(
            {
                id: item.numericId,
                data: { completion_notes: data.notes },
            },
            {
                onSuccess: () => {
                    toast.success(`Task completed: ${item.title}`);
                    setShowCompleteModal(false);
                    queryClient.invalidateQueries(matchKey(["capa-my-tasks"]));
                    queryClient.invalidateQueries(matchKey(["needs-you"]));
                },
                onError: (error: any) => {
                    const message = error?.response?.data?.error || "Failed to complete task";
                    toast.error(message);
                    console.error(error);
                },
            }
        );
    };

    const isSubmitting = completeTask.isPending;

    return (
        <>
            <div className="flex gap-4 p-4 border rounded-lg hover:bg-muted/50 transition-colors">
                {/* Icon */}
                <div className={cn(
                    "flex h-10 w-10 shrink-0 items-center justify-center rounded-lg mt-0.5",
                    typeInfo.bgColor
                )}>
                    <TypeIcon className={cn("h-5 w-5", typeInfo.iconColor)} />
                </div>

                {/* Content */}
                <div className="flex-1 min-w-0 space-y-1">
                    {/* Title row with subtitle badge */}
                    <div className="flex items-center gap-2 flex-wrap">
                        <span className="font-medium line-clamp-1">{item.title}</span>
                        {item.subtitle && (
                            <Badge variant="outline" className="text-xs shrink-0">
                                {item.subtitle}
                            </Badge>
                        )}
                        <span className="text-sm font-mono text-muted-foreground ml-auto shrink-0">
                            {item.reference}
                        </span>
                    </div>

                    {/* Description - for tasks, show CAPA description */}
                    {item.description && (
                        <p className="text-sm text-muted-foreground line-clamp-1">
                            {item.description}
                        </p>
                    )}

                    {/* Meta row */}
                    <div className="flex items-center gap-4 text-xs text-muted-foreground">
                        {item.assignedTo && (
                            <span>assigned to {item.assignedTo}</span>
                        )}
                        {item.requestedBy && (
                            <span>from {item.requestedBy}</span>
                        )}
                        <Badge
                            variant="secondary"
                            className={cn(
                                "text-xs",
                                item.status === "IN_PROGRESS" && "bg-blue-100 text-blue-800",
                                item.status === "PENDING" && "bg-yellow-100 text-yellow-800",
                            )}
                        >
                            {item.statusDisplay}
                        </Badge>
                        {item.dueDate && (
                            <span className={cn(
                                "flex items-center gap-1 ml-auto",
                                item.isOverdue && "text-destructive font-medium"
                            )}>
                                <Calendar className="h-3 w-3" />
                                {formatDueDate(item.dueDate, item.isOverdue)}
                            </span>
                        )}
                    </div>
                </div>

                {/* Actions */}
                <div className="flex items-center gap-2 shrink-0">
                    <Button size="sm" variant="ghost" className="h-8 gap-1 text-muted-foreground" asChild>
                        <Link to={item.referenceUrl}>
                            <ExternalLink className="h-3 w-3" />
                            View
                        </Link>
                    </Button>
                    {item.type === "approval" ? (
                        <Button
                            size="sm"
                            variant="default"
                            className="h-8 gap-1"
                            asChild
                        >
                            <Link to={item.referenceUrl}>
                                <FileSignature className="h-3 w-3" />
                                Review
                            </Link>
                        </Button>
                    ) : item.type === "attention" ? null : item.type === "disposition" ? (
                        // Dispositions resolve on their own workflow surface
                        // (disposition type, containment, verification) — route.
                        <Button size="sm" variant="default" className="h-8 gap-1" asChild>
                            <Link to={item.referenceUrl}>
                                <PackageSearch className="h-3 w-3" />
                                Disposition
                            </Link>
                        </Button>
                    ) : (
                        <Button
                            size="sm"
                            variant="outline"
                            className="h-8 gap-1"
                            onClick={() => setShowCompleteModal(true)}
                            disabled={isSubmitting}
                        >
                            <Check className="h-3 w-3" />
                            Complete
                        </Button>
                    )}
                </div>
            </div>

            {/* Modals */}
            <CompleteTaskModal
                open={showCompleteModal}
                onOpenChange={setShowCompleteModal}
                item={item}
                onComplete={handleCompleteTask}
                isSubmitting={completeTask.isPending}
            />
        </>
    );
}

// ============================================================================
// URGENCY SECTION
// ============================================================================

function UrgencySection({
    urgency,
    items,
    defaultOpen = true,
}: {
    urgency: UrgencyLevel;
    items: InboxItem[];
    defaultOpen?: boolean;
}) {
    const [isOpen, setIsOpen] = useState(defaultOpen);
    const config = urgencyConfig[urgency];
    const Icon = config.icon;

    if (items.length === 0) return null;

    return (
        <Collapsible open={isOpen} onOpenChange={setIsOpen}>
            <CollapsibleTrigger className="flex items-center gap-2 w-full py-2 hover:bg-muted/50 rounded-md px-2 -mx-2">
                {isOpen ? (
                    <ChevronDown className="h-4 w-4 text-muted-foreground" />
                ) : (
                    <ChevronRight className="h-4 w-4 text-muted-foreground" />
                )}
                <Icon className={cn("h-4 w-4", config.className)} />
                <span className={cn("font-medium text-sm", config.className)}>
                    {config.label}
                </span>
                <Badge variant="secondary" className="ml-auto">
                    {items.length}
                </Badge>
            </CollapsibleTrigger>
            <CollapsibleContent className="space-y-2 pt-2">
                {items.map(item => (
                    <InboxItemCard key={item.id} item={item} />
                ))}
            </CollapsibleContent>
        </Collapsible>
    );
}

// ============================================================================
// AVAILABLE TO CLAIM
// ============================================================================

/** Group-routed approvals nobody has picked up. Group assignment means "any
 *  member may respond" — so these sit in every member's queue while everyone
 *  assumes someone else is signing. Accept converts shared eligibility into
 *  individual ownership and the item moves into "my approvals". */
function ClaimableStrip() {
    const { data: claimable = [] } = useClaimableApprovals();
    const claim = useClaimApproval();

    if (claimable.length === 0) return null;

    return (
        <div className="rounded-lg border border-dashed p-3">
            <p className="text-xs text-muted-foreground">
                Available to claim — your group is eligible, nobody has it yet:
            </p>
            <div className="mt-2 space-y-1">
                {claimable.map((c) => (
                    <div key={c.id} className="flex items-center gap-3 rounded-md border p-2.5">
                        <ArrowRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                        <span className="min-w-0 flex-1">
                            <span className="block truncate text-sm">
                                {c.reason || c.approval_type}
                            </span>
                            <span className="block text-xs text-muted-foreground">
                                <span className="font-mono">{c.approval_number}</span>
                                {c.due_date ? ` · due ${formatDate(c.due_date)}` : ""}
                            </span>
                        </span>
                        <Button
                            size="sm" variant="outline" className="h-8 shrink-0"
                            disabled={claim.isPending}
                            onClick={() =>
                                claim.mutate(c.id, {
                                    onSuccess: () => toast.success("Claimed — moved to your approvals."),
                                    onError: () => toast.error("Could not claim (someone may have beaten you to it)."),
                                })
                            }
                        >
                            Accept
                        </Button>
                    </div>
                ))}
            </div>
        </div>
    );
}

// ============================================================================
// LOADING & EMPTY STATES
// ============================================================================

function LoadingSkeleton() {
    return (
        <div className="space-y-4">
            {[1, 2, 3].map((i) => (
                <div key={i} className="flex gap-4 p-4 border rounded-lg">
                    <Skeleton className="h-10 w-10 rounded-lg" />
                    <div className="flex-1 space-y-2">
                        <Skeleton className="h-4 w-3/4" />
                        <Skeleton className="h-3 w-1/2" />
                        <Skeleton className="h-3 w-1/4" />
                    </div>
                    <Skeleton className="h-8 w-20" />
                </div>
            ))}
        </div>
    );
}

function EmptyState() {
    return (
        <div className="flex flex-col items-center justify-center py-16 text-center">
            <CheckSquare className="h-12 w-12 text-muted-foreground/30 mb-4" />
            <h3 className="text-lg font-medium text-muted-foreground">All clear!</h3>
            <p className="text-sm text-muted-foreground/70 mt-1">
                You have no pending tasks or approvals.
            </p>
        </div>
    );
}

// ============================================================================
// MAIN COMPONENT
// ============================================================================

export function InboxPage() {
    // One definition of "needs me" (GET /api/NeedsYou/) — the home card reads the same.
    // The server buckets by the plant's today; the Inbox keeps them as given.
    const { data, isLoading, error: hasError } = useNeedsYou();
    const grouped: Record<UrgencyLevel, InboxItem[]> = {
        overdue: [], due_today: [], due_this_week: [], upcoming: [],
    };
    for (const bucket of Object.keys(BUCKET_TO_URGENCY) as AttentionBucket[]) {
        // Overdue is the server's call (the plant's today), not the browser's clock.
        grouped[BUCKET_TO_URGENCY[bucket]] = (data?.[bucket] ?? [])
            .map((i) => ({ ...toInboxItem(i), isOverdue: bucket === "overdue" }));
    }
    const items = Object.values(grouped).flat();

    const overdueCount = grouped.overdue.length;
    const totalCount = items.length;
    const capaTaskCount = items.filter((i) => i.type === "capa_task").length;
    const approvalCount = items.filter((i) => i.type === "approval").length;
    const dispositionCount = items.filter((i) => i.type === "disposition").length;
    const otherCount = items.filter((i) => i.type === "attention").length;

    if (hasError) {
        return (
            <div className="container mx-auto p-6 max-w-4xl">
                <div className="text-center py-12">
                    <p className="text-destructive">Failed to load inbox items</p>
                </div>
            </div>
        );
    }

    return (
        <div className="container mx-auto p-6 max-w-4xl">
            {/* Header */}
            <div className="mb-6">
                <h1 className="text-2xl font-bold">Inbox</h1>
                <p className="text-muted-foreground">
                    {isLoading
                        ? "Loading..."
                        : totalCount === 0
                            ? "You're all caught up!"
                            : overdueCount > 0
                                ? `${overdueCount} overdue, ${totalCount} total items`
                                : `${totalCount} item${totalCount !== 1 ? "s" : ""} requiring attention`
                    }
                </p>
            </div>

            {/* Tabs for filtering */}
            <Tabs defaultValue="all" className="space-y-6">
                <TabsList>
                    <TabsTrigger value="all" className="gap-2">
                        All
                        <Badge variant="secondary">{totalCount}</Badge>
                    </TabsTrigger>
                    <TabsTrigger value="tasks" className="gap-2">
                        <ClipboardList className="h-4 w-4" />
                        Tasks
                        <Badge variant="secondary">{capaTaskCount}</Badge>
                    </TabsTrigger>
                    <TabsTrigger value="approvals" className="gap-2">
                        <FileSignature className="h-4 w-4" />
                        Approvals
                        <Badge variant="secondary">{approvalCount}</Badge>
                    </TabsTrigger>
                    <TabsTrigger value="dispositions" className="gap-2">
                        <PackageSearch className="h-4 w-4" />
                        Dispositions
                        <Badge variant="secondary">{dispositionCount}</Badge>
                    </TabsTrigger>
                    <TabsTrigger value="other" className="gap-2">
                        <Bell className="h-4 w-4" />
                        Other
                        <Badge variant="secondary">{otherCount}</Badge>
                    </TabsTrigger>
                </TabsList>

                <TabsContent value="all" className="space-y-4">
                    {isLoading ? (
                        <LoadingSkeleton />
                    ) : (
                        <>
                            <ClaimableStrip />
                            {totalCount === 0 ? (
                                <EmptyState />
                            ) : (
                                <>
                                    <UrgencySection urgency="overdue" items={grouped.overdue} />
                                    <UrgencySection urgency="due_today" items={grouped.due_today} />
                                    <UrgencySection urgency="due_this_week" items={grouped.due_this_week} />
                                    <UrgencySection urgency="upcoming" items={grouped.upcoming} defaultOpen={false} />
                                </>
                            )}
                        </>
                    )}
                </TabsContent>

                <TabsContent value="tasks" className="space-y-4">
                    {isLoading ? (
                        <LoadingSkeleton />
                    ) : capaTaskCount === 0 ? (
                        <EmptyState />
                    ) : (
                        <>
                            <UrgencySection urgency="overdue" items={grouped.overdue.filter(i => i.type === "capa_task")} />
                            <UrgencySection urgency="due_today" items={grouped.due_today.filter(i => i.type === "capa_task")} />
                            <UrgencySection urgency="due_this_week" items={grouped.due_this_week.filter(i => i.type === "capa_task")} />
                            <UrgencySection urgency="upcoming" items={grouped.upcoming.filter(i => i.type === "capa_task")} defaultOpen={false} />
                        </>
                    )}
                </TabsContent>

                <TabsContent value="approvals" className="space-y-4">
                    {isLoading ? (
                        <LoadingSkeleton />
                    ) : (
                        <>
                            <ClaimableStrip />
                            {approvalCount === 0 ? (
                                <EmptyState />
                            ) : (
                                <>
                                    <UrgencySection urgency="overdue" items={grouped.overdue.filter(i => i.type === "approval")} />
                                    <UrgencySection urgency="due_today" items={grouped.due_today.filter(i => i.type === "approval")} />
                                    <UrgencySection urgency="due_this_week" items={grouped.due_this_week.filter(i => i.type === "approval")} />
                                    <UrgencySection urgency="upcoming" items={grouped.upcoming.filter(i => i.type === "approval")} defaultOpen={false} />
                                </>
                            )}
                        </>
                    )}
                </TabsContent>

                <TabsContent value="dispositions" className="space-y-4">
                    {isLoading ? (
                        <LoadingSkeleton />
                    ) : dispositionCount === 0 ? (
                        <EmptyState />
                    ) : (
                        <>
                            <UrgencySection urgency="overdue" items={grouped.overdue.filter(i => i.type === "disposition")} />
                            <UrgencySection urgency="due_today" items={grouped.due_today.filter(i => i.type === "disposition")} />
                            <UrgencySection urgency="due_this_week" items={grouped.due_this_week.filter(i => i.type === "disposition")} />
                            <UrgencySection urgency="upcoming" items={grouped.upcoming.filter(i => i.type === "disposition")} defaultOpen={false} />
                        </>
                    )}
                </TabsContent>

                {/* Everything else waiting on you: lots, deliveries, your training… */}
                <TabsContent value="other" className="space-y-4">
                    {isLoading ? (
                        <LoadingSkeleton />
                    ) : otherCount === 0 ? (
                        <EmptyState />
                    ) : (
                        <>
                            <UrgencySection urgency="overdue" items={grouped.overdue.filter(i => i.type === "attention")} />
                            <UrgencySection urgency="due_today" items={grouped.due_today.filter(i => i.type === "attention")} />
                            <UrgencySection urgency="due_this_week" items={grouped.due_this_week.filter(i => i.type === "attention")} />
                            <UrgencySection urgency="upcoming" items={grouped.upcoming.filter(i => i.type === "attention")} defaultOpen={false} />
                        </>
                    )}
                </TabsContent>
            </Tabs>
        </div>
    );
}
