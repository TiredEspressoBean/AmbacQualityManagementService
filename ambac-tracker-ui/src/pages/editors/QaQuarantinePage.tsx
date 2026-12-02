import { useRetrieveParts } from "@/hooks/parts";
import { ModelEditorPage, createColumnHelper } from "@/pages/editors/ModelEditorPage.tsx";
import { QaQuarantineActionsCell } from "@/components/qa-quarantine-actions-cell.tsx";
import { usePartOpenDisposition } from "@/hooks/usePartOpenDisposition";
import type { Schema } from "@/lib/api/types";
import { formatDate, formatDateTime } from "@/lib/date-only";

const col = createColumnHelper<Schema<"Parts">>();

function QuarantineReason({ partId }: { partId: string }) {
    const { data: d } = usePartOpenDisposition(partId);
    if (!d) return <span className="text-muted-foreground">—</span>;
    const what = (d.description ?? "").trim();
    return (
        <span className="block max-w-[320px] truncate" title={what || undefined}>
            <span className="whitespace-nowrap font-mono text-xs">{d.ncr_number ?? d.disposition_number}</span>
            {what ? <span className="text-muted-foreground"> · {what}</span> : null}
        </span>
    );
}

// Custom wrapper hook for consistent usage
function usePartsList({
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
    // Build the queries object incrementally so optional fields are simply
    // absent rather than `key: undefined` — `exactOptionalPropertyTypes: true`
    // rejects the latter when assigning into the strict openapi-typescript
    // queries shape.
    const queries: Parameters<typeof useRetrieveParts>[0] = {
        offset,
        limit,
        archived: false,
        // What the title says, and what the home tile and Needs attention count:
        // parts held in quarantine. Awaiting QA and rework have their own queues.
        status__in: ["QUARANTINED"],
        ...filters,
    };
    if (ordering !== undefined) queries.ordering = ordering;
    if (search !== undefined) queries.search = search;
    return useRetrieveParts(queries);
}

export function QaQuarantinePage() {
    return (
        <ModelEditorPage
            title="Quarantined Parts"
            modelName="Parts"
            showDetailsLink={true}
            useList={usePartsList}
            sortOptions={[
                { label: "Created (Newest)", value: "-created_at" },
                { label: "Created (Oldest)", value: "created_at" },
                { label: "ERP ID (A-Z)", value: "ERP_id" },
                { label: "ERP ID (Z-A)", value: "-ERP_id" },
            ]}
            columns={[
                col({ header: "ERP ID", renderCell: (p) => <span className="font-mono">{p.ERP_id}</span> }),
                // Why it's held, from its open disposition (the same batched lookup as the
                // row's action), in place of a Status column that read "Quarantined" on
                // every row of a quarantine list (walk 2026-12-02).
                col({ header: "Why", renderCell: (p) => <QuarantineReason partId={String(p.id)} /> }),
                col({ header: "Step", renderCell: (p) => p.step_name ?? "—" }),
                // Type with its process beneath: one column, so Process isn't clipped
                // under the sticky Actions and the type doesn't wrap to three lines.
                col({
                    header: "Part type",
                    renderCell: (p) => (
                        <div className="min-w-0">
                            <div>{p.part_type_name ?? p.part_type}</div>
                            {p.process_name && <div className="text-xs text-muted-foreground">{p.process_name}</div>}
                        </div>
                    ),
                }),
                // The date, whole; the time on hover ("Dec / 202 / 10:2 / AM" was cut).
                col({
                    header: "Created",
                    renderCell: (p) => (
                        <span className="whitespace-nowrap" title={formatDateTime(p.created_at)}>
                            {formatDate(p.created_at)}
                        </span>
                    ),
                }),
            ]}
            renderActions={(part) => <QaQuarantineActionsCell part={part} />}
        />
    );
}
