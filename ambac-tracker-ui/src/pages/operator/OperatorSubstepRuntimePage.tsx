/**
 * OperatorSubstepRuntimePage — Tulip-style player redesign.
 *
 * Architecture (per the design pass we just ran):
 * - One substep at a time, full-bleed, centered max-width on tablet
 * - Top progress rail: Step name + substep dots (filled / current / pending)
 * - Bottom fixed action bar: large "Confirm & next" primary, secondary actions
 * - Substep responses are sealed client-side on confirm (auto-advance);
 *   server flush is opportunistic via `useSubmitSubstep` and forced at
 *   end-of-step
 * - End-of-step review screen — operator sees what they recorded, can jump
 *   back to edit, then "Complete step" flushes the rest
 * - URL carries the current substep index so refresh / kiosk-handoff
 *   resume cleanly
 *
 * Out of scope this iteration (follow-up):
 * - Required-field "amber pill" affordance per capture
 * - Out-of-spec blocked panel for inspection-point measurement failures
 * - Sampling-rule "Sampled check — this part" badge logic
 * - Kiosk-specific session binding (auto-fill provider)
 *
 * URL: `/operator/steps/$stepId/substeps?part=&workOrder=&execution=&at=`
 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useParams, useSearch, useNavigate } from "@tanstack/react-router";
import { toast } from "sonner";
import {
    Loader2,
    ArrowLeft,
    ArrowRight,
    Check,
    Bug,
    FlaskConical,
    PenLine,
    ListChecks,
    Pencil,
    ShieldAlert,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useSubsteps, useSubmitSubstep } from "@/hooks/useSubsteps";
import { draftsSettled, useDraftAutosave } from "@/lib/dwi/capture-draft-saver";
import { useSignaturePrompt } from "@/components/dwi/useSignaturePrompt";
import type { Substep } from "@/hooks/useSubsteps";
import { getCookie } from "@/lib/utils";

const csrfHeaders = () => ({ "X-CSRFToken": getCookie("csrftoken") ?? "" });
import {
    OperatorResponseContext,
    type OperatorResponses,
    type OperatorResponseContextValue,
} from "@/components/dwi/shared/OperatorResponseContext";
import {
    PartContext,
    type PartContextValue,
} from "@/components/dwi/shared/PartContext";
import { SubstepOperatorView } from "@/components/dwi/SubstepOperatorView";
import { BatchPanel } from "@/components/dwi/BatchPanel";
import { useBatchesForWoStep } from "@/hooks/useBatchExecutions";
import { DecisionResolverPanel } from "@/components/dwi/DecisionResolverPanel";
import { ReworkLimitBanner } from "@/components/dwi/ReworkLimitBanner";
import { FpiStatusBanner } from "@/components/fpi-status-banner";
import { FpiSignOffDialog } from "@/components/fpi-sign-off-dialog";
import { useFpiCheckStatus } from "@/hooks/useFpiRecords";
import { useRetrieveParts, useCompleteStep } from "@/hooks/parts";
import {
    useSamplingDecisionsForExecution,
    buildOutcomeMap,
    type SamplingOutcome,
} from "@/hooks/useSamplingDecisions";
import {
    buildCaptures,
    findMissingRequired,
    needsBoundReport,
    summarizeResponses,
} from "@/lib/dwi/build-captures";
import { queryOptions, useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { type CapturedMeasurement } from "@/components/dwi/ReceivingAcceptanceStage";
import { useSamplePlan } from "@/hooks/useReceivingMutations";
import {
    resolveCompletion,
    advanceToNextQueuedPart,
    type CompletionContext,
} from "./completion-adapters";
import type { OperatorRuntimeSearchParams } from "@/lib/routes/operator-runtime-search";

// What the step holds — read fresh on every visit, never from a cache (walk 2026-11-03:
// reopening within the cache's life showed the draft from the start of the previous
// visit, and the runtime hydrates once, so the newer entries never appeared). It waits
// for draft saves still in flight, so the exit save of the visit just left is in it.
const captureStateOptions = (executionId: unknown, enabled: boolean) =>
    queryOptions({
        queryKey: ["capture-state", executionId],
        queryFn: async () => {
            await draftsSettled();
            return api.api_StepExecutions_capture_state_retrieve({
                params: { id: executionId as string },
            });
        },
        staleTime: 0,
        gcTime: 0,
        enabled,
    });

// The visit itself: whether this check offers "Needs repair" is the server's answer.
const stepExecutionOptions = (executionId: unknown) =>
    queryOptions({
        queryKey: ["step-execution", executionId],
        queryFn: () => api.api_StepExecutions_retrieve({ params: { id: executionId as string } }),
        enabled: Boolean(executionId),
    });

type RouteParams = { stepId: string };
// Derived from the schema the router validates with, rather than restated
// here — the two can't drift, and the ids are known-good UUIDs by the time
// this page renders because the route rejects malformed ones.
type SearchParams = OperatorRuntimeSearchParams;

export function OperatorSubstepRuntimePage() {
    const params = useParams({ strict: false }) as Partial<RouteParams>;
    const search = useSearch({ strict: false }) as Partial<SearchParams>;
    const navigate = useNavigate();
    const stepId = params.stepId;

    const { data, isLoading, isError, error } = useSubsteps(
        stepId ? { step: stepId } : undefined,
    );

    // One response map per substep so each substep submit sees only its own
    // captures. Sealed via "Confirm & next" — the in-memory map is the
    // canonical "what the operator has filled out" until end-of-step server
    // flush.
    const [responsesBySubstepId, setResponsesBySubstepId] = useState<
        Record<string, OperatorResponses>
    >({});

    // Sealed = substep was Confirmed by the operator. Auto-advance + the
    // review screen both key off this set.
    const [confirmedIds, setConfirmedIds] = useState<Set<string>>(new Set());

    const setResponseFor = (substepId: string, node_id: string, value: unknown) => {
        setResponsesBySubstepId((prev) => ({
            ...prev,
            [substepId]: { ...(prev[substepId] ?? {}), [node_id]: value },
        }));
    };

    // QR ids pre-bound for the inspection-point substeps we've already
    // landed on this session. Keyed by substep id so each inspection
    // point gets its own (part, step)-scoped inspection record. Populated
    // by the eager `ensure_inspection_qr` effect below; consumed by the
    // partContext memo so PartAnnotation et al. can find their bound QR
    // without waiting for substep submit.
    const [qrIdBySubstepId, setQrIdBySubstepId] = useState<Record<string, string>>({});

    // Resolve the active substep id eagerly so the eager-bind effect can
    // run unconditionally (Rules of Hooks: no conditional hook calls).
    // Falls back to undefined while data is loading; the effect bails.
    // useMemo, not a bare `?? []`: the fallback builds a NEW array on every
    // render while data is undefined, so the memo below never actually memoised.
    const rawSubsteps = useMemo(
        () => (data?.results as Substep[] | undefined) ?? [],
        [data],
    );
    // Receiving, unit by unit: a lot-level check (`once_per_lot` — is the CoC present
    // and correct?) is asked on the first sampled unit only. `unit` is only ever set in
    // that unit-by-unit walk, so past 1 means "a later unit of the same lot".
    const laterUnit = Number(search.unit ?? 1) > 1;
    const sortedForBind = useMemo(
        () => [...rawSubsteps]
            .filter((s) => !(laterUnit && (s as { once_per_lot?: boolean }).once_per_lot))
            .sort((a, b) => (a.order ?? 0) - (b.order ?? 0)),
        [rawSubsteps, laterUnit],
    );
    const rawAtBind = Number(search.at ?? 0);
    const atBind = Number.isFinite(rawAtBind)
        ? Math.max(0, Math.min(rawAtBind, sortedForBind.length))
        : 0;
    const activeSubstep =
        atBind < sortedForBind.length ? sortedForBind[atBind] : undefined;
    const activeSubstepId = activeSubstep?.id;
    // A BATCH substep's inspection is the load's, reported once on the batch's report (in
    // the batch panel) — pre-binding a per-part report here left a PENDING report behind
    // on every unit in the load.
    const activeIsInspectionPoint = Boolean(activeSubstep?.is_inspection_point)
        && activeSubstep?.scope !== "batch";
    // Pre-bind only for a substep whose capture needs the report while it's worked
    // (the 3D annotator). Binding on every inspection point left a PENDING report
    // behind whenever someone merely opened the step (2026-12-03); everything else
    // gets its report at Confirm.
    const activeNeedsBoundReport = activeIsInspectionPoint
        && needsBoundReport(activeSubstep?.body_blocks ?? undefined);

    // Flatten the measurement captures across all substeps — feeds the
    // receiving acceptance stage's family verdict (attribute count / Z1.9 x̄·s).
    const capturedMeasurements = useMemo<CapturedMeasurement[]>(() => {
        const out: CapturedMeasurement[] = [];
        for (const s of sortedForBind) {
            const caps = buildCaptures(
                s.body_blocks,
                responsesBySubstepId[s.id] ?? {},
            );
            for (const c of caps) {
                if (c.kind !== "measurement") continue;
                out.push({
                    definition_id: String(c.measurement_definition_id ?? ""),
                    value_numeric: (c.value_numeric as number | null) ?? null,
                    value_pass_fail: (c.value_string as string) || null,
                });
            }
        }
        return out;
    }, [sortedForBind, responsesBySubstepId]);

    // The defects captured in this run (error type ids), not yet saved: the receiving
    // review counts them before anything is recorded — a preview, not a commit.
    const capturedDefectTypeIds = useMemo<string[]>(() => {
        const out: string[] = [];
        for (const s of sortedForBind) {
            for (const c of buildCaptures(s.body_blocks, responsesBySubstepId[s.id] ?? {})) {
                if (c.kind !== "defects") continue;
                for (const r of ((c.rows as { error_type_id?: string }[] | undefined) ?? [])) {
                    if (r.error_type_id) out.push(String(r.error_type_id));
                }
            }
        }
        return out;
    }, [sortedForBind, responsesBySubstepId]);

    // Receiving unit-by-unit cadence. Variables (Z1.9) needs n individual
    // readings, so the operator walks the substeps once per sampled unit and
    // each pass stamps its sample_number. Attribute plans stay single-pass
    // (aggregate defectives count on the acceptance stage).
    const isReceiving = Boolean(search.material_lot);
    const { data: recvPlan } = useSamplePlan(isReceiving ? search.material_lot : undefined);
    const unitCount = recvPlan?.sample_size ?? 1;
    const isUnitMode = isReceiving && recvPlan?.k != null && unitCount > 1;
    const currentUnit = Math.max(1, Number(search.unit ?? 1));

    // Fresh capture state per unit — clear when the unit index changes.
    useEffect(() => {
        if (!isUnitMode) return;
        setResponsesBySubstepId({});
        setConfirmedIds(new Set());
    }, [search.unit, isUnitMode]);

    // A different visit — the queue moving to the next part keeps this page mounted —
    // starts from its own stored captures, not the last part's entries: hydration keeps
    // whatever is already on screen, so they carried over and autosave would have
    // written them into the next part's draft. Declared before the hydration effect, so
    // in one commit the clear runs first. The inspection-report bindings are per visit
    // too (each part's inspection has its own report), so they clear with it.
    useEffect(() => {
        setResponsesBySubstepId({});
        setConfirmedIds(new Set());
        setQrIdBySubstepId({});
    }, [search.execution]);

    // Hydrate prior captures from the server (the source of truth). Opening an
    // execution whose operator already did the work should show their entered
    // values + a correct "N of M confirmed / K missing" summary, not a blank
    // form. The server reconstructs {substep_id: {node_id: response}} from its
    // stored SubstepResponse / StepExecutionMeasurement rows; we drop it straight
    // into the in-session map and derive confirmed via the SAME findMissingRequired
    // the live capture path uses. Skipped in receiving unit-mode (each unit is a
    // deliberately fresh pass).
    const { data: captureState } = useQuery(
        captureStateOptions(search.execution, Boolean(search.execution) && !isUnitMode));
    const { data: stepExecution } = useQuery(stepExecutionOptions(search.execution));
    // The step's name for the header, from the visit; a load or a receiving pass has no
    // visit here, so it comes from the step itself.
    const { data: stepRow } = useQuery({
        queryKey: ["steps", "detail", stepId],
        queryFn: () => api.api_Steps_retrieve({ params: { id: stepId as string } }),
        enabled: Boolean(stepId) && !search.execution,
        staleTime: 5 * 60_000,
    });
    const stepTitle = (stepExecution?.step_info as { name?: string } | undefined)?.name ?? stepRow?.name;

    // Autosave the substep on screen (services: save-draft). Batch substeps are the
    // load's, and receiving's unit-by-unit passes start fresh, so neither is drafted.
    // Held off until the stored draft has loaded (`hydratedFor`), so an empty screen
    // is never saved over it.
    const [hydratedFor, setHydratedFor] = useState<string | null>(null);
    // One "couldn't save" warning per visit, not one per substep.
    const draftWarned = useRef(false);
    const draftable = Boolean(search.execution) && !isUnitMode
        && Boolean(activeSubstep) && activeSubstep?.scope !== "batch";
    const { markSaved } = useDraftAutosave({
        current: draftable && search.execution && activeSubstep
            ? {
                executionId: search.execution,
                substepId: activeSubstep.id,
                responses: (responsesBySubstepId[activeSubstep.id] ?? {}) as Record<string, unknown>,
            }
            : null,
        ready: Boolean(search.execution) && hydratedFor === search.execution,
        onRefused: (detail) => toast.error("Your entries aren't being saved", { description: detail }),
        onSignedOut: () => toast.error("Your last entries weren't saved", {
            description: "You were signed out before they reached the server. " +
                "Sign in and re-enter them on the step.",
            duration: Infinity,
        }),
        onFailed: () => {
            if (draftWarned.current) return;
            draftWarned.current = true;
            toast.warning("Couldn't save your progress", {
                description: "It's still on this screen, and Complete step records it. " +
                    "Closing this step now would lose it.",
            });
        },
    });

    useEffect(() => {
        const exec = search.execution;
        if (!exec || isUnitMode || !captureState || sortedForBind.length === 0) return;
        if (hydratedFor === exec) return; // once per execution
        const state = captureState as Record<string, Record<string, unknown>>;
        if (!state || Object.keys(state).length === 0) {
            setHydratedFor(exec);
            return;
        }
        markSaved(exec, state);
        setHydratedFor(exec);
        // The stored state is the base; anything already on screen lays over it, per node.
        // Not "keep what's on screen if anything is": a signature block mirrors its record
        // into its node as it mounts, so the screen was rarely empty by the time the stored
        // state arrived, and the stored entries were dropped (walk 2026-11-03).
        setResponsesBySubstepId((prev) => {
            const merged: Record<string, OperatorResponses> = { ...(state as Record<string, OperatorResponses>) };
            for (const [sid, nodes] of Object.entries(prev)) {
                merged[sid] = { ...(merged[sid] ?? {}), ...nodes };
            }
            return merged;
        });
        const done = new Set<string>();
        for (const s of sortedForBind) {
            const resp = state[s.id];
            if (resp && findMissingRequired(s.body_blocks, resp).length === 0) done.add(s.id);
        }
        setConfirmedIds((prev) => (prev.size ? prev : done));
        // Opened without a position (Resume, a link): continue at the first substep
        // not yet complete, or the review when all are. Batch substeps are the load's,
        // worked from the batch panel, so they don't hold the position back.
        if (search.at == null) {
            const next = sortedForBind.findIndex((s) => s.scope !== "batch" && !done.has(s.id));
            const at = next === -1 ? sortedForBind.length : next;
            if (at > 0) {
                navigate({
                    to: "/operator/steps/$stepId/substeps",
                    params: { stepId: stepId as string },
                    search: (prev) => ({ ...prev, at }),
                    replace: true,
                });
            }
        }
    }, [captureState, search.execution, search.at, isUnitMode, sortedForBind, hydratedFor,
        markSaved, navigate, stepId]);

    // Pre-bind a QualityReports row when the operator lands on an inspection-point
    // substep whose 3D annotator needs the QR id *before* submit, to attach findings
    // to it as the operator works. The endpoint is idempotent — re-calls return the
    // same row.
    useEffect(() => {
        if (!activeSubstepId || !activeNeedsBoundReport) return;
        if (!search.execution) return; // can't bind without a step_execution
        if (qrIdBySubstepId[activeSubstepId]) return; // already bound
        let cancelled = false;
        api.api_Substeps_ensure_inspection_qr_create(
            { step_execution: search.execution },
            { params: { id: activeSubstepId }, headers: csrfHeaders() },
        )
            .then((resp) => {
                if (cancelled) return;
                const qrId = resp?.quality_report_id;
                if (qrId) {
                    setQrIdBySubstepId((prev) =>
                        prev[activeSubstepId] === qrId
                            ? prev
                            : { ...prev, [activeSubstepId]: qrId },
                    );
                }
            })
            .catch((err: unknown) => {
                console.error("ensure_inspection_qr failed:", err);
            });
        return () => {
            cancelled = true;
        };
    }, [activeSubstepId, activeNeedsBoundReport, search.execution, qrIdBySubstepId]);

    const submit = useSubmitSubstep();
    // Verified signatures for `requires_signature` substeps, asked for at Complete step.
    const signaturePrompt = useSignaturePrompt();
    const completeStep = useCompleteStep();

    // FPI hold state for the review stage. `can_advance_from_step` blocks EVERY
    // part at a step whose FPI isn't PASSED/WAIVED — including the first piece
    // itself — so "Complete step" is the point where the operator actually hits
    // the hold. Surfacing it there (rather than only in the top-of-page banner)
    // means they walk into it in the flow instead of having to notice a banner.
    const fpiStatusQuery = useFpiCheckStatus(search.workOrder ?? "", stepId);
    const fpiHold = useMemo(() => {
        const s = fpiStatusQuery.data;
        if (!s?.requires_fpi || s.satisfied || !s.has_pending || !s.pending_fpi_id) {
            return null;
        }
        return {
            fpiId: s.pending_fpi_id,
            canSignOff: Boolean(s.can_sign_off),
            assurance: s.assurance,
            partLabel: s.designated_part_label ?? null,
            firstPieceReady: Boolean(s.first_piece_ready),
        };
    }, [fpiStatusQuery.data]);

    // SamplingDecisions for this StepExecution. Called unconditionally to
    // satisfy Rules of Hooks; the query is `enabled` only when an execution
    // id is present, so a missing exec is a cheap no-op.
    const { data: decisionsData } = useSamplingDecisionsForExecution(
        search.execution ?? "",
    );
    const outcomeBySubstepId = useMemo(
        () => buildOutcomeMap(decisionsData?.results),
        [decisionsData],
    );

    // Cohort parts at this (WO, Step) — fuels the BatchPanel's "Start
    // batch with cohort" action. Enabled only when both ids are present.
    // This step's loads (the BatchPanel's own query, so cached): names a load in the header.
    const { data: loadsData } = useBatchesForWoStep(search.workOrder ?? "", stepId ?? "");
    const cohortQueryEnabled = Boolean(search.workOrder && stepId);
    const { data: cohortPartsData } = useRetrieveParts(
        cohortQueryEnabled
            // exclude_terminal: a scrapped/cancelled/shipped part sitting at the
            // step is not live work and must not be selectable into a load.
            ? { work_order: search.workOrder, step: stepId, exclude_terminal: true, limit: 500 }
            : undefined,
        undefined,
        { enabled: cohortQueryEnabled },
    );
    const cohortParts = useMemo(
        () =>
            (cohortPartsData?.results ?? [])
                // The Parts list serializer doesn't expose a split-off marker, so
                // this narrows optionally: a future `split_from_cohort` field would
                // exclude solo-advancing parts; until then it's a no-op passthrough.
                .filter((p) => !(p as { split_from_cohort?: boolean }).split_from_cohort)
                .map((p) => ({
                    id: String(p.id), label: p.ERP_id ?? String(p.id).slice(0, 8),
                    // A held unit (quarantined, or on hold — e.g. a core awaiting the
                    // customer's answer) isn't loadable: sealing the load would carry it
                    // past its hold. Shown, disabled, with why — as Start Work does.
                    // A voided result is re-captured before QA closes its disposition.
                    held: p.part_status === "QUARANTINED" && !p.awaiting_recapture ? "quarantined — waiting on its disposition"
                        : p.part_status === "ON_HOLD" ? "on hold" : undefined,
                })),
        [cohortPartsData],
    );
    // A >500-part cohort would silently truncate the batch-start list (§3.10);
    // surface it so the operator never starts a load on a partial cohort.
    const cohortTruncated = Boolean(
        cohortPartsData &&
            (cohortPartsData.count ?? 0) > (cohortPartsData.results?.length ?? 0),
    );

    if (!stepId) {
        return <MissingStepIdScreen />;
    }
    if (isLoading) {
        return <LoadingScreen />;
    }
    if (isError) {
        return <ErrorScreen error={error} />;
    }

    const substeps: Substep[] = (data?.results as Substep[] | undefined) ?? [];
    const sortedSubsteps = [...substeps]
        .filter((s) => !(laterUnit && (s as { once_per_lot?: boolean }).once_per_lot))
        .sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
    if (sortedSubsteps.length === 0) {
        // A step can legitimately have no substeps — most commonly a pure
        // decision point (routing, no work to instruct). Still render the
        // runtime banners (they self-hide when not applicable) so a decision
        // point shows its resolver and a capped step shows its rework status,
        // rather than dead-ending on the "author substeps" prompt.
        return (
            <div className="flex h-full min-h-0 flex-col bg-background operator-runtime">
                <main className="flex min-h-0 flex-1 justify-center overflow-auto p-6">
                    <div className="w-full max-w-3xl space-y-4">
                        {search.workOrder && (
                            <FpiStatusBanner workOrderId={search.workOrder} stepId={stepId} partId={search.part} />
                        )}
                        {search.part && <ReworkLimitBanner partId={search.part} />}
                        {search.part && (
                            <DecisionResolverPanel
                                partId={search.part}
                                onResolved={() =>
                                    advanceToNextQueuedPart({
                                        queue: search.queue ?? "",
                                        workOrderId: search.workOrder ?? null,
                                        navigate,
                                    })
                                }
                            />
                        )}
                        <EmptyStepScreen />
                    </div>
                </main>
            </div>
        );
    }


    // Index 0..n-1 selects a substep; index n is the end-of-step review.
    const rawAt = Number(search.at ?? 0);
    const at = Number.isFinite(rawAt) ? Math.max(0, Math.min(rawAt, sortedSubsteps.length)) : 0;
    const isReview = at >= sortedSubsteps.length;
    const current = isReview ? null : sortedSubsteps[at];

    // Leaving a substep saves its draft on the way (useDraftAutosave), as does leaving
    // the step, hiding the tab, or logging out.
    const goTo = (idx: number) => {
        navigate({
            to: "/operator/steps/$stepId/substeps",
            params: { stepId },
            search: {
                part: search.part,
                workOrder: search.workOrder,
                material_lot: search.material_lot,
                osp_shipment: search.osp_shipment,
                execution: search.execution,
                unit: search.unit,
                queue: search.queue,
                debug: search.debug,
                at: idx,
            },
        });
    };

    const totalCaptures = Object.values(responsesBySubstepId).reduce(
        (n, m) => n + Object.keys(m).length,
        0,
    );

    const partContext: PartContextValue = {
        part_id: search.part ?? null,
        work_order_id: search.workOrder ?? null,
        step_execution_id: search.execution ?? null,
        // BATCH-scope substeps are captured in BatchPanel, which provides its own
        // context carrying the load — a step can have several open at once.
        substep_id: current?.id ?? null,
        quality_report_id: current ? (qrIdBySubstepId[current.id] ?? null) : null,
        repair_result_offered: stepExecution?.repair_result_offered === true,
    };

    // Resolve the completion behaviour for this run's subject (part advancement,
    // receiving acceptance, …). The generic player is unchanged; only the ending
    // differs — see ./completion-adapters.
    const completionCtx: CompletionContext = {
        stepId,
        substeps: sortedSubsteps,
        responsesBySubstepId,
        stepExecutionId: search.execution ?? null,
        partId: search.part ?? null,
        workOrderId: search.workOrder ?? null,
        materialLotId: search.material_lot ?? null,
        ospShipmentId: search.osp_shipment ?? null,
        queue: search.queue ?? "",
        unitMode: isUnitMode,
        unit: currentUnit,
        unitCount,
        capturedMeasurements,
        capturedDefectTypeIds,
        search,
        navigate,
        submit,
        completeStep,
        requestSignature: signaturePrompt.request,
    };
    const completion = resolveCompletion(completionCtx);
    // The unit in the header; on a load, the load — naming one of three parts read as
    // working that one (walk 2026-12-02).
    const partId = stepExecution?.part_info?.id ? String(stepExecution.part_info.id) : null;
    const myLoad = partId
        ? (loadsData?.results ?? []).find((b) => !b.completed_at && (b.parts ?? []).map(String).includes(partId))
        : undefined;
    const loadSize = myLoad?.parts?.length ?? 0;
    const unitLabel = loadSize > 1 ? `Load of ${loadSize}` : stepExecution?.part_info?.ERP_id;

    return (
        <PartContext.Provider value={partContext}>
            <div className="flex h-full min-h-0 flex-col bg-background operator-runtime">
                <ProgressRail
                    heading={[stepTitle, unitLabel].filter(Boolean).join(" · ") || undefined}
                    substeps={sortedSubsteps}
                    currentIdx={at}
                    confirmedIds={confirmedIds}
                    outcomeBySubstepId={outcomeBySubstepId}
                    onJump={goTo}
                />

                {isUnitMode && (
                    <div className="shrink-0 border-b bg-muted/30 px-6 py-2 text-sm">
                        <span className="font-medium">Sampled unit {currentUnit} of {unitCount}</span>
                        <span className="ml-2 text-muted-foreground">
                            Record this unit's reading, then continue to the next — the lot verdict is computed from all {unitCount}.
                        </span>
                    </div>
                )}

                <main className="flex min-h-0 flex-1 justify-center overflow-auto p-6">
                    <div className="w-full max-w-3xl space-y-4">
                        {search.workOrder && (
                            <FpiStatusBanner workOrderId={search.workOrder} stepId={stepId} partId={search.part} />
                        )}
                        {search.part && <ReworkLimitBanner partId={search.part} />}
                        {search.part && (
                            <DecisionResolverPanel
                                partId={search.part}
                                onResolved={() =>
                                    advanceToNextQueuedPart({
                                        queue: search.queue ?? "",
                                        workOrderId: search.workOrder ?? null,
                                        navigate,
                                    })
                                }
                            />
                        )}
                        {sortedSubsteps.some((s) => s.scope === "batch") && search.workOrder && (
                            <BatchPanel
                                workOrderId={search.workOrder}
                                stepId={stepId}
                                cohortParts={cohortParts}
                                cohortTruncated={cohortTruncated}
                            />
                        )}
                        {isReview ? (
                            <ReviewStage
                                substeps={sortedSubsteps}
                                responsesBySubstepId={responsesBySubstepId}
                                outcomeBySubstepId={outcomeBySubstepId}
                                onEdit={(idx) => goTo(idx)}
                                onCompleteStep={async () => {
                                    await completion.onComplete?.(completionCtx);
                                    // Committing the first piece's captures is what makes it
                                    // ready for buy-off — re-read so sign-off appears now.
                                    if (fpiHold) void fpiStatusQuery.refetch();
                                }}
                                completing={submit.isPending || completeStep.isPending}
                                stepExecutionAvailable={Boolean(search.execution)}
                                fpiHold={fpiHold}
                                // Subject-specific ending (part advance / receiving accept / …).
                                completionFooter={
                                    completion.Footer ? <completion.Footer ctx={completionCtx} /> : undefined
                                }
                            />
                        ) : current && current.scope === "batch" ? (
                            // A BATCH substep is captured once for the load, in the panel
                            // above — not per part. Rendering its inputs here asked each
                            // part for the load's fields again (and could loop: a load-bound
                            // node in a part's context never settles).
                            <div className="rounded-lg border bg-muted/30 p-5 text-sm">
                                <div className="font-medium">{current.title}</div>
                                <p className="mt-1 text-muted-foreground">
                                    This is done once for the load — capture and seal it in the batch
                                    panel above. Nothing to record here for this part.
                                </p>
                            </div>
                        ) : current ? (
                            <SubstepStage
                                substep={current}
                                responses={responsesBySubstepId[current.id] ?? {}}
                                setResponse={(node_id, value) => setResponseFor(current.id, node_id, value)}
                                outcome={outcomeBySubstepId[current.id]}
                            />
                        ) : null}
                    </div>
                </main>

                {!isReview && current && (
                    <ActionBar
                        substep={current}
                        responses={responsesBySubstepId[current.id] ?? {}}
                        isFirst={at === 0}
                        isLast={at === sortedSubsteps.length - 1}
                        outcome={outcomeBySubstepId[current.id]}
                        onBack={() => goTo(at - 1)}
                        onConfirm={() => {
                            setConfirmedIds((prev) => new Set(prev).add(current.id));
                            goTo(at + 1);
                        }}
                    />
                )}

                {search.debug === "1" && (
                    <DebugPane
                        responsesBySubstepId={responsesBySubstepId}
                        totalCaptures={totalCaptures}
                    />
                )}

                {signaturePrompt.dialog}

            </div>
        </PartContext.Provider>
    );
}

// ============================================================================
// Top progress rail
// ============================================================================

function ProgressRail({
    heading,
    subheading,
    substeps,
    currentIdx,
    confirmedIds,
    outcomeBySubstepId,
    onJump,
}: {
    /** What is being worked: "<step> · <serial>" (walk 2026-12-02: the runtime never
     *  named the step or the unit, on the screen where a wrong unit is a physical
     *  mistake). */
    heading?: string;
    subheading?: string;
    substeps: Substep[];
    currentIdx: number;
    confirmedIds: Set<string>;
    outcomeBySubstepId: Record<string, SamplingOutcome>;
    onJump: (idx: number) => void;
}) {
    const reviewIdx = substeps.length;
    const sampledOutCount = substeps.filter(
        (s) => outcomeBySubstepId[s.id] === "deselected",
    ).length;
    return (
        <div className="sticky top-0 z-10 shrink-0 border-b bg-background px-6 py-3">
            {heading && (
                <div className="mb-1 flex flex-wrap items-baseline gap-x-3">
                    <h1 className="text-2xl font-semibold tracking-tight">{heading}</h1>
                    {subheading && <span className="text-base text-muted-foreground">{subheading}</span>}
                </div>
            )}
            <div className="mb-2 flex items-baseline justify-between">
                <div className="text-base font-medium">
                    {currentIdx >= reviewIdx
                        ? "Review"
                        : `Substep ${currentIdx + 1} of ${substeps.length}`}
                </div>
                <div className="text-sm text-muted-foreground">
                    {confirmedIds.size} of {substeps.length} confirmed
                    {sampledOutCount > 0 && (
                        <span className="ml-2">· {sampledOutCount} not in sample</span>
                    )}
                </div>
            </div>
            <div className="flex items-center gap-1">
                {substeps.map((s, i) => {
                    const isConfirmed = confirmedIds.has(s.id);
                    const isCurrent = i === currentIdx;
                    const outcome = outcomeBySubstepId[s.id];
                    const isDeselected = outcome === "deselected";
                    return (
                        <button
                            key={s.id}
                            type="button"
                            onClick={() => onJump(i)}
                            title={`${i + 1}. ${s.title}${isDeselected ? " — not in sample" : ""}`}
                            // A 44 px target around the slim bar: the 8 px bar was the
                            // whole target (walk 2026-12-02).
                            className="group flex h-11 flex-1 items-center"
                            aria-label={`Jump to substep ${i + 1}: ${s.title}`}
                        >
                            <span className={`h-2.5 w-full rounded-full transition ${
                                isCurrent
                                    ? "bg-primary/30 ring-2 ring-primary ring-offset-1 ring-offset-background"
                                    : isConfirmed
                                        ? "bg-success"
                                        : isDeselected
                                            ? "bg-muted-foreground/20 group-hover:bg-muted-foreground/40"
                                            : "bg-muted group-hover:bg-muted-foreground/30"
                            }`} />
                        </button>
                    );
                })}
                <button
                    type="button"
                    onClick={() => onJump(reviewIdx)}
                    title="End-of-step review"
                    className="group flex h-11 w-11 items-center"
                    aria-label="Jump to review"
                >
                    <span className={`h-2.5 w-full rounded-full transition ${
                        currentIdx === reviewIdx
                            ? "bg-primary"
                            : "bg-muted group-hover:bg-muted-foreground/30"
                    }`} />
                </button>
            </div>
        </div>
    );
}

// ============================================================================
// Substep stage — one substep, full attention
// ============================================================================

function SubstepStage({
    substep,
    responses,
    setResponse,
    outcome,
}: {
    substep: Substep;
    responses: OperatorResponses;
    setResponse: (node_id: string, value: unknown) => void;
    outcome?: SamplingOutcome;
}) {
    const contextValue = useMemo<OperatorResponseContextValue>(
        () => ({ responses, setResponse }),
        [responses, setResponse],
    );
    const isDeselected = outcome === "deselected";
    const isPending = outcome === "pending";
    return (
        <div className="rounded-lg border bg-card shadow-sm">
            <div className="flex items-center gap-3 border-b px-6 py-4">
                <span
                    className={
                        "text-2xl font-semibold tracking-tight " +
                        (isDeselected ? "text-muted-foreground" : "")
                    }
                >
                    {substep.title || "Untitled substep"}
                </span>
                <div className="ml-auto flex items-center gap-1.5">
                    {isDeselected ? (
                        <Badge variant="outline" className="border-muted-foreground/40 text-muted-foreground">
                            Not in sample
                        </Badge>
                    ) : (
                        <>
                            {!substep.is_optional && (
                                <Badge variant="secondary">Required</Badge>
                            )}
                            {substep.is_optional && (
                                <Badge variant="outline">Optional</Badge>
                            )}
                            {isPending && (
                                <Badge variant="warning">
                                    Pending sample
                                </Badge>
                            )}
                            {substep.is_critical && (
                                <Badge className="bg-destructive text-destructive-foreground">
                                    Critical
                                </Badge>
                            )}
                            {substep.is_inspection_point && (
                                <Badge className="bg-warning text-warning-foreground">
                                    <FlaskConical className="mr-1 h-3 w-3" /> Inspection point
                                </Badge>
                            )}
                            {substep.requires_signature && (
                                <Badge variant="outline">
                                    <PenLine className="mr-1 h-3 w-3" /> Sign-off
                                </Badge>
                            )}
                        </>
                    )}
                </div>
            </div>
            {isDeselected ? (
                <div className="px-6 py-8 text-center text-sm text-muted-foreground">
                    <p className="font-medium">This substep is not in your sample.</p>
                    <p className="mt-1 text-xs">
                        The sampling rule excluded this part from the check —
                        skip to the next substep.
                    </p>
                </div>
            ) : (
                <OperatorResponseContext.Provider value={contextValue}>
                    <SubstepOperatorView
                        body={substep.body_blocks ?? { type: "doc", content: [] }}
                    />
                </OperatorResponseContext.Provider>
            )}
        </div>
    );
}

// ============================================================================
// Bottom action bar
// ============================================================================

function ActionBar({
    substep,
    responses,
    isFirst,
    isLast,
    outcome,
    onBack,
    onConfirm,
}: {
    substep: Substep;
    responses: OperatorResponses;
    isFirst: boolean;
    isLast: boolean;
    outcome?: SamplingOutcome;
    onBack: () => void;
    onConfirm: () => void;
}) {
    const captureCount = Object.keys(responses).length;
    const isDeselected = outcome === "deselected";
    const missing = useMemo(
        () =>
            // A BATCH substep's fields belong to the load (captured in the batch panel),
            // so a part has none of its own to fill.
            isDeselected || substep.scope === "batch"
                ? []
                : findMissingRequired(substep.body_blocks, responses),
        [substep.body_blocks, substep.scope, responses, isDeselected],
    );
    const blocked = missing.length > 0;

    /** Confirm-tap behavior — when something is missing, scroll the first
     *  incomplete capture into view and pulse it briefly. Button stays
     *  enabled (per design rec: never silently disable, operators stare
     *  at a dead button and don't know why). When nothing's missing,
     *  fires the real confirm. */
    const handleConfirmAttempt = () => {
        if (!blocked) {
            onConfirm();
            return;
        }
        const first = missing[0];
        const el = document.querySelector<HTMLElement>(
            `[data-node-id="${cssEscape(first.node_id)}"]`,
        );
        if (el) {
            el.scrollIntoView({ behavior: "smooth", block: "center" });
            // Trigger the keyframe by re-applying the class — remove then add
            // after the next frame so a repeat tap pulses again.
            el.classList.remove("dwi-pulse-missing");
            void el.offsetWidth; // force reflow
            el.classList.add("dwi-pulse-missing");
            window.setTimeout(() => el.classList.remove("dwi-pulse-missing"), 1500);
        }
    };

    return (
        <div className="shrink-0 border-t bg-background/95 backdrop-blur px-6 py-4">
            <div className="mx-auto flex w-full max-w-3xl items-center gap-3">
                <Button
                    variant="ghost"
                    size="lg"
                    onClick={onBack}
                    disabled={isFirst}
                    className="h-14 min-w-32"
                >
                    <ArrowLeft className="mr-2 h-4 w-4" />
                    Back
                </Button>
                <div className="flex-1 text-center text-xs">
                    {isDeselected ? (
                        <span className="text-muted-foreground">
                            Not in sample — skip to the next substep
                        </span>
                    ) : blocked ? (
                        <span className="text-warning">
                            {missing.length === 1
                                ? `1 required field missing: ${missing[0].label}`
                                : `${missing.length} required fields missing — ${missing
                                      .slice(0, 2)
                                      .map((m) => m.label)
                                      // "+ N more" held to the last name by no-break spaces: a
                                      // bare "…" wrapped onto a line of its own (walk 2026-12-02).
                                      .join(", ")}${missing.length > 2 ? ` + ${missing.length - 2} more` : ""}`}
                        </span>
                    ) : captureCount > 0 ? (
                        <span className="text-muted-foreground">
                            {captureCount} field{captureCount === 1 ? "" : "s"} captured
                        </span>
                    ) : (
                        <span className="text-muted-foreground">
                            {substep.is_optional
                                ? "Nothing captured — you can still continue"
                                : "Ready to continue"}
                        </span>
                    )}
                </div>
                <Button
                    size="lg"
                    onClick={isDeselected ? onConfirm : handleConfirmAttempt}
                    title={
                        blocked
                            ? `Tap to scroll to: ${missing.map((m) => m.label).join(", ")}`
                            : undefined
                    }
                    // Not ready reads as not ready: an amber outline while fields are
                    // missing (a filled primary looked like it would go — walk
                    // 2026-12-02). Still tappable: it takes you to what's missing.
                    variant={isDeselected ? "secondary" : blocked ? "outline" : "default"}
                    className={`h-14 min-w-52 text-base font-semibold ${blocked && !isDeselected
                        ? "border-2 border-warning text-warning" : ""}`}
                >
                    {isDeselected ? (
                        <>Skip & next <ArrowRight className="ml-2 h-4 w-4" /></>
                    ) : (
                        <>
                            <Check className="mr-2 h-5 w-5" />
                            {isLast ? "Confirm & review" : "Confirm & next"}
                            <ArrowRight className="ml-2 h-4 w-4" />
                        </>
                    )}
                </Button>
            </div>
        </div>
    );
}

/** Minimal CSS.escape polyfill for node_ids that contain special chars.
 *  Modern browsers all have CSS.escape; this stub keeps us safe in old
 *  environments without bloating the bundle. */
function cssEscape(s: string): string {
    if (typeof CSS !== "undefined" && typeof CSS.escape === "function") {
        return CSS.escape(s);
    }
    return s.replace(/(["\\])/g, "\\$1");
}

// ============================================================================
// End-of-step review
// ============================================================================

function ReviewStage({
    substeps,
    responsesBySubstepId,
    outcomeBySubstepId,
    onEdit,
    onCompleteStep,
    completing,
    stepExecutionAvailable,
    completionFooter,
    fpiHold,
}: {
    substeps: Substep[];
    responsesBySubstepId: Record<string, OperatorResponses>;
    outcomeBySubstepId: Record<string, SamplingOutcome>;
    onEdit: (idx: number) => void;
    onCompleteStep: () => void;
    completing: boolean;
    stepExecutionAvailable: boolean;
    /** Subject-specific completion UI (receiving acceptance, etc.). When set,
     *  it replaces the generic Complete button — see completion-adapters. */
    completionFooter?: ReactNode;
    /** Non-null when this step's FPI is still pending, which blocks advancing
     *  any part at the step. Turns Complete into the buy-off. */
    fpiHold?: {
        fpiId: string;
        canSignOff: boolean;
        /** The step's authored QA assurance; "PASSWORD" asks the signer for theirs. */
        assurance?: string;
        partLabel: string | null;
        firstPieceReady: boolean;
    } | null;
}) {
    const [signOffOpen, setSignOffOpen] = useState(false);
    return (
        <div className="space-y-4">
            <div>
                <h1 className="text-2xl font-semibold tracking-tight">
                    Review captures
                </h1>
                <p className="mt-1 text-sm text-muted-foreground">
                    Confirm the captures look right, then complete the step.
                </p>
            </div>
            <div className="space-y-3">
                {substeps.map((s, idx) => {
                    const responses = responsesBySubstepId[s.id] ?? {};
                    const outcome = outcomeBySubstepId[s.id];
                    const isDeselected = outcome === "deselected";
                    const summary = summarizeResponses(
                        s.body_blocks,
                        responses,
                    );
                    const filled = summary.filter((r) => !r.empty);
                    // A reading out of spec beside a result of Pass: not wrong data (the
                    // spec decides at Complete), but worth a second look before it does
                    // (walk 2026-10-26: 6.2 typed, Pass picked).
                    const contradicts = !isDeselected && summary.some((r) => r.outOfSpec)
                        && summary.some((r) => r.qualityResult === "PASS");
                    const missing = isDeselected
                        ? []
                        : findMissingRequired(
                            s.body_blocks,
                            responses,
                          );
                    return (
                        <div
                            key={s.id}
                            className={
                                "rounded-md border bg-card " +
                                (isDeselected ? "opacity-60" : "")
                            }
                        >
                            <div className="flex items-center gap-3 border-b px-4 py-3">
                                <span className="w-6 shrink-0 text-sm font-medium text-muted-foreground tabular-nums">
                                    {idx + 1}.
                                </span>
                                <span className="flex-1 text-sm font-medium">
                                    {s.title}
                                </span>
                                {isDeselected ? (
                                    <Badge
                                        variant="outline"
                                        className="border-muted-foreground/40 text-[10px] text-muted-foreground"
                                    >
                                        Not in sample
                                    </Badge>
                                ) : (
                                    <Badge
                                        variant={filled.length > 0 ? "secondary" : "outline"}
                                        className="text-[10px]"
                                    >
                                        <ListChecks className="mr-1 h-3 w-3" />
                                        {filled.length} of {summary.length}
                                    </Badge>
                                )}
                                {s.is_inspection_point && !isDeselected && (
                                    <Badge className="bg-warning text-[10px] text-warning-foreground">
                                        Inspection
                                    </Badge>
                                )}
                                {missing.length > 0 && (
                                    <Badge variant="destructive" className="text-[10px]">
                                        {missing.length} required missing
                                    </Badge>
                                )}
                                <Button
                                    variant="ghost"
                                    size="sm"
                                    onClick={() => onEdit(idx)}
                                    className="h-8"
                                >
                                    <Pencil className="mr-1.5 h-3.5 w-3.5" />
                                    Edit
                                </Button>
                            </div>
                            {contradicts && (
                                <div className="flex items-start gap-2 border-b bg-warning/10 px-4 py-2 text-xs text-foreground">
                                    <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                                    <span>
                                        A reading is out of spec, but the result says Pass. Check the reading and the
                                        result — on Complete, the spec decides.
                                    </span>
                                </div>
                            )}
                            {isDeselected ? (
                                <div className="px-4 py-2 text-xs italic text-muted-foreground">
                                    Sampling rule excluded this part — nothing to capture.
                                </div>
                            ) : summary.length === 0 ? (
                                <div className="px-4 py-2 text-xs italic text-muted-foreground">
                                    No capture nodes in this substep.
                                </div>
                            ) : (
                                <dl className="divide-y text-sm">
                                    {summary.map((row) => (
                                        <div
                                            key={row.node_id}
                                            className="flex items-baseline gap-3 px-4 py-2"
                                        >
                                            <dt className="w-48 shrink-0 text-xs text-muted-foreground">
                                                {row.label}
                                            </dt>
                                            <dd
                                                className={
                                                    "flex-1 font-mono text-sm " +
                                                    (row.empty
                                                        ? "text-muted-foreground/60"
                                                        : "text-foreground")
                                                }
                                            >
                                                {row.display}
                                            </dd>
                                        </div>
                                    ))}
                                </dl>
                            )}
                        </div>
                    );
                })}
            </div>
            {/* FPI hold. Not operator-fixable, unlike missing fields — so the
                affordance is "get QA", not "scroll to the problem". The button
                stays enabled and opens the buy-off (house style: never silently
                disable, operators stare at a dead button and don't know why). */}
            {fpiHold && (
                <div className="rounded-lg border-2 border-warning/50 bg-warning/10 p-4">
                    <div className="flex items-start gap-3">
                        <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-warning" />
                        <div className="space-y-1">
                            <p className="font-medium">
                                Held — First Piece Inspection buy-off required
                            </p>
                            <p className="text-sm text-muted-foreground">
                                {fpiHold.firstPieceReady
                                    ? `The first piece${fpiHold.partLabel ? ` (${fpiHold.partLabel})` : ""} is inspected and waiting on QA. No part moves past this step until it's bought off.`
                                    : `The first piece${fpiHold.partLabel ? ` (${fpiHold.partLabel})` : ""} must finish its captures, then QA buys it off. No part moves past this step until then.`}
                            </p>
                            {!fpiHold.canSignOff && (
                                <p className="text-sm text-muted-foreground">
                                    A QA inspector can sign here at this station —
                                    you stay logged in.
                                </p>
                            )}
                        </div>
                    </div>
                </div>
            )}

            {/* "Complete step" never gives way to the FPI buy-off: it is what commits the
                captures, and the buy-off is refused until they're in — so replacing it
                left a unit with no way forward. Sign-off joins it once the first piece
                is ready; advancement then waits on the buy-off by itself. */}
            {fpiHold?.firstPieceReady && (
                <div className="flex items-center justify-end border-t pt-4">
                    <Button
                        size="lg"
                        variant="outline"
                        className="h-14 min-w-56 text-base font-semibold"
                        onClick={() => setSignOffOpen(true)}
                    >
                        <ShieldAlert className="mr-2 h-5 w-5" />
                        {fpiHold.canSignOff ? "Sign off first piece" : "Get QA sign-off"}
                    </Button>
                </div>
            )}
            {completionFooter ? (
                completionFooter
            ) : (
                <div className="flex items-center justify-end gap-3 border-t pt-4">
                    {!stepExecutionAvailable && (
                        <span className="text-xs text-warning">
                            This step isn&rsquo;t started for this part. Start it from Start Work to record and complete it.
                        </span>
                    )}
                    <Button
                        size="lg"
                        className="h-14 min-w-56 text-base font-semibold"
                        disabled={!stepExecutionAvailable || completing}
                        onClick={onCompleteStep}
                    >
                        {completing ? (
                            <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                        ) : (
                            <Check className="mr-2 h-5 w-5" />
                        )}
                        Complete step
                    </Button>
                </div>
            )}

            {fpiHold && (
                <FpiSignOffDialog
                    open={signOffOpen}
                    onOpenChange={setSignOffOpen}
                    fpiId={fpiHold.fpiId}
                    canSignOff={fpiHold.canSignOff}
                    assurance={fpiHold.assurance}
                    partLabel={fpiHold.partLabel}
                />
            )}
        </div>
    );
}

// ============================================================================
// Completion behaviours live in ./completion-adapters (resolveCompletion).
// The dead code below is removed; see the adapters module.
// ============================================================================


// ============================================================================
// Misc screens
// ============================================================================

function MissingStepIdScreen() {
    return (
        <div className="p-6">
            <h1 className="text-xl font-semibold">No step to show</h1>
            <p className="mt-2 text-sm text-muted-foreground">
                Open a step from <strong>Start Work</strong> on the work order, or scan the part.
            </p>
        </div>
    );
}

function LoadingScreen() {
    return (
        <div className="flex items-center gap-2 p-6 text-sm text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" />
            Loading substeps…
        </div>
    );
}

function ErrorScreen({ error }: { error: unknown }) {
    return (
        <div className="m-6 rounded-md border border-destructive/40 bg-destructive/5 p-3 text-sm text-destructive">
            Failed to load substeps: {String(error)}
        </div>
    );
}

function EmptyStepScreen() {
    return (
        <div className="m-6 rounded-md border bg-muted/30 p-6 text-center text-sm text-muted-foreground">
            <Bug className="mx-auto mb-2 h-6 w-6 opacity-60" />
            No substeps configured for this Step yet. Ask an engineer to author them.
        </div>
    );
}

// ============================================================================
// Optional debug pane (only when `?debug=1`)
// ============================================================================

function DebugPane({
    responsesBySubstepId,
    totalCaptures,
}: {
    responsesBySubstepId: Record<string, OperatorResponses>;
    totalCaptures: number;
}) {
    const [collapsed, setCollapsed] = useState(true);
    useEffect(() => {
        // Keyboard shortcut: D to toggle the dev pane.
        const handler = (e: KeyboardEvent) => {
            if (e.key.toLowerCase() === "d" && (e.metaKey || e.ctrlKey) && e.altKey) {
                setCollapsed((v) => !v);
            }
        };
        window.addEventListener("keydown", handler);
        return () => window.removeEventListener("keydown", handler);
    }, []);
    if (collapsed) {
        return (
            <button
                type="button"
                onClick={() => setCollapsed(false)}
                className="fixed bottom-2 right-2 z-50 rounded border bg-background/80 px-2 py-1 text-[10px] font-mono text-muted-foreground shadow"
                title="Show debug pane (Ctrl/Cmd+Alt+D)"
            >
                debug · {totalCaptures}
            </button>
        );
    }
    return (
        <div className="fixed bottom-0 right-0 z-50 m-2 max-h-[40vh] w-[420px] overflow-auto rounded border bg-background/95 p-2 font-mono text-[10px] shadow-lg">
            <div className="mb-1 flex items-center justify-between">
                <span className="font-semibold">debug · captures</span>
                <button
                    type="button"
                    onClick={() => setCollapsed(true)}
                    className="text-muted-foreground hover:text-foreground"
                >
                    ×
                </button>
            </div>
            <pre className="leading-tight">
                {JSON.stringify(responsesBySubstepId, null, 2)}
            </pre>
        </div>
    );
}

export default OperatorSubstepRuntimePage;
