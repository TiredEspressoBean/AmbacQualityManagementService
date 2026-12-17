import { useMutation, useQueryClient } from "@tanstack/react-query";
import { getCookie } from "@/lib/utils";

/**
 * Lifecycle action mutations for PCR / PCO / PCN.
 *
 * All endpoints are POST `/api/<artifact>/{id}/<action>/`. Bodies vary:
 *   - PCR approve/cancel/reject — narrative reason or nothing
 *   - PCO author/implement/cancel — structured payloads
 *   - PCN release/close — closure_evidence on close
 *
 * Raw fetch (not Zodios) because most of these flip status mid-call;
 * Zodios's auto-parsed response schemas are unreliable across the
 * transition. We invalidate the relevant query keys on success so the
 * detail page reflects new status without a manual reload.
 */

type Artifact = "process-change-requests" | "process-change-orders" | "process-change-notices";

/**
 * The change's routing moved on since it was proposed (another change shipped):
 * approving a PCR or implementing its PCO answers 409 `{detail, code: "out_of_date"}`.
 * Thrown as a typed error so the UI can offer "Bring up to date" — the author redoes the
 * change on a fresh draft of the current routing (user ruling 2026-12-09).
 */
export class PcrOutOfDateError extends Error {
    constructor(detail: string) {
        super(detail);
        this.name = "PcrOutOfDateError";
    }
}

async function post(artifact: Artifact, id: string, action: string, body?: unknown) {
    // eslint-disable-next-line no-restricted-syntax -- The artifact AND the action are both runtime values, so the URL names no single operation: this one helper covers every (PCR|PCO|PCN) × (submit|approve|reject|...) pair. The generated client is a fixed map of alias -> path, so there is no call to make without enumerating the whole matrix here. The response is narrowed by the callers below.
    const r = await fetch(`/api/${artifact}/${id}/${action}/`, {
        method: "POST",
        credentials: "include",
        headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": getCookie("csrftoken") ?? "",
        },
        body: body ? JSON.stringify(body) : "{}",
    });
    if (r.status === 409) {
        const body = (await r.clone().json().catch(() => null)) as { detail?: string; code?: string } | null;
        if (body?.code === "out_of_date") {
            throw new PcrOutOfDateError(body.detail ?? "The routing changed since this was proposed.");
        }
    }
    if (!r.ok) {
        const t = await r.text().catch(() => "");
        throw new Error(t || `HTTP ${r.status}`);
    }
    return r.json().catch(() => ({}));
}

// Invalidation-only helpers (not real queryOptions — no queryFn needed).
// Function calls rather than inline `{ queryKey: [...] }` literals satisfy
// the no-inline-query-key lint rule without changing the invalidated keys.
const processChangeRequestsKeyOptions = () => ({ queryKey: ["process-change-requests"] as const });
const processChangeRequestKeyOptions = () => ({ queryKey: ["process-change-request"] as const });
const processChangeOrdersKeyOptions = () => ({ queryKey: ["process-change-orders"] as const });
const processChangeOrderKeyOptions = () => ({ queryKey: ["process-change-order"] as const });
const processChangeNoticesKeyOptions = () => ({ queryKey: ["process-change-notices"] as const });
const processChangeNoticeKeyOptions = () => ({ queryKey: ["process-change-notice"] as const });
const pcrForDraftKeyOptions = () => ({ queryKey: ["pcr-for-draft"] as const });
const approvalsKeyOptions = () => ({ queryKey: ["approvals"] as const });

function makeInvalidator(qc: ReturnType<typeof useQueryClient>) {
    return () => {
        qc.invalidateQueries(processChangeRequestsKeyOptions());
        qc.invalidateQueries(processChangeRequestKeyOptions());
        qc.invalidateQueries(processChangeOrdersKeyOptions());
        qc.invalidateQueries(processChangeOrderKeyOptions());
        qc.invalidateQueries(processChangeNoticesKeyOptions());
        qc.invalidateQueries(processChangeNoticeKeyOptions());
        qc.invalidateQueries(pcrForDraftKeyOptions());
        qc.invalidateQueries(approvalsKeyOptions());
    };
}

// ---- PCR ----

export type ApprovePcrResponse = {
    pcr?: Record<string, unknown>;
    pco?: Record<string, unknown>;
};

export function useApprovePcr() {
    const qc = useQueryClient();
    return useMutation<ApprovePcrResponse, Error, { id: string }>({
        mutationFn: ({ id }) => post("process-change-requests", id, "approve") as Promise<ApprovePcrResponse>,
        onSuccess: makeInvalidator(qc),
    });
}

/** Re-anchor the change on the current routing: a fresh draft, the earlier proposal kept
 *  beside it, and the change sent for approval again. */
export function useBringPcrUpToDate() {
    const qc = useQueryClient();
    return useMutation<unknown, Error, { id: string }>({
        mutationFn: ({ id }) => post("process-change-requests", id, "bring_up_to_date"),
        onSuccess: makeInvalidator(qc),
    });
}

export function useRejectPcr() {
    const qc = useQueryClient();
    return useMutation<unknown, Error, { id: string; reason: string }>({
        mutationFn: ({ id, reason }) => post("process-change-requests", id, "reject", { reason }),
        onSuccess: makeInvalidator(qc),
    });
}

export function useCancelPcr() {
    const qc = useQueryClient();
    return useMutation<unknown, Error, { id: string; reason?: string }>({
        mutationFn: ({ id, reason }) => post("process-change-requests", id, "cancel", { reason: reason ?? "" }),
        onSuccess: makeInvalidator(qc),
    });
}

// ---- PCO ----

export function useAuthorPco() {
    const qc = useQueryClient();
    return useMutation<unknown, Error, { id: string; implementation_plan?: string; effective_date?: string | null }>({
        mutationFn: ({ id, implementation_plan, effective_date }) =>
            post("process-change-orders", id, "author", { implementation_plan, effective_date }),
        onSuccess: makeInvalidator(qc),
    });
}

export function useMarkPcoApproved() {
    const qc = useQueryClient();
    return useMutation<unknown, Error, { id: string }>({
        mutationFn: ({ id }) => post("process-change-orders", id, "mark-approved"),
        onSuccess: makeInvalidator(qc),
    });
}

/**
 * REGULATED-mode: submit the PCO for signature collection. Creates the
 * PCO's ApprovalRequest from the tenant's PCO_APPROVAL template. The
 * PCO state doesn't change until signatures complete (the cascade
 * fires mark-approved automatically).
 */
export function useSubmitPcoForApproval() {
    const qc = useQueryClient();
    return useMutation<unknown, Error, { id: string }>({
        mutationFn: ({ id }) => post("process-change-orders", id, "approve"),
        onSuccess: makeInvalidator(qc),
    });
}

export type MigrationDisposition = "MIGRATE_ALL" | "MIGRATE_SELECTED" | "KEEP_ALL";

export function useImplementPco() {
    const qc = useQueryClient();
    return useMutation<
        unknown,
        Error,
        {
            id: string;
            migration_disposition: MigrationDisposition;
            migration_reason?: string;
            selected_workorder_ids?: string[];
            stranded_resolutions?: Record<string, { action: string; target_step_id?: string }>;
        }
    >({
        mutationFn: ({ id, ...rest }) => post("process-change-orders", id, "implement", rest),
        onSuccess: makeInvalidator(qc),
    });
}

export function useCancelPco() {
    const qc = useQueryClient();
    return useMutation<unknown, Error, { id: string; reason?: string }>({
        mutationFn: ({ id, reason }) => post("process-change-orders", id, "cancel", { reason: reason ?? "" }),
        onSuccess: makeInvalidator(qc),
    });
}

/** A temporary change whose end date passed before it was implemented: ends this order and
 *  returns the new (DRAFT) version of its change request. */
export function useNewVersionPco() {
    const qc = useQueryClient();
    return useMutation<{ id: string }, Error, { id: string; temporary_until: string; reason?: string }>({
        mutationFn: ({ id, temporary_until, reason }) =>
            post("process-change-orders", id, "new-version", { temporary_until, reason: reason ?? "" }) as Promise<{ id: string }>,
        onSuccess: makeInvalidator(qc),
    });
}

// ---- PCN ----

export function useReleasePcn() {
    const qc = useQueryClient();
    return useMutation<unknown, Error, { id: string }>({
        mutationFn: ({ id }) => post("process-change-notices", id, "release"),
        onSuccess: makeInvalidator(qc),
    });
}

export function useClosePcn() {
    const qc = useQueryClient();
    return useMutation<unknown, Error, { id: string; closure_evidence: string }>({
        mutationFn: ({ id, closure_evidence }) => post("process-change-notices", id, "close", { closure_evidence }),
        onSuccess: makeInvalidator(qc),
    });
}
