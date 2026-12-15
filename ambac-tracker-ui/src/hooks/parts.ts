import type { AdvanceResultLike } from "@/lib/advanceOutcome";
/**
 * Parts API — consolidated hooks file.
 *
 * Owns every read and mutation for the `/api/Parts/...` endpoints. Mutations
 * invalidate via the local `partsKeys` namespace so cache-key drift between
 * factory and invalidator is structurally impossible — both reference the
 * same symbol.
 *
 * For the factory/hook pattern rules (no explicit `useQuery<X>` generic,
 * `Omit<ReturnType<typeof xOptions>, ...>` for options, etc.), see the
 * doc block on `partsOptions` below. The full rationale lives in this file
 * because mutation/invalidation coupling is part of the contract too.
 *
 * Convention for cache keys:
 *
 *   partsKeys.all                    → ["parts"]
 *   partsKeys.list(queries, config)  → ["parts", "list", queries, config]
 *   partsKeys.detail(id)             → ["parts", "detail", id]
 *   partsKeys.metadata()             → ["parts", "metadata"]
 *   partsKeys.traveler(id)           → ["parts", "traveler", id]
 *
 * Every key starts with the literal "parts" so a single predicate-match
 * invalidation (`predicate: q => q.queryKey[0] === "parts"`) or a
 * `partsKeys.all` prefix-match invalidation nukes every Parts query.
 *
 * Historical bug this prevents: before consolidation, the list factory used
 * ["part", ...] (singular) but mutations invalidated ["parts"] (plural).
 * The list never invalidated after bulk operations — silent stale UI.
 */

import { useQuery, useMutation, useQueryClient, queryOptions, mutationOptions, type QueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import type { components, operations } from "@/lib/api/generated-types";
import type { Schema } from "@/lib/api/types";
import { getCookie } from "@/lib/utils";

// =============================================================================
// Types
// =============================================================================

type PartsListQueries = NonNullable<operations["api_Parts_list"]["parameters"]["query"]>;
type PartsListResponse = components["schemas"]["PaginatedPartsList"];
type PartsResponse = Schema<"Parts">;
type TravelerResponse = Schema<"PartTravelerResponse">;

type CreatePartInput = Schema<"PartsRequest">;
type CreatePartResponse = Schema<"Parts">;

type UpdatePartInput = Schema<"PatchedPartsRequest">;
type UpdatePartResponse = Schema<"Parts">;
type UpdatePartVariables = { id: string; data: UpdatePartInput };

type ListHookConfig = { headers?: Record<string, string> };

// =============================================================================
// Cache keys — single source of truth for the Parts namespace.
// =============================================================================

export const partsKeys = {
    all: ["parts"] as const,
    list: (queries?: PartsListQueries, config?: ListHookConfig) =>
        ["parts", "list", queries, config] as const,
    detail: (query: Parameters<typeof api.api_Parts_retrieve>[0]) =>
        ["parts", "detail", query] as const,
    metadata: () => ["parts", "metadata"] as const,
    traveler: (id: string) => ["parts", "traveler", id] as const,
};

// =============================================================================
// Query option factories
// =============================================================================

/**
 * Canonical list-style hook factory.
 *
 * Rules (apply to every factory below):
 *   1. No explicit `useQuery<X, Error>` generic at the call site — spreading
 *      a queryOptions result with explicit generics kills inference and
 *      consumers see `NoInfer<TQueryFnData>` placeholder types.
 *   2. Runtime options typed as `Omit<ReturnType<typeof xOptions>, "queryKey"
 *      | "queryFn">` — derives from the factory's own return type.
 *   3. No cast on `{ queries, ...config }`. This used to say an `as never` was
 *      needed to bridge zodios's deep-readonly Args against the OpenAPI queries
 *      shape; it isn't, provided the queries type is indexed off the client
 *      (`NonNullable<Parameters<typeof api.foo_list>[0]>["queries"]`) rather
 *      than extracted with a conditional type that can fall through.
 *   4. `as Promise<XResponse>` is the single contract for the return type.
 */
export const partsOptions = (queries?: PartsListQueries, config?: ListHookConfig) =>
    queryOptions({
        queryKey: partsKeys.list(queries, config),
        queryFn: () =>
            api.api_Parts_list(
                (queries || config ? { queries, ...config } : undefined),
            ) as Promise<PartsListResponse>,
    });

export const partsMetadataOptions = () =>
    queryOptions({
        queryKey: partsKeys.metadata(),
        queryFn: () => api.api_Parts_metadata_retrieve(),
    });

export const retrievePartOptions = (query: Parameters<typeof api.api_Parts_retrieve>[0]) =>
    queryOptions({
        queryKey: partsKeys.detail(query),
        queryFn: () => api.api_Parts_retrieve(query) as Promise<PartsResponse>,
    });

export const partTravelerOptions = (partId: string) =>
    queryOptions({
        queryKey: partsKeys.traveler(partId),
        // eslint-disable-next-line local/no-double-cast-via-unknown -- api_Parts_traveler_retrieve returns an opaque type; Schema<"PartTravelerResponse"> matches runtime shape
        queryFn: () => api.api_Parts_traveler_retrieve({ params: { id: partId } }) as unknown as Promise<TravelerResponse>,
    });

// =============================================================================
// Read hooks
// =============================================================================

export function useRetrieveParts(
    queries?: PartsListQueries,
    config?: ListHookConfig,
    options?: Omit<ReturnType<typeof partsOptions>, "queryKey" | "queryFn">,
) {
    return useQuery({ ...partsOptions(queries, config), ...options });
}

export function useRetrievePart(
    query: Parameters<typeof api.api_Parts_retrieve>[0],
    options?: { enabled?: boolean },
) {
    return useQuery({ ...retrievePartOptions(query), enabled: options?.enabled ?? true });
}

export function usePartTraveler(partId: string, options?: { enabled?: boolean }) {
    return useQuery({
        ...partTravelerOptions(partId),
        enabled: (options?.enabled ?? true) && !!partId,
    });
}

// =============================================================================
// Mutation namespace + helpers
// =============================================================================

/**
 * Mutation keys. Used by `useIsMutating` / `useMutationState` to track parts
 * mutations from anywhere in the app without prop drilling.
 */
export const partsMutationKeys = {
    create: ["parts", "create"] as const,
    update: ["parts", "update"] as const,
    increment: ["parts", "increment"] as const,
    bulkIncrement: ["parts", "bulk-increment"] as const,
    bulkRollback: ["parts", "bulk-rollback"] as const,
    statusAction: ["parts", "status-action"] as const,
    splitFromLot: ["parts", "split-from-lot"] as const,
    rejoinToLot: ["parts", "rejoin-to-lot"] as const,
    advanceLot: ["parts", "advance-lot"] as const,
    completeStep: ["parts", "complete-step"] as const,
};

export type PartSplitReason =
    | "quarantine"
    | "rework"
    | "scrap";

type SplitFromLotVariables = {
    id: string;
    reason: PartSplitReason;
    rework_target_step_id?: string;
    notes?: string;
};

type RejoinToLotVariables = {
    id: string;
    notes?: string;
};

type AdvanceLotVariables = {
    work_order_id: string;
    step_id: string;
};

const csrfHeaders = () => ({ "X-CSRFToken": getCookie("csrftoken") ?? "" });

const invalidateAllParts = (queryClient: QueryClient) =>
    queryClient.invalidateQueries({
        predicate: (q) => q.queryKey[0] === partsKeys.all[0],
    });

// A part's status changes by hand only through its own action, each with a reason
// (user rulings 2026-11-30): scrap, hold, release, or a lead's correction.
type PartStatusActionVariables =
    | { action: "hold" | "release"; ids: string[]; reason: string }
    // A core among them: why, and on a destroy order how it was destroyed (CoreScrapFields).
    | { action: "scrap"; ids: string[]; reason: string; core?: Record<string, unknown> }
    | { action: "correct_status"; ids: string[]; reason: string;
        status: Parameters<typeof api.api_Parts_correct_status_create>[0]["status"] };

// =============================================================================
// Mutation option factories
//
// Each factory returns a `mutationOptions()` payload. The hook wires it into
// `useMutation`. Mutations invalidate `partsKeys.all` via symbol reference —
// the namespace lives in one place; renaming flows everywhere.
//
// `meta` tags fire global error/success toasts via the QueryClient's
// MutationCache (see src/lib/queryClient.ts). Per-call onError/onSuccess can
// still be supplied at the useMutation call site and runs in addition to the
// global handlers.
// =============================================================================

export const createPartMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<CreatePartResponse, unknown, CreatePartInput>({
        mutationKey: partsMutationKeys.create,
        mutationFn: (data) =>
            api.api_Parts_create(data, { headers: csrfHeaders() }) as Promise<CreatePartResponse>,
        onSuccess: () => invalidateAllParts(queryClient),
        meta: { errorMessage: "Couldn't create part", successMessage: "Part created" },
    });

/**
 * Update mutation with optimistic cache write. The user sees their edit
 * reflected immediately in the detail query; if the server rejects, the
 * cache rolls back via the `context.prev` captured in `onMutate`.
 */
export const updatePartMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<UpdatePartResponse, unknown, UpdatePartVariables, { prev?: PartsResponse }>({
        mutationKey: partsMutationKeys.update,
        mutationFn: ({ id, data }) =>
            api.api_Parts_partial_update(data, {
                params: { id },
                headers: csrfHeaders(),
            }) as Promise<UpdatePartResponse>,
        onMutate: async ({ id, data }) => {
            const detailKey = partsKeys.detail({ params: { id } });
            const cancelFilter = { queryKey: detailKey };
            await queryClient.cancelQueries(cancelFilter);
            const prev = queryClient.getQueryData<PartsResponse>(detailKey);
            if (prev) {
                queryClient.setQueryData<PartsResponse>(detailKey, { ...prev, ...data } as PartsResponse);
            }
            return { prev };
        },
        onError: (_err, { id }, ctx) => {
            if (ctx?.prev) {
                queryClient.setQueryData(partsKeys.detail({ params: { id } }), ctx.prev);
            }
        },
        onSettled: () => invalidateAllParts(queryClient),
        meta: { errorMessage: "Couldn't update part", successMessage: "Part updated" },
    });

export const partIncrementMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<unknown, unknown, string>({
        mutationKey: partsMutationKeys.increment,
        mutationFn: (id) =>
            // Empty body, not absent: the action's `decision` field is optional,
            // so the schema legitimately declares a body. `{}` is what this call
            // has always sent on the wire.
            api.api_Parts_increment_create({}, {
                params: { id },
                headers: csrfHeaders(),
            }),
        onSuccess: () => invalidateAllParts(queryClient),
        meta: { errorMessage: "Couldn't increment part", successMessage: "Part incremented" },
    });

export const bulkIncrementPartsMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<Awaited<ReturnType<typeof api.api_Parts_bulk_increment_create>>, unknown, string[]>({
        mutationKey: partsMutationKeys.bulkIncrement,
        mutationFn: (ids) =>
            api.api_Parts_bulk_increment_create({ ids }, { headers: csrfHeaders() }),
        onSuccess: () => invalidateAllParts(queryClient),
        meta: { errorMessage: "Couldn't increment parts", successMessage: "Parts incremented" },
    });

export const bulkRollbackPartsMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<Awaited<ReturnType<typeof api.api_Parts_bulk_rollback_create>>, unknown, { ids: string[]; reason: string }>({
        mutationKey: partsMutationKeys.bulkRollback,
        mutationFn: ({ ids, reason }) =>
            api.api_Parts_bulk_rollback_create({ ids, reason }, { headers: csrfHeaders() }),
        onSuccess: () => invalidateAllParts(queryClient),
        // No success toast: the response is per part (rolled back / sent for approval /
        // refused), and the caller reports which.
        meta: { errorMessage: "Couldn't roll back parts" },
    });

export const partStatusActionMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<Awaited<ReturnType<typeof api.api_Parts_scrap_create>>, unknown, PartStatusActionVariables>({
        mutationKey: partsMutationKeys.statusAction,
        mutationFn: (v) => {
            const opts = { headers: csrfHeaders() };
            const body = { ids: v.ids, reason: v.reason };
            switch (v.action) {
                case "scrap": return api.api_Parts_scrap_create({ ...body, ...(v.core ?? {}) }, opts);
                case "hold": return api.api_Parts_hold_create(body, opts);
                case "release": return api.api_Parts_release_create(body, opts);
                case "correct_status": return api.api_Parts_correct_status_create({ ...body, status: v.status }, opts);
            }
        },
        onSuccess: () => invalidateAllParts(queryClient),
        // Per-part results: the caller reports which parts were refused and why.
        meta: { errorMessage: "Couldn't change the parts' status" },
    });

// =============================================================================
// Mutation hooks — thin wrappers over the factories.
// =============================================================================

/** `handlesErrors`: the caller toasts the server's reason itself, so the global error
 *  toast is skipped (it showed the same message twice). */
export const useCreatePart = (opts?: { handlesErrors?: boolean }) => {
    const queryClient = useQueryClient();
    const options = createPartMutationOptions(queryClient);
    return useMutation(opts?.handlesErrors ? { ...options, meta: { ...options.meta, suppressGlobalError: true } } : options);
};

export const useUpdatePart = (opts?: { handlesErrors?: boolean }) => {
    const queryClient = useQueryClient();
    const options = updatePartMutationOptions(queryClient);
    return useMutation(opts?.handlesErrors ? { ...options, meta: { ...options.meta, suppressGlobalError: true } } : options);
};

export function usePartIncrementMutation() {
    const queryClient = useQueryClient();
    return useMutation(partIncrementMutationOptions(queryClient));
}

export const useBulkIncrementParts = () => {
    const queryClient = useQueryClient();
    return useMutation(bulkIncrementPartsMutationOptions(queryClient));
};

export const useBulkRollbackParts = () => {
    const queryClient = useQueryClient();
    return useMutation(bulkRollbackPartsMutationOptions(queryClient));
};

export const usePartStatusAction = () => {
    const queryClient = useQueryClient();
    return useMutation(partStatusActionMutationOptions(queryClient));
};

// -----------------------------------------------------------------------------
// Lot-cohesion engine — split + privileged advance
// -----------------------------------------------------------------------------

export const splitPartFromLotMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<unknown, unknown, SplitFromLotVariables>({
        mutationKey: partsMutationKeys.splitFromLot,
        mutationFn: ({ id, reason, rework_target_step_id, notes }) =>
            api.api_Parts_split_from_lot_create(
                {
                    reason,
                    ...(rework_target_step_id ? { rework_target_step_id } : {}),
                    ...(notes ? { notes } : {}),
                },
                { params: { id }, headers: csrfHeaders() },
            ),
        onSuccess: () => invalidateAllParts(queryClient),
        meta: { errorMessage: "Couldn't split part from lot", successMessage: "Part split from lot" },
    });

export const useSplitPartFromLot = () => {
    const queryClient = useQueryClient();
    return useMutation(splitPartFromLotMutationOptions(queryClient));
};

export const rejoinPartToLotMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<unknown, unknown, RejoinToLotVariables>({
        mutationKey: partsMutationKeys.rejoinToLot,
        mutationFn: ({ id, notes }) =>
            api.api_Parts_rejoin_to_lot_create(
                { ...(notes ? { notes } : {}) },
                { params: { id }, headers: csrfHeaders() },
            ),
        onSuccess: () => invalidateAllParts(queryClient),
        meta: { errorMessage: "Couldn't rejoin part to lot", successMessage: "Part rejoined its lot" },
    });

export const useRejoinPartToLot = () => {
    const queryClient = useQueryClient();
    return useMutation(rejoinPartToLotMutationOptions(queryClient));
};

export const advanceLotMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<unknown, unknown, AdvanceLotVariables>({
        mutationKey: partsMutationKeys.advanceLot,
        mutationFn: ({ work_order_id, step_id }) =>
            api.api_Parts_advance_lot_create(
                { work_order_id, step_id },
                { headers: csrfHeaders() },
            ),
        onSuccess: () => invalidateAllParts(queryClient),
        meta: {
            errorMessage: "Couldn't advance lot",
            successMessage: "Lot advancement evaluated",
        },
    });

export const useAdvanceLot = () => {
    const queryClient = useQueryClient();
    return useMutation(advanceLotMutationOptions(queryClient));
};

// 200 whether or not anything moved — read it with advanceOutcome().
type AdvanceLotResult = AdvanceResultLike;

/**
 * Operator "Complete step" — the canonical advancement trigger.
 *
 * Calls `POST /api/Parts/{id}/complete_step/` which synchronously runs
 * the gate via `try_advance_lot` and returns the result. The operator
 * sees the outcome (advanced N steps / blocked with reasons) inline.
 */
export const completeStepMutationOptions = (queryClient: QueryClient) =>
    mutationOptions<AdvanceLotResult, unknown, string>({
        mutationKey: partsMutationKeys.completeStep,
        mutationFn: (partId) =>
            api.api_Parts_complete_step_create(undefined, {
                params: { id: partId },
                headers: csrfHeaders(),
            }) as Promise<AdvanceLotResult>,
        onSuccess: () => invalidateAllParts(queryClient),
        meta: {
            errorMessage: "Couldn't complete step",
            // No successMessage: this answers 200 whether or not the part moved, so a
            // global "Step submitted" toast fired beside "Part didn't move". The caller
            // reports the real outcome — see lib/advanceOutcome.ts.
        },
    });

export const useCompleteStep = () => {
    const queryClient = useQueryClient();
    return useMutation(completeStepMutationOptions(queryClient));
};

// =============================================================================
// 4a — decision-point resolution
// =============================================================================

export type DecisionOptions = Schema<"DecisionOptionsResponse">;
/** One repair a reman check offers (services/reman/repair_routing). */
export type RepairBranch = Schema<"RepairBranch">;

/** Decision-point metadata for a part's current step (4a). Drives the
 *  runtime resolver: branch labels for MANUAL, auto-route note for QA_RESULT. */
export const decisionOptionsOptions = (partId: string | null | undefined) =>
    queryOptions({
        queryKey: [...partsKeys.detail({ params: { id: partId ?? "" } }), "decision_options"] as const,
        queryFn: () =>
            api.api_Parts_decision_options_retrieve({
                params: { id: String(partId) },
            }),
    });

export function useDecisionOptions(partId: string | null | undefined, options?: { enabled?: boolean }) {
    return useQuery({
        ...decisionOptionsOptions(partId),
        enabled: Boolean(partId) && (options?.enabled ?? true),
    });
}

/** Resolve a MANUAL decision point by choosing the routing branch (4a).
 *  Manager/lead-gated server-side (`resolve_step_decision`) — which an operator
 *  at the station may satisfy by having a lead co-sign inline. */
export type ResolveDecisionResult = {
    result: string;
    new_step_id: string | null;
    new_step_name: string | null;
    part_status: string;
    /** Who authorized the routing — the caller, or the lead who co-signed. */
    decided_by?: string;
};
export const useResolveDecision = () => {
    const queryClient = useQueryClient();
    return useMutation<ResolveDecisionResult, unknown, {
        partId: string;
        decision: "DEFAULT" | "ALTERNATE";
        /** Supplied only when the caller lacks `resolve_step_decision` and a
         *  lead is authenticating at their station. */
        cosign_email?: string;
        cosign_password?: string;
    }>({
        mutationFn: ({ partId, decision, cosign_email, cosign_password }) =>
            api.api_Parts_resolve_decision_create(
                { decision, ...(cosign_email ? { cosign_email, cosign_password } : {}) },
                { params: { id: partId }, headers: { "X-CSRFToken": getCookie("csrftoken") } },
            ) as Promise<ResolveDecisionResult>,
        onSuccess: () => invalidateAllParts(queryClient),
    });
};

// =============================================================================
// 4b — rework-cycle / escalation status
// =============================================================================

export type ReworkStatus = {
    total_rework_count: number;
    current_step_name: string | null;
    max_visits: number | null;
    current_visits: number;
    remaining: number | null;
    at_limit: boolean;
    escalation_step_name: string | null;
};

/** Rework-cycle status for a part: cumulative reworks, visits vs the current
 *  step's cap, and the escalation target when the cap is exceeded (4b). */
export const reworkStatusOptions = (partId: string | null | undefined) =>
    queryOptions({
        queryKey: [...partsKeys.detail({ params: { id: partId ?? "" } }), "rework_status"] as const,
        queryFn: () =>
            api.api_Parts_rework_status_retrieve({
                params: { id: String(partId) },
            }) as Promise<ReworkStatus>,
    });

export function useReworkStatus(partId: string | null | undefined, options?: { enabled?: boolean }) {
    return useQuery({
        ...reworkStatusOptions(partId),
        enabled: Boolean(partId) && (options?.enabled ?? true),
    });
}
