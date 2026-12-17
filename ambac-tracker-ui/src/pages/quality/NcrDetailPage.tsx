import { useEffect, useState } from "react";
import { Link, useNavigate, useParams, useSearch } from "@tanstack/react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, ExternalLink, FileText, Loader2, Plus } from "lucide-react";
import { api } from "@/lib/api/generated";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import { formatDate, formatDateTime } from "@/lib/date-only";
import { invalidateAfterNcrChange, ownerChangedMessage, partPickerDescription, useNcr, useOpenNcrByPart } from "@/hooks/ncrs";
import { useRetrieveParts } from "@/hooks/parts";
import { useEmployeeSearch } from "@/hooks/employee-search";
import { useAuthUser } from "@/hooks/useAuthUser";
import { NcrTodoChips } from "@/components/quality/MyNcrs";
import { toast } from "sonner";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { MultiPicker } from "@/components/ui/multi-picker";
import { Combobox } from "@/components/ui/combobox";
import { EntityDocumentsEditor } from "@/components/documents/EntityDocumentsEditor";
import { StatusBadge } from "@/components/ui/status-badge";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { ReportButton } from "@/components/reports/ReportButton";
import { SecondPersonCosignDialog } from "@/components/second-person-cosign-dialog";
import { ReasonPromptDialog } from "@/components/change-control/ReasonPromptDialog";
import { ScrapConfirmDialog } from "@/components/quality/ScrapConfirmDialog";
import { ConcessionFields } from "@/components/quality/ConcessionFields";
import { DefectRowsEditor, toDefectRowsPayload, type DefectRow } from "@/components/quality/DefectRowsEditor";
import { RequiredMark } from "@/components/ui/required-mark";
import {
    CoreScrapFields, coreScrapBody, coreScrapReady, emptyCoreScrap, type CoreScrapValue,
} from "@/components/reman/CoreScrapFields";
import type { Schema } from "@/lib/api/types";
import {
    CAPA_DECISION_LABEL, CONCESSION_DECISIONS, SEVERITIES, decisionLabel, decisionsFor, type DispositionType,
} from "@/lib/quality-labels";

type Ncr = Schema<"NCR">;

export function NcrDetailPage() {
    const { ncrId } = useParams({ strict: false }) as { ncrId: string };
    const { data: ncr, isLoading, isError } = useNcr(ncrId);

    if (isError) {
        return (
            <div className="flex h-full items-center justify-center p-6">
                <p className="text-sm text-destructive">Couldn't load this NCR. It may not exist, or you may not have access to it.</p>
            </div>
        );
    }
    if (isLoading || !ncr) {
        return (
            <div className="flex h-full items-center justify-center p-6">
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                <p className="text-sm text-muted-foreground">Loading NCR...</p>
            </div>
        );
    }
    return <NcrDetail ncr={ncr} />;
}

function NcrDetail({ ncr }: { ncr: Ncr }) {
    const navigate = useNavigate();
    const { from_disposition: fromDisposition } = useSearch({ strict: false }) as { from_disposition?: string };
    const queryClient = useQueryClient();
    const perms = usePermissionSet();
    const open = ncr.state === "OPEN";
    // Raising and adding parts is anyone's who can flag a problem; the header and
    // containment are the leads' and QA's (user ruling 2026-11-17).
    const canEdit = perms.has("change_ncr") && open;
    const canAdd = perms.has("add_ncr") && open;
    const refresh = () => { void invalidateAfterNcrChange(queryClient); };

    return (
        <div className="container space-y-6 py-8 px-4 md:px-6">
            <div className="flex flex-wrap items-center gap-3">
                {fromDisposition ? (
                    // Arrived from one of its decisions: the way back to it.
                    <Button variant="ghost" size="sm"
                            onClick={() => navigate({ to: "/production/dispositions/$id/edit", params: { id: fromDisposition } })}>
                        <ArrowLeft className="mr-2 h-4 w-4" />
                        Back to {ncr.members.find((m) => String(m.disposition_id) === fromDisposition)?.disposition_number ?? "the disposition"}
                    </Button>
                ) : (
                    <Button variant="ghost" size="sm" onClick={() => navigate({ to: "/quality/ncrs" })}>
                        <ArrowLeft className="mr-2 h-4 w-4" />
                        NCRs
                    </Button>
                )}
                <h1 className="text-xl font-semibold font-mono">{ncr.ncr_number}</h1>
                <StatusBadge status={ncr.state} label={ncr.state_display} />
                <StatusBadge status={ncr.severity} label={ncr.severity_display} />
                <div className="ml-auto flex items-center gap-2">
                    <ReportButton reportType="ncr_report" label="NCR Report" params={{ id: String(ncr.id) }} />
                </div>
            </div>

            <div className="grid gap-6 lg:grid-cols-3">
                <div className="space-y-6 lg:col-span-2">
                    <MembersCard ncr={ncr} onChanged={refresh} canAdd={canAdd} />
                    <HeaderCard ncr={ncr} canEdit={canEdit} onChanged={refresh} />
                    <ContainmentCard ncr={ncr} canEdit={canEdit} onChanged={refresh} />
                </div>
                <div className="space-y-6">
                    <OwnerCard ncr={ncr} onChanged={refresh} />
                    <FoundCard ncr={ncr} />
                    <CapaCard ncr={ncr} onChanged={refresh} />
                    <ReportsCard ncr={ncr} onChanged={refresh} />
                    <DocumentsCard ncr={ncr} />
                </div>
            </div>
        </div>
    );
}

// ---- What it covers, and the decisions ------------------------------------------

function MembersCard({ ncr, onChanged, canAdd }: { ncr: Ncr; onChanged: () => void; canAdd: boolean }) {
    // Parts and rejected lot quantities alike; a row is chosen by its decision.
    const waiting = ncr.members.filter((m) => m.awaiting_decision && m.disposition_id);
    const [chosen, setChosen] = useState<string[]>([]);
    const [decideOpen, setDecideOpen] = useState(false);
    const [addOpen, setAddOpen] = useState(false);
    const canDecide = ncr.state === "OPEN" && waiting.length > 0;
    // Only rows still waiting can be chosen — drop any decided since they were ticked.
    const chosenWaiting = chosen.filter((id) => waiting.some((m) => String(m.disposition_id) === id));
    const toggle = (id: string, on: boolean) =>
        setChosen((prev) => on ? [...prev, id] : prev.filter((x) => x !== id));
    // Every decided decision closed at once, through the same check as one (close_disposition).
    const canClose = usePermissionSet().has("close_disposition") && ncr.state === "OPEN";
    const closeDecided = useMutation({
        mutationFn: () => api.api_NCRs_close_decided_create(undefined, { params: { id: String(ncr.id) } }),
        meta: { errorMessage: "Couldn't close the decisions", successMessage: "Decided dispositions closed" },
        onSuccess: onChanged,
    });

    return (
        <Card>
            <CardHeader className="flex flex-row items-start justify-between gap-4 space-y-0">
                <div className="space-y-1.5">
                    <CardTitle>Parts and decisions</CardTitle>
                    <CardDescription>
                        Each part's decision is its own disposition. Decide them together or a few at a time;
                        the NCR closes when every decision under it is closed.
                    </CardDescription>
                </div>
                <div className="flex shrink-0 gap-2">
                    {canAdd && (
                        <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setAddOpen(true)}>
                            <Plus className="mr-1 h-4 w-4" /> Add parts
                        </Button>
                    )}
                    {canClose && ncr.todo.decided_to_close > 0 && (
                        <Button size="sm" variant="outline" disabled={closeDecided.isPending}
                                onClick={() => closeDecided.mutate()}>
                            {closeDecided.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
                            Close decided ({ncr.todo.decided_to_close})
                        </Button>
                    )}
                    {canDecide && (
                        <Button aria-haspopup="dialog" size="sm" onClick={() => setDecideOpen(true)}>
                            {chosenWaiting.length
                                ? `Decide ${chosenWaiting.length} chosen`
                                : `Decide all waiting (${waiting.length})`}
                        </Button>
                    )}
                </div>
            </CardHeader>
            <CardContent>
                {ncr.members.length === 0 ? (
                    ncr.combined_into ? (
                        <p className="text-sm text-muted-foreground">
                            Its parts and decisions moved to{" "}
                            <Link to="/quality/ncrs/$ncrId" params={{ ncrId: String(ncr.combined_into) }}
                                  className="link">{ncr.combined_into_number}</Link>.
                        </p>
                    ) : (
                        <p className="text-sm text-muted-foreground">Nothing has been put up for a decision yet.</p>
                    )
                ) : (
                    <table className="w-full text-sm">
                        <thead>
                            <tr className="border-b text-left text-muted-foreground">
                                <th className="w-8 py-2" aria-label="Choose" />
                                <th className="py-2">Part / Lot</th>
                                <th className="py-2">Part status</th>
                                <th className="py-2">Disposition</th>
                                <th className="py-2">Decision</th>
                                <th className="py-2">State</th>
                            </tr>
                        </thead>
                        <tbody>
                            {ncr.members.map((m) => {
                                const id = m.disposition_id ? String(m.disposition_id) : null;
                                const choosable = m.awaiting_decision && !!id && ncr.state === "OPEN";
                                return (
                                    <tr key={String(m.disposition_id ?? m.part_id ?? m.material_lot_id)} className="border-b last:border-0">
                                        <td className="py-2">
                                            {choosable && (
                                                <Checkbox
                                                    aria-label={`Choose ${m.erp_id ?? `lot ${m.lot_number}`}`}
                                                    checked={chosenWaiting.includes(id!)}
                                                    onCheckedChange={(on) => toggle(id!, on === true)}
                                                />
                                            )}
                                        </td>
                                        <td className="py-2">
                                            <span className="font-mono">{m.erp_id ?? (m.lot_number ? `Lot ${m.lot_number}` : "—")}</span>
                                            {/* Not held — a part already shipped, or past the step when its
                                                load failed: its decision is for the record. */}
                                            {!m.held && (
                                                <span className="block text-xs text-muted-foreground">
                                                    {/* Where it went: an escape after delivery starts here
                                                        (customer notice, recall) — walk 2026-11-30. */}
                                                    {m.shipment_number
                                                        ? `Shipped on ${m.shipment_number}${m.customer_name ? ` to ${m.customer_name}` : ""}`
                                                        : m.part_status === "SHIPPED" ? "Already shipped" : "Already past the step"}
                                                </span>
                                            )}
                                        </td>
                                        <td className="py-2">
                                            {m.part_status
                                                ? <StatusBadge status={m.part_status} />
                                                : <span className="text-muted-foreground">—</span>}
                                        </td>
                                        <td className="py-2">
                                            {m.disposition_id ? (
                                                <Link to="/production/dispositions/$id/edit"
                                                      params={{ id: String(m.disposition_id) }}
                                                      className="font-mono link">
                                                    {m.disposition_number}
                                                </Link>
                                            ) : <span className="text-muted-foreground">
                                                —
                                            </span>}
                                        </td>
                                        <td className="py-2">
                                            {m.requested ? (
                                                // Asked for, not decided: QA confirms or declines it on the lot.
                                                <span className="text-warning">
                                                    {decisionLabel(m.disposition_type)} requested
                                                    {m.material_lot_id && (
                                                        <Link to="/production/receiving-inspection/$lotId"
                                                              params={{ lotId: String(m.material_lot_id) }}
                                                              className="block text-xs link">
                                                            Confirm or decline on the lot
                                                        </Link>
                                                    )}
                                                </span>
                                            ) : decisionLabel(m.disposition_type)
                                                ?? (m.awaiting_decision
                                                    ? <span className="text-warning">Awaiting decision</span>
                                                    : <span className="text-muted-foreground">—</span>)}
                                        </td>
                                        <td className="py-2">
                                            {m.requested
                                                ? <StatusBadge status="PENDING" label="Awaiting confirmation" />
                                                : m.current_state
                                                ? <StatusBadge status={m.current_state} />
                                                : <span className="text-muted-foreground">—</span>}
                                        </td>
                                    </tr>
                                );
                            })}
                        </tbody>
                    </table>
                )}
            </CardContent>
            <DecideDialog
                ncr={ncr}
                open={decideOpen}
                onOpenChange={setDecideOpen}
                dispositions={chosenWaiting.length ? chosenWaiting : null}
                count={chosenWaiting.length || waiting.length}
                waiting={waiting}
                onDone={() => { setChosen([]); onChanged(); }}
            />
            {/* Mounted only while open: its picker loads parts. */}
            {addOpen && <AddPartsDialog ncr={ncr} open={addOpen} onOpenChange={setAddOpen} onDone={onChanged} />}
        </Card>
    );
}

function DecideDialog({ ncr, open, onOpenChange, dispositions, count, waiting, onDone }: {
    ncr: Ncr; open: boolean; onOpenChange: (o: boolean) => void;
    dispositions: string[] | null; count: number; waiting: Ncr["members"]; onDone: () => void;
}) {
    const canApprove = usePermissionSet().has("approve_disposition");
    const [type, setType] = useState<DispositionType | "">("");
    const [notes, setNotes] = useState("");
    const [reference, setReference] = useState("");
    const [referenceDate, setReferenceDate] = useState<string | undefined>(undefined);
    const [cosignOpen, setCosignOpen] = useState(false);
    const [cosignError, setCosignError] = useState<string | null>(null);
    const [error, setError] = useState<string | null>(null);
    const concession = CONCESSION_DECISIONS.includes(type);
    // Members a decision can't apply to are left out, said so in the dialog, and decided
    // on their own (walk 2026-11-30): a shipped unit can't be scrapped or returned to the
    // supplier (one refused the whole decision on an all-gone load), and only a customer's
    // returned unit can be returned to them unrepaired.
    const asked = dispositions ?? waiting.map((m) => String(m.disposition_id));
    const askedMembers = waiting.filter((m) => asked.includes(String(m.disposition_id)));
    const shippedOut = (type === "SCRAP" || type === "RETURN_TO_SUPPLIER")
        ? askedMembers.filter((m) => m.part_status === "SHIPPED" || m.part_status === "RMA_CLOSED")
        : [];
    const notReturnsOut = type === "RETURN_TO_CUSTOMER"
        ? askedMembers.filter((m) => !m.is_returned_unit)
        : [];
    const leftOut = [...shippedOut, ...notReturnsOut];
    // Scrapping a core whose order requires destruction records how (user ruling
    // 2026-12-15); one record for the cores decided together.
    const [coreScrap, setCoreScrap] = useState<CoreScrapValue>(emptyCoreScrap);
    const askDestruction = type === "SCRAP"
        && askedMembers.some((m) => !leftOut.includes(m) && m.core_destroy_required);
    // What's left is sent by PART (a part's every waiting decision is decided — a list of
    // its latest decisions alone dropped an older twin) and by decision for a lot.
    const kept = leftOut.length ? askedMembers.filter((m) => !leftOut.includes(m)) : null;
    const sent = kept ? {
        parts: kept.filter((m) => m.part_id).map((m) => String(m.part_id)),
        dispositions: kept.filter((m) => !m.part_id).map((m) => String(m.disposition_id)),
    } : null;

    useEffect(() => {
        if (open) { setType(""); setNotes(""); setReference(""); setReferenceDate(undefined); setError(null); }
    }, [open]);

    const decide = useMutation({
        mutationFn: (cosign?: { email: string; password: string }) => api.api_NCRs_decide_create({
            disposition_type: type as DispositionType,
            ...(notes.trim() ? { notes: notes.trim() } : {}),
            ...(concession && reference.trim() ? { customer_approval_reference: reference.trim() } : {}),
            ...(concession && referenceDate ? { customer_approval_date: referenceDate } : {}),
            ...(askDestruction ? coreScrapBody(coreScrap, { category: false, destruction: true }) : {}),
            // The chosen rows, or everything by name — the server refuses a request with
            // neither. With members left out, the rest are named.
            ...(sent
                ? { ...(sent.parts.length ? { parts: sent.parts } : {}),
                    ...(sent.dispositions.length ? { dispositions: sent.dispositions } : {}) }
                : dispositions ? { dispositions } : { all: true }),
            ...(cosign ? { cosign_email: cosign.email, cosign_password: cosign.password } : {}),
        }, { params: { id: String(ncr.id) } }),
        // Refusals show in the dialog that asked, where the person can fix them.
        meta: { suppressGlobalError: true, successMessage: "Decision recorded" },
        onSuccess: () => { setCosignOpen(false); onOpenChange(false); onDone(); },
        onError: (err) => {
            const msg = apiErrorMessage(err) ?? "Couldn't record the decision";
            // A co-signer's own failure (wrong password, not permitted, throttled) stays
            // with the co-sign; any other refusal is about the decision itself, so it goes
            // back to the decide dialog where it can be fixed.
            const code = String((err as { response?: { data?: { code?: string } } })?.response?.data?.code ?? "");
            if (cosignOpen && code.startsWith("cosign")) { setCosignError(msg); return; }
            setCosignOpen(false);
            setError(msg);
        },
    });

    const needsReference = concession && !reference.trim()
        || (askDestruction && !coreScrapReady(coreScrap, { category: false, destruction: true }));
    // Scrap is confirmed first, as everywhere a scrap is decided; then signed.
    const [scrapAsk, setScrapAsk] = useState(false);
    const record = () => {
        if (!canApprove) { setCosignError(null); setCosignOpen(true); return; }
        decide.mutate(undefined);
    };
    const submit = () => {
        if (!type || needsReference) return;
        if (kept && kept.length === 0) {
            setError(type === "RETURN_TO_CUSTOMER"
                ? "None of these is a customer's returned unit; only those can be returned to them unrepaired."
                : "Every one of these has shipped; a shipped unit can't be scrapped or returned to the supplier.");
            return;
        }
        if (type === "SCRAP") { setScrapAsk(true); return; }
        record();
    };

    return (
        <>
            <ScrapConfirmDialog open={scrapAsk} onOpenChange={setScrapAsk}
                                what={count === 1 ? "1 part" : `${count} parts`}
                                onConfirm={() => { setScrapAsk(false); record(); }} />
            <Dialog open={open && !cosignOpen} onOpenChange={onOpenChange}>
                <DialogContent>
                    <DialogHeader>
                        <DialogTitle>Decide {dispositions ? `${count} chosen` : `all ${count} waiting`}</DialogTitle>
                        <DialogDescription>
                            Each part's decision goes on its own disposition under {ncr.ncr_number}, with you
                            (or a co-signer) as who authorized it.
                        </DialogDescription>
                    </DialogHeader>
                    <div className="space-y-4">
                        <div className="space-y-2">
                            <Label htmlFor="ncr-decision">Decision<RequiredMark /></Label>
                            <Select value={type} onValueChange={(v) => v && setType(v as DispositionType)}>
                                <SelectTrigger id="ncr-decision"><SelectValue placeholder="Choose the decision" /></SelectTrigger>
                                <SelectContent>
                                    {decisionsFor((ncr.customer_returns ?? []).length > 0)
                                        .map((d) => <SelectItem key={d.value} value={d.value}>{d.label}</SelectItem>)}
                                </SelectContent>
                            </Select>
                        </div>
                        {concession && (
                            <ConcessionFields decision={type} idPrefix="ncr-concession"
                                              reference={reference} onReference={setReference}
                                              date={referenceDate} onDate={setReferenceDate} />
                        )}
                        {askDestruction && (
                            <CoreScrapFields value={coreScrap} onChange={setCoreScrap}
                                             category={false} destruction idPrefix="ncr-destroy" />
                        )}
                        {type === "NOT_NONCONFORMANCE" && (
                            <p className="text-xs text-muted-foreground">
                                For a finding withdrawn in error: each inspection result must be voided and
                                re-inspected with a PASS, and someone other than who recorded or voided it closes it.
                            </p>
                        )}
                        <div className="space-y-2">
                            <Label htmlFor="ncr-notes">Notes</Label>
                            <Textarea id="ncr-notes" value={notes} onChange={(e) => setNotes(e.target.value)}
                                      className="resize-none" placeholder="Why — kept on each part's disposition" />
                        </div>
                        {notReturnsOut.length > 0 && (
                            <p className="text-sm text-muted-foreground">
                                {notReturnsOut.length} part{notReturnsOut.length === 1 ? "" : "s"} left out
                                ({notReturnsOut.map((m) => m.erp_id ?? m.lot_number).join(", ")}): only a customer's
                                returned unit can be returned to them unrepaired.
                            </p>
                        )}
                        {shippedOut.length > 0 && (
                            <p className="text-sm text-muted-foreground">
                                {shippedOut.length} shipped part{shippedOut.length === 1 ? "" : "s"} left out
                                ({shippedOut.map((m) => m.erp_id).join(", ")}): a shipped unit can't be
                                {type === "SCRAP" ? " scrapped" : " returned to the supplier"}. Decide{" "}
                                {shippedOut.length === 1 ? "it" : "them"} on {shippedOut.length === 1 ? "its" : "their"} own.
                            </p>
                        )}
                        {error && <p className="text-sm text-destructive">{error}</p>}
                    </div>
                    <DialogFooter>
                        <Button variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
                        <Button disabled={!type || needsReference || decide.isPending} onClick={submit}
                                variant={type === "SCRAP" ? "destructive" : "default"}>
                            {decide.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                            {canApprove ? "Record decision" : "Co-sign and record"}
                        </Button>
                    </DialogFooter>
                </DialogContent>
            </Dialog>
            <SecondPersonCosignDialog
                open={cosignOpen}
                onOpenChange={(v) => { setCosignOpen(v); if (!v) setCosignError(null); }}
                title="Authorize disposition decision"
                description={`Recording "${decisionLabel(type) ?? type}" for ${count} part${count === 1 ? "" : "s"} needs approval authority. An authorized colleague can co-sign here; the decision is recorded under their name.`}
                emailLabel="Approver email"
                confirmationText="I authorize this disposition decision."
                confirmLabel="Authorize"
                error={cosignError}
                pending={decide.isPending}
                onConfirm={(creds) => decide.mutate(creds)}
            />
        </>
    );
}

function AddPartsDialog({ ncr, open, onOpenChange, onDone }: {
    ncr: Ncr; open: boolean; onOpenChange: (o: boolean) => void; onDone: () => void;
}) {
    const [parts, setParts] = useState<string[]>([]);
    const [reason, setReason] = useState("");
    const [defects, setDefects] = useState<DefectRow[]>([]);
    const [search, setSearch] = useState("");
    const { data } = useRetrieveParts({ limit: 100, search });
    const on = new Set(ncr.members.map((m) => String(m.part_id)));
    const elsewhere = useOpenNcrByPart(open);

    useEffect(() => { if (open) { setParts([]); setReason(""); setDefects([]); } }, [open]);

    const add = useMutation({
        mutationFn: () => api.api_NCRs_add_parts_create({
            parts, ...(reason.trim() ? { reason: reason.trim() } : {}),
            ...(defects.length ? { defect_rows: toDefectRowsPayload(defects) } : {}),
        },
            { params: { id: String(ncr.id) } }),
        meta: { errorMessage: "Couldn't add the parts", successMessage: "Parts added" },
        onSuccess: () => { onOpenChange(false); onDone(); },
    });

    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Add parts to {ncr.ncr_number}</DialogTitle>
                    <DialogDescription>
                        Each part is held, gets a failed inspection record, and waits for its own decision under
                        this NCR.
                    </DialogDescription>
                </DialogHeader>
                <div className="space-y-4">
                    <MultiPicker
                        label="Parts"
                        required
                        items={(data?.results ?? []).filter((p) => !on.has(String(p.id))).map((p) => ({
                            id: p.id, label: p.ERP_id,
                            description: partPickerDescription(p, elsewhere.get(String(p.id))),
                        }))}
                        selected={parts}
                        onChange={setParts}
                        onSearch={setSearch}
                        placeholder="Choose the parts"
                        searchPlaceholder="Search parts..."
                        emptyHint="No parts found."
                    />
                    <div className="space-y-2">
                        <Label htmlFor="ncr-add-reason">Why these parts</Label>
                        <Textarea id="ncr-add-reason" value={reason} onChange={(e) => setReason(e.target.value)}
                                  className="resize-none" placeholder="e.g. Same grinder setup" />
                    </div>
                    <div className="space-y-2">
                        <Label>Defects found</Label>
                        <DefectRowsEditor rows={defects} onChange={setDefects}
                                          emptyText="None recorded. The same defects go on every added part's record." />
                    </div>
                </div>
                <DialogFooter>
                    <Button variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
                    <Button disabled={!parts.length || add.isPending} onClick={() => add.mutate()}>
                        {add.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                        Add {parts.length || ""} part{parts.length === 1 ? "" : "s"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

// ---- What is wrong -----------------------------------------------------------------

function HeaderCard({ ncr, canEdit, onChanged }: { ncr: Ncr; canEdit: boolean; onChanged: () => void }) {
    const [description, setDescription] = useState(ncr.description ?? "");
    const [severity, setSeverity] = useState<string>(ncr.severity ?? "MAJOR");
    useEffect(() => { setDescription(ncr.description ?? ""); setSeverity(ncr.severity ?? "MAJOR"); },
        [ncr.description, ncr.severity]);
    const dirty = description !== (ncr.description ?? "") || severity !== (ncr.severity ?? "MAJOR");
    // Once anything is decided, severity may only rise (the server refuses a lowering).
    const decided = ncr.members.some((m) => !!m.disposition_type);
    const rank = ["MINOR", "MAJOR", "CRITICAL"];

    const save = useMutation({
        mutationFn: () => api.api_NCRs_partial_update(
            { description, severity: severity as "CRITICAL" | "MAJOR" | "MINOR" },
            { params: { id: String(ncr.id) } }),
        meta: { errorMessage: "Couldn't save the NCR", successMessage: "NCR saved" },
        onSuccess: onChanged,
    });

    return (
        <Card>
            <CardHeader><CardTitle>What's wrong</CardTitle></CardHeader>
            <CardContent className="space-y-4">
                {canEdit ? (
                    <>
                        <div className="space-y-2">
                            <Label htmlFor="ncr-description">Description</Label>
                            <Textarea id="ncr-description" value={description} onChange={(e) => setDescription(e.target.value)}
                                      className="resize-none" rows={4} />
                        </div>
                        <div className="flex flex-wrap items-end gap-3">
                            <div className="space-y-2">
                                <Label htmlFor="ncr-severity">Severity</Label>
                                <Select value={severity} onValueChange={(v) => v && setSeverity(v)}>
                                    <SelectTrigger id="ncr-severity" className="w-[300px]"><SelectValue /></SelectTrigger>
                                    <SelectContent>
                                        {/* Only the severities it may still take are listed. */}
                                        {SEVERITIES.filter((s) => !decided || rank.indexOf(s.value) >= rank.indexOf(ncr.severity ?? "MINOR"))
                                            .map((s) => <SelectItem key={s.value} value={s.value}>{s.label}</SelectItem>)}
                                    </SelectContent>
                                </Select>
                            </div>
                            {/* Beside the severity it saves, not detached at the far edge. */}
                            <Button disabled={!dirty || save.isPending} onClick={() => save.mutate()}>
                                {save.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                                Save
                            </Button>
                        </div>
                        {decided && (
                            <p className="text-xs text-muted-foreground">
                                Decided at this severity: it can be raised, not lowered.
                            </p>
                        )}
                    </>
                ) : (
                    <p className="whitespace-pre-wrap text-sm">
                        {ncr.description || <span className="text-muted-foreground">No description recorded.</span>}
                    </p>
                )}
            </CardContent>
        </Card>
    );
}

function ContainmentCard({ ncr, canEdit, onChanged }: { ncr: Ncr; canEdit: boolean; onChanged: () => void }) {
    const [action, setAction] = useState(ncr.containment_action ?? "");
    useEffect(() => setAction(ncr.containment_action ?? ""), [ncr.containment_action]);
    // Who physically did it, when that wasn't the person recording it (user decision
    // 2026-10-07: the record says who vouched for it as well as who did it).
    const [performedBy, setPerformedBy] = useState<number | null>(ncr.containment_performed_by ?? null);
    const done = !!ncr.containment_completed_at;
    const [correcting, setCorrecting] = useState(false);
    // "If not you": the picker leaves you out.
    const { data: me } = useAuthUser();
    const employees = useEmployeeSearch(canEdit && !done, me?.pk);

    const record = useMutation({
        mutationFn: async () => {
            if (action !== (ncr.containment_action ?? "") || performedBy !== (ncr.containment_performed_by ?? null)) {
                await api.api_NCRs_partial_update({ containment_action: action, containment_performed_by: performedBy },
                    { params: { id: String(ncr.id) } });
            }
            return api.api_NCRs_containment_complete_create(undefined, { params: { id: String(ncr.id) } });
        },
        meta: { errorMessage: "Couldn't record the containment", successMessage: "Containment recorded" },
        onSuccess: onChanged,
    });

    // Decisions are made and waiting on this: say so where it's recorded.
    const blocking = ncr.todo.containment_needed && ncr.todo.decided_to_close > 0;
    return (
        <Card className={blocking ? "border-destructive" : undefined}>
            <CardHeader>
                <CardTitle>Containment</CardTitle>
                {blocking && (
                    <p className="text-sm font-medium text-destructive">
                        Record containment before these decisions can close.
                    </p>
                )}
                <CardDescription>
                    The immediate action taken to prevent escape — once, for everything this NCR covers.
                    {(ncr.severity === "CRITICAL" || ncr.severity === "MAJOR") && !done
                        && " A decision under a Critical or Major NCR can't be closed until it's recorded."}
                </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
                {canEdit && !done ? (
                    <>
                        <div className="space-y-2">
                            <Label htmlFor="ncr-containment">Containment action</Label>
                            <Textarea id="ncr-containment" value={action} onChange={(e) => setAction(e.target.value)}
                                      className="resize-none"
                                      placeholder="e.g. Segregated the run; re-checked the other bores from this setup" />
                        </div>
                        <div className="space-y-2">
                            <Label htmlFor="ncr-performed-by">Performed by <span className="text-muted-foreground">(if not you)</span></Label>
                            <Combobox
                                id="ncr-performed-by"
                                value={performedBy == null ? null : String(performedBy)}
                                onChange={(v) => setPerformedBy(v ? Number(v) : null)}
                                options={employees.options}
                                onSearch={employees.onSearch}
                                loading={employees.loading}
                                selectedLabel={ncr.containment_performed_by_name ?? undefined}
                                placeholder="Select employee"
                                searchPlaceholder="Search..."
                                emptyText="No employees found."
                                clearLabel="Nobody else"
                            />
                        </div>
                        <div className="flex justify-end">
                            <Button disabled={!action.trim() || record.isPending} onClick={() => record.mutate()}>
                                {record.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                                Record containment
                            </Button>
                        </div>
                    </>
                ) : (
                    <>
                        <p className="whitespace-pre-wrap text-sm">
                            {ncr.containment_action || <span className="text-muted-foreground">No containment action recorded.</span>}
                        </p>
                        {done && (
                            <p className="text-xs text-muted-foreground">
                                Recorded by {ncr.containment_completed_by_name ?? "—"} on{" "}
                                {formatDateTime(ncr.containment_completed_at)}
                            </p>
                        )}
                        {/* A correction keeps the first wording in sight, not only in the audit log. */}
                        {ncr.containment_corrected_at && (
                            <div className="space-y-1 rounded-md border bg-muted/30 p-2 text-xs">
                                <p>
                                    Corrected by {ncr.containment_corrected_by_name ?? "—"} on{" "}
                                    {formatDateTime(ncr.containment_corrected_at)}: {ncr.containment_correction_reason}
                                </p>
                                {ncr.containment_original_action && (
                                    <p className="whitespace-pre-wrap text-muted-foreground">
                                        Originally: {ncr.containment_original_action}
                                    </p>
                                )}
                            </div>
                        )}
                        {done && canEdit && (
                            <Button size="sm" variant="outline" onClick={() => setCorrecting(true)}>
                                Correct containment
                            </Button>
                        )}
                    </>
                )}
                {correcting && (
                    <CorrectContainmentDialog ncr={ncr} onClose={() => setCorrecting(false)} onDone={onChanged} />
                )}
                {/* Evidence goes where every NCR document goes — one place to add and find it. */}
                {canEdit && (
                    <p className="border-t pt-3 text-xs text-muted-foreground">
                        Photos or segregation tags as evidence: add them in the Documents card.
                    </p>
                )}
            </CardContent>
        </Card>
    );
}

/** Correct recorded containment — the only way it changes once recorded. The original
 *  recorder and date stay; the correction says who, when and why (change_ncr). */
function CorrectContainmentDialog({ ncr, onClose, onDone }: { ncr: Ncr; onClose: () => void; onDone: () => void }) {
    const [action, setAction] = useState(ncr.containment_action ?? "");
    const [performedBy, setPerformedBy] = useState<number | null>(ncr.containment_performed_by ?? null);
    const [reason, setReason] = useState("");
    const employees = useEmployeeSearch(true);
    const correct = useMutation({
        mutationFn: () => api.api_NCRs_correct_containment_create({
            containment_action: action.trim(), containment_performed_by: performedBy, reason: reason.trim(),
        }, { params: { id: String(ncr.id) } }),
        meta: { errorMessage: "Couldn't correct the containment", successMessage: "Containment corrected" },
        onSuccess: () => { onClose(); onDone(); },
    });
    return (
        <Dialog open onOpenChange={(o) => { if (!o) onClose(); }}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Correct containment on {ncr.ncr_number}</DialogTitle>
                    <DialogDescription>
                        Recorded by {ncr.containment_completed_by_name ?? "—"}; that stays. The correction is stamped
                        with your name, the date and your reason, and the original wording stays on the NCR.
                    </DialogDescription>
                </DialogHeader>
                <div className="space-y-3">
                    <div className="space-y-2">
                        <Label htmlFor="cc-action">Containment action<RequiredMark /></Label>
                        <Textarea id="cc-action" value={action} onChange={(e) => setAction(e.target.value)} className="resize-none" />
                    </div>
                    <div className="space-y-2">
                        <Label htmlFor="cc-performed-by">Performed by <span className="text-muted-foreground">(if not the recorder)</span></Label>
                        <Combobox
                            id="cc-performed-by"
                            value={performedBy == null ? null : String(performedBy)}
                            onChange={(v) => setPerformedBy(v ? Number(v) : null)}
                            options={employees.options}
                            onSearch={employees.onSearch}
                            loading={employees.loading}
                            selectedLabel={ncr.containment_performed_by_name ?? undefined}
                            placeholder="Select employee"
                            searchPlaceholder="Search..."
                            emptyText="No employees found."
                            clearLabel="Nobody else"
                        />
                    </div>
                    <div className="space-y-2">
                        <Label htmlFor="cc-reason">Why it's corrected<RequiredMark /></Label>
                        <Textarea id="cc-reason" value={reason} onChange={(e) => setReason(e.target.value)}
                                  className="resize-none" placeholder="e.g. Recorded the wrong rack; the parts were moved to MRB" />
                    </div>
                </div>
                <DialogFooter>
                    <Button variant="outline" onClick={onClose}>Cancel</Button>
                    <Button disabled={!action.trim() || !reason.trim() || correct.isPending} onClick={() => correct.mutate()}>
                        {correct.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                        Save correction
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

// ---- Context ---------------------------------------------------------------------

/** Who owns the NCR — its containment, its CAPA call, and its open decisions, which go
 *  with it when it's taken or reassigned (change_quarantinedisposition, as taking a
 *  decision always needed). */
function OwnerCard({ ncr, onChanged }: { ncr: Ncr; onChanged: () => void }) {
    const canAssign = usePermissionSet().has("change_quarantinedisposition") && ncr.state === "OPEN";
    const me = useAuthUser().data?.pk;
    const [picking, setPicking] = useState(false);
    const employees = useEmployeeSearch(picking);
    const assign = useMutation({
        mutationFn: (userId: number | null) =>
            api.api_NCRs_assign_create({ assigned_to: userId }, { params: { id: String(ncr.id) } }),
        meta: { errorMessage: "Couldn't change the owner" },
        onSuccess: (n) => {
            toast.success(ownerChangedMessage(n));
            setPicking(false);
            onChanged();
        },
    });
    return (
        <Card>
            <CardHeader className="pb-2"><CardTitle className="text-sm">Owner</CardTitle></CardHeader>
            <CardContent className="space-y-2 text-sm">
                <p>{ncr.assigned_to_name ?? <span className="text-warning">Nobody — it's in the queue.</span>}</p>
                <NcrTodoChips todo={ncr.todo} />
                {canAssign && (picking ? (
                    <Combobox
                        value={ncr.assigned_to == null ? null : String(ncr.assigned_to)}
                        onChange={(v) => assign.mutate(v ? Number(v) : null)}
                        options={employees.options}
                        onSearch={employees.onSearch}
                        loading={employees.loading}
                        selectedLabel={ncr.assigned_to_name ?? undefined}
                        placeholder="Choose the owner"
                        searchPlaceholder="Search..."
                        emptyText="No employees found."
                        clearLabel="Back to the queue"
                    />
                ) : (
                    <div className="flex flex-wrap gap-2">
                        {me != null && ncr.assigned_to !== me && (
                            <Button size="sm" variant="outline" disabled={assign.isPending}
                                    onClick={() => assign.mutate(me)}>Take it</Button>
                        )}
                        <Button size="sm" variant="ghost" onClick={() => setPicking(true)}>
                            {ncr.assigned_to ? "Reassign" : "Assign"}
                        </Button>
                    </div>
                ))}
                <p className="text-xs text-muted-foreground">Its decisions not yet closed go with it.</p>
            </CardContent>
        </Card>
    );
}

function FoundCard({ ncr }: { ncr: Ncr }) {
    const row = (label: string, value: React.ReactNode) => (
        <div className="flex justify-between gap-4">
            <span className="text-muted-foreground">{label}</span>
            <span className="text-right">{value ?? "—"}</span>
        </div>
    );
    return (
        <Card>
            <CardHeader className="pb-2"><CardTitle className="text-sm">Where it was found</CardTitle></CardHeader>
            <CardContent className="space-y-2 text-sm">
                {row("Work order", ncr.work_order
                    ? <Link to="/workorder/$workOrderId" params={{ workOrderId: String(ncr.work_order) }}
                            className="link">{ncr.work_order_erp_id}</Link>
                    : null)}
                {row("Step", ncr.step_name)}
                {ncr.batch_execution && row("Failed batch load", `${ncr.members.length} parts`)}
                {row("Raised by", ncr.raised_by_name)}
                {row("Opened", formatDateTime(ncr.created_at))}
                {ncr.closed_at && row("Closed", formatDateTime(ncr.closed_at))}
                {/* Combined NCRs, both ways (services/qms/ncr.combine_ncrs). */}
                {ncr.combined_into && row("Combined into",
                    <Link to="/quality/ncrs/$ncrId" params={{ ncrId: String(ncr.combined_into) }}
                          className="font-mono link">
                        {ncr.combined_into_number}
                    </Link>)}
                {ncr.combined_from.length > 0 && row("Combined from",
                    <span className="flex flex-wrap justify-end gap-x-2">
                        {ncr.combined_from.map((n) => (
                            <Link key={String(n.id)} to="/quality/ncrs/$ncrId" params={{ ncrId: String(n.id) }}
                                  className="font-mono link">
                                {n.ncr_number}
                            </Link>
                        ))}
                    </span>)}
            </CardContent>
        </Card>
    );
}

function CapaCard({ ncr, onChanged }: { ncr: Ncr; onChanged: () => void }) {
    const perms = usePermissionSet();
    const canDecide = perms.has("initiate_capa");
    // Creating the CAPA also takes add_capa on the server (create isn't exempt from the
    // method check); every preset with initiate_capa has it, but the button follows the server.
    const canRaise = canDecide && perms.has("add_capa");
    const [asking, setAsking] = useState<"NOT_REQUIRED" | "DEFERRED" | null>(null);
    const record = useMutation({
        mutationFn: (v: { decision: "NOT_REQUIRED" | "DEFERRED"; note: string }) =>
            api.api_NCRs_capa_decision_create(v, { params: { id: String(ncr.id) } }),
        meta: { errorMessage: "Couldn't record the CAPA decision", successMessage: "CAPA decision recorded" },
        onSuccess: () => { setAsking(null); onChanged(); },
    });
    const decision = ncr.capa_decision;

    return (
        <Card>
            <CardHeader className="pb-2">
                <CardTitle className="text-sm">CAPA</CardTitle>
                <CardDescription>Whether this nonconformance needs corrective action — decided, not assumed.</CardDescription>
            </CardHeader>
            <CardContent className="space-y-3 text-sm">
                {ncr.combined_into ? (
                    // Its records and decisions moved; the CAPA call is the kept NCR's.
                    <p className="text-muted-foreground">
                        Combined into{" "}
                        <Link to="/quality/ncrs/$ncrId" params={{ ncrId: String(ncr.combined_into) }}
                              className="link">{ncr.combined_into_number}</Link>
                        {" "}— its CAPA decision is made there.
                    </p>
                ) : decision ? (
                    <div className="space-y-1">
                        <StatusBadge status={decision} label={CAPA_DECISION_LABEL[decision] ?? decision} />
                        {ncr.capa_decision_note && <p className="whitespace-pre-wrap">{ncr.capa_decision_note}</p>}
                        {ncr.capa_decided_by_name && (
                            <p className="text-xs text-muted-foreground">
                                {ncr.capa_decided_by_name}
                                {ncr.capa_decided_at && `, ${formatDate(ncr.capa_decided_at)}`}
                            </p>
                        )}
                    </div>
                ) : (
                    <p className="text-warning">Not decided yet.</p>
                )}
                {canDecide && decision !== "PROMOTED" && !ncr.combined_into && (
                    <div className="flex flex-wrap gap-2">
                        {canRaise && <Button size="sm" asChild>
                            <Link to="/quality/capas/new"
                                  search={{ ncrs: String(ncr.id),
                                            quality_reports: ncr.report_ids.map(String).join(",") || undefined }}>
                                Raise CAPA
                            </Link>
                        </Button>}
                        <Button size="sm" variant="outline" onClick={() => setAsking("NOT_REQUIRED")}>No CAPA needed</Button>
                        <Button size="sm" variant="outline" onClick={() => setAsking("DEFERRED")}>Defer</Button>
                    </div>
                )}
                {ncr.capa_refs.length > 0 && (
                    <div className="space-y-1">
                        {ncr.capa_refs.map((c) => (
                            <Link key={String(c.id)} to="/quality/capas/$id" params={{ id: String(c.id) }}
                                  className="flex items-center gap-1.5 font-mono link">
                                <ExternalLink className="h-3.5 w-3.5" /> {String(c.capa_number)}
                            </Link>
                        ))}
                    </div>
                )}
            </CardContent>
            <ReasonPromptDialog
                open={asking !== null}
                onOpenChange={(o) => { if (!o) setAsking(null); }}
                title={asking === "DEFERRED" ? "Defer the CAPA decision" : "No CAPA needed"}
                description="The reason is what an auditor reads."
                placeholder={asking === "DEFERRED" ? "Why it can wait, and until when" : "e.g. One-off: the disposition handles it"}
                confirmLabel="Record"
                pending={record.isPending}
                onSubmit={(note) => asking && record.mutate({ decision: asking, note })}
            />
        </Card>
    );
}

/** The NCR's documents: what was filed under it (containment evidence from the
 *  Containment card included) and what was attached to it from a document's page. */
function DocumentsCard({ ncr }: { ncr: Ncr }) {
    const [open, setOpen] = useState(false);
    const canAttach = usePermissionSet().has("add_documents");
    return (
        <Card>
            <CardHeader className="pb-2">
                <CardTitle className="text-sm">Documents</CardTitle>
                <CardDescription>Evidence for this NCR: containment photos, segregation tags, concessions.</CardDescription>
            </CardHeader>
            <CardContent>
                <Button aria-haspopup="dialog" type="button" variant="outline" size="sm" className="w-full" onClick={() => setOpen(true)}>
                    <FileText className="mr-2 h-4 w-4" />
                    View or attach documents
                </Button>
                <EntityDocumentsEditor
                    contentTypeModel="ncr"
                    objectId={String(ncr.id)}
                    label={ncr.ncr_number}
                    description="Evidence for this NCR: containment photos, segregation tags, concessions."
                    open={open}
                    onOpenChange={setOpen}
                    readOnly={!canAttach}
                />
            </CardContent>
        </Card>
    );
}

function ReportsCard({ ncr, onChanged }: { ncr: Ncr; onChanged: () => void }) {
    // A finding made later (at MRB, say) goes on the record it belongs to, while the NCR
    // is open and the record stands (change_ncr: QA and leads).
    const canAdd = usePermissionSet().has("change_ncr") && ncr.state === "OPEN";
    const [adding, setAdding] = useState<Ncr["reports"][number] | null>(null);
    if (!ncr.reports.length) return null;
    return (
        <Card>
            <CardHeader className="pb-2">
                <CardTitle className="text-sm">Inspection records ({ncr.reports.length})</CardTitle>
            </CardHeader>
            <CardContent className="space-y-1.5">
                {ncr.reports.map((r) => (
                    <div key={String(r.id)} className="space-y-1 rounded-md border p-2 text-sm">
                        <Link to="/details/$model/$id" params={{ model: "QualityReports", id: String(r.id) }}
                              className="flex items-center justify-between gap-2 hover:underline">
                            <span className={`flex items-center gap-1.5 font-mono text-primary${r.superseded ? " line-through" : ""}`}>
                                <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                                {r.report_number || "Inspection record"}
                            </span>
                            <span className="text-xs text-muted-foreground">{r.part_erp_id ?? ""}</span>
                            {r.superseded ? (
                                // Its capture voided and re-recorded: kept, no longer the finding.
                                <span className="flex items-center gap-1.5">
                                    <span className="line-through opacity-60"><StatusBadge status={r.status} /></span>
                                    <span className="text-xs text-muted-foreground">superseded</span>
                                </span>
                            ) : (
                                <StatusBadge status={r.status} />
                            )}
                        </Link>
                        <p className="text-xs text-muted-foreground">
                            {r.defects.length ? r.defects.join(" · ") : "No defects recorded."}
                        </p>
                        {canAdd && !r.superseded && (
                            <Button size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={() => setAdding(r)}>
                                <Plus className="mr-1 h-3 w-3" /> Add a defect
                            </Button>
                        )}
                    </div>
                ))}
            </CardContent>
            {adding && (
                <AddDefectDialog ncr={ncr} report={adding} onClose={() => setAdding(null)} onDone={onChanged} />
            )}
        </Card>
    );
}

function AddDefectDialog({ ncr, report, onClose, onDone }: {
    ncr: Ncr; report: Ncr["reports"][number]; onClose: () => void; onDone: () => void;
}) {
    const [rows, setRows] = useState<DefectRow[]>([]);
    const add = useMutation({
        mutationFn: () => api.api_NCRs_add_defects_create(
            { report: String(report.id), defect_rows: toDefectRowsPayload(rows) },
            { params: { id: String(ncr.id) } }),
        meta: { errorMessage: "Couldn't record the defect", successMessage: "Defect recorded" },
        onSuccess: () => { onClose(); onDone(); },
    });
    return (
        <Dialog open onOpenChange={(o) => { if (!o) onClose(); }}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Add a defect to {report.report_number}{report.part_erp_id ? ` (${report.part_erp_id})` : ""}</DialogTitle>
                    <DialogDescription>
                        A finding made after the inspection. Until something on {ncr.ncr_number} is decided, its
                        severity follows the worst defect.
                    </DialogDescription>
                </DialogHeader>
                <DefectRowsEditor rows={rows} onChange={setRows} emptyText="Add what was found." />
                <DialogFooter>
                    <Button variant="outline" onClick={onClose}>Cancel</Button>
                    <Button disabled={!rows.length || add.isPending} onClick={() => add.mutate()}>
                        {add.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                        Record defect{rows.length === 1 ? "" : "s"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}
