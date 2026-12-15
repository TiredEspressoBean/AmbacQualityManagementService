import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { getCookie } from "@/lib/utils";

type ScrapCoreVars = {
    id: string;
    /** Why — required except on a unit destroyed per contract, where the server sets it. */
    category?: string;
    note?: string;
    /** The destruction record, for a unit its order requires destroyed. */
    destruction?: { method: string; on?: string | null; witness?: string };
};

export const useScrapCore = () => {
    const queryClient = useQueryClient();

    return useMutation({
        mutationFn: (vars: ScrapCoreVars) =>
            api.api_Cores_scrap_create(
                {
                    category: (vars.category ?? "") as never,
                    note: vars.note ?? "",
                    destruction_method: (vars.destruction?.method ?? "") as never,
                    destroyed_on: vars.destruction?.on ?? null,
                    destruction_witness: vars.destruction?.witness ?? "",
                },
                {
                    params: { id: vars.id },
                    headers: { "X-CSRFToken": getCookie("csrftoken") },
                },
            ),
        onSuccess: () => {
            // The core, and its History (audit trail + corrections), shown without a reload.
            queryClient.invalidateQueries({
                predicate: (q) => ["cores", "core", "record-edits", "logs"].includes(String(q.queryKey[0])),
            });
        },
    });
};
