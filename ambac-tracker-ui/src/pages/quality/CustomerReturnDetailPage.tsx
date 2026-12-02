import { useState } from "react";
import { Link, useParams } from "@tanstack/react-router";
import { ArrowLeft, FileText, Undo2 } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { StatusBadge } from "@/components/ui/status-badge";
import { Textarea } from "@/components/ui/textarea";
import { OUTCOME_TONE, useCustomerReturn, useReturnUnrepaired } from "@/hooks/customerReturns";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { useReportEmail } from "@/hooks/useReportEmail";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import { formatDateTime } from "@/lib/date-only";

/** One customer return: the unit as it shipped and as it came back, its work order and
 *  NCR, and how it ended. "Return unrepaired…" ships it back on QA's decision. */
export function CustomerReturnDetailPage() {
    const { returnId } = useParams({ strict: false }) as { returnId: string };
    const { data: r, isLoading } = useCustomerReturn(returnId);
    const canChange = usePermissionSet().has("change_customerreturn");
    const [returnOpen, setReturnOpen] = useState(false);

    if (isLoading || !r) return <div className="p-6 text-sm text-muted-foreground">Loading…</div>;

    const row = (label: string, value: React.ReactNode) => (
        <div className="grid grid-cols-3 gap-2 py-1 text-sm">
            <span className="text-muted-foreground">{label}</span>
            <span className="col-span-2">{value}</span>
        </div>
    );
    // Underlined at rest: hover-only underlines didn't read as links (walk 2026-12-02).
    const linkClass = "text-primary underline underline-offset-4 decoration-primary/40 hover:decoration-primary";
    const partLink = (id: string | number, label: string) => (
        <Link to="/details/$model/$id" params={{ model: "Parts", id: String(id) }}
              className={linkClass}>{label}</Link>
    );

    return (
        <div className="container mx-auto max-w-4xl space-y-4 p-6">
            <Link to="/quality/returns"
                  className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground">
                <ArrowLeft className="h-4 w-4" /> Customer returns
            </Link>
            <Card>
                <CardHeader className="flex flex-row items-start justify-between gap-4 space-y-0">
                    <div className="space-y-1.5">
                        <CardTitle className="flex items-center gap-3">
                            <span className="font-mono">{r.return_number}</span>
                            {r.outcome
                                ? <Badge className={OUTCOME_TONE[r.outcome] ?? ""}>{r.outcome_label}</Badge>
                                : <Badge variant="outline">Open</Badge>}
                        </CardTitle>
                        <CardDescription>
                            {r.customer_name}{r.customer_reference ? ` · their reference ${r.customer_reference}` : ""}
                        </CardDescription>
                    </div>
                    {canChange && r.can_return_unrepaired && (
                        <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setReturnOpen(true)}>
                            <Undo2 className="mr-1 h-4 w-4" /> Return unrepaired…
                        </Button>
                    )}
                </CardHeader>
                <CardContent className="space-y-1">
                    {row("What the customer says", <span className="whitespace-pre-wrap">{r.complaint}</span>)}
                    {row("Unit as it shipped", <>
                        {partLink(r.original_part, r.original_erp_id)}
                        {r.original_shipment_number ? ` on ${r.original_shipment_number}` : ""}
                        <span className="block text-xs text-muted-foreground">Left as it went — every delivery figure stands.</span>
                    </>)}
                    {row("Unit as it came back", <>
                        {partLink(r.returned_part, r.original_erp_id)}{" "}
                        <StatusBadge status={r.returned_part_status} />
                    </>)}
                    {row("Work order", (
                        <Link to="/workorder/$workOrderId/control" params={{ workOrderId: String(r.work_order) }}
                              className={`font-mono ${linkClass}`}>
                            {r.work_order_erp_id}
                        </Link>
                    ))}
                    {row("NCR", (
                        <Link to="/quality/ncrs/$ncrId" params={{ ncrId: String(r.ncr) }}
                              className={`font-mono ${linkClass}`}>
                            {r.ncr_number}
                        </Link>
                    ))}
                    {row("Received", `${formatDateTime(r.received_at)}${r.received_by_name ? ` by ${r.received_by_name}` : ""}`)}
                    {!r.outcome && (r.can_return_unrepaired ? row("QA decided", (
                        <span>Return to customer unrepaired, on {r.ncr_number}. Send it back with "Return unrepaired…".</span>
                    )) : row("What happens next", (
                        <span className="text-muted-foreground">
                            QA decides it on the NCR: rework (then it ships again), scrap, use as is, or return to the
                            customer unrepaired — which brings "Return unrepaired…" here.
                        </span>
                    )))}
                </CardContent>
            </Card>
            {returnOpen && <ReturnUnrepairedDialog id={String(r.id)} rmaNumber={r.return_number}
                                                   open={returnOpen} onOpenChange={setReturnOpen} />}
        </div>
    );
}

function ReturnUnrepairedDialog({ id, rmaNumber, open, onOpenChange }: {
    id: string; rmaNumber: string; open: boolean; onOpenChange: (o: boolean) => void;
}) {
    const [carrier, setCarrier] = useState("");
    const [tracking, setTracking] = useState("");
    const [reference, setReference] = useState("");
    const [notes, setNotes] = useState("");
    const [error, setError] = useState<string | null>(null);
    const send = useReturnUnrepaired();
    const { downloadReport } = useReportEmail();

    const submit = () => {
        setError(null);
        send.mutate({ id, carrier, tracking_number: tracking, reference, notes }, {
            onSuccess: (shipment) => {
                onOpenChange(false);
                toast.success(`Returned unrepaired on ${(shipment as { shipment_number?: string }).shipment_number ?? "a shipment"}`);
                const shipmentId = (shipment as { id?: string | number }).id;
                if (shipmentId != null) void downloadReport("returned_as_received", { shipment_id: shipmentId });
            },
            onError: (err) => setError(apiErrorMessage(err) ?? "Couldn't send it back"),
        });
    };

    return (
        <Dialog open={open} onOpenChange={onOpenChange}>
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Return {rmaNumber} unrepaired</DialogTitle>
                    <DialogDescription>
                        It goes back as it came, on QA's decision: no CoC, a "returned as received" note instead,
                        and the return ends.
                    </DialogDescription>
                </DialogHeader>
                <div className="grid grid-cols-2 gap-3">
                    <div className="space-y-1">
                        <Label htmlFor="ru-carrier">Carrier</Label>
                        <Input id="ru-carrier" value={carrier} onChange={(e) => setCarrier(e.target.value)} />
                    </div>
                    <div className="space-y-1">
                        <Label htmlFor="ru-tracking">Tracking number</Label>
                        <Input id="ru-tracking" value={tracking} onChange={(e) => setTracking(e.target.value)} />
                    </div>
                    <div className="col-span-2 space-y-1">
                        <Label htmlFor="ru-reference">Packing-slip / ERP reference</Label>
                        <Input id="ru-reference" value={reference} onChange={(e) => setReference(e.target.value)} />
                    </div>
                    <div className="col-span-2 space-y-1">
                        <Label htmlFor="ru-notes">Notes</Label>
                        <Textarea id="ru-notes" rows={2} value={notes} onChange={(e) => setNotes(e.target.value)} />
                    </div>
                </div>
                {error && <p className="text-sm text-destructive">{error}</p>}
                <DialogFooter>
                    <Button variant="ghost" onClick={() => onOpenChange(false)}>Cancel</Button>
                    <Button disabled={send.isPending} onClick={submit}>
                        <FileText className="mr-1 h-4 w-4" /> Return unrepaired
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}
