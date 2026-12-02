import { useState } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { useDebounce } from "@/hooks/useDebounce";

/**
 * Employee picker options searched on the server, for a `Combobox` (`onSearch`).
 * A first page alone leaves out anyone past it; typing a name finds them.
 */
/** `excludeId`: leave someone out — the signed-in person on a "performed by (if not
 *  you)" picker, where choosing yourself means nothing. Options are sorted by name. */
export function useEmployeeSearch(enabled = true, excludeId?: number | string | null) {
    const [search, setSearch] = useState("");
    const q = useDebounce(search.trim(), 250);
    const { data, isFetching } = useQuery({
        queryKey: ["employee-options", "search", q],
        queryFn: () => api.api_Employees_Options_list({ queries: { offset: 0, ...(q ? { search: q } : {}) } }),
        enabled,
        placeholderData: keepPreviousData,
    });
    const options = (data?.results ?? [])
        .filter((e) => excludeId == null || String(e.id) !== String(excludeId))
        .map((e) => ({
            value: String(e.id),
            label: e.full_name?.trim() || e.email || e.username || "Unknown",
        }))
        .sort((a, b) => a.label.localeCompare(b.label));
    return { options, onSearch: setSearch, loading: isFetching };
}
