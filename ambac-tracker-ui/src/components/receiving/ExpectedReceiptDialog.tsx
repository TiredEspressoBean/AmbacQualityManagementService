import { todayLocal } from "@/lib/date-only";
import { useState } from "react";
import { toast } from "sonner";
import {
    Dialog,
    DialogContent,
    DialogHeader,
    DialogTitle,
    DialogDescription,
    DialogFooter,
} from "@/components/ui/dialog";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { StockItemCombobox, stockItemFields, useStockItems } from "@/components/receiving/StockItemCombobox";
import { useRetrieveCompanies } from "@/hooks/useRetrieveCompanies";
import { useRecordExpectedReceipt } from "@/hooks/useReceivingMutations";
import { apiErrorMessage } from "@/lib/api/describeApiError";

type Props = {
    open: boolean;
    onOpenChange: (open: boolean) => void;
};

/**
 * Record stock that has been ordered but hasn't arrived.
 *
 * This is a planning signal, not a purchase order — purchasing lives in the ERP and
 * the PO number here is a reference back to it. Recording the expectation is what stops
 * the sourcing report asking for a second order of something already on a truck.
 *
 * The promised date is required rather than optional: material planning places incoming
 * stock in the month it lands, so an undated receipt would count as cover without ever
 * arriving anywhere on the plan.
 *
 * Supplier and promised date together are also what on-time-delivery scoring measures —
 * OTD is `received_date <= promised_date` across a supplier's dated lots, so an
 * expectation recorded here becomes a real OTD data point the moment it's booked in.
 * Leaving the supplier blank silently opts that delivery out of the scorecard.
 */
export function ExpectedReceiptDialog({ open, onOpenChange }: Props) {
    const [material, setMaterial] = useState("");
    const [quantity, setQuantity] = useState("");
    const [promisedDate, setPromisedDate] = useState("");
    const [supplier, setSupplier] = useState("");
    const [poNumber, setPoNumber] = useState("");
    const [poLine, setPoLine] = useState("");
    const [poRelease, setPoRelease] = useState("");

    const stockItems = useStockItems();
    const companies = useRetrieveCompanies({ ordering: "name", limit: 1000, is_supplier: true });
    const record = useRecordExpectedReceipt();

    /** Picking a material pre-selects its preferred supplier — the common case is buying
     *  from the usual source, and a second-source order just overrides it. */
    const chooseMaterial = (value: string | null) => {
        setMaterial(value ?? "");
        const preferred = value ? stockItems.supplierOf.get(value) : null;
        if (preferred) setSupplier(preferred);
    };

    const reset = () => {
        setMaterial("");
        setQuantity("");
        setPromisedDate("");
        setSupplier("");
        setPoNumber("");
        setPoLine("");
        setPoRelease("");
    };

    const qtyValid = quantity !== "" && Number(quantity) > 0;
    const canSubmit = material !== "" && qtyValid && promisedDate !== "" && !record.isPending;

    const submit = () => {
        if (!canSubmit) return;
        record.mutate(
            {
                ...stockItemFields(material),
                quantity,
                promised_date: promisedDate,
                supplier: supplier || null,
                erp_po_number: poNumber.trim(),
                erp_po_line: poLine.trim(),
                erp_po_release: poRelease.trim(),
            },
            {
                onSuccess: () => {
                    toast.success("Expected receipt recorded — planning now counts it as incoming.");
                    reset();
                    onOpenChange(false);
                },
                onError: (err: unknown) => {
                    const detail =
                        apiErrorMessage(err);
                    toast.error(detail ?? "Could not record the expected receipt");
                },
            },
        );
    };

    return (
        <Dialog
            open={open}
            onOpenChange={(o) => {
                if (!o) reset();
                onOpenChange(o);
            }}
        >
            <DialogContent>
                <DialogHeader>
                    <DialogTitle>Add an expected delivery</DialogTitle>
                    <DialogDescription>
                        Record a material or part that&rsquo;s on order but hasn&rsquo;t arrived, so planning
                        counts it as incoming supply. It stays out of stock and can&rsquo;t be
                        picked until it&rsquo;s booked in at receiving.
                    </DialogDescription>
                </DialogHeader>

                <div className="space-y-4 py-2">
                    <div className="space-y-1.5">
                        <Label htmlFor="er-material">Material or part</Label>
                        <StockItemCombobox id="er-material" items={stockItems}
                            value={material || null} onChange={chooseMaterial} />
                    </div>

                    <div className="grid grid-cols-2 gap-3">
                        <div className="space-y-1.5">
                            <Label htmlFor="er-qty">Quantity</Label>
                            <Input
                                id="er-qty"
                                type="number"
                                min="0"
                                step="any"
                                value={quantity}
                                onChange={(e) => setQuantity(e.target.value)}
                            />
                        </div>
                        <div className="space-y-1.5">
                            <Label htmlFor="er-date">Promised delivery</Label>
                            <Input
                                id="er-date"
                                type="date"
                                value={promisedDate}
                                onChange={(e) => setPromisedDate(e.target.value)}
                            />
                            {/* Back-recording a known-late delivery is legitimate, so warn,
                                don't refuse — a mistyped month counts as late from day one. */}
                            {promisedDate && promisedDate < todayLocal() && (
                                <p className="text-xs text-warning">
                                    That date has passed — the delivery counts as late from the start.
                                </p>
                            )}
                        </div>
                    </div>

                    <div className="space-y-1.5">
                        <Label htmlFor="er-supplier">Supplier</Label>
                        <Select value={supplier} onValueChange={setSupplier}>
                            <SelectTrigger id="er-supplier">
                                <SelectValue
                                    placeholder={
                                        companies.isLoading ? "Loading…" : "Select a supplier"
                                    }
                                />
                            </SelectTrigger>
                            <SelectContent>
                                {(companies.data?.results ?? []).map((c) => (
                                    <SelectItem key={String(c.id)} value={String(c.id)}>
                                        {c.name}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                        <p className="text-xs text-muted-foreground">
                            {supplier
                                ? "On-time delivery is scored against the promised date above when this lands."
                                : "Without a supplier this delivery won’t count toward anyone’s on-time-delivery score."}
                        </p>
                    </div>

                    <div className="space-y-1.5">
                        <Label htmlFor="er-po">
                            PO reference <span className="text-muted-foreground">(optional)</span>
                        </Label>
                        <div className="grid grid-cols-[1fr_5rem_5rem] gap-2">
                            <Input
                                id="er-po"
                                placeholder="e.g. PO-4471"
                                value={poNumber}
                                onChange={(e) => setPoNumber(e.target.value)}
                            />
                            <Input
                                aria-label="PO line"
                                placeholder="Line"
                                value={poLine}
                                onChange={(e) => setPoLine(e.target.value)}
                            />
                            <Input
                                aria-label="Release"
                                placeholder="Release"
                                value={poRelease}
                                onChange={(e) => setPoRelease(e.target.value)}
                            />
                        </div>
                        <p className="text-xs text-muted-foreground">
                            Points back at the order in your ERP, and names the expected lot until
                            it&rsquo;s received and given its own lot number. Release: which scheduled
                            delivery on the line this is — blank for the first.
                        </p>
                    </div>
                </div>

                <DialogFooter>
                    <Button
                        variant="outline"
                        onClick={() => onOpenChange(false)}
                        disabled={record.isPending}
                    >
                        Cancel
                    </Button>
                    <Button onClick={submit} disabled={!canSubmit}>
                        {record.isPending ? "Recording…" : "Record expected receipt"}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    );
}
