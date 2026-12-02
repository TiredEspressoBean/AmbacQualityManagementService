import { useState } from "react";
import { Link, useNavigate } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { Undo2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { listNcrsOptions } from "@/hooks/ncrs";
import { useListCustomerReturns, useReceiveReturn } from "@/hooks/customerReturns";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { useRetrieveProcesses } from "@/hooks/useRetrieveProcesses";
import { apiErrorMessage } from "@/lib/api/describeApiError";

/**
 * A unit's customer returns, on its part page (user rulings 2026-11-30):
 * - a shipped unit offers "Receive return…" — a new row for the same unit on its own
 *   work order, held under an NCR; this shipped row is left exactly as it went;
 * - the shipped row says it came back, and that its work and life tracking moved to the
 *   returned row (so an empty life card isn't read as "never tracked");
 * - the returned row says what it was returned from.
 */
export function PartReturnSection({ partId, partStatus, partTypeId }: {
    partId: string; partStatus?: string | null; partTypeId?: string | null;
}) {
    const perms = usePermissionSet();
    const canView = perms.has("view_customerreturn");
    const { data: came } = useListCustomerReturns({ original_part: partId }, canView);
    const { data: is } = useListCustomerReturns({ returned_part: partId }, canView);
    const [open, setOpen] = useState(false);
    const returnsOfThis = came?.results ?? [];
    const asReturned = is?.results?.[0];
    // At the customer: shipped, or a return already sent back unrepaired coming back again.
    const atCustomer = partStatus === "SHIPPED" || partStatus === "RMA_CLOSED";
    const canReceive = perms.has("add_customerreturn") && atCustomer && returnsOfThis.length === 0;

    // Kept mounted while open: receiving flips canReceive (the part now has a return), and
    // a dialog inside that gate unmounted before its navigate ran (walk 2026-11-30).
    if (!canView || (!canReceive && !open && returnsOfThis.length === 0 && !asReturned)) return null;
    return (
        <div className="space-y-2">
            {returnsOfThis.map((r) => (
                <p key={String(r.id)} className="rounded-md border bg-muted/30 p-3 text-sm">
                    Returned by the customer on{" "}
                    <Link to="/quality/returns/$returnId" params={{ returnId: String(r.id) }}
                          className="font-mono text-primary underline-offset-2 hover:underline">
                        {r.return_number}
                    </Link>
                    . This row stays as it shipped; the work, and its life tracking, moved to the{" "}
                    <Link to="/details/$model/$id" params={{ model: "Parts", id: String(r.returned_part) }}
                          className="text-primary underline-offset-2 hover:underline">
                        returned unit
                    </Link>.
                </p>
            ))}
            {asReturned && (
                <p className="rounded-md border bg-muted/30 p-3 text-sm">
                    A customer return —{" "}
                    <Link to="/quality/returns/$returnId" params={{ returnId: String(asReturned.id) }}
                          className="font-mono text-primary underline-offset-2 hover:underline">
                        {asReturned.return_number}
                    </Link>
                    , returned from{" "}
                    <Link to="/details/$model/$id" params={{ model: "Parts", id: String(asReturned.original_part) }}
                          className="text-primary underline-offset-2 hover:underline">
                        the unit as it shipped
                    </Link>
                    {asReturned.original_shipment_number ? ` (${asReturned.original_shipment_number})` : ""}.
                </p>
            )}
            {canReceive && (
                <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setOpen(true)}>
                    <Undo2 className="mr-1 h-4 w-4" /> Receive return…
                </Button>
            )}
            {open && <ReceiveReturnDialog partId={partId} partTypeId={partTypeId ?? null}
                                          open={open} onOpenChange={setOpen} />}
        </div>
    );
}

/** "Receive return…" for one shipped unit, where it's listed outside its part page (the
 *  shipment's unit rows). The caller decides it's eligible: shipped, not yet returned. */
export function ReceiveReturnButton({ partId, partTypeId }: { partId: string; partTypeId: string | null }) {
    const [open, setOpen] = useState(false);
    return (
        <>
            <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setOpen(true)}>
                <Undo2 className="mr-1 h-4 w-4" /> Receive return…
            </Button>
            {open && <ReceiveReturnDialog partId={partId} partTypeId={partTypeId}
                                          open={open} onOpenChange={setOpen} />}
        </>
    );
}

const NEW_NCR = "__new__";

function ReceiveReturnDialog({ partId, partTypeId, open, onOpenChange }: {
    partId: string; partTypeId: string | null; open: boolean; onOpenChange: (o: boolean) => void;
}) {
    const navigate = useNavigate();
    const [complaint, setComplaint] = useState("");
    const [reference, setReference] = useState("");
    const [processId, setProcessId] = useState("");
    const [ncrId, setNcrId] = useState(NEW_NCR);
    const [error, setError] = useState<string | null>(null);
    const { data: processes } = useRetrieveProcesses(
        partTypeId ? { part_type: partTypeId, for_new_work: true, limit: 100 } : undefined);
    const { data: ncrs } = useQuery(listNcrsOptions({ state: "OPEN", limit: 100 }));
    const receive = useReceiveReturn();
    // Open NCRs newest first (the list's own order), the ones that already list this unit
    // — a finding after it shipped — at the top, each with what it's about.
    const pickable = (ncrs?.results ?? [])
        .map((n) => ({ ncr: n, holdsIt: n.members.some((m) => String(m.part_id) === partId) }))
        .sort((a, b) => Number(b.holdsIt) - Number(a.holdsIt));

    const submit = () => {
        setError(null);
        receive.mutate({
            part: partId, process: processId, complaint: complaint.trim(),
            customer_reference: reference.trim(),
            ncr: ncrId === NEW_NCR ? null : ncrId,
        }, {
            onSuccess: (r) => {
                onOpenChange(false);
                void navigate({ to: "/quality/returns/$returnId", params: { returnId: String(r.id) } });
            },
            onError: (err) => setError(apiErrorMessage(err) ?? "Couldn't receive the return"),
        });
    };

    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Receive a customer return</DialogTitle>
                    <DialogDescription>
                        The unit comes back as new work: a new row for it on its own work order, held
                        under an NCR. The shipment it went out on stays as it was.
                    </DialogDescription>
                </DialogHeader>
                <div className="space-y-3">
                    <div className="space-y-1">
                        <Label htmlFor="rma-complaint">What does the customer say is wrong? *</Label>
                        <Textarea id="rma-complaint" rows={3} value={complaint}
                                  onChange={(e) => setComplaint(e.target.value)} />
                    </div>
                    <div className="space-y-1">
                        <Label htmlFor="rma-reference">Customer's RMA or complaint number</Label>
                        <Input id="rma-reference" value={reference} onChange={(e) => setReference(e.target.value)} />
                    </div>
                    <div className="space-y-1">
                        <Label>Process for its work order *</Label>
                        <Select value={processId} onValueChange={(v) => { if (v) setProcessId(v); }}>
                            <SelectTrigger><SelectValue placeholder="Choose an approved process" /></SelectTrigger>
                            <SelectContent>
                                {(processes?.results ?? []).map((p) => (
                                    <SelectItem key={String(p.id)} value={String(p.id)}>{p.name}</SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    </div>
                    <div className="space-y-1">
                        <Label>NCR</Label>
                        <Select value={ncrId} onValueChange={(v) => { if (v) setNcrId(v); }}>
                            <SelectTrigger><SelectValue /></SelectTrigger>
                            <SelectContent>
                                <SelectItem value={NEW_NCR}>Raise a new NCR</SelectItem>
                                {pickable.map(({ ncr: n, holdsIt }) => (
                                    <SelectItem key={String(n.id)} value={String(n.id)}>
                                        <span className="block max-w-[28rem] truncate">
                                            Put it on {n.ncr_number}{holdsIt ? " (already lists this unit)" : ""}
                                            {n.description ? ` — ${n.description}` : ""}
                                        </span>
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    </div>
                    {error && <p className="text-sm text-destructive">{error}</p>}
                </div>
                <DialogFooter>
                    <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
                    <Button disabled={!complaint.trim() || !processId || receive.isPending} onClick={submit}>
                        Receive return
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}
