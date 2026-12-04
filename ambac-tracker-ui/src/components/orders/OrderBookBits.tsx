/** Shared pieces of Production › Orders: the projection line, blocker chips and the
 *  progress bar. */
import { Link } from "@tanstack/react-router";
import { Badge } from "@/components/ui/badge";
import { startOfToday } from "date-fns";
import { formatDate, parseDateOnly } from "@/lib/date-only";
import type { OrderBlocker, OrderBookRow } from "@/hooks/useOrderBook";

type Projection = OrderBookRow["projection"];
type Progress = OrderBookRow["progress"];

const fmt = (d: string | null | undefined) => formatDate(d, "");

/** "Due Nov 11, 2026 · projected Nov 14, 2026 · 3 d late" / "· on track" / "· not scheduled". */
export function ProjectionText({ p }: { p: Projection }) {
    const due = fmt(p.due);
    const projected = fmt(p.projected);
    // A due date already gone with nothing scheduled is overdue, not merely unscheduled.
    const pastDue = !!p.due && parseDateOnly(p.due) < startOfToday();
    return (
        <span className="text-sm">
            {due ? `Due ${due}` : "No due date"}
            {p.state === "late" && (
                <span className="font-medium text-destructive">
                    {projected ? ` · projected ${projected}` : ""} · {p.slip_days ?? "?"} d late
                </span>
            )}
            {p.state === "on_track" && (
                <span className="text-success">
                    {projected ? ` · projected ${projected}` : ""} · on track
                </span>
            )}
            {p.state === "not_scheduled" && (
                <span className={pastDue ? "font-medium text-destructive" : "text-warning"}>
                    {projected ? ` · projected ${projected} (part)` : ""} · {pastDue ? "past due, not scheduled" : "not scheduled"}
                </span>
            )}
        </span>
    );
}

export function BlockerChips({ blockers, more = 0 }: { blockers: readonly OrderBlocker[]; more?: number }) {
    if (blockers.length === 0) return <span className="text-xs text-muted-foreground">—</span>;
    return (
        <span className="flex flex-wrap gap-1">
            {blockers.map((b, i) => (
                <Link key={`${b.kind}-${i}`} to={b.link} onClick={(e) => e.stopPropagation()}>
                    <Badge variant={b.kind === "on_hold" || b.kind === "quarantined" ? "danger" : "warning"}>
                        {b.label}
                    </Badge>
                </Link>
            ))}
            {more > 0 && <Badge variant="secondary">+{more}</Badge>}
        </span>
    );
}

/** Ordered → planned → in work → done → shipped, as one stacked bar. */
export function ProgressBar({ p }: { p: Progress }) {
    const total = Math.max(p.ordered, p.planned, 1);
    const notStarted = Math.max(0, p.planned - p.in_work - p.done - p.shipped);
    const unplanned = Math.max(0, p.ordered - p.planned);
    const seg = (n: number, cls: string) =>
        n > 0 ? <div className={cls} style={{ width: `${(n / total) * 100}%` }} /> : null;
    const title = `Ordered ${p.ordered} · planned ${p.planned} · in work ${p.in_work} · done ${p.done} · shipped ${p.shipped}`;
    return (
        <div className="w-28" title={title} aria-label={title}>
            <div className="flex h-2 overflow-hidden rounded bg-muted">
                {seg(p.shipped, "bg-success")}
                {seg(p.done, "bg-success/50")}
                {seg(p.in_work, "bg-info")}
                {seg(notStarted, "bg-muted-foreground/30")}
                {seg(unplanned, "bg-warning/40")}
            </div>
            <div className="mt-0.5 text-[10px] tabular-nums text-muted-foreground">
                {p.shipped}/{p.ordered} shipped
            </div>
        </div>
    );
}
