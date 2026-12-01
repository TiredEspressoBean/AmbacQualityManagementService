import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { getCookie } from "@/lib/utils";

type ScrapCoreVars = {
    id: string;
    reason?: string;
};

export const useScrapCore = () => {
    const queryClient = useQueryClient();

    return useMutation({
        mutationFn: (vars: ScrapCoreVars) =>
            api.api_Cores_scrap_create(
                { reason: vars.reason ?? "" },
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