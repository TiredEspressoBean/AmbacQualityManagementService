import { Link } from "@tanstack/react-router";
import { useQueries } from "@tanstack/react-query";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { isForbidden } from "@/lib/api/describeApiError";
import { useRetrieveCompanies } from "@/hooks/useRetrieveCompanies";
import { supplierScorecardOptions, useSupplierScorecard } from "@/hooks/useSupplierScorecard";
import { useSupplierQualificationStatus } from "@/hooks/useSupplierQualifications";

const pct = (v: number) => `${Math.round(v * 100)}%`;

function Metric({ label, value, tone }: { label: string; value: string; tone?: "good" | "bad" | "warn" }) {
    const color =
        tone === "bad" ? "text-destructive" : tone === "warn" ? "text-warning" : tone === "good" ? "text-success" : "";
    return (
        <div className="rounded-md border p-3">
            <div className="text-xs text-muted-foreground">{label}</div>
            <div className={`text-xl font-semibold tabular-nums ${color}`}>{value}</div>
        </div>
    );
}

function QualificationBadge({ supplierId }: { supplierId: string }) {
    const { data: q, error } = useSupplierQualificationStatus(supplierId);
    // Refused: say so. Nothing here read as "no qualification on file". The query stays
    // quiet (a toast per supplier row would be noise).
    if (isForbidden(error)) return <Badge variant="outline" className="text-muted-foreground">No access</Badge>;
    if (!q) return null;
    if (!q.qualified) {
        return <Badge variant="outline" className="text-muted-foreground">Not qualified</Badge>;
    }
    const tone = q.status === "CONDITIONAL" ? "secondary" : "default";
    const expiringSoon = q.days_to_expiry != null && q.days_to_expiry <= 30;
    const badge = (
        <Badge variant={expiringSoon ? "secondary" : tone} className={q.record_id ? "cursor-pointer hover:opacity-80" : ""}>
            {q.status === "CONDITIONAL" ? "Conditional" : "Qualified"}
            {expiringSoon ? ` · ${q.days_to_expiry}d` : ""}
        </Badge>
    );
    // The qualification itself is where a review is acted on (suspend, renew).
    return q.record_id ? (
        <Link to="/production/supplier-qualifications/$qualId/edit" params={{ qualId: q.record_id }}
              title="Open the qualification">
            {badge}
        </Link>
    ) : badge;
}

const RATING_STYLE: Record<string, string> = {
    A: "bg-success text-success-foreground",
    B: "bg-warning text-warning-foreground",
    C: "bg-destructive text-destructive-foreground",
};

function RatingBadge({ rating, reason }: { rating: string | null; reason?: string }) {
    if (!rating) return null;
    return (
        <Badge className={RATING_STYLE[rating] ?? ""} title={reason}>
            Rating {rating}
        </Badge>
    );
}

// Recommend-only standing review from the scorecard (never auto-transitions —
// this is the human's cue to act via the qualification lifecycle).
const STANDING_STYLE: Record<string, { label: string; className: string }> = {
    REVIEW_SUSPEND: { label: "Review: suspend", className: "bg-destructive/15 text-destructive" },
    REVIEW_CONDITIONAL: { label: "Review: conditional", className: "bg-warning/15 text-warning" },
    REVIEW_RESTORE: { label: "Review: restore", className: "bg-success/15 text-success" },
};

const REVIEW_ACTION: Record<string, string> = {
    REVIEW_SUSPEND: "Suspend from the Approved Supplier List",
    REVIEW_CONDITIONAL: "Re-grant as conditional on the Approved Supplier List",
    REVIEW_RESTORE: "Restore (grant) on the Approved Supplier List",
};

function StandingBadge({ action, reason }: { action?: string; reason?: string }) {
    if (!action || action === "NONE") return null;
    const cfg = STANDING_STYLE[action];
    if (!cfg) return null;
    // Link to the ASL — that's where a QA manager confirms the review (grant / suspend / restore).
    return (
        <Link to="/production/supplier-qualifications">
            <Badge className={`cursor-pointer hover:opacity-80 ${cfg.className}`} title={reason}>
                {cfg.label}
            </Badge>
        </Link>
    );
}

function ScorecardCard({ id, name }: { id: string; name: string }) {
    const { data: sc, isLoading } = useSupplierScorecard(id);
    const scarLink = {
        to: "/quality/capas" as const,
        search: { supplier: id, capa_type: "SUPPLIER" },
    };
    return (
        <Card className="h-full">
            <CardHeader>
                {/* The name on its own line, the badges under it: in one row they
                    squeezed the name to three lines. */}
                <CardTitle className="flex items-start justify-between gap-2">
                    <span className="block min-w-0">{name}</span>
                    {sc && sc.open_scar_count > 0 && (
                        <Link {...scarLink} className="shrink-0">
                            <Badge variant="destructive" className="cursor-pointer hover:opacity-80">
                                {sc.open_scar_count} open SCAR{sc.open_scar_count === 1 ? "" : "s"}
                            </Badge>
                        </Link>
                    )}
                </CardTitle>
                <div className="flex flex-wrap items-center gap-2">
                        {sc && <RatingBadge rating={sc.rating} reason={sc.rating_reason} />}
                        {sc && <StandingBadge action={sc.recommended_action} reason={sc.recommendation_reason} />}
                        {/* Every recommendation says where it's acted on — only suspend did. */}
                        {sc && REVIEW_ACTION[sc.recommended_action ?? ""] && (
                            <Link to="/production/supplier-qualifications" className="text-xs font-normal underline underline-offset-2">
                                {REVIEW_ACTION[sc.recommended_action ?? ""]}
                            </Link>
                        )}
                        <QualificationBadge supplierId={id} />
                </div>
            </CardHeader>
            <CardContent>
                {isLoading || !sc ? (
                    <p className="text-sm text-muted-foreground">Loading…</p>
                ) : sc.lots_received === 0 ? (
                    <p className="text-sm text-muted-foreground">No material lots received from this supplier yet.</p>
                ) : (
                    <>
                        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
                            <Metric label="Lots received" value={String(sc.lots_received)} />
                            {/* Zero accepted isn't good news: neutral, not green. */}
                            <Metric label="Accepted" value={String(sc.lots_accepted)} tone={sc.lots_accepted > 0 ? "good" : undefined} />
                            <Metric label="Rejected" value={String(sc.lots_rejected)} tone={sc.lots_rejected > 0 ? "bad" : undefined} />
                            {/* No lot decided yet: no rate to show, and not a green 0%. */}
                            {sc.lots_accepted + sc.lots_rejected === 0
                                ? <Metric label="Reject rate" value="—" />
                                : <Metric label="Reject rate" value={pct(sc.reject_rate)} tone={sc.reject_rate > 0 ? "warn" : "good"} />}
                            <Metric label="CoC compliance" value={pct(sc.coc_compliance)} tone={sc.coc_compliance < 1 ? "warn" : "good"} />
                            <Metric
                                label="On-time delivery"
                                value={sc.on_time_rate === null ? "—" : pct(sc.on_time_rate)}
                                tone={sc.on_time_rate !== null && sc.on_time_rate < 0.9 ? "warn" : undefined}
                            />
                        </div>
                        <div className="mt-3 text-right">
                            <Link {...scarLink} className="text-sm link">
                                View SCARs →
                            </Link>
                        </div>
                    </>
                )}
            </CardContent>
        </Card>
    );
}

// Worst first: rating C before B before A, then by reject rate; suppliers with nothing
// received yet go last (walk 2026-12-02: the worst supplier sorted to the bottom).
const RATING_RANK: Record<string, number> = { C: 0, B: 1, A: 2 };

export function SupplierQualityPage() {
    const { data: companies, isLoading } = useRetrieveCompanies({ limit: 200, supplying: true });
    const list = companies?.results ?? [];
    // The same queries the cards read, so the sort costs no extra requests.
    const scores = useQueries({ queries: list.map((c) => supplierScorecardOptions(String(c.id))) });
    const sorted = list
        .map((c, i) => ({ c, sc: scores[i]?.data }))
        .sort((a, b) => {
            const ra = a.sc && a.sc.lots_received > 0 ? (RATING_RANK[a.sc.rating ?? ""] ?? 3) : 4;
            const rb = b.sc && b.sc.lots_received > 0 ? (RATING_RANK[b.sc.rating ?? ""] ?? 3) : 4;
            if (ra !== rb) return ra - rb;
            const diff = (b.sc?.reject_rate ?? 0) - (a.sc?.reject_rate ?? 0);
            return diff !== 0 ? diff : a.c.name.localeCompare(b.c.name);
        })
        .map(({ c }) => c);
    return (
        <div className="container mx-auto space-y-4 p-6">
            <div>
                <h1 className="text-2xl font-semibold tracking-tight">Supplier Quality</h1>
                <p className="text-sm text-muted-foreground">
                    Receiving-inspection scorecards: acceptance, reject rate, CoC compliance, on-time delivery, and open SCARs.
                </p>
            </div>
            {isLoading ? (
                <p className="text-sm text-muted-foreground">Loading suppliers…</p>
            ) : (
                <div className="grid gap-4 lg:grid-cols-2">
                    {sorted.map((c) => (
                        <ScorecardCard key={c.id} id={String(c.id)} name={c.name} />
                    ))}
                </div>
            )}
        </div>
    );
}
