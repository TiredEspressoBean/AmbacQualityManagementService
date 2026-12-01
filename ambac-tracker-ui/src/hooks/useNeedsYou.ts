/** "Needs you" — what's waiting on the current user, from every area (GET /api/NeedsYou/,
 *  services/core/attention.py). The home card (limit 8) and the Inbox (no limit) read
 *  this one list. */
import { useQuery, queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";

// From the client's own return type: it's what the hook's data actually is.
export type NeedsYou = Awaited<ReturnType<typeof api.api_NeedsYou_retrieve>>;
export type AttentionItem = NeedsYou["overdue"][number];
export type AttentionBucket = "overdue" | "due_today" | "this_week" | "upcoming";

export const ATTENTION_BUCKETS: AttentionBucket[] = ["overdue", "due_today", "this_week", "upcoming"];

export const needsYouOptions = (limit?: number) => queryOptions({
    queryKey: ["needs-you", limit ?? "all"] as const,
    queryFn: () => api.api_NeedsYou_retrieve({ queries: limit != null ? { limit } : {} }),
    staleTime: 30_000,
});

export function useNeedsYou(limit?: number) {
    return useQuery(needsYouOptions(limit));
}
