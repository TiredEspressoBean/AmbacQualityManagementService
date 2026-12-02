import { useCallback, useState } from "react";
import { useRetrieveCores, coresOptions } from "@/hooks/useRetrieveCores";
import { useNavigate } from "@tanstack/react-router";
import { ModelEditorPage, createColumnHelper } from "@/pages/editors/ModelEditorPage.tsx";
import { formatDate } from "@/lib/date-only";
import type { QueryClient } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import {
    coreStageClassName, coreStageLabel, coreStageShortLabel, coreStageVariant, isScrappable,
} from "@/lib/reman/core-stages";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import type { Schema } from "@/lib/api/types";
import { CoresBulkActionsBar, type SelectedCore } from "./CoresBulkActionsBar";

const col = createColumnHelper<Schema<"CoreList">>();
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MoreHorizontal, Play, CheckCircle, Trash2, Eye } from "lucide-react";
import { Link } from "@tanstack/react-router";

// Default params that match what useCoresList passes on initial render
const DEFAULT_LIST_PARAMS = {
    offset: 0,
    limit: 25,
    search: "",
};

// Prefetch function for route loader
export const prefetchCoresEditor = (queryClient: QueryClient) => {
    queryClient.prefetchQuery(coresOptions(DEFAULT_LIST_PARAMS));
};

// Custom wrapper hook for consistent usage
function useCoresList({
    offset, limit, ordering, search, filters,
}: {
    offset: number; limit: number; ordering?: string; search?: string; filters?: Record<string, string>;
}) {
    const queries: Parameters<typeof useRetrieveCores>[0] = { offset, limit, ...filters };
    if (ordering !== undefined) queries.ordering = ordering;
    if (search !== undefined) queries.search = search;
    return useRetrieveCores(queries);
}

// Condition grade color mapping
function getConditionBadgeVariant(grade: string): "default" | "secondary" | "destructive" | "outline" {
    switch (grade) {
        case 'A': return 'default';
        case 'B': return 'secondary';
        case 'C': return 'outline';
        case 'SCRAP': return 'destructive';
        default: return 'outline';
    }
}


type CoreRow = Schema<"CoreList">;

// Actions cell component for cores
function CoreActionsCell({ core }: { core: CoreRow }) {
    return (
        <DropdownMenu>
            <DropdownMenuTrigger asChild>
                <Button variant="ghost" size="sm" className="h-8 w-8 p-0">
                    <MoreHorizontal className="h-4 w-4" />
                </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
                <DropdownMenuItem asChild>
                    <Link to="/reman/cores/$id" params={{ id: String(core.id) }}>
                        <Eye className="mr-2 h-4 w-4" />
                        View Details
                    </Link>
                </DropdownMenuItem>
                {/* Teardown and rebuild run in the DWI operator runtime. The core's page
                    decides how to open it — start its teardown, or continue at the step
                    its unit is at. */}
                {(core.status === 'RECEIVED' || core.status === 'IN_DISASSEMBLY'
                  || core.status === 'IN_REBUILD') && (
                    <DropdownMenuItem asChild>
                        <Link to="/reman/cores/$id" params={{ id: String(core.id) }}>
                            {core.status === 'RECEIVED'
                                ? <Play className="mr-2 h-4 w-4" />
                                : <CheckCircle className="mr-2 h-4 w-4" />}
                            {core.status === 'RECEIVED' ? 'Start teardown…'
                              : core.status === 'IN_REBUILD' ? 'Continue rebuild…' : 'Continue teardown…'}
                        </Link>
                    </DropdownMenuItem>
                )}
                {/* Scrap lives on the core's page, which owns the dialog and the reason
                    it records. */}
                {isScrappable(core.status) && (
                    <DropdownMenuItem asChild className="text-destructive">
                        <Link to="/reman/cores/$id" params={{ id: String(core.id) }}>
                            <Trash2 className="mr-2 h-4 w-4" />
                            Scrap core…
                        </Link>
                    </DropdownMenuItem>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    );
}

// Adapt a CoreList row to the toolbar's SelectedCore shape.
function toSelectedCore(core: CoreRow): SelectedCore {
    return {
        id: String(core.id),
        core_number: core.core_number ?? String(core.id),
        status: core.status ?? "",
        core_type: (core.core_type ?? null) as string | null,
        core_type_name: core.core_type_name ?? null,
    };
}

export function CoresEditorPage() {
    const navigate = useNavigate();
    // Map keyed by core id so selection survives pagination / filter changes
    // and we keep enough metadata (status, core_type) to drive the toolbar.
    const [selected, setSelected] = useState<Map<string, SelectedCore>>(new Map());
    // Mirror of the rows currently visible on the page (pushed up from
    // ModelEditorPage). Drives the "Select all on page" toolbar action.
    const [pageItems, setPageItems] = useState<SelectedCore[]>([]);

    const handleDataChange = useCallback((items: CoreRow[]) => {
        setPageItems(items.map(toSelectedCore));
    }, []);

    function toggleOne(core: CoreRow) {
        setSelected((prev) => {
            const next = new Map(prev);
            const id = String(core.id);
            if (next.has(id)) {
                next.delete(id);
            } else {
                next.set(id, toSelectedCore(core));
            }
            return next;
        });
    }

    function selectAllOnPage() {
        setSelected((prev) => {
            const next = new Map(prev);
            for (const item of pageItems) next.set(item.id, item);
            return next;
        });
    }

    function deselectPage() {
        setSelected((prev) => {
            const next = new Map(prev);
            for (const item of pageItems) next.delete(item.id);
            return next;
        });
    }

    function clearSelection() {
        setSelected(new Map());
    }

    // Selection survives pagination, so "the page" and "the selection" are not
    // the same set: the header box reports and toggles only what is on screen.
    const selectedOnPage = pageItems.filter((p) => selected.has(p.id)).length;
    const pageFullySelected = pageItems.length > 0 && selectedOnPage === pageItems.length;

    return (
        <ModelEditorPage
                title="Cores"
                modelName="Cores"
                // Daily reman work, reached from the sidebar's Remanufacturing group.
                parentLink={{ label: "Remanufacturing", to: "/reman" }}
                showDetailsLink={true}
                useList={useCoresList}
                generateDetailLink={(core) => `/reman/cores/${core.id}`}
                columns={[
                    col({
                        header: "Select",
                        headerCell: (
                            <Checkbox
                                checked={pageFullySelected}
                                disabled={pageItems.length === 0}
                                onCheckedChange={() =>
                                    pageFullySelected ? deselectPage() : selectAllOnPage()
                                }
                                aria-label={
                                    pageFullySelected
                                        ? "Deselect all cores on this page"
                                        : `Select all ${pageItems.length} cores on this page`
                                }
                            />
                        ),
                        priority: 1,
                        renderCell: (core) => {
                            const id = String(core.id);
                            return (
                                <Checkbox
                                    checked={selected.has(id)}
                                    onCheckedChange={() => toggleOne(core)}
                                    onClick={(e) => e.stopPropagation()}
                                    aria-label={`Select ${core.core_number ?? id}`}
                                />
                            );
                        },
                    }),
                    // The type under the number, and fulfilment beside the customer: two
                    // fewer columns, so the table fits 1440 beside the filter rail.
                    col({
                        header: "Core",
                        priority: 1,
                        renderCell: (core) => (
                            <div>
                                <Link
                                    to="/reman/cores/$id"
                                    params={{ id: String(core.id) }}
                                    className="font-mono text-sm font-medium text-primary hover:underline"
                                >
                                    {core.core_number}
                                </Link>
                                <div className="text-xs text-muted-foreground">{core.core_type_name || "—"}</div>
                            </div>
                        ),
                    }),
                    col({
                        header: "Status",
                        priority: 1,
                        // The short form keeps the column narrow; the full one is the title.
                        renderCell: (core) => {
                            const status = core.status;
                            if (!status) return "—";
                            return (
                                <Badge
                                    variant={coreStageVariant(status)}
                                    className={coreStageClassName(status)}
                                    title={coreStageLabel(status)}
                                >
                                    {coreStageShortLabel(status)}
                                </Badge>
                            );
                        },
                    }),
                    col({
                        header: "Condition",
                        priority: 2,
                        renderCell: (core) => {
                            const grade = core.condition_grade;
                            if (!grade) return "—";
                            const labels: Record<string, string> = {
                                'A': 'Grade A',
                                'B': 'Grade B',
                                'C': 'Grade C',
                                'SCRAP': 'Scrap',
                            };
                            return (
                                <Badge variant={getConditionBadgeVariant(grade)}>
                                    {labels[grade] || grade}
                                </Badge>
                            );
                        },
                    }),
                    col({
                        header: "Source",
                        priority: 3,
                        renderCell: (core) => {
                            const sourceLabels: Record<string, string> = {
                                'CUSTOMER_RETURN': 'Customer Return',
                                'PURCHASED': 'Purchased',
                                'WARRANTY': 'Warranty',
                                'TRADE_IN': 'Trade-In',
                            };
                            const src = core.source_type;
                            return (src && (sourceLabels[src] ?? src)) || "—";
                        },
                    }),
                    col({
                        header: "Customer",
                        // Whose unit is this, and does it go back to them. Exchange is
                        // the unremarkable case and isn't marked, so a shelf of cores
                        // shows only the ones that constrain what the bench may do.
                        priority: 4,
                        renderCell: (core) => (
                            <span className="inline-flex flex-wrap items-center gap-1.5">
                                {core.customer_name || "—"}
                                {core.fulfilment_mode === "REPAIR_RETURN" && (
                                    <Badge variant="outline">Returns</Badge>
                                )}
                            </span>
                        ),
                    }),
                    col({
                        header: "Received",
                        priority: 3,
                        renderCell: (core) => formatDate(core.received_date),
                    }),
                    col({
                        header: "Components",
                        priority: 4,
                        renderCell: (core) => {
                            const harvested = core.harvested_component_count ?? 0;
                            const usable = core.usable_component_count ?? 0;
                            if (harvested === 0) return "—";
                            return (
                                <span className="text-sm">
                                    {usable} / {harvested}
                                </span>
                            );
                        },
                    }),
                    col({
                        header: "Credit",
                        priority: 5,
                        renderCell: (core) => {
                            if (!core.core_credit_value) return "—";
                            return (
                                <span className={core.core_credit_issued ? "text-success" : ""}>
                                    ${parseFloat(core.core_credit_value).toFixed(2)}
                                    {core.core_credit_issued && " (Issued)"}
                                </span>
                            );
                        },
                    }),
                ]}
                renderActions={(core) => <CoreActionsCell core={core} />}
                onCreate={() => navigate({ to: "/reman/cores/receive" })}
                onDataChange={handleDataChange}
                headerContent={
                    <CoresBulkActionsBar
                        selected={Array.from(selected.values())}
                        onClear={clearSelection}
                    />
            }
        />
    );
}

export default CoresEditorPage;