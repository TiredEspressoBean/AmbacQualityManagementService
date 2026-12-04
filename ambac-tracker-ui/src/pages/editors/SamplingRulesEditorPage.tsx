import { useRetrieveSamplingRules, samplingRulesOptions, samplingRulesMetadataOptions } from "@/hooks/useRetrieveSamplingRules";
import { Link } from "@tanstack/react-router";
import { Pencil } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ModelEditorPage, createColumnHelper } from "@/pages/editors/ModelEditorPage.tsx";
import type { QueryClient } from "@tanstack/react-query";
import type { Schema } from "@/lib/api/types";
import { DateCell } from "@/components/date-cell";

const col = createColumnHelper<Schema<"SamplingRule">>();

// Default params that match what useSamplingRuleList passes on initial render
const DEFAULT_LIST_PARAMS = {
    offset: 0,
    limit: 25,
    search: "",
};

// Prefetch function for route loader
export const prefetchSamplingRulesEditor = (queryClient: QueryClient) => {
    queryClient.prefetchQuery(samplingRulesOptions(DEFAULT_LIST_PARAMS));
    queryClient.prefetchQuery(samplingRulesMetadataOptions());
};

// Custom wrapper hook for consistent usage
function useSamplingRuleList({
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
    const queries: Parameters<typeof useRetrieveSamplingRules>[0] = {
        offset,
        limit,
        ...filters,
    };
    if (ordering !== undefined) queries.ordering = ordering;
    if (search !== undefined) queries.search = search;
    return useRetrieveSamplingRules(queries);
}

// A rule always belongs to one rule set, and is edited there: rules are versioned
// with their set, so this page lists them and opens the set.
export function SamplingRulesEditorPage() {
    return (
        <ModelEditorPage
            title="Sampling Rules"
            modelName="SamplingRules"
            showDetailsLink={true}
            useList={useSamplingRuleList}
            columns={[
                col({ header: "Rule Type", renderCell: (rule) => rule.ruletype_name || rule.rule_type || "-", priority: 2 }),
                col({ header: "Ruleset", renderCell: (rule) => rule.ruleset_name || (rule.ruleset ? `#${rule.ruleset}` : "-"), priority: 3 }),
                col({ header: "Order", renderCell: (rule) => rule.order ?? "-", priority: 2 }),
                col({ header: "Value", renderCell: (rule) => rule.value ?? "-", priority: 2 }),
                col({ header: "Created", renderCell: (rule) => <DateCell value={rule.created_at} />, priority: 4 }),
            ]}
            renderActions={(rule) => rule.ruleset ? (
                <Button asChild variant="ghost" size="icon" title="Edit in its rule set">
                    <Link to="/editor/sampling-rule-sets/$id/edit" params={{ id: String(rule.ruleset) }}>
                        <Pencil className="h-4 w-4" />
                    </Link>
                </Button>
            ) : null}
        />
    );
}
