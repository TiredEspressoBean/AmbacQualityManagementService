/**
 * DWI completion-stage adapters.
 *
 * The operator runtime (`OperatorSubstepRuntimePage`) is a generic player:
 * walk substeps → capture → review. What differs by context is *what finishing
 * means* — the terminal action. That behaviour is factored here as a set of
 * adapters resolved by subject:
 *
 *   - PART (default): run the advancement gate (`complete_step`), then advance
 *     to the next queued part.
 *   - RECEIVING: the lot acceptance decision + guided disposition happen in the
 *     runtime (unit-by-unit stepper → verdict → accept / reject).
 *
 * New endings (timed batch, reman teardown, FAI, outside processing) plug in as
 * additional adapters — a `matches` predicate plus either a `Footer` (custom
 * end-of-flow UI) or an `onComplete` (terminal action for the generic Complete
 * button). The player never changes.
 */
import { useState, type FC } from "react";
import { toast } from "sonner";
import { advanceOutcome } from "@/lib/advanceOutcome";
import { useQueryClient } from "@tanstack/react-query";
import type { useNavigate } from "@tanstack/react-router";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useOspSamplePlan } from "@/hooks/useReceivingMutations";
import { apiErrorMentions, describeApiError } from "@/lib/api-error";
import { Check, ArrowRight, Loader2 } from "lucide-react";
import { useSubmitSubstep, type Substep } from "@/hooks/useSubsteps";
import { useCompleteStep } from "@/hooks/parts";
import { ensureStepExecution, TrainingGateError } from "@/hooks/useEnsureStepExecution";
import type { OperatorResponses } from "@/components/dwi/shared/OperatorResponseContext";
import { buildCaptures } from "@/lib/dwi/build-captures";
import {
    ReceivingAcceptanceStage,
    type CapturedMeasurement,
} from "@/components/dwi/ReceivingAcceptanceStage";
import { api } from "@/lib/api/generated";
import { getCookie } from "@/lib/utils";
import type { RequestSignature } from "@/components/dwi/useSignaturePrompt";
import { submitSignedSubstep } from "@/lib/dwi/signed-submit";

// ---------------------------------------------------------------------------
// Context handed to every adapter
// ---------------------------------------------------------------------------

export type CompletionContext = {
    stepId: string;
    substeps: Substep[];
    responsesBySubstepId: Record<string, OperatorResponses>;
    stepExecutionId: string | null;
    partId: string | null;
    workOrderId: string | null;
    materialLotId: string | null;
    ospShipmentId: string | null;
    queue: string;
    // Receiving unit-by-unit cadence.
    unitMode: boolean;
    unit: number;
    unitCount: number;
    capturedMeasurements: CapturedMeasurement[];
    /** Defects captured in this run, not yet saved (error type ids). */
    capturedDefectTypeIds: string[];
    /** Current URL search, spread when navigating within the same run. */
    search: Record<string, unknown>;
    navigate: ReturnType<typeof useNavigate>;
    submit: ReturnType<typeof useSubmitSubstep>;
    completeStep: ReturnType<typeof useCompleteStep>;
    /** Ask the operator for a verified signature (pad + own password). */
    requestSignature: RequestSignature;
};

export type CompletionAdapter = {
    key: string;
    matches: (ctx: CompletionContext) => boolean;
    /** Custom end-of-flow UI, rendered in place of the generic Complete button. */
    Footer?: FC<{ ctx: CompletionContext }>;
    /** Terminal action for the generic Complete button (adapters without a Footer). */
    onComplete?: (ctx: CompletionContext) => Promise<void> | void;
};

// ---------------------------------------------------------------------------
// Shared helpers
// ---------------------------------------------------------------------------

/** Whether a substep needs a verified signature to be submitted. */
const needsSignature = (s: Substep) =>
    Boolean((s as { requires_signature?: boolean }).requires_signature);

// No substep-level signature is asked for at submit. A substep "requires a
// signature" because its body has Signature + password blocks, and each is signed
// where it sits, before submit (services.dwi.gate_signature). The server checks those
// blocks were signed (unsigned_signature_blocks) and asks for nothing more — the
// prompt here made the inspector sign the same act twice.

/** Substeps on this execution with a live (not voided) completion — committed.
 *  A signed one isn't re-submitted: it's recorded, and changing a signed entry is
 *  a void and re-capture, not an overwrite. */
async function committedSubstepIds(stepExecutionId: string): Promise<Set<string>> {
    const page = await api.api_SubstepCompletions_list({
        queries: { step_execution__in: [stepExecutionId], limit: 500 },
    });
    return new Set(page.results.filter((c) => !c.is_voided).map((c) => String(c.substep)));
}

/** Flush every substep's captures to its inspection record. Returns false if
 *  any substep failed or a signature was cancelled (caller surfaces it). */
export async function flushSubstepCaptures({
    substeps,
    responsesBySubstepId,
    stepExecutionId,
    submit,
    requestSignature,
    sampleNumber,
}: {
    substeps: Substep[];
    responsesBySubstepId: Record<string, OperatorResponses>;
    stepExecutionId: string | null;
    submit: ReturnType<typeof useSubmitSubstep>;
    requestSignature: RequestSignature;
    /** Receiving unit-by-unit: tags this unit's measurements (1..n). */
    sampleNumber?: number | null;
}): Promise<boolean> {
    if (!stepExecutionId) return false;
    // Each sampled unit re-submits the same substeps by design, so nothing is
    // skipped as committed here. Only substeps with captures are sent: one with none
    // would only be refused for its required fields.
    const toSubmit = substeps.filter((s) =>
        s.scope !== "batch" && Object.keys(responsesBySubstepId[s.id] ?? {}).length > 0);
    let failCount = 0;
    for (const s of toSubmit) {
        const body = { captures: buildCaptures(s.body_blocks, responsesBySubstepId[s.id] ?? {}) };
        const refused = await submitSignedSubstep(s, undefined, requestSignature,
            (fields) => submit.mutateAsync({
                id: s.id,
                data: {
                    step_execution: stepExecutionId,
                    ...body,
                    ...fields,
                    ...(sampleNumber != null ? { sample_number: sampleNumber } : {}),
                },
            }));
        if (refused !== null) failCount++;
    }
    return failCount === 0;
}

/** Advance the operator to the next part in the StartWorkDialog queue.
 *  With nothing left queued the batch is finished: leave the step (for its work
 *  order, else operator home) — staying put left a spent "Complete step" button
 *  whose second press only met a cohort warning. No-op when context is missing. */
export async function advanceToNextQueuedPart({
    queue,
    workOrderId,
    navigate,
}: {
    queue: string;
    workOrderId: string | null;
    navigate: ReturnType<typeof useNavigate>;
}) {
    const ids = (queue ?? "").split(",").filter(Boolean);
    if (ids.length === 0) {
        if (workOrderId) navigate({ to: "/workorder/$workOrderId", params: { workOrderId } });
        else navigate({ to: "/production/operator" });
        return;
    }
    if (!workOrderId) return;

    const [nextPartId, ...rest] = ids;

    // Look up the next part's current step so we know where to route. The
    // part may have been advanced or split since dialog open, so we read
    // current state rather than trusting the dialog snapshot.
    let nextStepId: string | null = null;
    try {
        const part = await api.api_Parts_retrieve({ params: { id: nextPartId } });
        if (part?.step) nextStepId = String(part.step);
    } catch {
        // network/auth blip — fall through, toast below
    }
    if (!nextStepId) {
        toast.warning("Next queued part isn't at a routable step — skipping the rest", {
            description: `${ids.length} part${ids.length === 1 ? "" : "s"} remaining in your queue.`,
        });
        return;
    }

    // Ensure the next part's StepExecution through the SHARED gated path
    // (`ensureStepExecution`) — same competence + reassignment gate as the
    // Start-Work dialog. Previously this was an ungated inline copy that
    // silently reused an existing row, bypassing the gate for the queue flow.
    let executionId: string | null = null;
    try {
        const result = await ensureStepExecution({
            partId: nextPartId,
            stepId: nextStepId,
        });
        executionId = result.executionId;
    } catch (e) {
        if (e instanceof TrainingGateError) {
            // The next queued part is gated for this operator. Stop the queue
            // and send them to Start Work, where the supervisor-override panel
            // lives (we can't collect credentials from here).
            toast.error(
                e.gate.code === "assigned_to_other"
                    ? "Next queued part is assigned to someone else — a supervisor must reassign it."
                    : e.gate.code === "revisit_rule"
                        ? `${e.gate.detail} Use Start Work to get a supervisor override.`
                        : "You're not qualified for the next queued part — use Start Work to get a supervisor override.",
                { description: `${ids.length} part${ids.length === 1 ? "" : "s"} remaining.` },
            );
            return;
        }
        // fall through to the generic error below
    }
    if (!executionId) {
        toast.error("Could not open the next queued part — try Start Work again.");
        return;
    }

    toast.info(`Moving to next part (${ids.length - 1} remaining)`);
    navigate({
        to: "/operator/steps/$stepId/substeps",
        params: { stepId: nextStepId },
        // Fresh search for the next part — drop the previous part's context
        // (material_lot / unit / osp_shipment) rather than carrying it over.
        search: {
            part: nextPartId,
            workOrder: workOrderId,
            execution: executionId,
            at: 0,
            queue: rest.length > 0 ? rest.join(",") : undefined,
        },
    });
}

// ---------------------------------------------------------------------------
// PART — default completion: advancement gate + serial-queue advance
// ---------------------------------------------------------------------------

/** A heading for a hold that names what the unit is waiting on, or null when the
 *  blockers aren't one of these (services/reman/repair_routing, the decision engine). */
function holdHeading(reasons: string[]): string | null {
    const has = (re: RegExp) => reasons.some((r) => re.test(r));
    if (has(/no planned repair/i)) return "Held at this check — no planned repair: raise an NCR";
    if (has(/waiting on a lead's decision/i)) return "Held at this check — a finding is waiting on a lead";
    if (has(/isn't pre-approved/i)) return "Held at this check — this repair needs approval";
    if (has(/QualityReport required/i)) return "Held — record the inspection result first";
    return null;
}

async function completePart(ctx: CompletionContext): Promise<void> {
    const { substeps, responsesBySubstepId, stepExecutionId, partId, workOrderId,
        materialLotId, queue, navigate, submit, completeStep } = ctx;

    if (!stepExecutionId) {
        toast.error("This step isn't started for this part", {
            description: "Start it from Start Work, then complete it.",
        });
        return;
    }
    // Phase 1: commit per-substep captures. A substep already committed is left alone
    // (see committedSubstepIds): only what isn't recorded yet is sent. Re-sending every
    // substep re-ran today's gauge and tool checks on yesterday's readings and credited
    // them to whoever pressed Complete (user ruling 2026-12-09; the server also treats
    // an unchanged resubmit as a no-op).
    let committed: Set<string>;
    try {
        committed = await committedSubstepIds(stepExecutionId);
    } catch {
        toast.error("Couldn't check what's already recorded", { description: "Try Complete step again." });
        return;
    }
    const toSubmit = substeps.filter((s) => {
        // A BATCH substep belongs to the load: captured, signed and sealed in the batch
        // panel, and accepted for each part by the server's gate. Submitting it per part
        // asked each part for the load's signature again (Operator walk 2026-10-21).
        if (s.scope === "batch") return false;
        if (committed.has(s.id)) return false;
        if (needsSignature(s)) return true;
        return Object.keys(responsesBySubstepId[s.id] ?? {}).length > 0;
    });
    let okCount = 0;
    const failures: string[] = [];
    for (const s of toSubmit) {
        const body = { captures: buildCaptures(s.body_blocks, responsesBySubstepId[s.id] ?? {}) };
        const refused = await submitSignedSubstep(s, undefined, ctx.requestSignature,
            (fields) => submit.mutateAsync({
                id: s.id,
                data: { step_execution: stepExecutionId, ...body, ...fields },
            }));
        if (refused === null) okCount++;
        else failures.push(`${s.title}: ${refused}`);
    }
    if (failures.length > 0) {
        toast.error(`${failures.length} substep${failures.length === 1 ? "" : "s"} not recorded`, {
            description: `${okCount} recorded. ${failures.slice(0, 2).join(" · ")}`,
            duration: 12000,
        });
        return;
    }

    // Receiving inspection (MaterialLot subject) with no Footer path: captures
    // saved, route back to the receiving page to finish. (Normally the
    // RECEIVING adapter's Footer owns this; kept as a defensive fallback.)
    if (!partId && materialLotId) {
        toast.success("Inspection captures saved", {
            description: "Accept or reject the lot to finish.",
        });
        navigate({
            to: "/production/receiving-inspection/$lotId",
            params: { lotId: materialLotId },
        });
        return;
    }

    // Phase 2: THE advancement trigger. Synchronously run the gate via
    // `complete_step` and surface the result.
    if (!partId) {
        toast("Captures submitted", {
            description: "Add `?part=<id>` to the URL to trigger advancement.",
        });
        return;
    }
    try {
        const result = await completeStep.mutateAsync(partId);
        // This unit's own blockers, not another cohort member's — an operator looking at
        // one unit was once shown another's as if it were theirs (lib/advanceOutcome).
        const { advancedCount, mine, othersWaiting, others, reason } = advanceOutcome(result, partId);
        if (result.status === "advanced") {
            toast.success(`Step complete — lot advanced (${advancedCount} part${advancedCount === 1 ? "" : "s"} moved).`);
        } else if (result.status === "blocked") {
            // A nonconformance holds the part until its disposition is decided — the
            // server gives one reason for it (services/qms/nonconformance.py), so one
            // heading: who decides it, or that it still needs a disposition.
            const reasonList = mine;
            const held = reasonList.find((r) => /is quarantined|needs a disposition/i.test(r));
            const disp = held?.match(/(DISP-[\w-]+)/)?.[1];
            const hasHardFail = reasonList.some((r) => /not qualified|Manual decision required/i.test(r));
            const hasSignoffPending = reasonList.some((r) =>
                /First Piece Inspection required|QA signoff required|Sampling inspection required/i.test(r),
            );
            // Each reason is a sentence; joined as sentences, not with ";".
            // The lot-mates' reasons too: they explain why the lot didn't move (walk
            // 2026-11-30). A few, then a count.
            const lotLines = others.slice(0, 3).map((r) => r.trim());
            const lotMore = others.length > 3 ? ` …and ${others.length - 3} more.` : "";
            const lotPart = lotLines.length > 0 ? ` In the lot: ${lotLines.join(" ")}${lotMore}` : "";
            // Each reason ends as a sentence, so "In the lot:" never runs on from it.
            const sentence = (r: string) => (/[.!?]$/.test(r.trim()) ? r.trim() : `${r.trim()}.`);
            const description = reasonList.length > 0
                ? reasonList.slice(0, 3).map(sentence).join(" ") + lotPart
                : (lotLines.length > 0
                    ? `Waiting on the lot. ${lotLines.join(" ")}${lotMore}`
                    : `Waiting on ${othersWaiting} other unit${othersWaiting === 1 ? "" : "s"} in the lot.`);
            // A hold on THIS unit is named for what it waits on and stays up until the
            // operator closes it — a timed toast was gone before anyone read why Complete
            // did nothing (walk 2026-11-30). The operator stays on the step (below).
            const hold = { description, duration: Infinity, closeButton: true };
            const heading = holdHeading(reasonList);
            if (heading) {
                toast.warning(heading, hold);
            } else if (held) {
                toast.warning(disp ? `Part held — ${disp} decides it` : "Part held — needs a disposition", hold);
            } else if (hasHardFail) {
                toast.error("Part held", hold);
            } else if (hasSignoffPending) {
                toast.warning("Step submitted — awaiting QA sign-off", hold);
            } else if (reasonList.length > 0) {
                toast.warning("Part didn't move — see why", hold);
            } else {
                // This unit's work is done and recorded; it moves when the rest of its
                // lot does. Said plainly, with who it's waiting on (the server names them).
                toast.success("Recorded — moves on with its lot", {
                    description: reason || description,
                    duration: 10000,
                });
            }
            // Only this unit's own blockers keep the operator here. Waiting on the rest
            // of the lot means this unit's work is done, so the queue moves on.
            if (mine.length > 0) return;
        } else if (result.status === "halted") {
            toast.error("Lot halted", { description: reason, duration: 12000 });
            return;
        } else {
            toast.success("Step submitted");
        }

        // Serial queue: jump to the next checked part, if any — only once this unit has
        // moved (or is just waiting on its lot). Leaving a held unit looked like success.
        await advanceToNextQueuedPart({ queue, workOrderId, navigate });
    } catch {
        toast.error("Couldn't run advancement", {
            description: "Captures saved; advancement will retry on the next event.",
        });
    }
}

const PART_COMPLETION: CompletionAdapter = {
    key: "part",
    matches: () => true, // default — resolver tries it last
    onComplete: completePart,
};

// ---------------------------------------------------------------------------
// RECEIVING — lot acceptance + guided disposition, in-runtime
// ---------------------------------------------------------------------------

/** Flush the runtime's captures, stamped with the sampled unit in unit mode. */
const sampleFlush = (ctx: CompletionContext) => (sampleNumber?: number | null) =>
    flushSubstepCaptures({
        substeps: ctx.substeps,
        responsesBySubstepId: ctx.responsesBySubstepId,
        stepExecutionId: ctx.stepExecutionId,
        submit: ctx.submit,
        requestSignature: ctx.requestSignature,
        sampleNumber,
    });

/** More sampled units to read before the verdict — record this one, advance. A lot's
 *  sample and an outside-process return's are read the same way (2026-12-21). */
function NextUnitFooter({ ctx }: { ctx: CompletionContext }) {
    const [advancing, setAdvancing] = useState(false);
    const flush = sampleFlush(ctx);
    return (
        <div className="flex items-center justify-end gap-3 border-t pt-4">
            <Button
                size="lg"
                className="h-14 min-w-64 text-base font-semibold"
                disabled={advancing}
                onClick={async () => {
                    setAdvancing(true);
                    const ok = await flush(ctx.unit);
                    if (!ok) { toast.error("Could not record this unit"); setAdvancing(false); return; }
                    ctx.navigate({
                        to: "/operator/steps/$stepId/substeps",
                        params: { stepId: ctx.stepId },
                        search: { ...ctx.search, unit: ctx.unit + 1, at: 0 },
                    });
                }}
            >
                {advancing ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Check className="mr-2 h-5 w-5" />}
                Record unit {ctx.unit} of {ctx.unitCount} → next unit
                <ArrowRight className="ml-2 h-4 w-4" />
            </Button>
        </div>
    );
}

function ReceivingCompletionFooter({ ctx }: { ctx: CompletionContext }) {
    const flush = sampleFlush(ctx);
    if (ctx.unitMode && ctx.unit < ctx.unitCount) return <NextUnitFooter ctx={ctx} />;

    // Final unit (or single-pass): decide the lot in-runtime.
    return (
        <ReceivingAcceptanceStage
            lotId={ctx.materialLotId as string}
            capturedMeasurements={ctx.capturedMeasurements}
            capturedDefectTypeIds={ctx.capturedDefectTypeIds}
            flushCaptures={() => flush(ctx.unitMode ? ctx.unit : undefined)}
            unitMode={ctx.unitMode}
        />
    );
}

const RECEIVING_COMPLETION: CompletionAdapter = {
    key: "receiving",
    matches: (ctx) => Boolean(ctx.materialLotId),
    Footer: ReceivingCompletionFooter,
};

// ---------------------------------------------------------------------------
// OSP — outside-process return inspection: accept advances the parts, reject
// quarantines them for disposition. Same DWI runtime, shipment as subject.
// ---------------------------------------------------------------------------

function OutsideProcessCompletionFooter({ ctx }: { ctx: CompletionContext }) {
    const [busy, setBusy] = useState<"accept" | "reject" | "incomplete" | null>(null);
    // An unfinished sample isn't accepted as PASS: it goes the purchased lot's
    // accept-incomplete route, on a reason that needs approving (ruling 2026-12-17).
    const [incomplete, setIncomplete] = useState(false);
    const [reason, setReason] = useState("");
    const qc = useQueryClient();
    const shipmentId = ctx.ospShipmentId as string;
    // The return's sample is finished with the lot's tools (user decision 2026-12-21):
    // a variables plan reads unit by unit (NextUnitFooter), an attribute plan records
    // the defectives found across its sample here.
    const { data: plan } = useOspSamplePlan(shipmentId);
    const sampleSize = plan?.sample_size ?? 0;
    const attributeSample = !ctx.unitMode && plan?.k == null && sampleSize > 0;
    const [defectives, setDefectives] = useState("0");

    const leave = () => {
        // Terminal action moved parts off the OSP surfaces — refresh them before leaving.
        const keys = ["ospReadyToShip", "ospShipments", "parts", "incomingInspection"];
        qc.invalidateQueries({ predicate: (q) => keys.includes(q.queryKey[0] as string) });
        ctx.navigate({ to: "/production/outside-processing" });
    };

    const acceptIncomplete = async () => {
        setBusy("incomplete");
        try {
            const headers = { "X-CSRFToken": getCookie("csrftoken") ?? "" };
            const res = await api.api_OutsideProcessShipments_accept_incomplete_create(
                { reason: reason.trim() }, { params: { id: shipmentId }, headers });
            if (res.outcome === "ACCEPTED") {
                toast.success("Accepted with the sample unfinished — parts advanced.");
                leave();
            } else {
                toast.info(`Sent for approval (${res.approval_number}). The return waits until it's decided.`);
                setIncomplete(false);
            }
        } catch (e) {
            toast.error(describeApiError(e));
        } finally {
            setBusy(null);
        }
    };

    const decide = async (decision: "accept" | "reject") => {
        setBusy(decision);
        // Flush the inspector's captures to the shipment's return-inspection report first
        // (stamped with the last sampled unit in unit mode).
        const ok = await sampleFlush(ctx)(ctx.unitMode ? ctx.unit : undefined);
        if (!ok) { toast.error("Could not record the inspection"); setBusy(null); return; }
        try {
            const headers = { "X-CSRFToken": getCookie("csrftoken") ?? "" };
            if (attributeSample) {
                // The sample's tally, then the verdict reads it (as a lot's bulk count).
                await api.api_OutsideProcessShipments_record_bulk_create(
                    { defectives_found: Math.max(0, Number(defectives) || 0) },
                    { params: { id: shipmentId }, headers });
            }
            if (decision === "accept") {
                await api.api_OutsideProcessShipments_accept_create(undefined, { params: { id: shipmentId }, headers });
                toast.success("Accepted — parts advanced past the outside-process step.");
            } else {
                await api.api_OutsideProcessShipments_reject_create(undefined, { params: { id: shipmentId }, headers });
                toast.warning("Rejected — parts quarantined for disposition.");
            }
            leave();
        } catch (e) {
            if (decision === "accept" && apiErrorMentions(e, /sample isn't complete/i)) {
                setIncomplete(true);   // offer the accept-incomplete route below
            }
            toast.error(describeApiError(e));
        } finally {
            setBusy(null);
        }
    };

    // More sampled units to read before the verdict (a variables plan).
    if (ctx.unitMode && ctx.unit < ctx.unitCount) return <NextUnitFooter ctx={ctx} />;

    return (
        <div className="space-y-3 border-t pt-4">
        {attributeSample && (
            <div className="flex items-center justify-end gap-3">
                <Label htmlFor="osp-defectives" className="text-sm">
                    Defectives found in the sample of {sampleSize}
                </Label>
                <Input id="osp-defectives" type="number" min={0} className="w-24"
                    value={defectives} onChange={(e) => setDefectives(e.target.value)} />
            </div>
        )}
        {incomplete && (
            <div className="space-y-2 rounded-md border p-3">
                <p className="text-sm text-muted-foreground">
                    The sample isn't finished. Finish it, or give the reason to accept the
                    return as it stands — that needs approving by someone with the authority.
                </p>
                <Textarea value={reason} onChange={(e) => setReason(e.target.value)}
                    placeholder="Why accept it unfinished (at least 10 characters)" />
                <div className="flex justify-end">
                    <Button disabled={reason.trim().length < 10 || busy !== null} onClick={acceptIncomplete}>
                        {busy === "incomplete" && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                        Accept unfinished
                    </Button>
                </div>
            </div>
        )}
        <div className="flex items-center justify-end gap-3">
            <Button size="lg" variant="outline" className="h-14 min-w-40 text-base"
                disabled={busy !== null} onClick={() => decide("reject")}>
                {busy === "reject" && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                Reject
            </Button>
            <Button size="lg" className="h-14 min-w-48 text-base font-semibold"
                disabled={busy !== null} onClick={() => decide("accept")}>
                {busy === "accept" ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Check className="mr-2 h-5 w-5" />}
                Accept return
            </Button>
        </div>
        </div>
    );
}

const OSP_COMPLETION: CompletionAdapter = {
    key: "osp",
    matches: (ctx) => Boolean(ctx.ospShipmentId),
    Footer: OutsideProcessCompletionFooter,
};

// ---------------------------------------------------------------------------
// Registry + resolver
// ---------------------------------------------------------------------------

/** Ordered most-specific → default. New endings insert before PART. */
export const COMPLETION_ADAPTERS: CompletionAdapter[] = [
    RECEIVING_COMPLETION,
    OSP_COMPLETION,
    PART_COMPLETION,
];

export function resolveCompletion(ctx: CompletionContext): CompletionAdapter {
    return COMPLETION_ADAPTERS.find((a) => a.matches(ctx)) ?? PART_COMPLETION;
}
