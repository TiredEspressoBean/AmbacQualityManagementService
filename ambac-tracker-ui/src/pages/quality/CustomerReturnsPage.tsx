import { useState } from "react";
import { Link } from "@tanstack/react-router";
import { formatDistanceToNowStrict } from "date-fns";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { OUTCOME_TONE, useListCustomerReturns } from "@/hooks/customerReturns";
import { formatDateTime } from "@/lib/date-only";

/**
 * Customer returns (RMA): units customers sent back. Each is new work on a known unit —
 * its own work order and NCR — and ends where its unit ends: shipped again, scrapped,
 * returned unrepaired, or into stock (user rulings 2026-11-30). A return is received from
 * the shipped unit's own page ("Receive return…").
 */
export function CustomerReturnsPage() {
    const [search, setSearch] = useState("");
    const [state, setState] = useState<"OPEN" | "CLOSED" | "ALL">("OPEN");
    const { data, isLoading } = useListCustomerReturns({
        limit: 100,
        ...(search.trim() ? { search: search.trim() } : {}),
        ...(state !== "ALL" ? { status: state } : {}),
    });
    const rows = data?.results ?? [];

    return (
        <div className="container mx-auto space-y-4 p-6">
            <Card>
                <CardHeader className="flex flex-row items-start justify-between gap-4 space-y-0">
                    <div className="space-y-1.5">
                        <CardTitle>Customer returns</CardTitle>
                        <CardDescription>
                            Units customers sent back. Receive one from the shipped unit's page; each gets its
                            own work order and NCR, and the shipment it went out on stays as it was.
                        </CardDescription>
                    </div>
                    <div className="flex items-center gap-2">
                        {(["OPEN", "CLOSED", "ALL"] as const).map((v) => (
                            <Button key={v} size="sm" variant={state === v ? "default" : "outline"} onClick={() => setState(v)}>
                                {v === "OPEN" ? "Open" : v === "CLOSED" ? "Closed" : "All"}
                            </Button>
                        ))}
                        {/* Sized like the shared list toolbar's box, its hint on hover. */}
                        <Input className="w-80" placeholder="Search RMA, serial, customer, NCR…" value={search}
                               title="Search RMA, serial, customer, NCR…"
                               onChange={(e) => setSearch(e.target.value)} />
                    </div>
                </CardHeader>
                <CardContent>
                    {isLoading ? (
                        <p className="text-sm text-muted-foreground">Loading…</p>
                    ) : rows.length === 0 ? (
                        <p className="text-sm text-muted-foreground">No customer returns{search ? " match" : " yet"}.</p>
                    ) : (
                        <table className="w-full text-sm">
                            <thead>
                                <tr className="border-b text-left text-muted-foreground">
                                    <th className="py-2">RMA</th>
                                    <th className="py-2">Customer</th>
                                    <th className="py-2">Unit</th>
                                    <th className="py-2">Received</th>
                                    <th className="py-2">NCR</th>
                                    <th className="py-2">Outcome</th>
                                </tr>
                            </thead>
                            <tbody>
                                {rows.map((r) => (
                                    <tr key={String(r.id)} className="border-b last:border-0">
                                        <td className="py-2">
                                            <Link to="/quality/returns/$returnId" params={{ returnId: String(r.id) }}
                                                  className="font-mono text-primary underline-offset-2 hover:underline">
                                                {r.return_number}
                                            </Link>
                                            {r.customer_reference && (
                                                <span className="block text-xs text-muted-foreground">{r.customer_reference}</span>
                                            )}
                                        </td>
                                        <td className="py-2">{r.customer_name}</td>
                                        <td className="py-2">
                                            <span className="font-mono">{r.original_erp_id}</span>
                                            {r.part_type_name && (
                                                <span className="block text-xs text-muted-foreground">{r.part_type_name}</span>
                                            )}
                                        </td>
                                        <td className="py-2" title={formatDateTime(r.received_at)}>
                                            {formatDistanceToNowStrict(new Date(r.received_at), { addSuffix: true })}
                                        </td>
                                        <td className="py-2">
                                            <Link to="/quality/ncrs/$ncrId" params={{ ncrId: String(r.ncr) }}
                                                  className="font-mono text-primary underline-offset-2 hover:underline">
                                                {r.ncr_number}
                                            </Link>
                                        </td>
                                        <td className="py-2">
                                            {r.outcome ? (
                                                <Badge className={OUTCOME_TONE[r.outcome] ?? ""}>{r.outcome_label}</Badge>
                                            ) : (
                                                <Badge variant="outline">Open</Badge>
                                            )}
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    )}
                </CardContent>
            </Card>
        </div>
    );
}
