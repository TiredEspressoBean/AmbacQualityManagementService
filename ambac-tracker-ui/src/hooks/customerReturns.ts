import { queryOptions, useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import type { components, operations } from "@/lib/api/generated-types";

// Customer returns (RMA) — a shipped unit sent back: new work on a known unit, never an
// un-shipment (Tracker/services/qms/customer_return.py). Receiving one makes a new row
// for the unit, a work order and an NCR, so it reaches parts, work orders and NCRs too.

type ListQueries = NonNullable<operations["api_CustomerReturns_list"]["parameters"]["query"]>;
export type CustomerReturn = components["schemas"]["CustomerReturn"];
type ListResponse = components["schemas"]["PaginatedCustomerReturnList"];

export const customerReturnKeys = {
    all: ["customer-returns"] as const,
    list: (queries?: ListQueries) => ["customer-returns", "list", queries] as const,
    detail: (id: string) => ["customer-returns", "detail", id] as const,
};

export const listCustomerReturnsOptions = (queries?: ListQueries) => queryOptions({
    queryKey: customerReturnKeys.list(queries),
    queryFn: () => api.api_CustomerReturns_list(queries ? { queries } : undefined) as Promise<ListResponse>,
});

export function useListCustomerReturns(queries?: ListQueries, enabled = true) {
    return useQuery({ ...listCustomerReturnsOptions(queries), enabled });
}

export const customerReturnOptions = (id: string) => queryOptions({
    queryKey: customerReturnKeys.detail(id),
    queryFn: () => api.api_CustomerReturns_retrieve({ params: { id } }) as Promise<CustomerReturn>,
});

export function useCustomerReturn(id: string) {
    return useQuery(customerReturnOptions(id));
}

const invalidateAfterReturn = (qc: QueryClient) => Promise.all([
    qc.invalidateQueries({ queryKey: customerReturnKeys.all }),
    qc.invalidateQueries({ queryKey: ["ncrs"] }),
    qc.invalidateQueries({ predicate: (q) => ["parts", "workorder", "workorders"].includes(String(q.queryKey[0])) }),
]);

export type ReceiveReturnInput = {
    part: string; process: string; complaint: string; customer_reference?: string; ncr?: string | null;
};

export function useReceiveReturn() {
    const qc = useQueryClient();
    return useMutation({
        mutationFn: (body: ReceiveReturnInput) => api.api_CustomerReturns_receive_create(body) as Promise<CustomerReturn>,
        onSuccess: () => invalidateAfterReturn(qc),
    });
}

export type ReturnUnrepairedInput = {
    id: string; carrier?: string; tracking_number?: string; reference?: string; notes?: string;
};

export function useReturnUnrepaired() {
    const qc = useQueryClient();
    return useMutation({
        mutationFn: ({ id, ...body }: ReturnUnrepairedInput) =>
            api.api_CustomerReturns_return_unrepaired_create(body, { params: { id } }),
        onSuccess: () => invalidateAfterReturn(qc),
    });
}

export const OUTCOME_TONE: Record<string, string> = {
    SHIPPED_AGAIN: "bg-green-100 text-green-800 dark:bg-green-900 dark:text-green-200",
    TO_STOCK: "bg-blue-100 text-blue-800 dark:bg-blue-900 dark:text-blue-200",
    RETURNED_UNREPAIRED: "bg-amber-100 text-amber-800 dark:bg-amber-900 dark:text-amber-200",
    SCRAPPED: "bg-red-100 text-red-800 dark:bg-red-900 dark:text-red-200",
    CANCELLED: "bg-muted text-muted-foreground",
};
