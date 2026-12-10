import { useQuery, queryOptions } from "@tanstack/react-query";
import { api, type ApprovalResponseDecisionEnum } from "@/lib/api/generated";
import { useContentTypeMapping } from "./useContentTypes";

export interface ApprovalResponse {
    id: string;
    approver: string;
    approver_info?: {
        id: string;
        username: string;
        full_name?: string;
    };
    decision: ApprovalResponseDecisionEnum;
    decision_display: string;
    comments?: string;
    /** The requester decided their own request (only where nobody else could). */
    self_approved?: boolean;
    signature_data?: string;
    signature_meaning?: string;
    decision_date: string;
    /** Withdrawn and answered again while the request was open — each change and why. */
    corrections?: { field: string; old_value: string; new_value: string; reason: string;
                    by: string | null; at: string }[];
    delegated_to?: string;
    delegated_to_info?: {
        id: string;
        username: string;
        full_name?: string;
    };
}

export interface ApprovalRequest {
    id: string;
    /** Sequential requests: the stages, open one marked; null when parallel. */
    stages?: unknown[] | null;
    /** Why the viewer can't answer yet ("Not your turn — waiting on ..."), or null. */
    turn_refusal?: string | null;
    approval_number: string;
    approval_type: string;
    approval_type_display: string;
    status: string;
    status_display: string;
    flow_type: string;
    flow_type_display: string;
    content_type: string;
    object_id: string;
    content_object_display?: string;
    requested_by: string;
    requested_by_info?: {
        id: string;
        username: string;
        full_name?: string;
    };
    requested_at: string;
    completed_at?: string;
    due_date: string | null;
    reason?: string;
    notes?: string;
    is_overdue?: boolean;
    /** The viewer requested this and may decide it themselves, with a justification. */
    can_self_approve?: boolean;
    /** Why the requester withdrew it (null unless withdrawn). */
    withdrawal_reason?: string | null;
    /** Hand-offs: the delegate's user id, whose place they took, and why. */
    delegations?: Array<{ delegate: number | string; on_behalf_of: string; reason: string }>;
    // `required_approvers` used to be declared here as a flat id list. The
    // API never emits it — ApprovalRequestSerializer sends
    // `required_approvers_info` — so the declaration was a lie that let
    // `approvalRequest.required_approvers?.some(...)` compile and return
    // false for everyone. Removed so that read cannot type-check again.
    required_approvers_info?: Array<{
        id: string;
        username: string;
        full_name?: string;
    }>;
    optional_approvers: string[];
    approver_groups: string[];
    approver_groups_info?: Array<{
        id: string;
        name: string;
    }>;
    responses: ApprovalResponse[];
    threshold?: number;
}

interface PaginatedResponse {
    count: number;
    next: string | null;
    previous: string | null;
    results: ApprovalRequest[];
}

export const documentApprovalRequestOptions = (documentId: string | undefined, documentsContentTypeId: number | undefined) => queryOptions({
    queryKey: ["approvals", "document", documentId, documentsContentTypeId] as const,
    queryFn: async () => {
        if (!documentsContentTypeId) {
            throw new Error("Documents content type not found");
        }
        // eslint-disable-next-line local/no-double-cast-via-unknown -- local ApprovalRequest interface has narrower types than the generated schema; runtime shape is correct
        const response = await api.api_ApprovalRequests_list({
            queries: {
                content_type: documentsContentTypeId,
                object_id: documentId!,
                ordering: '-requested_at',
                limit: 10,
            }
        }) as unknown as PaginatedResponse;

        return response.results;
    },
});

/**
 * Hook to fetch the approval request(s) for a specific Document.
 * Returns the most recent pending or completed approval request.
 */
export function useDocumentApprovalRequest(documentId: string | undefined) {
    const { getContentTypeId, isLoading: contentTypesLoading } = useContentTypeMapping();
    const documentsContentTypeId = getContentTypeId('documents');

    return useQuery({
        ...documentApprovalRequestOptions(documentId, documentsContentTypeId),
        enabled: documentId !== undefined && !!documentsContentTypeId && !contentTypesLoading,
    });
}
