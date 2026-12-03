import { useQuery, queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { CATALOG_LIMIT } from "@/lib/api/list-limits";

export interface PendingApproval {
    id: string;
    approval_number: string;
    approval_type: string;
    approval_type_display: string;
    status: string;
    status_display: string;
    content_type: string;
    object_id: string;
    content_object_info?: {
        type: string;
        id: string;
        str?: string;
        /** A receiving inspection report's lot — the page its request is decided on. */
        material_lot_id?: string | null;
        /** Where the request is decided, when that's a page of its own (a life-limit
         *  extension: the tool's or part's Life section). */
        page?: string | null;
    };
    content_object_display?: string | null;
    requested_by: string;
    requested_by_info?: {
        id: string;
        username: string;
        full_name?: string;
    };
    requested_at: string;
    due_date: string | null;
    is_overdue?: boolean;
    reason?: string;
    notes?: string;
}

// Response can be either an array or paginated result
type MyPendingResponse = PendingApproval[] | { results: PendingApproval[]; count: number };

export const myPendingApprovalsOptions = () => queryOptions({
    queryKey: ["approvals", "my-pending"] as const,
    queryFn: async (): Promise<PendingApproval[]> => {
        // eslint-disable-next-line local/no-double-cast-via-unknown -- api_ApprovalRequests_my_pending_list returns a custom action response not typed in the schema
        // Read whole: callers count this list (badges, "View all N"), and its default
        // page of 25 made them stop at 25 (audit 2026-12-03).
        const response = await api.api_ApprovalRequests_my_pending_list({ queries: { limit: CATALOG_LIMIT } }) as unknown as MyPendingResponse;
        // Normalize response: return array whether paginated or not
        return Array.isArray(response) ? response : response.results;
    },
});

export function useMyPendingApprovals() {
    return useQuery(myPendingApprovalsOptions());
}
