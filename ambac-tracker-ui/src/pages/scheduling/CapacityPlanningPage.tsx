/** Rough-cut capacity planning (/production/capacity).
 *
 * The coarse layer above the CP-SAT board. The Gantt answers "what runs Tuesday";
 * this answers "where are we tight in Q2" and "could we take 500 injectors in six
 * months" — questions a 30-day detailed schedule structurally cannot address.
 *
 * Two views on the same arithmetic: a utilization heatmap per resource per month, and
 * an order simulator that adds a hypothetical order to the committed load. Capacity is
 * cumulative in the quote — an order due in March may use every free hour between now
 * and March, so a big order isn't rejected just for exceeding one month.
 */
import { useMemo, useState } from "react";
import { CalendarClock, Gauge, Rocket, Star } from "lucide-react";
import { Link, useSearch } from "@tanstack/react-router";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from "@/components/ui/select";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  useCapacityLoad, useCapableToPromise, useReleaseForScheduling,
  type CapacityBucket, type CapacityLoad, type PlannedRelease, type ReleaseCheck, type UnplannedDemand,
} from "@/hooks/useScheduling";
import { useRetrievePartTypes } from "@/hooks/useRetrievePartTypes";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { downloadCsv } from "@/lib/csv";
import { formatDate, formatMonth } from "@/lib/date-only";
import { DatePicker } from "@/components/ui/date-picker";

const HORIZONS = [6, 12, 24, 36];

/** Utilization → cell colour. Deliberately banded rather than a continuous gradient:
 *  the planner's decision changes at "comfortable / tight / over", and a smooth ramp
 *  makes 88% and 96% look alike when they call for different actions. */
function tone(u: number | null): string {
  if (u == null) return "bg-muted/30 text-muted-foreground";
  if (u >= 1) return "bg-destructive text-destructive-foreground";
  if (u >= 0.85) return "bg-warning text-warning-foreground";
  if (u >= 0.6) return "bg-success/80 text-success-foreground";
  if (u > 0) return "bg-success/25";
  return "bg-muted/30 text-muted-foreground";
}

const pct = (u: number | null) => (u == null ? "—" : `${Math.round(u * 100)}%`);

/** Material cells carry a quantity, not a ratio — what's LEFT after everything
 *  committed through that month. Banded like the capacity rows so a shortage catches
 *  the eye the same way an overload does, but the number itself is the answer. */
function coverTone(remaining: number, available: number): string {
  if (remaining < 0) return "bg-destructive text-destructive-foreground";
  if (available <= 0) return "bg-muted/30 text-muted-foreground";
  const left = remaining / available;
  if (left <= 0.15) return "bg-warning text-warning-foreground";
  if (left <= 0.4) return "bg-success/80 text-success-foreground";
  return "bg-success/25";
}

/** Trim trailing zeros — a shop reads "18", not "18.00". */
const qty = (n: number) => Number(n.toFixed(2)).toLocaleString();

/** How many buckets this resource is at/over capacity in, out of how many it has
 *  numbers for.
 *
 *  The pinch-point callout finds the FIRST tight month, which answers "what do I move".
 *  This answers the other question, and it is the one a long horizon exists for: a
 *  resource over in 7 of 12 months is not a sequencing problem, it is a capacity
 *  problem, and that ratio is the argument for a shift, a hire, or a machine. One
 *  tight month buried among eleven slack ones is noise; seven is a decision.
 */
function overloadRatio(series: CapacityBucket[]): { over: number; measured: number } {
  const measured = series.filter((b) => b.utilization != null);
  return { over: measured.filter((b) => (b.utilization as number) >= 1).length,
           measured: measured.length };
}

/** The worst month in a series: `{bucket, utilization}`, or null with no capacity. */
function peak(series: CapacityBucket[]) {
  let best: CapacityBucket | null = null;
  for (const b of series) {
    if (b.utilization == null) continue;
    if (!best || b.utilization > (best.utilization ?? 0)) best = b;
  }
  return best;
}

const TIGHT = 0.85;

/** "Is my crew enough?", answered in one line above the heatmap: the aggregate crew's
 *  worst month, the tightest certified skill, and how many skills hang on one person. */
function CrewVerdict({ labor, pools, unplanned, forecast }: {
  labor: CapacityBucket[];
  pools: { name: string; qualified: number; series: CapacityBucket[] }[];
  unplanned?: UnplannedDemand;
  forecast?: CapacityLoad["forecast_demand"];
}) {
  const over = labor.filter((b) => (b.utilization ?? 0) >= 1).map((b) => formatMonth(b.bucket));
  const worst = peak(labor);
  const tightest = pools
    .map((p) => ({ p, b: peak(p.series) }))
    .filter((x) => x.b && (x.b.load_hours ?? 0) > 0)
    .sort((x, y) => (y.b!.utilization ?? 0) - (x.b!.utilization ?? 0))[0];
  const singles = pools.filter((p) => p.qualified === 1 && p.series.some((b) => b.load_hours > 0));
  const pctOf = (b: CapacityBucket) => `${Math.round((b.utilization ?? 0) * 100)}%`;
  const headline = over.length > 0
    ? <span className="font-semibold text-destructive">Crew: short in {over.join(", ")} (over 100%)</span>
    : worst && (worst.utilization ?? 0) >= TIGHT
      ? <span className="font-semibold text-warning">Crew: tight in {formatMonth(worst.bucket)} ({pctOf(worst)})</span>
      : <span className="font-semibold text-success">
          Crew: enough for the planned work{worst && worst.load_hours > 0 ? ` · busiest ${formatMonth(worst.bucket)} at ${pctOf(worst)}` : ""}
        </span>;
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg border px-3 py-2 text-sm" role="status">
      {headline}
      {tightest?.b && (
        <span className="text-muted-foreground">
          Tightest skill: {tightest.p.name} at {pctOf(tightest.b)} in {formatMonth(tightest.b.bucket)}
        </span>
      )}
      {unplanned && unplanned.placed_lines > 0 && (
        // Placed by due date and IN the load above, though no work order carries it yet.
        // The legend swatch beside the link, not inside its underlined text.
        <span className="inline-flex items-center gap-1.5">
          <Link to="/production/orders" search={{}} className="text-muted-foreground underline underline-offset-2"
                title="Open order lines not yet planned into work orders. Their hours are in the load above, placed from each line's due date on its part type's approved routing.">
            Includes {unplanned.placed_lines} open order line{unplanned.placed_lines === 1 ? "" : "s"} not yet planned
            {unplanned.tentative_lines > 0 && `, ${unplanned.tentative_lines} of them RFI (tentative)`}
            {unplanned.labor_hours > 0 ? ` (~${Math.round(unplanned.labor_hours).toLocaleString()} h crew time)` : ""}
          </Link>
          {unplanned.tentative_lines > 0 && <span className="inline-block h-1 w-3 bg-info/80" aria-hidden />}
        </span>
      )}
      {forecast && forecast.units > 0 && (
        <span className="inline-flex items-center gap-1.5">
          <Link to="/production/forecast" className="text-muted-foreground underline underline-offset-2"
                title="Forecast volume that firm and RFI orders don't already cover, planned as due at each month's end. Its hours are in the load above.">
            {/* Thousands separators: "6130 units, ~11180 h" read as one long number. */}
            Includes {forecast.units.toLocaleString()} unit{forecast.units === 1 ? "" : "s"} of unclaimed forecast
            {forecast.labor_hours > 0 ? ` (~${Math.round(forecast.labor_hours).toLocaleString()} h)` : ""}
          </Link>
          <span className="inline-block h-1 w-3 bg-forecast/80" aria-hidden />
        </span>
      )}
      {forecast && forecast.unplaceable.length > 0 && (
        <span className="text-warning"
              title={forecast.unplaceable.map((u) => `${u.part_type} ${formatMonth(u.month)} × ${u.quantity}: ${u.reason}`).join("\n")}>
          Forecast for {forecast.unplaceable.length} part type-month{forecast.unplaceable.length === 1 ? "" : "s"} ({forecast.unplaceable_units.toLocaleString()} unit{forecast.unplaceable_units === 1 ? "" : "s"}) can't be placed (no approved routing) — not in the load
        </span>
      )}
      {unplanned && unplanned.unplaceable.length > 0 && (
        <span className="text-warning"
              title={unplanned.unplaceable.map((u) => `${u.order} line ${u.line_number} · ${u.part_type} × ${u.quantity}: ${u.reason}`).join("\n")}>
          {unplanned.unplaceable.length} order line{unplanned.unplaceable.length === 1 ? "" : "s"} can't be placed (no due date or no approved routing) — not in the load
        </span>
      )}
      {/* A capacity term, not the training matrix's "single point of failure": only
          schedulable operators with every certification the gated work needs count. */}
      {singles.length > 0 && (
        <Link to="/quality/training/matrix" className="text-warning underline underline-offset-2"
          title={`${singles.map((p) => p.name).join(", ")}: only one schedulable operator holds the certification this work needs`}>
          {singles.length} skill bottleneck{singles.length === 1 ? "" : "s"} — one certified operator on the schedule
        </Link>
      )}
    </div>
  );
}

function HeatRow({ name, series, critical, badge }: {
  name: string; series: CapacityBucket[]; critical?: boolean; badge?: React.ReactNode;
}) {
  const { over, measured } = overloadRatio(series);
  return (
    <tr className="border-t">
      <th scope="row" className="sticky left-0 z-10 bg-background px-3 py-1.5 text-left text-xs font-medium">
        <span className="flex items-center gap-1.5">
          {/* Marked in the full view so a planner can see which rows the filter would
              keep without flipping it on and losing their place. */}
          {critical && (
            <Star aria-label="Critical resource"
                  className="h-3 w-3 shrink-0 fill-warning text-warning" />
          )}
          <span className="truncate">{name}</span>
          {badge}
        </span>
      </th>
      <td className="px-2 py-1.5 text-center text-[11px] tabular-nums">
        {measured === 0 ? (
          <span className="text-muted-foreground">—</span>
        ) : (
          <span
            className={over === 0 ? "text-muted-foreground"
              : over / measured >= 0.5 ? "font-semibold text-destructive"
              : "text-warning"}
            title={`Over capacity in ${over} of ${measured} month(s) with data.
`
              + `Sustained overload is a capacity decision (shift / hire / machine); `
              + `a single month is a sequencing one.`}
          >
            {over}/{measured}
          </span>
        )}
      </td>
      {series.map((b) => (
        <td key={b.bucket} className="p-0.5">
          <div
            className={`overflow-hidden rounded px-1.5 py-1.5 text-center text-[11px] tabular-nums ${tone(b.utilization)}`}
            title={`${name} · ${formatMonth(b.bucket)}\n${b.load_hours}h load / ${b.capacity_hours}h capacity${bandLines(b)}`}
          >
            {pct(b.utilization)}
            <BandStrip b={b} />
          </div>
        </td>
      ))}
    </tr>
  );
}

/** The load's not-yet-firm share, for a heat cell's tooltip. */
function bandLines(b: CapacityBucket): string {
  const parts: string[] = [];
  if (b.tentative_hours) parts.push(`${b.tentative_hours}h tentative (RFI orders)`);
  if (b.forecast_hours) parts.push(`${b.forecast_hours}h unclaimed forecast`);
  return parts.length ? `\nof which ${parts.join(", ")}` : "";
}

const BAND_LABEL: Record<string, string> = {
  work_orders: "work orders", firm: "order lines not yet planned",
  tentative: "RFI (tentative)", forecast: "unclaimed forecast",
};

/** "work orders 120h · RFI (tentative) 40h · unclaimed forecast 300h" */
function bandBreakdown(byBand: Record<string, number>): string {
  return ["work_orders", "firm", "tentative", "forecast"]
    .filter((k) => (byBand[k] ?? 0) > 0)
    .map((k) => `${BAND_LABEL[k]} ${Math.round(byBand[k])}h`)
    .join(" · ");
}

/** A material month's demand by band, for its tooltip — only when not all firm. */
function materialBandLines(byBand?: Record<string, number>): string {
  const t = byBand?.tentative ?? 0, f = byBand?.forecast ?? 0;
  if (t <= 0 && f <= 0) return "";
  return `\n(firm ${qty(byBand?.firm ?? 0)} · RFI ${qty(t)} · forecast ${qty(f)})`;
}

/** Tentative and forecast load, shaded apart from firm: a strip along the cell's foot,
 *  each band's width its share of the month's load. Absent when the load is all firm. */
function BandStrip({ b }: { b: CapacityBucket }) {
  const t = b.tentative_hours ?? 0, f = b.forecast_hours ?? 0;
  if (!b.load_hours || (t <= 0 && f <= 0)) return null;
  const w = (h: number) => `${Math.min(100, (h / b.load_hours) * 100)}%`;
  return (
    <div className="-mx-1.5 -mb-1.5 mt-0.5 flex h-1 justify-end" aria-hidden>
      {t > 0 && <div className="h-full bg-info/80" style={{ width: w(t) }} />}
      {f > 0 && <div className="h-full bg-forecast/80" style={{ width: w(f) }} />}
    </div>
  );
}

/** Whole days from today to `iso`. Negative = already past. */
function daysFromToday(iso: string): number {
  const d = new Date(`${iso}T00:00:00`);
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  return Math.round((d.getTime() - today.getTime()) / 86_400_000);
}

const fmtDate = (iso: string | null) => formatDate(iso);

/** One line of the release list. Late-to-release is the state worth acting on, so it
 *  gets the colour; everything else stays quiet.
 *
 *  Release lives here rather than only in the Control Center because this is the one
 *  surface that knows WHEN an order has to start — which is what makes the readiness
 *  question urgent in the first place. The gate itself is advisory: a blocked order
 *  comes back 409 with its reasons, and a planner can still release with a recorded
 *  override, because the system knowing a job isn't ready doesn't mean it's wrong to
 *  start it. */
function ReleaseRow({ r }: { r: PlannedRelease }) {
  const days = daysFromToday(r.planned_start);
  const release = useReleaseForScheduling();
  const [blockers, setBlockers] = useState<ReleaseCheck[] | null>(null);
  const [reason, setReason] = useState("");

  const doRelease = (override?: string) =>
    release.mutate(
      { id: r.work_order_id, override_reason: override },
      {
        onSuccess: () => { setBlockers(null); setReason(""); },
        onError: (e: unknown) => {
          // 409 = not ready. The blockers are the useful part, so surface them inline
          // rather than a toast that says "failed" and drops the reasons.
          const found = (e as { response?: { data?: { blockers?: ReleaseCheck[] } } })
            ?.response?.data?.blockers;
          setBlockers(found ?? [{ code: "error", detail: "Release failed." }]);
        },
      }
    );

  return (
    <tr className="border-t">
      <td className="px-3 py-2">
        {/* The legacy detail path — it's the one that exists. Not adding a route in
            that style, just linking to it until the URL modernisation pass. */}
        <Link
          to="/workorder/$workOrderId"
          params={{ workOrderId: r.work_order_id }}
          className="font-mono text-xs hover:underline"
        >
          {r.erp_id}
        </Link>
      </td>
      <td className="px-3 py-2 text-xs tabular-nums">
        <span className={r.overdue ? "font-semibold text-destructive" : ""}>
          {r.asap ? "ASAP" : fmtDate(r.planned_start)}
        </span>
        {r.is_estimate && !r.asap && (
          <span
            className="ml-1.5 text-[10px] text-muted-foreground"
            title="Derived from the due date and lead time — no release date was set on this order."
          >
            est.
          </span>
        )}
      </td>
      <td className="px-3 py-2 text-right text-xs tabular-nums text-muted-foreground">
        {r.asap ? "no dates" : days < 0 ? `${-days}d late` : days === 0 ? "today" : `in ${days}d`}
      </td>
      <td className="px-3 py-2 text-xs tabular-nums text-muted-foreground">
        {fmtDate(r.due_date)}
      </td>
      <td className="px-3 py-2 text-right">
        {r.released ? (
          <span className="text-xs text-muted-foreground">Released</span>
        ) : (
          <Button
            size="sm"
            variant={r.overdue ? "default" : "outline"}
            disabled={release.isPending}
            onClick={() => doRelease()}
          >
            {release.isPending ? "Releasing…" : "Release"}
          </Button>
        )}

        {blockers && (
          <div className="mt-2 space-y-2 rounded-md border border-warning/40 bg-warning/5 p-2 text-left">
            <p className="text-xs font-medium">Not ready:</p>
            <ul className="space-y-0.5">
              {blockers.map((b) => (
                <li key={b.code} className="text-[11px] text-muted-foreground">
                  {b.detail}
                </li>
              ))}
            </ul>
            {/* Advisory, not blocking — a planner may know something the data doesn't.
                The reason is required so the override is a decision on the record. */}
            <Input
              className="h-7 text-xs"
              placeholder="Reason to release anyway…"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            />
            <div className="flex gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={!reason.trim() || release.isPending}
                onClick={() => doRelease(reason.trim())}
              >
                Release anyway
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setBlockers(null)}>
                Cancel
              </Button>
            </div>
          </div>
        )}
      </td>
    </tr>
  );
}

export function CapacityPlanningPage() {
  // Purchasing's "Material outlook" link opens the two-year view: ?months=24.
  const initialMonths = (useSearch({ strict: false }) as { months?: number }).months;
  const [months, setMonths] = useState(
    initialMonths && HORIZONS.includes(initialMonths) ? initialMonths : 12);
  const canExport = usePermissionSet().has("export_data");
  // Off by default: a planner who has never flagged anything would otherwise open an
  // empty heatmap and conclude the page is broken.
  const [criticalOnly, setCriticalOnly] = useState(false);
  const { data, isLoading } = useCapacityLoad(months, criticalOnly);

  const { data: partTypesData } = useRetrievePartTypes({ limit: 200 });
  const partTypes = partTypesData?.results ?? [];

  // An order line's "Check capacity" lands here prefilled: ?tab=simulator&part_type=…
  const search = useSearch({ strict: false }) as {
    tab?: string; part_type?: string; quantity?: number; due?: string;
  };
  // Controlled, so the header can drop what doesn't apply to the open tab.
  const [tab, setTab] = useState(search.tab ?? "heatmap");
  const [partType, setPartType] = useState(search.part_type ?? "");
  // Empty unless a link brings one: a prefilled 100 was easy to check by mistake.
  const [quantity, setQuantity] = useState(search.quantity ? String(search.quantity) : "");
  const [targetDate, setTargetDate] = useState(search.due ?? "");
  const [submitted, setSubmitted] = useState<{
    part_type: string; quantity: number; target_date: string; months: number;
  } | null>(null);
  const quote = useCapableToPromise(submitted);

  // Memoised: `buckets` is a dependency of the pinch-point memo below.
  const buckets = useMemo(() => data?.buckets ?? [], [data]);

  // Where it gets tight first — the one line a planner actually acts on.
  const firstOverload = useMemo(() => {
    if (!data) return null;
    const rows = [
      { name: data.labor.name, series: data.labor.series },
      ...data.work_centers,
    ];
    let best: { name: string; bucket: string; u: number } | null = null;
    for (const r of rows) {
      for (const b of r.series) {
        if (b.utilization != null && b.utilization >= 0.85) {
          const idx = buckets.indexOf(b.bucket);
          if (!best || idx < buckets.indexOf(best.bucket)) {
            best = { name: r.name, bucket: b.bucket, u: b.utilization };
          }
          break;
        }
      }
    }
    return best;
  }, [data, buckets]);

  // Split rather than sorted: "already late to release" is a different decision from
  // "coming up", and burying the former in a date-ordered list hides the only rows that
  // need action today.
  // Late splits again: one not released needs releasing; one released but not started
  // needs starting — "release them" was wrong advice for a row whose action read
  // "Released" (PM walk 2026-10-21).
  const { overdue, lateReleased, upcoming } = useMemo(() => {
    const all = data?.planned_releases ?? [];
    return {
      overdue: all.filter((r) => r.overdue && !r.released),
      lateReleased: all.filter((r) => r.overdue && r.released),
      upcoming: all.filter((r) => !r.overdue),
    };
  }, [data]);

  const exportCsv = () => {
    if (!data) return;
    const rows = [
      ["Labor", ...data.labor.series.map((b) => `${b.load_hours}/${b.capacity_hours}`)],
      ...data.work_centers.map((w) => [
        w.name, ...w.series.map((b) => `${b.load_hours}/${b.capacity_hours}`),
      ]),
    ];
    downloadCsv(`capacity_${new Date().toISOString().slice(0, 10)}`,
                ["Resource", ...buckets], rows);
  };

  return (
    <div className="space-y-6 p-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Capacity planning</h1>
          <p className="text-sm text-muted-foreground">
            Rough-cut capacity vs committed load, month by month — the long view the
            30-day schedule can&rsquo;t give you.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Select value={String(months)} onValueChange={(v) => setMonths(Number(v))}>
            <SelectTrigger className="w-36"><SelectValue /></SelectTrigger>
            <SelectContent>
              {HORIZONS.map((m) => (
                <SelectItem key={m} value={String(m)}>{m} months</SelectItem>
              ))}
            </SelectContent>
          </Select>
          {/* The CSV is the heatmap's grid; the order check has nothing to export. The
              horizon stays there: the check reads load over it. */}
          {tab !== "simulator" && (
            <Button variant="outline" size="sm" onClick={exportCsv} disabled={!data}>
              Export CSV
            </Button>
          )}
        </div>
      </header>

      {/* Sits above the tabs because it qualifies everything on the page, not one view
          of it. An untimed operation costs zero hours and zero lead days, so it makes
          both the utilisation and the release dates read low with full confidence. */}
      {!!data?.untimed_orders?.length && (
        <div className="rounded-md border border-warning/40 bg-warning/5 px-3 py-2 text-sm">
          <strong>{data.untimed_orders.length}</strong>{" "}
          {data.untimed_orders.length === 1 ? "order has" : "orders have"} operations with
          no cycle time recorded, so their load and release dates below are understated.{" "}
          <span className="text-muted-foreground">
            {/* Each ID whole (monospace stays on one line): "TD-INJ- / 2026-0007" broke. */}
            {data.untimed_orders.slice(0, 4).map((o, i) => (
              <span key={o.erp_id}>{i > 0 && ", "}<span className="font-mono text-xs">{o.erp_id}</span></span>
            ))}
            {data.untimed_orders.length > 4 && `, +${data.untimed_orders.length - 4} more`}
            {" — set cycle and setup times on the step in the process editor."}
          </span>
        </div>
      )}

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList>
          <TabsTrigger value="heatmap">
            <Gauge className="mr-1.5 h-4 w-4" /> Capacity heatmap
          </TabsTrigger>
          <TabsTrigger value="releases">
            <Rocket className="mr-1.5 h-4 w-4" /> What to release
            {overdue.length > 0 && (
              <span className="ml-1.5 rounded bg-destructive px-1.5 text-[10px] font-semibold text-destructive-foreground tabular-nums">
                {overdue.length}
              </span>
            )}
          </TabsTrigger>
          <TabsTrigger value="simulator">
            <CalendarClock className="mr-1.5 h-4 w-4" /> Could we take this order?
          </TabsTrigger>
        </TabsList>

        <TabsContent value="heatmap" className="mt-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            {firstOverload ? (
              <p className="min-w-0 flex-1 rounded-md border border-warning/40 bg-warning/5 px-3 py-2 text-sm">
                First pinch point: <strong>{firstOverload.name}</strong> hits{" "}
                {pct(firstOverload.u)} in <strong>{formatMonth(firstOverload.bucket)}</strong>.
              </p>
            ) : (
              <span className="min-w-0 flex-1" />
            )}
            {/* Rough-cut planning is defined over critical resources; a forty-centre
                shop has a handful anyone can act on. The filter changes what is shown
                and nothing else — load and capacity are computed over every centre
                either way, so a row's numbers are the same on both sides of it. */}
            <label className="flex shrink-0 cursor-pointer items-center gap-2 text-sm">
              <Switch checked={criticalOnly} onCheckedChange={setCriticalOnly} />
              <span className="whitespace-nowrap">Critical resources only</span>
              {data && (
                <span className="tabular-nums text-xs text-muted-foreground">
                  {data.work_centers.length}/{data.work_center_total}
                </span>
              )}
            </label>
          </div>

          {data && <CrewVerdict labor={data.labor.series} pools={data.labor_pools ?? []}
                                unplanned={data.unplanned_demand} forecast={data.forecast_demand} />}

          <div className="overflow-x-auto rounded-lg border">
            {isLoading ? (
              <p className="p-4 text-sm text-muted-foreground">Computing capacity…</p>
            ) : !data ? (
              <p className="p-4 text-sm text-muted-foreground">No capacity data.</p>
            ) : (
              <table className="w-full border-separate border-spacing-0 text-sm">
                <thead>
                  <tr>
                    <th className="sticky left-0 z-10 bg-background px-3 py-2 text-left text-xs font-medium">
                      Resource
                    </th>
                    {/* Dotted, with a help cursor: says there's an explanation on hover
                        (a bare "Over" read as unexplained). */}
                    <th className="px-2 py-2 text-center text-[11px] font-medium text-muted-foreground">
                      <abbr title="Months at or over capacity, of those with data"
                            className="cursor-help underline decoration-dotted underline-offset-2">
                        Over
                      </abbr>
                    </th>
                    {buckets.map((b) => (
                      <th key={b} className="px-1 py-2 text-center text-[11px] font-medium text-muted-foreground">
                        {formatMonth(b)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  <HeatRow
                    name={`${data.labor.name} · ${data.labor.crew_size} crew`}
                    series={data.labor.series}
                  />
                  {/* Certification-limited crews, directly under the aggregate they
                      qualify. A step one person is certified for does not get the whole
                      roster's hours, and this is the row that says so. */}
                  {data.labor_pools?.map((p) => (
                    <HeatRow
                      key={p.name}
                      name={`↳ ${p.name} · ${p.qualified} qualified`}
                      series={p.series}
                      badge={p.qualified === 1 && p.series.some((b) => b.load_hours > 0) ? (
                        // Low load reads as safe; one certified person means one absence
                        // stops the step. The fix is a second person trained.
                        <Link to="/quality/training/matrix" title="Only one person is certified for this work — one absence stops it. Train a second."
                              className="shrink-0 rounded border border-warning/60 px-1 text-[10px] font-normal text-warning">
                          one person
                        </Link>
                      ) : undefined}
                    />
                  ))}
                  {data.work_centers.map((w) => (
                    <HeatRow key={w.id} name={w.name} series={w.series}
                             critical={w.is_critical} />
                  ))}

                  {/* Filtered down to nothing. The honest answer to "show me what I
                      said matters" when nothing is flagged — but it needs to say so,
                      and say where the flag lives, or the toggle reads as broken. */}
                  {criticalOnly && data.work_centers.length === 0 && (
                    <tr className="border-t">
                      <td colSpan={buckets.length + 2} className="px-3 py-6 text-center text-sm text-muted-foreground">
                        No work centre is flagged as critical.{" "}
                        <Link to="/admin/work-centers" className="underline underline-offset-2">
                          Flag the ones you watch
                        </Link>
                        , or turn this off to see all {data.work_center_total}.
                      </td>
                    </tr>
                  )}

                  {/* Materials share the grid but not the units — these cells are
                      cumulative demand against stock, not hours against capacity. Same
                      colour bands so a shortage reads at the same glance as an overload,
                      with the tooltip carrying the real quantities. */}
                  {data.materials?.length > 0 && (
                    <>
                      <tr className="border-t">
                        <th
                          scope="row"
                          colSpan={buckets.length + 2}   /* + Resource + Over */
                          className="sticky left-0 bg-background px-3 pb-1 pt-3 text-left text-[11px] font-semibold uppercase tracking-wide text-muted-foreground"
                        >
                          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
                            <span>Materials — stock left after committed work (negative = short)</span>
                            {/* The 24-month spread for buyers: per item and month, in stock
                                units, keyed as the ERP keys it. A spread, not a plan. */}
                            {canExport && (
                              <span className="font-normal normal-case tracking-normal">
                                Material outlook ({months} months):{" "}
                                <a className="underline underline-offset-2" download
                                   href={`/api/Schedules/material-outlook/export/xlsx/?months=${months}`}>Excel</a>
                                {" · "}
                                <a className="underline underline-offset-2" download
                                   href={`/api/Schedules/material-outlook/export/csv/?months=${months}`}>CSV</a>
                              </span>
                            )}
                          </span>
                        </th>
                      </tr>
                      {data.materials.map((m) => (
                        <tr key={m.id} className="border-t">
                          <th scope="row" className="sticky left-0 z-10 bg-background px-3 py-1.5 text-left text-xs font-medium"
                              title={[
                                m.order_by
                                  ? `First short (firm) ${formatMonth(m.first_short_month)} · order by ${formatDate(m.order_by)}${m.order_by_late ? " (late)" : ""}`
                                    + (m.lead_time_days ? ` · ${m.lead_time_days}-day lead time` : " · no lead time set")
                                  : null,
                                // Short earlier only once RFI or forecast is added: watch it,
                                // nothing to order yet.
                                m.watch_from ? `Watch: short from ${formatMonth(m.watch_from)} (on ${m.watch_on})` : null,
                              ].filter(Boolean).join("\n") || undefined}>
                            {m.name}
                            {m.order_by_late && (
                              <span className="ml-1.5 text-[10px] font-normal text-destructive">order late</span>
                            )}
                          </th>
                          {/* A material has no "months over capacity" — it has a balance,
                              not a rate. Held empty so the buckets stay aligned with the
                              resource rows above rather than shifting a column left. */}
                          <td className="px-2 py-1.5 text-center text-[11px] text-muted-foreground">
                            {m.series.some((b) => b.short) ? "short" : "—"}
                          </td>
                          {m.series.map((b) => (
                            <td key={b.bucket} className="p-0.5">
                              <div
                                className={`overflow-hidden rounded px-1.5 py-1.5 text-center text-[11px] tabular-nums ${coverTone(b.remaining_cover, b.available)}`}
                                title={`${m.name} · ${formatMonth(b.bucket)}\n${qty(b.demand)} ${m.unit_of_measure} needed this month${materialBandLines(b.demand_by_band)}\n${qty(b.cumulative_demand)} committed to date · ${qty(b.available)} on hand and inbound\n${b.short ? `SHORT by ${qty(-b.remaining_cover)}` : `${qty(b.remaining_cover)} left`}`}
                              >
                                {qty(b.remaining_cover)}
                                <BandStrip b={{
                                  bucket: b.bucket, capacity_hours: 0, utilization: null,
                                  load_hours: b.demand,
                                  tentative_hours: b.demand_by_band?.tentative ?? 0,
                                  forecast_hours: b.demand_by_band?.forecast ?? 0,
                                }} />
                              </div>
                            </td>
                          ))}
                        </tr>
                      ))}
                    </>
                  )}
                </tbody>
              </table>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-3 text-[11px] text-muted-foreground">
            <span className="flex items-center gap-1.5">
              <span className="h-3 w-6 rounded bg-success/25" /> under 60%
            </span>
            <span className="flex items-center gap-1.5">
              <span className="h-3 w-6 rounded bg-success/80" /> 60–85%
            </span>
            <span className="flex items-center gap-1.5">
              <span className="h-3 w-6 rounded bg-warning" /> 85–100% (tight)
            </span>
            <span className="flex items-center gap-1.5">
              <span className="h-3 w-6 rounded bg-destructive" /> over capacity
            </span>
            <span>
              · Load sits in the run-up to each order&rsquo;s due date &mdash; the months
              the work actually needs, not spread from today. Material cells show the
              quantity <em>left</em> after everything committed by that month &mdash; it
              falls as orders accrue and goes negative exactly when you&rsquo;re short.
            </span>
          </div>
        </TabsContent>

        <TabsContent value="releases" className="mt-4 space-y-4">
          <p className="text-sm text-muted-foreground">
            When each order has to <strong>start</strong> to hit its due date &mdash;
            due date less the time the work actually takes: run hours at each resource,
            vendor turnaround for outside processing, and the queue measured on your own
            floor. Suggestions only; nothing here changes an order&rsquo;s release date.
          </p>

          {isLoading ? (
            <p className="text-sm text-muted-foreground">Computing release dates&hellip;</p>
          ) : overdue.length === 0 && lateReleased.length === 0 && upcoming.length === 0 ? (
            <p className="rounded-lg border p-4 text-sm text-muted-foreground">
              Nothing to release in this horizon. Orders already in progress aren&rsquo;t
              listed &mdash; releasing them isn&rsquo;t a decision any more.
            </p>
          ) : (
            <div className="space-y-5">
              {overdue.length > 0 && (
                <div>
                  <h2 className="mb-1.5 text-sm font-semibold text-destructive">
                    Late to release &mdash; {overdue.length}
                  </h2>
                  <p className="mb-2 text-xs text-muted-foreground">
                    The date these needed to start has passed and no work has begun, so
                    they are behind before they start. Release them, cut scope, or move
                    the promise.
                  </p>
                  <div className="overflow-x-auto rounded-lg border border-destructive/30">
                    <table className="w-full text-sm">
                      <thead className="bg-destructive/5 text-xs text-muted-foreground">
                        <tr>
                          <th className="px-3 py-2 text-left font-medium">Work order</th>
                          <th className="px-3 py-2 text-left font-medium">Should have started</th>
                          <th className="px-3 py-2 text-right font-medium">Slip</th>
                          <th className="px-3 py-2 text-left font-medium">Due</th>
                          <th className="px-3 py-2 text-right font-medium">Action</th>
                        </tr>
                      </thead>
                      <tbody>
                        {overdue.map((r) => (
                          <ReleaseRow key={r.work_order_id} r={r} />
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {lateReleased.length > 0 && (
                <div>
                  <h2 className="mb-1.5 text-sm font-semibold text-destructive">
                    Released, not started &mdash; {lateReleased.length}
                  </h2>
                  <p className="mb-2 text-xs text-muted-foreground">
                    Released, but the date these needed to start has passed and no work has
                    begun. Get them onto the floor (dispatch or re-sequence), cut scope, or
                    move the promise.
                  </p>
                  <div className="overflow-x-auto rounded-lg border border-destructive/30">
                    <table className="w-full text-sm">
                      <thead className="bg-destructive/5 text-xs text-muted-foreground">
                        <tr>
                          <th className="px-3 py-2 text-left font-medium">Work order</th>
                          <th className="px-3 py-2 text-left font-medium">Should have started</th>
                          <th className="px-3 py-2 text-right font-medium">Slip</th>
                          <th className="px-3 py-2 text-left font-medium">Due</th>
                          <th className="px-3 py-2 text-right font-medium">Action</th>
                        </tr>
                      </thead>
                      <tbody>
                        {lateReleased.map((r) => (
                          <ReleaseRow key={r.work_order_id} r={r} />
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {upcoming.length > 0 && (
                <div>
                  <h2 className="mb-2 text-sm font-semibold">
                    Coming up &mdash; {upcoming.length}
                  </h2>
                  <div className="overflow-x-auto rounded-lg border">
                    <table className="w-full text-sm">
                      <thead className="bg-muted/40 text-xs text-muted-foreground">
                        <tr>
                          <th className="px-3 py-2 text-left font-medium">Work order</th>
                          <th className="px-3 py-2 text-left font-medium">Release by</th>
                          <th className="px-3 py-2 text-right font-medium">When</th>
                          <th className="px-3 py-2 text-left font-medium">Due</th>
                          <th className="px-3 py-2 text-right font-medium">Action</th>
                        </tr>
                      </thead>
                      <tbody>
                        {upcoming.map((r) => (
                          <ReleaseRow key={r.work_order_id} r={r} />
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              <p className="text-[11px] text-muted-foreground">
                <strong>est.</strong> means the date was derived rather than set on the
                order. Setting an earliest start on a work order overrides the estimate,
                and the queue figures sharpen as the floor records more history.
              </p>
            </div>
          )}
        </TabsContent>

        <TabsContent value="simulator" className="mt-4 space-y-4">
          <div className="grid gap-3 rounded-lg border p-4 sm:grid-cols-4">
            <div className="grid gap-1 sm:col-span-2">
              {/* Each label tied to its control (they named nothing for a screen reader). */}
              <Label htmlFor="sim-part-type" className="text-xs">Part type</Label>
              <Select value={partType} onValueChange={setPartType}>
                <SelectTrigger id="sim-part-type" className="w-full"><SelectValue placeholder="Choose a part type" /></SelectTrigger>
                <SelectContent>
                  {partTypes.map((p: any) => (
                    <SelectItem key={p.id} value={String(p.id)}>{p.name}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="grid gap-1">
              <Label htmlFor="sim-quantity" className="text-xs">Quantity</Label>
              <Input id="sim-quantity" type="number" min="1" value={quantity}
                     onChange={(e) => setQuantity(e.target.value)} />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="sim-wanted-by" className="text-xs">Wanted by</Label>
              {/* The app's date popover, not the browser's mm/dd/yyyy box. */}
              <DatePicker id="sim-wanted-by" value={targetDate} onChange={setTargetDate} />
            </div>
            <div className="sm:col-span-4">
              <Button
                disabled={!partType || Number(quantity) <= 0 || !targetDate}
                onClick={() => setSubmitted({
                  part_type: partType, quantity: Number(quantity),
                  target_date: targetDate, months,
                })}
              >
                Check capacity
              </Button>
            </div>
          </div>

          {quote.isFetching && (
            <p className="text-sm text-muted-foreground">Checking…</p>
          )}

          {quote.data && !quote.isFetching && (
            <div className="space-y-3 rounded-lg border p-4">
              <p className="text-lg font-semibold">
                {/* The DATE, not its month. Both answers used to print
                    `target_bucket`, so a due date early in a month produced
                    "Not by 2026-11 … Earliest it fits: 2026-11" — a counter-offer
                    restating the date just refused. The refusal is measured to the
                    due date; the earliest-fit to a month end. */}
                {quote.data.feasible ? (
                  <span className="text-success">
                    Yes — capacity exists by{" "}
                    {quote.data.target_date ? formatDate(quote.data.target_date) : formatMonth(quote.data.target_bucket)}.
                  </span>
                ) : (
                  <span className="text-destructive">
                    Not by {quote.data.target_date ? formatDate(quote.data.target_date) : formatMonth(quote.data.target_bucket, "then")}.
                  </span>
                )}
              </p>

              {quote.data.reason && (
                <p className="text-sm text-muted-foreground">{quote.data.reason}</p>
              )}

              {/* The part of the order the forecast already expected isn't extra load:
                  it consumes that forecast, and only the rest needs free hours. */}
              {!!quote.data.forecast_absorbed && (
                <p className="text-sm">
                  {quote.data.forecast_absorbed === quote.data.quantity
                    ? <>All {quote.data.quantity} were already forecast</>
                    : <>{quote.data.forecast_absorbed} of the {quote.data.quantity} were already forecast</>}
                  {" "}({(quote.data.forecast_absorbed_from ?? []).map((f) => `${f.quantity} in ${formatMonth(f.month)}`).join(", ")})
                  {quote.data.needs_capacity_quantity
                    ? <>; {quote.data.needs_capacity_quantity} need free capacity
                        {quote.data.feasible ? ", which exists by then." : ", which isn't there by then."}</>
                    : <> — promisable against that forecast.</>}
                  {/* The due month's own forecast is placed as due at month end, so its
                      hours may come after the due date: those units must fit by then. */}
                  {!!quote.data.forecast_rebooked_before_due && (
                    <span className="block text-xs text-muted-foreground">
                      {quote.data.forecast_rebooked_before_due} of those come from {formatMonth(quote.data.target_bucket)}&rsquo;s
                      own forecast, planned to month end — so they still have to fit by the due date.
                    </span>
                  )}
                </p>
              )}

              {/* Hours that fit aren't enough if the route can't get through by then:
                  vendor trips, queue and move time, and the work itself. */}
              {(quote.data.lead_time_short || quote.data.material_short) && (
                <p className="text-sm">
                  <strong>Lead time:</strong> {quote.data.lead_reason
                    ?? `the route needs about ${quote.data.lead_time_days} days.`}
                </p>
              )}
              {/* A short item with no purchase lead time set can't be dated: named, not blocking. */}
              {!!quote.data.material_no_lead_time?.length && (
                <p className="text-xs text-muted-foreground">
                  Short, no lead time set: {quote.data.material_no_lead_time
                    .map((i) => i.name).join(", ")}.
                </p>
              )}

              {/* "No" without a reason is useless to whoever has to answer the
                  customer — always name what runs out, and when it would work. */}
              {!quote.data.feasible && !!quote.data.binding_resources?.length && (
                <div className="space-y-1 text-sm">
                  <p className="font-medium">What runs out:</p>
                  <ul className="space-y-0.5">
                    {/* Backend sorts worst-first; show the few that matter. An order
                        that badly overruns the shop trips every resource, and the full
                        list buries the actual constraint. */}
                    {quote.data.binding_resources.slice(0, 3).map((b) => (
                      <li key={b.resource} className="text-muted-foreground">
                        <strong className="text-foreground">{b.resource}</strong> — needs{" "}
                        {b.need}h, only {b.free_through_target}h free by then.
                        {/* Real orders or forecast standing in the way? */}
                        {b.load_by_band && Object.keys(b.load_by_band).length > 0 && (
                          <span className="block text-xs">
                            Already taken by {bandBreakdown(b.load_by_band)}.
                          </span>
                        )}
                      </li>
                    ))}
                    {quote.data.binding_resources.length > 3 && (
                      <li className="text-muted-foreground">
                        + {quote.data.binding_resources.length - 3} other resource(s) short.
                      </li>
                    )}
                  </ul>
                  <p className="pt-1">
                    {/* When the earliest fit is the due date's OWN month, it fits by
                        month end but not by the date asked for — say so, or it reads
                        as the refusal repeated back. */}
                    {quote.data.earliest_feasible_bucket
                      ? <>Earliest it fits:{" "}
                          <strong>
                            {quote.data.earliest_is_target_bucket ? "end of " : ""}
                            {formatMonth(quote.data.earliest_feasible_bucket)}
                          </strong>.
                        </>
                      : <>It doesn&rsquo;t fit anywhere in this horizon — it needs overtime, an
                         extra shift, or subcontract.</>}
                  </p>
                </div>
              )}

              {quote.data.work_content_hours && (
                <div className="text-xs text-muted-foreground">
                  Work content:{" "}
                  {Object.entries(quote.data.work_content_hours)
                    .map(([k, v]) => `${k} ${v}h`)
                    .join(" · ")}
                </div>
              )}
            </div>
          )}
        </TabsContent>
      </Tabs>
    </div>
  );
}
