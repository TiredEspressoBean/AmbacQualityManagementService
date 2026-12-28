import { useEffect, useState } from "react";
import { toast } from "sonner";
import { Download, Upload } from "lucide-react";
import {
    Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { api } from "@/lib/api/generated";
import { blobErrorMessage, downloadBlob } from "@/lib/download";
import { useImportExpectedReceipts } from "@/hooks/useReceivingMutations";
import type { Schema } from "@/lib/api/types";
import { CancelExpectedReceiptDialog } from "@/components/receiving/CancelExpectedReceiptDialog";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import { releaseSuffix } from "@/lib/poRelease";

type Result = Schema<"ExpectedReceiptImportResult">;

const OUTCOME_LABEL: Record<string, string> = {
    CREATED: "Added",
    UPDATED: "Updated",
    UNCHANGED: "No change",
    REOPENED: "Expected again",
    ERROR: "Error",
};

type Props = { open: boolean; onOpenChange: (open: boolean) => void };

/**
 * Upload open purchase-order lines typed up from the ERP. The ERP can't send them, so a
 * person copies them into the template. Matched on PO number + line: re-uploading
 * updates rather than duplicates, a line missing from the sheet is left alone, and a
 * line already received is never put back on order. Bad rows are listed; the rest land.
 */
export function ImportExpectedReceiptsDialog({ open, onOpenChange }: Props) {
    const [file, setFile] = useState<File | null>(null);
    const [result, setResult] = useState<Result | null>(null);
    // An "Expected again" row being cancelled (the ERP hadn't caught up), and those done.
    const [cancelRow, setCancelRow] = useState<{ lotId: string; label: string } | null>(null);
    const [cancelled, setCancelled] = useState<Set<string>>(new Set());
    const upload = useImportExpectedReceipts();

    const downloadTemplate = async () => {
        try {
            const resp = await api.axios.get("/api/MaterialLots/import-expected-template/",
                { responseType: "blob" });
            downloadBlob(resp.data, "expected_receipts_template.csv");
        } catch (e) {
            toast.error(await blobErrorMessage(e, "Couldn't download the template."));
        }
    };

    const submit = () => {
        if (!file) return;
        upload.mutate(file, {
            onSuccess: (r) => {
                setResult(r);
                // Every outcome that happened, as the chips say it — "0 added, 0 updated"
                // after a re-release hid the row expected again.
                const said = [
                    [r.created, "added"], [r.updated, "updated"], [r.reopened, "expected again"],
                    [r.unchanged, "no change"], [r.errors, "not imported"],
                ].filter(([n]) => Number(n) > 0).map(([n, what]) => `${n} ${what}`).join(", ");
                const text = `${said || "Nothing in the file"}.`;
                if (r.errors > 0) toast.warning(text);
                else toast.success(text);
            },
            onError: (err: unknown) => {
                const detail = apiErrorMessage(err);
                toast.error(detail ?? "Couldn't read that file.");
            },
        });
    };

    // Closing only closes; the form starts empty each time it opens. Reset on close, the
    // empty upload form showed through the close animation.
    const close = (o: boolean) => onOpenChange(o);
    useEffect(() => {
        if (open) { setFile(null); setResult(null); }
    }, [open]);

    const problems = (result?.rows ?? []).filter((r) => r.outcome === "ERROR" || r.outcome === "REOPENED");

    return (
        <>
        {cancelRow && (
            <CancelExpectedReceiptDialog
                key={cancelRow.lotId}
                lotId={cancelRow.lotId}
                label={cancelRow.label}
                open
                onOpenChange={(o) => { if (!o) setCancelRow(null); }}
                onCancelled={() => setCancelled((s) => new Set(s).add(cancelRow.lotId))}
            />
        )}
        <Dialog open={open} onOpenChange={close}>
            <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
                <DialogHeader>
                    <DialogTitle>Import expected deliveries</DialogTitle>
                    <DialogDescription>
                        Your ERP&rsquo;s open PO lines, typed into the template: each row
                        becomes an expected receipt, matched on the ERP&rsquo;s PO number and line.
                        Uploading again updates quantities and dates. The sheet is the ERP&rsquo;s word:
                        a line it shows open is expected — even one received before, which is
                        flagged — and nothing is closed by being left off it.
                    </DialogDescription>
                </DialogHeader>

                {!result ? (
                    <div className="space-y-3">
                        <Button variant="outline" size="sm" onClick={downloadTemplate}>
                            <Download className="mr-1.5 h-4 w-4" /> Template (.csv)
                        </Button>
                        <p className="text-xs text-muted-foreground">
                            Columns: PO Number, PO Line, Item (part number or name), Quantity (still to
                            come), Promised Date, and optionally Release, Supplier and Unit. A line
                            delivered on a schedule has a row per delivery, each with its Release
                            (blank is the first); the same PO, line and release twice is refused.
                        </p>
                        <Input type="file" accept=".csv,.xlsx"
                            onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
                    </div>
                ) : (
                    <div className="space-y-3 text-sm">
                        <div className="flex flex-wrap gap-2">
                            <Badge>{result.created} added</Badge>
                            <Badge variant="secondary">{result.updated} updated</Badge>
                            <Badge variant="outline">{result.unchanged} no change</Badge>
                            {result.reopened > 0 && <Badge variant="outline">{result.reopened} expected again</Badge>}
                            {result.errors > 0 && <Badge variant="destructive">{result.errors} not imported</Badge>}
                        </div>
                        {problems.length > 0 && (
                            <div className="overflow-x-auto rounded-md border">
                                <table className="w-full text-sm">
                                    <thead>
                                        <tr className="border-b bg-muted/40 text-left text-muted-foreground">
                                            <th className="p-2 font-medium">Row</th>
                                            <th className="p-2 font-medium">PO / line</th>
                                            <th className="p-2 font-medium">Result</th>
                                            <th className="p-2 font-medium">Why</th>
                                            <th className="p-2" />
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {problems.map((r) => (
                                            <tr key={r.row} className="border-b last:border-0">
                                                <td className="p-2 tabular-nums">{r.row}</td>
                                                <td className="p-2 font-mono">{r.erp_po_number || "—"} / {r.erp_po_line || "—"}{releaseSuffix(r.erp_po_release)}</td>
                                                <td className="p-2">{OUTCOME_LABEL[r.outcome] ?? r.outcome}</td>
                                                <td className="p-2 text-muted-foreground">{r.detail}</td>
                                                <td className="p-2 text-right">
                                                    {r.outcome === "REOPENED" && r.lot_id && (
                                                        cancelled.has(r.lot_id)
                                                            ? <span className="text-xs text-muted-foreground">Cancelled</span>
                                                            : <Button size="sm" variant="ghost" onClick={() => setCancelRow({
                                                                lotId: r.lot_id as string,
                                                                label: `PO ${r.erp_po_number} / ${r.erp_po_line}${releaseSuffix(r.erp_po_release)}`,
                                                            })}>Cancel</Button>
                                                    )}
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        )}
                    </div>
                )}

                <DialogFooter>
                    {!result ? (
                        <>
                            <Button variant="outline" onClick={() => close(false)} disabled={upload.isPending}>Cancel</Button>
                            <Button onClick={submit} disabled={!file || upload.isPending}>
                                <Upload className="mr-1.5 h-4 w-4" />
                                {upload.isPending ? "Importing…" : "Import"}
                            </Button>
                        </>
                    ) : (
                        <Button onClick={() => close(false)}>Done</Button>
                    )}
                </DialogFooter>
            </DialogContent>
        </Dialog>
        </>
    );
}
