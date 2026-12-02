import { useState } from "react";
import { useListCapas } from "@/hooks/useListCapas";
import { useNavigate, useSearch } from "@tanstack/react-router";
import { asUserInfo, userName } from "@/lib/extended-types";
import { ModelEditorPage, createColumnHelper } from "@/pages/editors/ModelEditorPage";
import { EditCapaActionsCell } from "@/components/edit-capa-action-cell";
import { StatusBadge } from "@/components/ui/status-badge";
import { CapaStatsCards } from "@/components/capa-stats-cards";
import { Button } from "@/components/ui/button";
import { FileSignature } from "lucide-react";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import type { Schema } from "@/lib/api/types";
import type { CapaListSearchParams } from "@/lib/routes/search-params";
import { formatDate } from "@/lib/date-only";

const col = createColumnHelper<Schema<"CAPA">>();

// Custom wrapper hook with filter support. URL filters (supplier, capa_type) let
// other pages deep-link into a scoped list — e.g. a supplier scorecard → its SCARs.
// Takes the validated search params rather than bare strings: capa_type is a
// choice field, and the route's schema already narrowed it to the real enum.
function useCapasListWithFilter(urlFilters: CapaListSearchParams, needsMyApproval = false) {
    return function useCapasList({
        offset,
        limit,
        ordering,
        search,
    }: {
        offset: number;
        limit: number;
        ordering?: string;
        search?: string;
        filters?: Record<string, string>;
    }) {
        const queries: Parameters<typeof useListCapas>[0] = {
            offset,
            limit,
        };
        if (ordering !== undefined) queries.ordering = ordering;
        if (search !== undefined) queries.search = search;
        if (urlFilters.supplier) queries.supplier = urlFilters.supplier;
        if (urlFilters.capa_type) queries.capa_type = urlFilters.capa_type;
        // The toggle never reached the query (round-3 #4).
        if (needsMyApproval) queries.needs_my_approval = true;
        return useListCapas(queries);
    };
}

export function CapaListPage() {
    const navigate = useNavigate();
    // No cast: the route declares CapaListSearch, so this is already validated.
    const search = useSearch({ strict: false }) as CapaListSearchParams;
    const [needsMyApproval, setNeedsMyApproval] = useState(false);
    const canInitiateCapa = usePermissionSet().has("initiate_capa");

    const filterToolbar = (
        <Button
            variant={needsMyApproval ? "default" : "outline"}
            size="sm"
            onClick={() => setNeedsMyApproval(!needsMyApproval)}
            className="gap-2"
        >
            <FileSignature className="h-4 w-4" />
            Needs My Approval
        </Button>
    );

    return (
        <ModelEditorPage
            title="CAPAs"
            modelName="CAPA"
            headerContent={<CapaStatsCards filters={{ supplier: search.supplier, capa_type: search.capa_type }} />}
            extraToolbarContent={filterToolbar}
            useList={useCapasListWithFilter({ supplier: search.supplier, capa_type: search.capa_type }, needsMyApproval)}
            sortOptions={[
                { label: "CAPA # (Newest)", value: "-capa_number" },
                { label: "CAPA # (Oldest)", value: "capa_number" },
                { label: "Due Date (Soonest)", value: "due_date" },
                { label: "Due Date (Latest)", value: "-due_date" },
                // Severity codes sort alphabetically: CRITICAL < MAJOR < MINOR. Status is
                // computed (not a sortable column), so it isn't offered (round-3 #5).
                { label: "Severity (Critical First)", value: "severity" },
                { label: "Severity (Minor First)", value: "-severity" },
                { label: "Created (Newest)", value: "-created_at" },
                { label: "Created (Oldest)", value: "created_at" },
            ]}
            columns={[
                col({
                    header: "CAPA #",
                    renderCell: (capa) => (
                        <span className="font-mono font-medium">{capa.capa_number}</span>
                    ),
                }),
                col({
                    header: "Type",
                    renderCell: (capa) => capa.capa_type_display,
                }),
                col({
                    header: "Problem",
                    renderCell: (capa) => (
                        <span className="max-w-[300px] truncate block" title={capa.problem_statement}>
                            {capa.problem_statement}
                        </span>
                    ),
                }),
                col({
                    header: "Status",
                    renderCell: (capa) => (
                        // A plan waiting on (or refused) its approval reads Open like an
                        // untouched one; say which (walk 2026-12-02).
                        <span className="inline-flex flex-wrap items-center gap-1">
                            <StatusBadge status={capa.status} label={capa.status_display} />
                            {capa.approval_status === "PENDING" && (
                                <StatusBadge status="PENDING" label="Awaiting approval" />
                            )}
                            {capa.approval_status === "REJECTED" && (
                                <StatusBadge status="REJECTED" label="Plan rejected" />
                            )}
                        </span>
                    ),
                }),
                col({
                    header: "Severity",
                    renderCell: (capa) => (
                        <StatusBadge status={capa.severity} label={capa.severity_display} />
                    ),
                }),
                col({
                    header: "Due Date",
                    renderCell: (capa) => {
                        if (!capa.due_date) return <span className="text-muted-foreground">—</span>;
                        const isOverdue = capa.is_overdue;
                        return (
                            <span className={isOverdue ? "text-destructive font-medium" : ""}>
                                {formatDate(capa.due_date)}
                                {isOverdue && " (Overdue)"}
                            </span>
                        );
                    },
                }),
                col({
                    header: "Progress",
                    renderCell: (capa) => (
                        <span>{capa.completion_percentage}%</span>
                    ),
                }),
                col({
                    header: "Assigned To",
                    renderCell: (capa) => {
                        // A name, not a clipped email (walk 2026-12-02).
                        return asUserInfo(capa.assigned_to_info)
                            ? userName(capa.assigned_to_info)
                            : <span className="text-muted-foreground">Unassigned</span>;
                    },
                }),
            ]}
            renderActions={(capa) => <EditCapaActionsCell capaId={capa.id} />}
            // Formally raising a CAPA needs initiate_capa (gated server-side on
            // CAPAViewSet.create). Without the perm we hide the button rather
            // than let the user fill in the form and eat a 403 on submit.
            onCreate={canInitiateCapa ? () => navigate({ to: "/quality/capas/new" }) : undefined}
            showDetailsLink={false}
        />
    );
}