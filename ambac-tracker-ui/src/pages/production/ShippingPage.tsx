import { useState } from "react";
import { formatDate } from "@/lib/date-only";
import { Link } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { FileCheck2, PackageCheck, ScanLine, Truck } from "lucide-react";
import { api } from "@/lib/api/generated";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import { resolveScan } from "@/lib/scan";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { DataExportMenu } from "@/components/data-export-menu";
import { ShipDialog, type LotPick } from "@/components/shipping/ShipDialog";
import {
    deliveryPerformanceOptions, readyToShipOptions, shipmentsOptions,
    type ReadyOrder,
} from "@/hooks/useShipping";

type Tab = "ready" | "shipped";

/**
 * The outbound dock. Parts waiting at their route's Ship step (or finished to stock)
 * are listed by order, and a customer's own material still here is listed under them;
 * pick what's going, record the carrier and the ERP's paperwork number, and it leaves
 * on one shipment. Our own material — surplus bar stock, a kit — ships from "Ship stock".
 * A reman unit is listed once it is finished: a customer's own unit, rebuilt or declined,
 * goes back to them; exchange stock on an order goes out like any stock.
 * A customer who wants a CoC with every shipment gets it printed with the packing list.
 */
export function ShippingPage() {
    const [tab, setTab] = useState<Tab>("ready");
    const [search, setSearch] = useState("");
    const [stockOpen, setStockOpen] = useState(false);
    const ready = useQuery(readyToShipOptions());
    const shipped = useQuery({ ...shipmentsOptions(search), enabled: tab === "shipped" });
    const perf = useQuery(deliveryPerformanceOptions(90));
    const readyCount = (ready.data ?? []).reduce((n, g) => n + g.parts.length + g.lots.length, 0);

    return (
        <div className="mx-auto max-w-6xl space-y-4 p-6">
            <div className="flex flex-wrap items-end justify-between gap-3">
                <div>
                    <h1 className="text-2xl font-semibold tracking-tight">Shipping</h1>
                    <p className="text-sm text-muted-foreground">
                        What can go to customers now, and what has gone. Invoicing stays in your ERP.
                    </p>
                </div>
                <div className="flex items-center gap-2">
                    <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setStockOpen(true)}>
                        <Truck className="mr-1 h-4 w-4" /> Ship stock…
                    </Button>
                    <div className="rounded-md border px-3 py-2 text-sm">
                        <span className="text-muted-foreground">On time, last 90 days: </span>
                        <span className="font-semibold tabular-nums">
                            {perf.data?.on_time_pct != null ? `${perf.data.on_time_pct}%` : "—"}
                        </span>
                        {perf.data && perf.data.deliveries > 0 && (
                            <span className="text-muted-foreground"> ({perf.data.on_time} of {perf.data.deliveries})</span>
                        )}
                        {/* Shipments with no due date at all can't be judged, so they're out of
                            the percentage. Saying so is the point: the figure used to cover a
                            subset silently, which reads as covering everything. */}
                        {perf.data && perf.data.unmeasured > 0 && (
                            <span
                                className="text-warning"
                                title="Shipped work orders with no order-line due date and no expected completion. They can't be scored on time, so they're excluded from the percentage."
                            > · {perf.data.unmeasured} not measurable</span>
                        )}
                    </div>
                </div>
            </div>

            <div className="flex gap-1 border-b">
                {([["ready", `Ready to ship${readyCount ? ` (${readyCount})` : ""}`], ["shipped", "Shipped"]] as const).map(([id, label]) => (
                    <Button key={id} size="sm" variant={tab === id ? "default" : "ghost"}
                        className="rounded-b-none" onClick={() => setTab(id)}>
                        {label}
                    </Button>
                ))}
            </div>

            {tab === "ready" ? (
                ready.isLoading ? <div className="h-32 animate-pulse rounded bg-muted" />
                    : (ready.data ?? []).length === 0 ? (
                        <p className="flex items-center gap-2 py-8 text-sm text-muted-foreground">
                            <PackageCheck className="h-4 w-4" /> Nothing is waiting to ship. Parts appear here
                            when they reach their route&rsquo;s Ship step, or are finished to stock, and a
                            reman unit when it is ready to go back; a customer&rsquo;s own material
                            appears under them.
                        </p>
                    ) : (
                        <div className="space-y-3">
                            {ready.data!.map((g) => <ReadyOrderCard key={g.order_id ?? `owner-${g.customer_id}`} group={g} allGroups={ready.data!} />)}
                        </div>
                    )
            ) : (
                <div className="space-y-2">
                    <div className="flex flex-wrap items-center gap-2">
                        <Input placeholder="Search shipment, customer, serial, tracking…" value={search}
                            onChange={(e) => setSearch(e.target.value)} className="max-w-sm" />
                        <DataExportMenu modelName="CustomerShipments" filename="shipments" size="sm" variant="outline"
                            className="ml-auto" {...(search ? { queryParams: { search } } : {})} />
                    </div>
                    <div className="overflow-x-auto rounded-lg border">
                        <table className="w-full text-sm">
                            <thead>
                                <tr className="border-b text-left text-muted-foreground">
                                    <th className="px-3 py-2 font-medium">Shipment</th>
                                    <th className="px-3 py-2 font-medium">Customer</th>
                                    <th className="px-3 py-2 font-medium">Shipped</th>
                                    <th className="px-3 py-2 text-right font-medium">Units · lots</th>
                                    <th className="px-3 py-2 font-medium">Carrier · tracking</th>
                                    <th className="px-3 py-2 font-medium">Reference</th>
                                </tr>
                            </thead>
                            <tbody>
                                {(shipped.data?.results ?? []).map((s) => (
                                    <tr key={s.id} className="border-b last:border-0">
                                        <td className="px-3 py-2">
                                            <Link to="/production/shipments/$shipmentId" params={{ shipmentId: s.id }}
                                                className="font-mono hover:underline">{s.shipment_number}</Link>
                                            {s.is_voided && <Badge variant="destructive" className="ml-2">Voided</Badge>}
                                        </td>
                                        <td className="px-3 py-2">{s.customer_name}</td>
                                        <td className="px-3 py-2 tabular-nums">{formatDate(s.shipped_at)}</td>
                                        <td className="px-3 py-2 text-right tabular-nums">
                                            {s.parts.length}{s.lots.length > 0 ? ` · ${s.lots.length} lot${s.lots.length === 1 ? "" : "s"}` : ""}
                                        </td>
                                        <td className="px-3 py-2">{[s.carrier, s.tracking_number].filter(Boolean).join(" · ") || "—"}</td>
                                        <td className="px-3 py-2 font-mono text-xs">{s.reference || "—"}</td>
                                    </tr>
                                ))}
                                {!shipped.isLoading && (shipped.data?.results ?? []).length === 0 && (
                                    <tr><td colSpan={6} className="px-3 py-8 text-center text-muted-foreground">No shipments yet.</td></tr>
                                )}
                            </tbody>
                        </table>
                    </div>
                </div>
            )}

            {stockOpen && <ShipDialog group={null} partIds={[]} initialLots={[]} open onOpenChange={setStockOpen} onShipped={() => {}} />}
        </div>
    );
}

/** Pick by scanning: a unit's serial (its label's Code 128) or the label's QR ticks
 *  that unit on this order, a customer lot's label ticks the lot. A scanner is a
 *  keyboard — Enter submits and focus stays here for the next one. What's refused
 *  says why: on another order, or not at its Ship step. */
function ScanToPick({ group, allGroups, onUnit, onLot, picked, pickedLots }: {
    group: ReadyOrder; allGroups: ReadyOrder[];
    onUnit: (id: string) => void; onLot: (id: string) => void;
    picked: Set<string>; pickedLots: Set<string>;
}) {
    const [code, setCode] = useState("");
    const [busy, setBusy] = useState(false);
    const scan = async () => {
        const typed = code.trim();
        if (!typed || busy) return;
        setBusy(true);
        try {
            let hit: Awaited<ReturnType<typeof resolveScan>>;
            try {
                hit = await resolveScan(typed);
            } catch (e) {
                toast.error(apiErrorMessage(e) ?? "Couldn't look that up — try again.");
                return;
            }
            if (hit?.kind === "LOT") {
                const lot = group.lots.find((l) => l.id === hit.id);
                if (!lot) { toast.error(`Lot ${hit.label} isn't listed on this order.`); return; }
                if (pickedLots.has(lot.id)) { toast.info(`Lot ${lot.lot_number} is already ticked.`); }
                else { onLot(lot.id); toast.success(`Lot ${lot.lot_number} ticked.`); }
                setCode("");
                return;
            }
            if (hit?.kind !== "PART") {
                toast.error(hit ? `“${typed}” is ${hit.kind === "WORK_ORDER" ? "a work order" : "not a unit"} — scan the unit's label.`
                    : `No unit matches “${typed}”.`);
                return;
            }
            const unit = group.parts.find((p) => p.id === hit.id);
            if (unit) {
                if (picked.has(unit.id)) toast.info(`${unit.erp_id} is already ticked.`);
                else { onUnit(unit.id); toast.success(`${unit.erp_id} ticked.`); }
                setCode("");
                return;
            }
            const elsewhere = allGroups.find((g) => g !== group && g.parts.some((p) => p.id === hit.id));
            if (elsewhere) {
                toast.error(`${hit.label} is on ${elsewhere.order_number ? `order ${elsewhere.order_number}` : "another order"}`
                    + `${elsewhere.customer_name ? ` (${elsewhere.customer_name})` : ""}, not this one.`);
                return;
            }
            // Not ready to ship anywhere: say why — already gone, or where it is.
            try {
                const part = await api.api_Parts_retrieve({ params: { id: hit.id } });
                if (part.part_status === "SHIPPED") {
                    // Which shipment: the Shipped list's search matches a serial.
                    const found = await api.api_CustomerShipments_list({ queries: { search: part.ERP_id, limit: 1 } })
                        .catch(() => null);
                    const number = found?.results?.[0]?.shipment_number;
                    toast.error(`${part.ERP_id} has already shipped${number ? ` (${number})` : ""}.`);
                    return;
                }
                const at = part.step_name ? ` — it's at ${part.step_name}` : "";
                toast.error(`${part.ERP_id} isn't ready to ship: it isn't at its Ship step${at}`
                    + ` (${String(part.part_status ?? "").toLowerCase().replace(/_/g, " ")}).`);
            } catch {
                toast.error(`${hit.label} isn't ready to ship.`);
            }
        } finally {
            // Clear after EVERY scan, ticked or refused: a scanner types the next code
            // straight in, and a refusal left in the box was glued onto it — every scan
            // after the first refusal failed. The message names what was scanned.
            setCode("");
            setBusy(false);
        }
    };
    return (
        <div className="flex gap-2">
            {/* Never disabled while looking up: a disabled input drops focus, and the
                next scan would type into nothing. */}
            <Input placeholder="Scan a unit or lot label to tick it" value={code}
                onChange={(e) => setCode(e.target.value)} aria-label="Scan to pick"
                onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); void scan(); } }}
                className="max-w-sm font-mono" />
            <Button type="button" variant="outline" size="sm" onClick={() => void scan()} disabled={busy || !code.trim()}>
                <ScanLine className="mr-1 h-4 w-4" /> Tick
            </Button>
        </div>
    );
}

function ReadyOrderCard({ group, allGroups }: { group: ReadyOrder; allGroups: ReadyOrder[] }) {
    const [picked, setPicked] = useState<Set<string>>(new Set());
    const [pickedLots, setPickedLots] = useState<Set<string>>(new Set());
    const [open, setOpen] = useState(false);
    const toggle = (id: string) =>
        setPicked((s) => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n; });
    const toggleLot = (id: string) =>
        setPickedLots((s) => { const n = new Set(s); if (n.has(id)) n.delete(id); else n.add(id); return n; });
    const count = picked.size + pickedLots.size;
    const lotPicks: LotPick[] = group.lots.filter((l) => pickedLots.has(l.id)).map((l) => ({
        id: l.id, lot_number: l.lot_number, item_name: l.item_name, remaining: l.quantity_remaining,
        unit: l.unit_of_measure, quantity: "",
    }));

    return (
        <Card>
            <CardHeader className="pb-2">
                <CardTitle className="flex flex-wrap items-center gap-2 text-base">
                    {/* The staff order page; /orders/… is the customer portal's. */}
                    {group.order_number
                        ? <Link to="/production/orders/$orderId" params={{ orderId: group.order_id! }} className="hover:underline">{group.order_number}</Link>
                        : <span className="text-muted-foreground">{group.lots.length > 0 && group.parts.length === 0 ? "Customer property" : "No order"}</span>}
                    <span className="font-normal text-muted-foreground">· {group.customer_name ?? "customer not set"}</span>
                    {group.requires_coc && (
                        <Badge variant="outline" className="gap-1"><FileCheck2 className="h-3 w-3" /> CoC with every shipment</Badge>
                    )}
                    <Button aria-haspopup="dialog" size="sm" className="ml-auto" disabled={count === 0} onClick={() => setOpen(true)}>
                        <Truck className="mr-1 h-4 w-4" /> {count ? `Ship ${count}…` : "Tick what's going"}
                    </Button>
                </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 overflow-x-auto">
                <ScanToPick group={group} allGroups={allGroups} picked={picked} pickedLots={pickedLots}
                    onUnit={(id) => setPicked((s) => new Set(s).add(id))}
                    onLot={(id) => setPickedLots((s) => new Set(s).add(id))} />
                {group.parts.length > 0 && (
                    // Fixed column widths, so the columns line up from one order card to the
                    // next; serials in order, each a link to its unit.
                    <table className="w-full table-fixed text-sm">
                        <thead>
                            <tr className="border-b text-left text-muted-foreground">
                                <th className="w-8 py-2">
                                    <Checkbox checked={group.parts.every((p) => picked.has(p.id))} aria-label="Select all units"
                                        onCheckedChange={(v) => setPicked(v ? new Set(group.parts.map((p) => p.id)) : new Set())} />
                                </th>
                                <th className="w-[22%] py-2 pr-3 font-medium">Serial</th>
                                <th className="w-[26%] py-2 pr-3 font-medium">Item</th>
                                <th className="w-[18%] py-2 pr-3 font-medium">Work order</th>
                                <th className="w-[18%] py-2 pr-3 font-medium">Line · due</th>
                                <th className="py-2 font-medium">Waiting at</th>
                            </tr>
                        </thead>
                        <tbody>
                            {[...group.parts].sort((a, b) => a.erp_id.localeCompare(b.erp_id, undefined, { numeric: true })).map((p) => (
                                <tr key={p.id} className="border-b last:border-0">
                                    <td className="py-2"><Checkbox checked={picked.has(p.id)} onCheckedChange={() => toggle(p.id)} aria-label={`Ship ${p.erp_id}`} /></td>
                                    <td className="truncate py-2 pr-3">
                                        <Link to="/details/$model/$id" params={{ model: "Parts", id: String(p.id) }}
                                            className="font-mono hover:underline" title={p.erp_id}>{p.erp_id}</Link>
                                    </td>
                                    <td className="py-2 pr-3">{p.part_type ?? "—"}</td>
                                    <td className="py-2 pr-3">{p.work_order ?? "—"}</td>
                                    <td className="py-2 pr-3 tabular-nums">
                                        {p.order_line != null ? `L${p.order_line}` : "—"}{p.due_date ? ` · ${formatDate(p.due_date)}` : ""}
                                    </td>
                                    <td className="py-2">{p.source === "REMAN" ? p.status : p.source === "STOCK" ? "Stock" : "Ship step"}</td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                )}
                {group.lots.length > 0 && (
                    <table className="w-full text-sm">
                        <thead>
                            <tr className="border-b text-left text-muted-foreground">
                                <th className="w-8 py-2" />
                                <th className="py-2 pr-3 font-medium">Their material · lot</th>
                                <th className="py-2 pr-3 text-right font-medium">Here</th>
                                <th className="py-2 pl-4 font-medium">Location</th>
                            </tr>
                        </thead>
                        <tbody>
                            {group.lots.map((l) => (
                                <tr key={l.id} className="border-b last:border-0">
                                    <td className="py-2"><Checkbox checked={pickedLots.has(l.id)} onCheckedChange={() => toggleLot(l.id)} aria-label={`Ship lot ${l.lot_number}`} /></td>
                                    <td className="py-2 pr-3">{l.item_name || "—"} <span className="font-mono text-xs text-muted-foreground">· {l.lot_number}</span></td>
                                    <td className="py-2 pr-3 text-right tabular-nums">{l.quantity_remaining} {l.unit_of_measure}</td>
                                    <td className="py-2 pl-4">{l.storage_location || "—"}</td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                )}
            </CardContent>
            {open && (
                <ShipDialog group={group} partIds={[...picked]} initialLots={lotPicks} open
                    onOpenChange={setOpen} onShipped={() => { setPicked(new Set()); setPickedLots(new Set()); }} />
            )}
        </Card>
    );
}
