import { useRetrievePartTypes, partTypesOptions, partTypesMetadataOptions } from "@/hooks/useRetrievePartTypes";
import { useNavigate } from "@tanstack/react-router";
import {ModelEditorPage, createColumnHelper} from "@/pages/editors/ModelEditorPage.tsx";
import {EditPartTypeActionsCell} from "@/components/edit-part-type-action-cell.tsx";
import type { QueryClient } from "@tanstack/react-query";
import type { Schema } from "@/lib/api/types";
import { formatDate, formatDateTime } from "@/lib/date-only";

const col = createColumnHelper<Schema<"PartTypes">>();

// Default params that match what usePartTypesList passes on initial render
const DEFAULT_LIST_PARAMS = {
    offset: 0,
    limit: 25,
    search: "",
};

// Prefetch function for route loader
export const prefetchPartTypesEditor = (queryClient: QueryClient) => {
    queryClient.prefetchQuery(partTypesOptions(DEFAULT_LIST_PARAMS));
    queryClient.prefetchQuery(partTypesMetadataOptions());
};

// Custom wrapper hook for consistent usage
function usePartTypesList({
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

    return useRetrievePartTypes({
        offset,
        limit,
        ordering,
        search,
        ...filters,
    })
}

export function PartTypesEditorPage() {
    const navigate = useNavigate();
    return (
        <ModelEditorPage
            title="Part Types"
            modelName="PartTypes"
            showDetailsLink={true}
            useList={usePartTypesList}
            columns={[
                col({ header: "Name", renderCell: (p) => p.name, priority: 1 }),
                col({ header: "ID prefix", renderCell: (p) => p.ID_prefix, priority: 1 }),
                col({ header: "Version", renderCell: (p) => p.version || "—", priority: 2 }),
                // The day, with the time on hover: full datetimes wrapped their "AM".
                col({ header: "Updated", renderCell: (p) => (
                    <span className="whitespace-nowrap" title={formatDateTime(p.updated_at)}>{formatDate(p.updated_at)}</span>
                ), priority: 4 }),
                col({ header: "Created", renderCell: (p) => (
                    <span className="whitespace-nowrap" title={formatDateTime(p.created_at)}>{formatDate(p.created_at)}</span>
                ), priority: 4 }),
                col({ header: "Previous version", renderCell: (p) => p.previous_version || "—", priority: 5 }),
            ]}
            searchPlaceholder="Search name or ID prefix…"
            renderActions={(partType) => <EditPartTypeActionsCell partTypeId={partType.id} partTypeName={partType.name} />}
            onCreate={() => navigate({ to: "/editor/part-types/new" })}
        />
    );
}
