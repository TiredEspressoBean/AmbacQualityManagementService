/** Scrap a core, reopen one, and record that its core credit was issued — the core
 *  page's less frequent actions.
 *
 * Each is a dialog the page opens from its More menu; the page owns `open`. Each also
 * exports whether it is offered for this core and user, so the menu lists only what
 * the dialog would accept.
 */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { PackageOpen, Trash2 } from "lucide-react";
import { useScrapCore } from "@/hooks/useScrapCore";
import { useReleaseCore } from "@/hooks/useReleaseCore";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { api } from "@/lib/api/generated";
import { getCookie } from "@/lib/utils";
import {
    DESTRUCTION_METHODS, SCRAP_NOTE_REQUIRED, SCRAP_REASON_CHOICES, isScrappable,
} from "@/lib/reman/core-stages";
import { apiErrorMessage } from "@/lib/api/describeApiError";

function detailOf(err: unknown, fallback: string) {
    const d = apiErrorMessage(err);
    return d ?? fallback;
}

type DialogProps = { open: boolean; onOpenChange: (open: boolean) => void };

/** Scrap is offered where the unit scraps directly (not rebuilt, not gone), to holders
 *  of scrap_core. A rebuilt unit is offered Raise nonconformance instead. */
export function canScrapCore(core: { scrap_route?: "DIRECT" | "NONCONFORMANCE" | null } | undefined,
                             has: (perm: string) => boolean): boolean {
    return isScrappable(core) && has("scrap_core");
}

type ScrapCore = {
    id: string | number; core_number?: string; status?: string; fulfilment_mode?: string;
    must_destroy?: boolean; customer_released_at?: string | null; usable_component_count?: number;
};

/** A unit its customer released on an order that requires destruction: scrapping it
 *  destroys it, and the destruction record replaces the reason. */
export function destroysPerContract(core: ScrapCore): boolean {
    return !!core.must_destroy && !!core.customer_released_at;
}

export function ScrapCoreDialog({ core, open, onOpenChange }: DialogProps & { core: ScrapCore }) {
    const [category, setCategory] = useState("");
    const [note, setNote] = useState("");
    const [method, setMethod] = useState("");
    const [destroyedOn, setDestroyedOn] = useState(() => new Date().toLocaleDateString("en-CA"));
    const [witness, setWitness] = useState("");
    const scrap = useScrapCore();
    const destroy = destroysPerContract(core);
    const theirs = core.fulfilment_mode === "REPAIR_RETURN" && !core.customer_released_at;
    const usable = core.customer_released_at ? (core.usable_component_count ?? 0) : 0;
    const close = (o: boolean) => {
        onOpenChange(o);
        if (!o) { setCategory(""); setNote(""); setMethod(""); setWitness(""); }
    };
    const ready = destroy
        ? !!method && !!destroyedOn
        : !!category && (!SCRAP_NOTE_REQUIRED.has(category) || !!note.trim());

    const submit = () =>
        scrap.mutate(
            destroy
                ? { id: String(core.id), note: note.trim(),
                    destruction: { method, on: destroyedOn, witness: witness.trim() } }
                : { id: String(core.id), category, note: note.trim() },
            {
                onSuccess: () => {
                    toast.success(`${core.core_number ?? "Core"} ${destroy ? "destroyed" : "scrapped"}`);
                    close(false);
                },
                onError: (e) => toast.error(detailOf(e, "Could not scrap the core.")),
            },
        );

    return (
        <Dialog open={open} onOpenChange={close}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>{destroy ? "Destroy" : "Scrap"} {core.core_number}</DialogTitle>
                    <DialogDescription>
                        {destroy
                            ? "Its order requires units not returned to the customer to be destroyed. Record how; anything taken out of it is destroyed with it, and a certificate of destruction prints from its page."
                            : "The unit is beyond use. This ends it — its part is scrapped with it, and its work order closes if nothing else on it is open."}
                        {theirs && " It is the customer's unit (repair-and-return), so the reason is what they will be told."}
                    </DialogDescription>
                </DialogHeader>
                {usable > 0 && (
                    <p className="text-sm font-medium text-destructive">
                        {usable} component{usable === 1 ? "" : "s"} graded A/B will be {destroy ? "destroyed" : "scrapped"}.
                    </p>
                )}
                {destroy ? (
                    <div className="grid gap-3 sm:grid-cols-2">
                        <div className="space-y-1.5">
                            <Label>Method</Label>
                            <Select value={method} onValueChange={setMethod}>
                                <SelectTrigger aria-label="Destruction method"><SelectValue placeholder="How it was destroyed" /></SelectTrigger>
                                <SelectContent>
                                    {DESTRUCTION_METHODS.map((m) => <SelectItem key={m.value} value={m.value}>{m.label}</SelectItem>)}
                                </SelectContent>
                            </Select>
                        </div>
                        <div className="space-y-1.5">
                            <Label htmlFor="destroyed-on">Destroyed on</Label>
                            <Input id="destroyed-on" type="date" value={destroyedOn} onChange={(e) => setDestroyedOn(e.target.value)} />
                        </div>
                        <div className="space-y-1.5 sm:col-span-2">
                            <Label htmlFor="destruction-witness">Witness (optional)</Label>
                            <Input id="destruction-witness" value={witness} onChange={(e) => setWitness(e.target.value)} />
                        </div>
                    </div>
                ) : (
                    <div className="space-y-1.5">
                        <Label>Why</Label>
                        <Select value={category} onValueChange={setCategory}>
                            <SelectTrigger aria-label="Scrap reason"><SelectValue placeholder="Choose a reason" /></SelectTrigger>
                            <SelectContent>
                                {SCRAP_REASON_CHOICES.map((c) => <SelectItem key={c.value} value={c.value}>{c.label}</SelectItem>)}
                            </SelectContent>
                        </Select>
                    </div>
                )}
                <div className="space-y-1.5">
                    <Label htmlFor="scrap-core-note">
                        Note{!destroy && SCRAP_NOTE_REQUIRED.has(category) ? "" : " (optional)"}
                    </Label>
                    <Textarea id="scrap-core-note" rows={3} value={note} onChange={(e) => setNote(e.target.value)}
                              placeholder={category === "CONDITION_NOT_INSPECTED"
                                  ? "What the inspection didn't cover — e.g. internal corrosion behind the seat"
                                  : "e.g. Cracked body found at teardown, beyond repair limits"} />
                </div>
                <DialogFooter>
                    <Button variant="outline" onClick={() => close(false)}>Cancel</Button>
                    <Button variant="destructive" disabled={!ready || scrap.isPending} onClick={submit}>
                        {scrap.isPending ? "Saving…" : destroy ? "Destroy core" : "Scrap core"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

/** The exit for a unit its customer released: Harvest (the default; release_core) or
 *  scrap it whole (scrap_core) — or, when its order requires destruction, only
 *  Scrap — destroy. `onScrap` opens the page's scrap dialog. */
export function ReleasedUnitExit({ core, onScrap }: {
    core: ScrapCore & { scrap_route?: "DIRECT" | "NONCONFORMANCE" | null };
    onScrap: () => void;
}) {
    const { has } = usePermissionSet();
    const release = useReleaseCore();
    if (core.status !== "DECLINED" || !core.customer_released_at) return null;
    if (destroysPerContract(core)) {
        return has("scrap_core") ? (
            <Button variant="destructive" onClick={onScrap}>
                <Trash2 className="mr-2 h-4 w-4" />
                Scrap — destroy…
            </Button>
        ) : null;
    }
    return (
        <>
            {has("release_core") && (
                <Button
                    disabled={release.isPending}
                    onClick={() => release.mutate({ id: String(core.id), to: "inventory" }, {
                        onSuccess: (r) => toast.success(
                            `${core.core_number ?? "Core"} harvested`
                            + (r.to === "inventory" ? ` — ${r.result.accepted_count} component(s) into stock` : "")),
                        onError: (e) => toast.error(detailOf(e, "Could not harvest the core.")),
                    })}
                >
                    <PackageOpen className="mr-2 h-4 w-4" />
                    {release.isPending ? "Harvesting…" : "Harvest"}
                </Button>
            )}
            {canScrapCore(core, has) && (
                <Button variant="outline" onClick={onScrap}>
                    <Trash2 className="mr-2 h-4 w-4" />
                    Scrap whole…
                </Button>
            )}
        </>
    );
}

/** Customer released it: offered on a declined customer unit not yet released, to
 *  whoever records the customer's answers (change_core). */
export function canRecordCustomerRelease(
    core: { status?: string; fulfilment_mode?: string; customer_released_at?: string | null },
    has: (perm: string) => boolean,
): boolean {
    return core.status === "DECLINED" && core.fulfilment_mode === "REPAIR_RETURN"
        && !core.customer_released_at && has("change_core");
}

/** The customer gave up their declined unit: who said so and their reference. The unit
 *  becomes the shop's; harvest or scrap follows on the page. */
export function CustomerReleaseDialog({ core, open, onOpenChange }: DialogProps & {
    core: { id: string | number; core_number?: string; must_destroy?: boolean };
}) {
    const [contact, setContact] = useState("");
    const [reference, setReference] = useState("");
    const qc = useQueryClient();
    const close = (o: boolean) => { onOpenChange(o); if (!o) { setContact(""); setReference(""); } };
    const release = useMutation({
        mutationFn: () =>
            api.api_Cores_customer_release_create({ contact: contact.trim(), reference: reference.trim() }, {
                params: { id: String(core.id) },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            toast.success(`${core.core_number ?? "Core"} released by the customer`);
            close(false);
            qc.invalidateQueries({
                predicate: (q) => ["cores", "core", "record-edits", "logs", "harvested-components"].includes(String(q.queryKey[0])),
            });
        },
        onError: (e) => toast.error(detailOf(e, "Could not record the release.")),
    });

    return (
        <Dialog open={open} onOpenChange={close}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Customer released {core.core_number}</DialogTitle>
                    <DialogDescription>
                        They don't want it back. The unit becomes ours; the repairs they declined stay on
                        record. {core.must_destroy
                            ? "Its order requires units not returned to be destroyed, so it is destroyed next."
                            : "Harvest it next — good components go into stock — or scrap it whole."}
                    </DialogDescription>
                </DialogHeader>
                <div className="space-y-3">
                    <div className="space-y-1.5">
                        <Label htmlFor="release-contact">Who at the customer</Label>
                        <Input id="release-contact" value={contact} onChange={(e) => setContact(e.target.value)} />
                    </div>
                    <div className="space-y-1.5">
                        <Label htmlFor="release-reference">Their reference</Label>
                        <Input id="release-reference" value={reference} onChange={(e) => setReference(e.target.value)}
                               placeholder="e.g. email of 12/15, call ref" />
                    </div>
                </div>
                <DialogFooter>
                    <Button variant="outline" onClick={() => close(false)}>Cancel</Button>
                    <Button disabled={!contact.trim() || !reference.trim() || release.isPending}
                            onClick={() => release.mutate()}>
                        {release.isPending ? "Recording…" : "Record release"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

/** Reopen is for a scrap or return made by mistake, by holders of reopen_core. */
export function canReopenCore(status: string | undefined, has: (perm: string) => boolean): boolean {
    return has("reopen_core") && (status === "SCRAPPED" || status === "RETURNED");
}

/** Reopen a core scrapped or returned by mistake: back to the stage it was at before,
 *  with a reason (QA Manager — reopen_core). */
export function ReopenCoreDialog({ core, open, onOpenChange }: DialogProps & {
    core: { id: string | number; core_number?: string; status?: string };
}) {
    const [reason, setReason] = useState("");
    const qc = useQueryClient();
    const close = (o: boolean) => { onOpenChange(o); if (!o) setReason(""); };
    const reopen = useMutation({
        mutationFn: () =>
            api.api_Cores_reopen_create({ reason: reason.trim() }, {
                params: { id: String(core.id) },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            toast.success(`${core.core_number ?? "Core"} reopened`);
            close(false);
            // The core, and its History — the reopen's reason shows at once, no reload.
            qc.invalidateQueries({
                predicate: (q) => ["cores", "core", "record-edits", "logs"].includes(String(q.queryKey[0])),
            });
        },
        onError: (e) => toast.error(detailOf(e, "Could not reopen the core.")),
    });

    return (
        <Dialog open={open} onOpenChange={close}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Reopen {core.core_number}</DialogTitle>
                    <DialogDescription>
                        For a {core.status === "SCRAPPED" ? "scrap" : "return"} made by mistake. The core
                        goes back to the stage it was at before, and its part with it. A core that left on
                        a shipment is reopened by voiding the shipment instead.
                    </DialogDescription>
                </DialogHeader>
                <Textarea rows={3} value={reason} onChange={(e) => setReason(e.target.value)}
                          aria-label="Why it's being reopened"
                          placeholder="e.g. The mark was a casting flash, not a crack" />
                <DialogFooter>
                    <Button variant="outline" onClick={() => close(false)}>Cancel</Button>
                    <Button disabled={!reason.trim() || reopen.isPending} onClick={() => reopen.mutate()}>
                        {reopen.isPending ? "Reopening…" : "Reopen core"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}

/** Issuing is offered while a credit value is set and not yet recorded as issued. */
export function canIssueCredit(core: { core_credit_issued?: boolean; core_credit_value?: string | null }): boolean {
    return !core.core_credit_issued && !!core.core_credit_value;
}

/** Records that the core credit was issued. Informational: the credit itself is
 *  settled in the accounting system — UQMES only keeps that it happened. Asked first,
 *  so a click meant to look records nothing. */
export function IssueCreditDialog({ core, open, onOpenChange }: DialogProps & {
    core: { id: string | number; core_number?: string; core_credit_issued?: boolean; core_credit_value?: string | null };
}) {
    const qc = useQueryClient();
    const issue = useMutation({
        mutationFn: () =>
            api.api_Cores_issue_credit_create(undefined, {
                params: { id: String(core.id) },
                headers: { "X-CSRFToken": getCookie("csrftoken") },
            }),
        onSuccess: () => {
            onOpenChange(false);
            toast.success("Core credit recorded as issued");
            qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === "cores" || q.queryKey[0] === "core" });
        },
        onError: (e) => toast.error(detailOf(e, "Could not record the credit.")),
    });
    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Record core credit as issued{core.core_number ? ` for ${core.core_number}` : ""}?</DialogTitle>
                    <DialogDescription>
                        Credit of {core.core_credit_value}. This records that the credit was given to the
                        customer; the credit itself is settled in your accounting system.
                    </DialogDescription>
                </DialogHeader>
                <DialogFooter>
                    <Button variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
                    <Button disabled={issue.isPending} onClick={() => issue.mutate()}>
                        {issue.isPending ? "Recording…" : "Record as issued"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}
