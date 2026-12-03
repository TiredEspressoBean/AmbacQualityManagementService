import { useRetrieveAuditLogEntries, auditLogOptions } from "@/hooks/useRetrieveAuditLogEntries";
import { ModelEditorPage, createColumnHelper } from "@/pages/editors/ModelEditorPage";
import { formatDistanceToNow } from "date-fns";
import { formatDateTime } from "@/lib/date-only";
import { Link } from "@tanstack/react-router";
import { Badge } from "@/components/ui/badge";
import { cn } from "@/lib/utils";
import type { QueryClient } from "@tanstack/react-query";
import { Plus, Pencil, Trash2, Eye } from "lucide-react";
import type { Schema } from "@/lib/api/types";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { renderChanges as renderAuditChanges } from "@/pages/detail pages/AuditTrail";

const col = createColumnHelper<Schema<"AuditLog">>();

// Default params for prefetching
const DEFAULT_LIST_PARAMS = {
    offset: 0,
    limit: 25,
    ordering: "-timestamp",
    search: "",
};

// Prefetch function for route loader
export const prefetchAuditLogEditor = (queryClient: QueryClient) => {
    queryClient.prefetchQuery(auditLogOptions(DEFAULT_LIST_PARAMS));
};

// Custom wrapper hook that properly passes filters
function useAuditLogList({
    offset,
    limit,
    ordering,
    search,
    filters,
}: {
    offset: number;
    limit: number;
    ordering?: string;
    search?: string;
    filters?: Record<string, string>;
}) {
    const queries: Parameters<typeof useRetrieveAuditLogEntries>[0] = { offset, limit, ...filters };
    if (ordering !== undefined) queries.ordering = ordering;
    if (search !== undefined) queries.search = search;
    return useRetrieveAuditLogEntries(queries);
}

// Map content_type_name to route model names
const CONTENT_TYPE_TO_MODEL: Record<string, string> = {
    order: "Orders",
    orders: "Orders",
    part: "Parts",
    parts: "Parts",
    workorder: "WorkOrders",
    work_order: "WorkOrders",
    process: "Processes",
    processes: "Processes",
    step: "Steps",
    steps: "Steps",
    parttype: "PartTypes",
    part_type: "PartTypes",
    equipment: "Equipment",
    equipmenttype: "EquipmentTypes",
    equipment_type: "EquipmentTypes",
    errortype: "ErrorTypes",
    error_type: "ErrorTypes",
    documents: "Documents",
    document: "Documents",
    company: "Companies",
    companies: "Companies",
    user: "User",
    capa: "CAPAs",
    qualityreport: "QualityReports",
    quality_report: "QualityReports",
    errorreport: "QualityReports",
    error_report: "QualityReports",
    threedmodel: "ThreeDModels",
    three_d_model: "ThreeDModels",
    samplingrule: "SamplingRules",
    sampling_rule: "SamplingRules",
    samplingruleset: "SamplingRuleSets",
    sampling_rule_set: "SamplingRuleSets",
    approvaltemplate: "ApprovalTemplates",
    approval_template: "ApprovalTemplates",
};

// Generate link to the object if possible
function getObjectLink(entry: any): string | null {
    if (!entry.content_type_name || !entry.object_pk) return null;

    const normalized = entry.content_type_name.toLowerCase().replace(/\s+/g, "");
    const modelName = CONTENT_TYPE_TO_MODEL[normalized];

    if (!modelName) return null;

    return `/details/${modelName}/${entry.object_pk}`;
}

// Action badge component for audit log actions
function ActionBadge({ action }: { action: number }) {
    const config = {
        // Theme tokens, not palette classes with dark: variants (ruling 2026-12-02).
        0: { label: "Created", icon: Plus, className: "bg-success/15 text-success border-success/40" },
        1: { label: "Updated", icon: Pencil, className: "bg-primary/10 text-foreground border-primary/30" },
        2: { label: "Deleted", icon: Trash2, className: "bg-destructive/15 text-destructive border-destructive/40" },
        3: { label: "Accessed", icon: Eye, className: "bg-muted text-muted-foreground border-border" },
    }[action] ?? { label: "Unknown", icon: Eye, className: "bg-muted text-muted-foreground border-border" };

    const Icon = config.icon;

    return (
        <Badge
            variant="outline"
            className={cn("inline-flex items-center gap-1 text-xs px-2 py-1 font-medium", config.className)}
        >
            <Icon className="h-3 w-3" />
            {config.label}
        </Badge>
    );
}

// Render the object cell with optional link
function ObjectCell({ entry }: { entry: any }) {
    const link = getObjectLink(entry);
    // The model in words ("Step execution"), from the API's label.
    const kind = entry.content_type_label || entry.content_type_name;
    const display = kind
        ? `${kind}: ${entry.object_repr}`
        : entry.object_repr ?? `#${entry.object_pk}`;

    // Two lines at most, the full name on hover: the Changes column gets the room.
    if (link && entry.action !== 2) {
        // Don't link deleted objects
        return (
            <Link
                to={link}
                title={display}
                className="line-clamp-2 max-w-60 font-medium text-primary hover:underline"
            >
                {display}
            </Link>
        );
    }

    return (
        <span title={display}
            className={`line-clamp-2 max-w-60 ${entry.action === 2 ? "text-muted-foreground line-through" : ""}`}>
            {display}
        </span>
    );
}

export function AuditLogViewerPage() {
    // Exporting the audit trail is its own permission (export_auditlog); the server
    // refuses it too, and logs every export.
    const canExport = usePermissionSet().has("export_auditlog");
    return (
        <ModelEditorPage
            title="Audit Log"
            modelName="AuditLog"
            showDetailsLink={true}
            disableExport={!canExport}
            useList={useAuditLogList}
            sortOptions={[
                { label: "Most Recent", value: "-timestamp" },
                { label: "Oldest First", value: "timestamp" },
                { label: "User (A-Z)", value: "actor" },
                { label: "User (Z-A)", value: "-actor" },
            ]}
            columns={[
                col({
                    header: "Time",
                    priority: 1,
                    // One line, the exact time on hover: two stacked lines in a narrow
                    // column wrapped to seven (walk 2026-12-03).
                    renderCell: (entry) => (
                        <span className="whitespace-nowrap text-sm" title={formatDateTime(entry.timestamp)}>
                            {formatDistanceToNow(new Date(entry.timestamp), { addSuffix: true })}
                        </span>
                    ),
                }),
                col({
                    header: "User",
                    priority: 1,
                    renderCell: (entry) => (
                        <span className="font-medium">
                            {entry.actor_info?.username || entry.actor || "System"}
                        </span>
                    ),
                }),
                col({
                    header: "Action",
                    priority: 1,
                    renderCell: (entry) => <ActionBadge action={entry.action} />,
                }),
                col({
                    header: "Object",
                    priority: 2,
                    renderCell: (entry) => <ObjectCell entry={entry} />,
                }),
                col({
                    header: "Changes",
                    priority: 3,
                    // The same words as a record's history (changes_display: foreign keys
                    // named, a create's empty fields dropped), not the raw stored diff.
                    // An update whose only change is a step's autosaved draft has nothing
                    // to show: say what it was rather than an empty dash.
                    renderCell: (entry) => entry.changes_display?.length
                        ? <div className="min-w-[16rem] text-sm">{renderAuditChanges(entry.changes_display.slice(0, 4), entry.action)}</div>
                        : entry.changes && typeof entry.changes === "object" && "capture_draft" in entry.changes
                            ? <span className="text-sm text-muted-foreground">Draft saved</span>
                            : <span className="text-muted-foreground">—</span>,
                }),
            ]}
        />
    );
}

