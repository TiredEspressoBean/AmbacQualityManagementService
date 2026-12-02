import { useState, useMemo } from "react";
import { Link } from "@tanstack/react-router";
import { queryOptions, useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { formatDate } from "@/lib/date-only";
import { Package, Clock, CheckCircle2, ArrowLeft } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
    KpiCard,
    KpiGrid,
    ChartCard,
    DateRangeToggle,
    DonutChart,
    TrendLineChart,
    AgingBucketChart,
    AnalyticsTable,
    StatusBadge,
    rangeToDays,
    type DateRange,
    type AnalyticsColumnDef,
} from "@/components/analytics";

// Hooks
import { useNcrTrend } from "@/hooks/useNcrTrend";
import { useDispositionBreakdown } from "@/hooks/useDispositionBreakdown";
import { useNcrAging } from "@/hooks/useNcrAging";
import { useOpenDispositions } from "@/hooks/useDashboardData";

// Types for the table
type DispositionRow = {
    id: string;
    part: string;
    part_id: string | null;
    disposition: string;
    reason: string;
    assignee: string;
    created: string;
    status: string;
};

type UndecidedRow = { id: string; ncr: string; item: string; description: string; created: string; createdIso: string };

// NCRs nobody has decided on — raise a CAPA, or record why not
// (services/qms/capa_decision). The decision itself is made on the NCR's page.
const undecidedColumns: AnalyticsColumnDef<UndecidedRow>[] = [
    { key: "ncr", header: "NCR", accessor: (r) => <span className="font-mono text-xs text-primary">{r.ncr}</span>,
      sortable: true, sortValue: (r) => r.ncr },
    { key: "item", header: "Covers", accessor: (r) => r.item },
    { key: "description", header: "Finding",
      accessor: (r) => <span className="truncate max-w-[260px] block" title={r.description}>{r.description}</span> },
    // Sorted by the date itself, not its display text.
    { key: "created", header: "Opened", accessor: (r) => r.created, sortable: true, sortValue: (r) => r.createdIso },
];

const repeatDefectsOptions = (days: number) =>
    queryOptions({
        queryKey: ["dashboard", "repeat-defects", { days }] as const,
        queryFn: () => api.api_dashboard_repeat_defects_retrieve({ queries: { days } }),
    });

export function NcrAnalysisPage() {
    const [range, setRange] = useState<DateRange>("30d");

    // API Hooks
    const { data: ncrTrendData, isLoading: isLoadingTrend } = useNcrTrend({ days: rangeToDays(range) });
    const { data: dispositionData, isLoading: isLoadingDisposition } = useDispositionBreakdown({ days: rangeToDays(range) });
    const { data: repeatData, isLoading: isLoadingRepeat } = useQuery(repeatDefectsOptions(rangeToDays(range)));
    const { data: agingData, isLoading: isLoadingAging } = useNcrAging();
    const { data: dispositionsResponse, isLoading: isLoadingTable } = useOpenDispositions(20);
    const { data: undecided, isLoading: isLoadingUndecided } = useQuery({
        queryKey: ["ncrs", "awaiting-capa-decision"],
        queryFn: () => api.api_NCRs_list({ queries: {
            capa_decision__isnull: true, combined_into__isnull: true, ordering: "created_at", limit: 50 } }),
    });
    const undecidedRows: UndecidedRow[] = useMemo(() => (undecided?.results ?? []).map((n) => {
        const parts = n.members.filter((m) => m.part_id && m.held);
        const lot = n.members.find((m) => m.lot_number);
        return {
            id: String(n.id),
            ncr: n.ncr_number,
            item: parts.length === 1 ? (parts[0]!.erp_id ?? "—")
                : parts.length > 1 ? `${parts.length} parts`
                : lot ? `Lot ${lot.lot_number}` : "—",
            description: n.description || (n.step_name ? `Failed ${n.step_name}` : ""),
            created: formatDate(n.created_at),
            createdIso: n.created_at,
        };
    }), [undecided]);

    // Transform NCR trend data for chart
    const ncrChartData = useMemo(() => {
        if (!ncrTrendData?.data) return [];
        return ncrTrendData.data.map(d => ({
            date: d.date,
            created: d.created,
            closed: d.closed,
        }));
    }, [ncrTrendData]);

    // Transform disposition breakdown for donut chart
    const donutData = useMemo(() => {
        if (!dispositionData?.data) return [];
        return dispositionData.data.map(d => ({
            name: d.type,
            value: d.count,
        }));
    }, [dispositionData]);

    // KPI values
    const totalCreated = ncrTrendData?.summary?.total_created ?? 0;
    const totalClosed = ncrTrendData?.summary?.total_closed ?? 0;
    const closureRate = totalCreated > 0 ? Math.round((totalClosed / totalCreated) * 100) : 0;
    const avgAge = agingData?.avg_age_days ?? 0;
    const overdueCount = agingData?.overdue_count ?? 0;
    const openNow = agingData?.open_count ?? 0;

    // Table columns
    const columns: AnalyticsColumnDef<DispositionRow>[] = [
        {
            key: "part",
            header: "Part",
            accessor: (row) => (
                <span className="font-mono text-xs text-primary">{row.part}</span>
            ),
            sortable: true,
            sortValue: (row) => row.part,
        },
        {
            key: "disposition",
            header: "Disposition",
            accessor: (row) => <StatusBadge status={row.disposition} />,
        },
        {
            key: "reason",
            header: "Reason",
            accessor: (row) => (
                <span className="truncate max-w-[200px] block" title={row.reason}>
                    {row.reason}
                </span>
            ),
        },
        {
            key: "assignee",
            header: "Assignee",
            accessor: (row) => row.assignee,
        },
        {
            key: "created",
            header: "Created",
            accessor: (row) => (
                <span className="text-muted-foreground">{row.created}</span>
            ),
        },
        {
            key: "status",
            header: "Status",
            accessor: (row) => <StatusBadge status={row.status} />,
        },
    ];

    const tableData: DispositionRow[] = (dispositionsResponse?.data ?? []).map(d => ({
        id: d.id,
        part: d.part,
        part_id: d.part_id,
        disposition: d.disposition,
        reason: d.reason,
        assignee: d.assignee,
        created: d.created,
        status: d.status,
    }));

    return (
        <div className="container mx-auto p-5 space-y-5">
            {/* Header */}
            <div className="flex flex-col gap-4">
                <div className="flex items-center gap-4">
                    <Button variant="ghost" size="sm" asChild>
                        <Link to="/analysis">
                            <ArrowLeft className="h-4 w-4 mr-2" />
                            Back to Dashboard
                        </Link>
                    </Button>
                </div>
                <div className="flex flex-col sm:flex-row sm:items-end sm:justify-between gap-4">
                    <div>
                        <h1 className="text-2xl font-semibold tracking-tight">NCR & Disposition Analysis</h1>
                        <p className="text-sm text-muted-foreground">
                            Non-conformance reports, aging analysis, and disposition tracking.
                        </p>
                    </div>
                    <DateRangeToggle value={range} onChange={setRange} />
                </div>
            </div>

            {/* KPI Cards */}
            <KpiGrid columns={4}>
                <KpiCard
                    title="Total NCRs"
                    value={totalCreated}
                    subtitle={`Created in ${rangeToDays(range)}d`}
                    icon={Package}
                    isLoading={isLoadingTrend}
                />
                {/* Open now, whenever opened — created − closed in the window wasn't
                    that, and could go negative (round-1 #25). */}
                <KpiCard
                    title="Open NCRs"
                    value={openNow}
                    subtitle="Currently unresolved"
                    icon={Clock}
                    variant={openNow > 10 ? "warning" : "default"}
                    isLoading={isLoadingAging}
                />
                <KpiCard
                    title="Avg Age"
                    value={avgAge}
                    subtitle="Days open"
                    icon={Clock}
                    variant={avgAge > 7 ? "warning" : "default"}
                    isLoading={isLoadingAging}
                    formatValue={(v) => `${v} days`}
                />
                <KpiCard
                    title="Closure Rate"
                    value={closureRate}
                    subtitle={`${totalClosed} closed`}
                    icon={CheckCircle2}
                    isLoading={isLoadingTrend}
                    formatValue={(v) => `${v}%`}
                />
            </KpiGrid>

            {/* Charts Row */}
            <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
                {/* NCR Trend */}
                <ChartCard
                    title="NCR Trend"
                    description="NCRs created vs closed over time"
                    isLoading={isLoadingTrend}
                >
                    <TrendLineChart
                        data={ncrChartData}
                        series={[
                            { dataKey: "created", label: "Created", color: "var(--chart-1)", type: "line" },
                            { dataKey: "closed", label: "Closed", color: "var(--chart-2)", type: "line" },
                        ]}
                        height={220}
                    />
                </ChartCard>

                {/* Disposition Breakdown */}
                <ChartCard
                    title="Disposition Breakdown"
                    description="Distribution by disposition type"
                    isLoading={isLoadingDisposition}
                >
                    <DonutChart
                        data={donutData}
                        centerValue={dispositionData?.total ?? 0}
                        centerLabel="Total"
                        height={220}
                    />
                </ChartCard>
            </div>

            {/* Second Charts Row */}
            <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
                {/* Aging Buckets */}
                <ChartCard
                    title="NCR Aging"
                    description={`${overdueCount} NCRs overdue (>7 days)`}
                    isLoading={isLoadingAging}
                >
                    <AgingBucketChart
                        data={agingData?.data ?? []}
                        height={180}
                        defaultColor="var(--chart-3)"
                    />
                </ChartCard>

                {/* Quick Stats */}
                <ChartCard
                    title="Summary Statistics"
                    description={`${rangeToDays(range)}-day period`}
                >
                    <div className="grid grid-cols-2 gap-4 p-4">
                        <div className="p-4 bg-muted/30 rounded-lg">
                            <p className="text-2xl font-bold">{totalCreated}</p>
                            <p className="text-xs text-muted-foreground">NCRs Created</p>
                        </div>
                        <div className="p-4 bg-muted/30 rounded-lg">
                            <p className="text-2xl font-bold">{totalClosed}</p>
                            <p className="text-xs text-muted-foreground">NCRs Closed</p>
                        </div>
                        <div className="p-4 bg-muted/30 rounded-lg">
                            <p className="text-2xl font-bold">{ncrTrendData?.summary?.net_change ?? 0}</p>
                            <p className="text-xs text-muted-foreground">Net Change</p>
                        </div>
                        <div className="p-4 bg-muted/30 rounded-lg">
                            <p className="text-2xl font-bold text-amber-600">{overdueCount}</p>
                            <p className="text-xs text-muted-foreground">Overdue (&gt;7 days)</p>
                        </div>
                    </div>
                </ChartCard>
            </div>

            {/* NCRs with no CAPA decision yet (ISO 9001 10.2.1: evaluate the need for action) */}
            <ChartCard
                title={`Awaiting a CAPA decision${undecided?.count ? ` (${undecided.count})` : ""}`}
                description="NCRs nobody has decided on yet: raise a CAPA, or record why one isn't needed"
                isLoading={isLoadingUndecided}
            >
                <AnalyticsTable
                    data={undecidedRows}
                    columns={undecidedColumns}
                    rowLink={(row) => `/quality/ncrs/${row.id}`}
                    maxRows={10}
                    emptyMessage="Every NCR has a CAPA decision"
                    compact
                />
            </ChartCard>

            {/* The same defect failing again and again — the pattern a corrective action should
                have stopped. min_occurrences 3 is the endpoint's default. */}
            <ChartCard
                title="Repeat defects"
                description={`Defects on 3 or more failed reports in the last ${rangeToDays(range)} days`}
                isLoading={isLoadingRepeat}
                loadingHeight="h-[120px]"
            >
                {(repeatData?.data ?? []).length === 0 ? (
                    <p className="py-6 text-center text-sm text-muted-foreground">No defect has repeated in this period</p>
                ) : (
                    <div className="divide-y">
                        {(repeatData?.data ?? []).map((d) => (
                            <div key={d.error_type} className="flex items-start justify-between gap-4 py-2 text-sm">
                                <div className="min-w-0">
                                    <p className="font-medium">{d.error_type}</p>
                                    <p className="text-xs text-muted-foreground">
                                        {d.part_types_affected.length > 0 && <>Part types: {d.part_types_affected.join(", ")}</>}
                                        {d.part_types_affected.length > 0 && d.processes_affected.length > 0 && " · "}
                                        {d.processes_affected.length > 0 && <>Steps: {d.processes_affected.join(", ")}</>}
                                    </p>
                                </div>
                                <span className="shrink-0 font-mono text-sm font-semibold">{d.count}×</span>
                            </div>
                        ))}
                    </div>
                )}
            </ChartCard>

            {/* Open Dispositions Table */}
            <ChartCard
                title="Open Dispositions"
                description="Non-conforming parts awaiting or undergoing disposition"
                isLoading={isLoadingTable}
                controls={
                    <Button variant="outline" size="sm" asChild>
                        <Link to="/quality/ncrs">View All</Link>
                    </Button>
                }
            >
                <AnalyticsTable
                    data={tableData}
                    columns={columns}
                    rowLink={(row) => `/production/dispositions/${row.id}/edit`}
                    maxRows={10}
                    showViewAll
                    viewAllLink="/quality/ncrs"
                    emptyMessage="No open dispositions"
                    compact
                />
            </ChartCard>
        </div>
    );
}

export default NcrAnalysisPage;
