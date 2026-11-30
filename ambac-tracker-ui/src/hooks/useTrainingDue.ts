import { useQuery, queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import type { Schema } from "@/lib/api/types";

export type TrainingDueItem = Schema<"TrainingDueItem">;

/**
 * Everyone's required training that is missing, overdue or expiring — GET /api/TrainingDue/,
 * the same calculation the "Training due" reminder schedule sends. Gated on
 * view_training_matrix (403 otherwise).
 */
export const trainingDueOptions = (expiringWithinDays = 30) => queryOptions({
    queryKey: ["training-due", expiringWithinDays] as const,
    queryFn: () => api.api_TrainingDue_list({ queries: { expiring_within_days: expiringWithinDays } }),
    retry: false,
});

export function useTrainingDue(expiringWithinDays = 30) {
    return useQuery(trainingDueOptions(expiringWithinDays));
}
