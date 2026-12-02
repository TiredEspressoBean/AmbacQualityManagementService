import { useQuery, queryOptions, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { getCookie } from "@/lib/utils";
import { toast } from "sonner";
import type { components, operations } from "@/lib/api/generated-types";
import type { Schema } from "@/lib/api/types";

type SubstepsListQueries = NonNullable<operations["api_Substeps_list"]["parameters"]["query"]>;
type SubstepsListResponse = components["schemas"]["PaginatedSubstepList"];
type Substep = Schema<"Substep">;
type SubstepRequest = Schema<"SubstepRequest">;
type PatchedSubstepRequest = Schema<"PatchedSubstepRequest">;

const QK_BASE = "substeps";

export const substepsOptions = (queries?: SubstepsListQueries) =>
    queryOptions({
        queryKey: [QK_BASE, "list", queries] as const,
        queryFn: () =>
            api.api_Substeps_list(
                (queries ? { queries } : undefined),
            ) as Promise<SubstepsListResponse>,
    });

/** List substeps. Pass `{ step: <step_id> }` to fetch substeps for a step. */
export function useSubsteps(queries?: SubstepsListQueries, opts?: { enabled?: boolean }) {
    return useQuery({ ...substepsOptions(queries), ...opts });
}

export const substepOptions = (id: string | null | undefined) =>
    queryOptions({
        queryKey: [QK_BASE, "detail", id] as const,
        queryFn: () =>
            api.api_Substeps_retrieve({ params: { id: String(id) } }) as Promise<Substep>,
    });

/** Single substep by id. */
export function useSubstep(id: string | null | undefined) {
    return useQuery({ ...substepOptions(id), enabled: Boolean(id) });
}

export function useCreateSubstep() {
    const qc = useQueryClient();
    return useMutation<Substep, unknown, SubstepRequest>({
        // Both callers report a refusal themselves (the substep editor inline, the
        // receiving plan editor in a toast).
        meta: { suppressGlobalError: true },
        mutationFn: (data) =>
            api.api_Substeps_create(data, {
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }) as Promise<Substep>,
        onSuccess: () => {
            qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === QK_BASE });
        },
    });
}

/** Partial update — used by the editor for autosave of body_blocks etc. */
export function useUpdateSubstep() {
    const qc = useQueryClient();
    return useMutation<
        Substep,
        unknown,
        { id: string; data: PatchedSubstepRequest }
    >({
        // The substep editor, its one caller, shows a refusal inline.
        meta: { suppressGlobalError: true },
        mutationFn: ({ id, data }) =>
            api.api_Substeps_partial_update(data, {
                params: { id },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }) as Promise<Substep>,
        onSuccess: (substep) => {
            qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === QK_BASE });
            qc.setQueryData([QK_BASE, "detail", substep.id], substep);
        },
    });
}

/** Atomic reorder. Body: `{ step, order: [substep_id, ...] }`. Backend runs
 *  a two-phase update inside a transaction to dodge the `(step, order)`
 *  unique constraint, so the client just sends the intended final ordering. */
export function useReorderSubsteps() {
    const qc = useQueryClient();
    return useMutation<void, unknown, { step: string; order: string[] }>({
        mutationFn: (body) =>
            api.api_Substeps_reorder_create(body, {
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === QK_BASE });
        },
    });
}

/** Operator-runtime submit: posts every capture for a substep + closes
 *  with a SubstepCompletion. Body shape lives in the backend service
 *  module `Tracker/services/dwi/operator_capture.py`. */
export type OperatorCapture = Record<string, unknown> & {
    node_id: string;
    kind: string;
};
export type SubmitSubstepRequest = {
    /** Exactly one of step_execution / batch_execution — per-part vs
     *  once-per-lot batch capture (3a). The backend rejects both/neither. */
    step_execution?: string;
    batch_execution?: string;
    captures: OperatorCapture[];
    notes?: string;
    signature_data?: string;
    signature_meaning?: string;
    /** The submitter's own password: required, with signature_data, for a substep
     *  authored `requires_signature` (a verified signature). The server derives
     *  how the signature was verified — the client no longer says. */
    password?: string;
};
export type SubmitSubstepResponse = {
    completion_id: string;
    response_count: number;
    quality_report_id: string | null;
    measurement_count: number;
    /** Recorded, but the operator should know (e.g. a gauge past its calibration due date). */
    warnings?: string[];
};

export function useSubmitSubstep() {
    const qc = useQueryClient();
    return useMutation<
        SubmitSubstepResponse,
        unknown,
        { id: string; data: SubmitSubstepRequest }
    >({
        // Every caller reports the server's reason itself (the completion adapters, the
        // batch panel); the global "Operation failed" doubled it.
        meta: { suppressGlobalError: true },
        mutationFn: ({ id, data }) =>
            api.api_Substeps_submit_create(data, {
                params: { id },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }) as Promise<SubmitSubstepResponse>,
        onSuccess: (data) => {
            // Shown here so every screen that submits a substep surfaces them.
            for (const w of data?.warnings ?? []) toast.warning(w, { duration: 10_000 });
            // Invalidate substep + completion queries so badges and
            // operator-side counters refresh.
            qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === QK_BASE });
            // The step's decision panel reads the inspection result this submit may
            // have just set; it kept showing the previous one until a reload.
            qc.invalidateQueries({
                predicate: (q) => q.queryKey[0] === "parts" && q.queryKey[q.queryKey.length - 1] === "decision_options",
            });
        },
    });
}

/** Save one substep's work in progress on its step execution, so the step resumes
 *  where the operator left off (closed tablet, shift handover). Records nothing
 *  official — that's `useSubmitSubstep`, at "Complete step". No cache to invalidate:
 *  the player already holds these values; the draft is only read on the next open. */
export function useSaveCaptureDraft() {
    return useMutation<
        unknown,
        unknown,
        { executionId: string; substepId: string; responses: Record<string, unknown> }
    >({
        mutationFn: ({ executionId, substepId, responses }) =>
            api.api_StepExecutions_save_draft_create(
                { substep: substepId, responses },
                {
                    params: { id: executionId },
                    headers: { "X-CSRFToken": getCookie("csrftoken") },
                },
            ),
    });
}

export function useDeleteSubstep() {
    const qc = useQueryClient();
    return useMutation<void, unknown, string>({
        mutationFn: (id) =>
            api.api_Substeps_destroy(undefined, {
                params: { id },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }) as Promise<void>,
        onSuccess: () => {
            qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === QK_BASE });
        },
    });
}

export type { Substep, SubstepRequest, PatchedSubstepRequest };
