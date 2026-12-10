/** Staging pick list (/production/staging).
 *
 * A materials handler's worksheet, not a report. They read it walking the floor with
 * a cart, so it's ordered the way the work arrives and says what to pick, in what
 * quantity, for which bench — and flags what isn't there so they escalate before the
 * operator discovers it.
 *
 * Everything here comes off the SCHEDULE, so it only says anything once a solve has
 * run. That's also the point: the scheduler makes time-specific promises, and this is
 * what makes them true.
 */
import { useMemo, useState } from "react";
import { AlertTriangle, CheckCircle2, PackageCheck, Wrench } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Checkbox } from "@/components/ui/checkbox";
import { ReportButton } from "@/components/reports/ReportButton";
import { Button } from "@/components/ui/button";
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from "@/components/ui/select";
import { queryOptions, useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { api } from "@/lib/api/generated";
import { resolveScan } from "@/lib/scan";
import { Input } from "@/components/ui/input";
import { plural } from "@/lib/utils";
import {
  useStagingList, useMarkStaged, useRecordPick,
  type StagingJob, type StagingMaterial,
} from "@/hooks/useScheduling";

const stagingPickerWorkCentersOptions = () =>
  queryOptions({
    queryKey: ["work-centers", "staging-picker"] as const,
    queryFn: () => api.api_WorkCenters_list({ queries: { limit: 100 } }),
  });

const WINDOWS = [4, 8, 12, 24];
const ALL = "__all__";

/** "in 20m" / "in 3h" / "09:40" — a handler cares how soon, not the timestamp. */
function whenLabel(iso: string): string {
  const t = new Date(iso).getTime();
  const mins = Math.round((t - Date.now()) / 60000);
  if (mins <= 0) return "now";
  if (mins < 60) return `in ${mins}m`;
  if (mins < 8 * 60) return `in ${Math.round(mins / 60)}h`;
  return new Date(iso).toLocaleTimeString(undefined, {
    hour: "2-digit", minute: "2-digit",
  });
}

/** One material on one job-operation, with confirm-or-deviate.
 *
 *  Most picks match the sheet, so the common path is one tap: confirm sends the planned
 *  lots back as the recorded fact. That is a stronger claim than today's, where nothing
 *  is recorded and consumption asserts FEFO with nobody having looked — but only as
 *  strong as the person tapping, which is why deviating has to be easy enough that
 *  confirming isn't the path of least resistance when the bin was empty.
 *
 *  Lots carry barcodes now, so the deviation is a scan: the scanned (or typed) lot is
 *  resolved to the real lot, checked to be the right item, and recorded by id — so
 *  consumption draws from the lot that went in the tote, not FEFO's guess. A code that
 *  matches nothing is still recorded as text, so the deviation is never lost. */
function MaterialRow({ job, m }: { job: StagingJob; m: StagingMaterial }) {
  const recordPick = useRecordPick();
  const [deviating, setDeviating] = useState(false);
  const [lotText, setLotText] = useState("");
  const [qty, setQty] = useState(String(m.needed));

  const confirmed = m.picked_qty != null;

  const recordDeviation = async () => {
    const text = lotText.trim();
    if (!text || recordPick.isPending) return;
    const amount = Number(qty) || 0;
    const hit = await resolveScan(text).catch(() => null);
    if (hit?.kind === "LOT") {
      if (hit.item_id && hit.item_id !== m.material_id) {
        toast.error(`Lot ${hit.label} is ${hit.detail || "another item"}, not ${m.material}.`);
        return;
      }
      send([{ lot_id: hit.id, lot_number: hit.label, qty: amount }], amount);
      return;
    }
    // No lot_id: the picker named a lot nothing matches. Recorded as text so the
    // deviation is visible rather than lost — consumption falls back to FEFO for the
    // draw, and the note is what an auditor reads.
    send([{ lot_id: "", lot_number: text, qty: amount }], amount);
  };

  const send = (lots: { lot_id: string; lot_number?: string; qty: number }[],
                pickedQty: number) =>
    recordPick.mutate({
      work_order: job.work_order_id, step: job.step_id, material: m.material_id,
      // Echo back which subject the row was for. A purchased part and a raw material
      // can share a uuid, so dropping this would let a pick land on the wrong FK.
      kind: m.kind ?? "MATERIAL",
      qty: pickedQty, qty_required: m.needed, lots,
    }, { onSuccess: () => { setDeviating(false); setLotText(""); } });

  // The recovered pool, shown only on rows it may supply: a reman job, on a line that
  // allows recovery — i.e. "from this unit's teardown" rows. It is the fallback when
  // the unit's own part comes out scrapped. Recovered stock never goes into a new
  // build, and the backend reports 0 on every other row.
  const poolNote = (m.recovered_on_hand ?? 0) > 0 ? (
    <span className="ml-1">
      · {m.recovered_on_hand} recovered in pool if scrapped
    </span>
  ) : null;

  return (
    <tr className="border-t align-top first:border-t-0">
      <td className="py-1 pr-2">
        {m.material}
        {m.optional && <span className="ml-1 text-muted-foreground">(optional)</span>}
        {m.deviated && (
          <span
            className="ml-1.5 text-warning"
            title="A different lot was pulled than the sheet named."
          >
            substituted
          </span>
        )}
      </td>
      <td className="w-24 py-1 text-right tabular-nums">
        {/* An optional line with a usage %: the most it can take and what's expected,
            like the WO's Materials panel, not the full quantity as if every unit used one. */}
        {m.optional && m.expected != null ? (
          <span className="whitespace-nowrap">
            up to <strong>{m.needed}</strong>
            <span className="block text-[11px] text-muted-foreground">expected {m.expected}</span>
          </span>
        ) : (
          <strong>{m.needed}</strong>
        )}
      </td>
      <td className="w-72 py-1 pl-2 text-right">
        {/* A rebuild supplies this line from what came out of the unit, and
            `consume_for_step` skips it — so the picker must NOT pull a new one.
            Shown rather than hidden: the bench still needs to know the line exists
            and where it is coming from. */}
        {m.from_teardown ? (
          <span className="text-muted-foreground">
            from this unit&apos;s teardown
            {poolNote}
          </span>
        ) : confirmed ? (
          <span className="text-muted-foreground">
            took{" "}
            <span className="tabular-nums">{m.picked_qty}</span>
            {m.picked_lots.length > 0 &&
              ` · ${m.picked_lots.map((l) => l.lot_number).join(", ")}`}
          </span>
        ) : m.short > 0 ? (
          <span className="tabular-nums text-warning">
            short {m.short}
          </span>
        ) : m.lots.length > 0 ? (
          // Each lot with its own location and quantity — the sheets' wording
          // (user ruling 2026-12-09: the first lot's location read for all of them).
          <span className="text-muted-foreground">
            {m.pick || m.lots.map((l) => `${l.lot_number}${l.storage_location ? ` · ${l.storage_location}` : ""} (${l.take})`).join(", ")}
          </span>
        ) : (
          <span className="tabular-nums text-muted-foreground">
            {m.on_hand} on hand
          </span>
        )}

        {!confirmed && m.lots.length > 0 && !deviating && (
          <span className="ml-2 inline-flex gap-1">
            <Button
              size="sm"
              variant="outline"
              className="h-6 px-2 text-[11px]"
              disabled={recordPick.isPending}
              onClick={() =>
                send(
                  m.lots.map((l) => ({
                    lot_id: l.lot_id, lot_number: l.lot_number, qty: l.take,
                  })),
                  m.needed
                )
              }
            >
              Confirm
            </Button>
            <Button
              size="sm"
              variant="ghost"
              className="h-6 px-2 text-[11px]"
              onClick={() => setDeviating(true)}
            >
              Took another
            </Button>
          </span>
        )}

        {deviating && (
          <div className="mt-1.5 space-y-1.5 rounded-md border p-2 text-left">
            <p className="text-[11px] text-muted-foreground">
              Which lot did you actually take? Scan its label, or type the lot number.
            </p>
            <div className="flex gap-1.5">
              <Input
                className="h-7 text-xs"
                placeholder="Scan or type the lot"
                autoFocus
                value={lotText}
                onChange={(e) => setLotText(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter") void recordDeviation(); }}
              />
              <Input
                className="h-7 w-20 text-xs"
                type="number"
                value={qty}
                onChange={(e) => setQty(e.target.value)}
              />
            </div>
            <div className="flex gap-1.5">
              <Button
                size="sm"
                className="h-6 px-2 text-[11px]"
                disabled={!lotText.trim() || recordPick.isPending}
                onClick={() => void recordDeviation()}
              >
                Record
              </Button>
              <Button
                size="sm"
                variant="ghost"
                className="h-6 px-2 text-[11px]"
                onClick={() => setDeviating(false)}
              >
                Cancel
              </Button>
            </div>
          </div>
        )}
      </td>
    </tr>
  );
}

function JobCard({ job, onToggle, busy }: {
  job: StagingJob;
  onToggle: (job: StagingJob, staged: boolean) => void;
  busy: boolean;
}) {
  const short = job.short_count > 0;
  const staged = !!job.staged_at;
  return (
    <div
      className={`rounded-lg border p-3 ${
        short ? "border-l-4 border-l-warning" : ""
      } ${staged ? "bg-muted/30" : ""}`}
    >
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <Checkbox
          className="mr-0.5 translate-y-0.5"
          checked={staged}
          disabled={busy}
          aria-label={staged ? "Mark not staged" : "Mark staged"}
          onCheckedChange={(v) => onToggle(job, v === true)}
        />
        <span className={`font-mono text-sm font-medium ${staged ? "line-through opacity-60" : ""}`}>
          {job.erp_id}
        </span>
        <span className="text-xs text-muted-foreground">{job.step_name}</span>
        {job.part_type && (
          <span className="truncate text-xs text-muted-foreground">
            · {job.part_type}
          </span>
        )}
        <span className="ml-auto shrink-0 text-xs tabular-nums">
          <strong>{job.units}</strong> unit{job.units === 1 ? "" : "s"}
          {" · "}
          <span className={short ? "text-warning" : ""}>
            {whenLabel(job.starts_at)}
          </span>
        </span>
      </div>

      {job.materials.length > 0 && (
        <table className="mt-2 w-full text-xs">
          <tbody>
            {job.materials.map((m) => (
              <MaterialRow key={m.material_id} job={job} m={m} />
            ))}
          </tbody>
        </table>
      )}

      {job.fixtures.length > 0 && (
        <p className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
          <Wrench className="h-3 w-3" /> {job.fixtures.join(" · ")}
        </p>
      )}

      {/* Who has it — the shift-handover question. */}
      {staged && job.staged_by && (
        <p className="mt-1.5 text-xs text-muted-foreground">
          Staged by {job.staged_by}
        </p>
      )}
    </div>
  );
}

export function StagingPage() {
  // Two lenses on the same data. "Deliver" groups by station — right for dropping
  // material off. "Pick" groups by material — right for the walk TO the crib, where
  // visiting the seal bin once for six jobs beats six trips.
  const [lens, setLens] = useState<"deliver" | "pick">("deliver");
  const [station, setStation] = useState<string>(ALL);
  const [hours, setHours] = useState(8);
  const { data, isLoading, isError, refetch, isFetching } = useStagingList(
    station === ALL ? undefined : station, hours);

  // Station picker options. Queried directly rather than through a hook, matching
  // how the work-centre admin page reads the same list.
  const markStaged = useMarkStaged();
  const toggleStaged = (job: StagingJob, staged: boolean) =>
    markStaged.mutate({ work_order: job.work_order_id, step: job.step_id, staged });

  const { data: wcData } = useQuery(stagingPickerWorkCentersOptions());
  const workCenters: { id: string; name: string }[] = wcData?.results ?? [];

  // One row per material across every station, with where each portion goes.
  // Every material across every station, with each portion's destination AND
  // whether it's already at the bench. Staged rows STAY on the list, ticked —
  // a pick sheet you can't see your own progress on is worse than paper.
  const pickRows = useMemo(() => {
    // Optional reads as the Pick Sheet's does (staging.consolidated_pick, user ruling
    // 2026-12-10): a row is optional when nothing in it is owed; its expected use is
    // what's owed plus each optional share's expectation.
    const by = new Map<string, {
      material: string; total: number; remaining: number; short: number;
      location: string; lots: string[];
      owed: number; expectedOptional: number | null;
      drops: { qty: number; station: string; erp: string; staged: boolean;
               optional: boolean; expected: number | null }[];
    }>();
    for (const st of data?.stations ?? []) {
      for (const j of st.jobs) {
        const staged = !!j.staged_at;
        for (const m of j.materials) {
          // The unit's own teardown supplies it and the draw never issues it — nothing
          // to pull (staging.consolidated_pick's rule).
          if (m.from_teardown) continue;
          const row = by.get(m.material) ?? {
            material: m.material, total: 0, remaining: 0, short: 0,
            location: m.lots[0]?.storage_location ?? "", lots: [], drops: [],
            owed: 0, expectedOptional: null,
          };
          row.total += m.needed;
          if (!m.optional) row.owed += m.needed;
          else if (m.expected != null) row.expectedOptional = (row.expectedOptional ?? 0) + m.expected;
          if (!staged) {
            row.remaining += m.needed;
            row.short += m.short;
            // Each lot with its own location (user ruling 2026-12-09).
            for (const l of m.lots) {
              const label = `${l.lot_number}${l.storage_location ? ` · ${l.storage_location}` : ""}`;
              if (!row.lots.includes(label)) row.lots.push(label);
            }
          }
          row.drops.push({ qty: m.needed, station: st.name, erp: j.erp_id, staged,
                           optional: !!m.optional, expected: m.expected ?? null });
          by.set(m.material, row);
        }
      }
    }
    return [...by.values()].sort(
      (a, b) => (b.short - a.short)
        || (b.remaining > 0 ? 1 : 0) - (a.remaining > 0 ? 1 : 0)
        || a.material.localeCompare(b.material));
  }, [data]);

  // How many scheduled jobs contribute nothing to this lens. Without this the
  // by-station and by-material tabs look wildly inconsistent for no stated
  // reason — 15 jobs on one, two lines on the other.
  const noMaterialJobs = useMemo(
    () => (data?.stations ?? []).reduce(
      (n, s) => n + s.jobs.filter((j) => j.materials.length === 0).length, 0),
    [data]);

  const totalJobs = (data?.stations ?? []).reduce((n, s) => n + s.jobs.length, 0);
  const totalShort = (data?.stations ?? []).reduce((n, s) => n + s.short_count, 0);

  return (
    <div className="space-y-5 p-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Staging list</h1>
          <p className="text-sm text-muted-foreground">
            What to put at each bench before the operator gets there — the next{" "}
            {data?.window_hours ?? hours} hours of scheduled work.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <div className="flex items-center rounded-md border p-0.5" role="group" aria-label="View">
            {([["deliver", "By station"], ["pick", "By material"]] as const).map(
              ([v, label]) => (
                <Button
                  key={v}
                  aria-pressed={lens === v}
                  variant={lens === v ? "secondary" : "ghost"}
                  size="sm"
                  className="h-7 px-2 text-xs"
                  onClick={() => setLens(v)}
                >
                  {label}
                </Button>
              ))}
          </div>
          <Select value={station} onValueChange={setStation}>
            <SelectTrigger className="w-52"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>All stations</SelectItem>
              {workCenters.map((w) => (
                <SelectItem key={w.id} value={w.id}>{w.name}</SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Select value={String(hours)} onValueChange={(v) => setHours(Number(v))}>
            <SelectTrigger className="w-32"><SelectValue /></SelectTrigger>
            <SelectContent>
              {WINDOWS.map((h) => (
                <SelectItem key={h} value={String(h)}>next {h}h</SelectItem>
              ))}
            </SelectContent>
          </Select>
          {/* The round's two sheets: one walk of the shelves, then the split into kits. */}
          <ReportButton
            reportType="pick_sheet"
            label="Pick Sheet"
            params={{ hours, ...(station === ALL ? {} : { work_center: station }) }}
          />
          <ReportButton
            reportType="staging_list"
            label="Kit Sheet"
            params={{ hours, ...(station === ALL ? {} : { work_center: station }) }}
          />
          <Button variant="outline" size="sm" onClick={() => refetch()}
                  disabled={isFetching}>
            {isFetching ? "Refreshing…" : "Refresh"}
          </Button>
        </div>
      </header>

      {/* A stale plan means these times have already moved — say so before someone
          stages to them. */}
      {data?.is_stale && (
        <p className="rounded-md border border-warning/40 bg-warning/5 px-3 py-2 text-sm">
          The schedule is stale — these times may have moved. Re-solve before staging
          to them.
        </p>
      )}

      {totalShort > 0 && (
        <p className="flex items-center gap-2 rounded-md border border-warning/40 bg-warning/5 px-3 py-2 text-sm">
          <AlertTriangle className="h-4 w-4 shrink-0 text-warning" />
          <span>
            <strong>{totalShort}</strong> line{totalShort === 1 ? "" : "s"} can&rsquo;t
            be picked in full. Escalate now rather than at the bench.
          </span>
        </p>
      )}

      {/* Can't be staged anywhere, so it would otherwise read as "nothing to pick"
          — surface it as a BOM to fix instead. */}
      {(data?.unmapped?.length ?? 0) > 0 && (
        <div className="rounded-md border border-info/40 bg-info/5 px-3 py-2 text-sm">
          <p className="font-medium">Some components aren&rsquo;t mapped to a step</p>
          <p className="mt-0.5 text-xs text-muted-foreground">
            These are needed but the BOM doesn&rsquo;t say at which operation, so they
            can&rsquo;t be put on a bench list. Set <em>consumed at step</em> on the BOM
            line to have them picked here.
          </p>
          <ul className="mt-1.5 space-y-0.5 text-xs">
            {data!.unmapped.map((u) => (
              <li key={u.erp_id}>
                <span className="font-mono">{u.erp_id}</span>{" — "}
                <span className="text-muted-foreground">{u.components.join(", ")}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {isLoading && <p className="text-sm text-muted-foreground">Loading…</p>}

      {isError && (
        <div className="space-y-2 text-sm">
          <p className="text-destructive">Couldn&rsquo;t load the staging list.</p>
          <Button variant="outline" size="sm" onClick={() => refetch()}>Try again</Button>
        </div>
      )}

      {/* "Nothing to stage" and "there is no plan" are different facts. */}
      {data?.note && (
        <div className="flex flex-col items-center gap-2 rounded-lg border border-dashed py-12 text-center">
          <PackageCheck className="h-8 w-8 text-muted-foreground" />
          <p className="text-sm font-medium">{data.note}</p>
        </div>
      )}

      {data && !data.note && totalJobs === 0 && (
        <div className="flex flex-col items-center gap-2 rounded-lg border border-dashed py-12 text-center">
          <CheckCircle2 className="h-8 w-8 text-success" />
          <p className="text-sm font-medium">Nothing scheduled in this window.</p>
          <p className="text-xs text-muted-foreground">
            Try a longer window, or check the schedule board.
          </p>
        </div>
      )}

      {/* Jobs exist but none carry material. Staged rows STAY in pickRows, so an
          empty list can only mean this — not "it's all been picked". Without the
          state the page renders blank: the station grid is hidden and the
          "nothing scheduled" state doesn't apply. */}
      {lens === "pick" && pickRows.length === 0 && totalJobs > 0 && (
        <div className="flex flex-col items-center gap-2 rounded-lg border border-dashed py-12 text-center">
          <PackageCheck className="h-8 w-8 text-muted-foreground" />
          <p className="text-sm font-medium">Nothing to pick in this window.</p>
          <p className="max-w-md text-xs text-muted-foreground">
            All {totalJobs} scheduled job{totalJobs === 1 ? "" : "s"} consume no
            material at their step, so there is nothing to fetch from stores. Switch
            to <strong>By station</strong> to see the work itself.
          </p>
        </div>
      )}

      {lens === "pick" && pickRows.length > 0 && (
        <div className="space-y-2">
          {noMaterialJobs > 0 && (
            <p className="text-xs text-muted-foreground">
              {noMaterialJobs} of {totalJobs} scheduled job
              {totalJobs === 1 ? "" : "s"} consume no material at their step, so
              they don&rsquo;t appear here — see <strong>By station</strong> for the
              work itself.
            </p>
          )}
          <div className="overflow-hidden rounded-lg border">
            <table className="w-full text-sm">
              <thead className="bg-muted/40 text-xs">
                <tr>
                  <th className="px-3 py-2 text-left font-medium">Pick</th>
                  <th className="w-24 px-3 py-2 text-right font-medium">Qty</th>
                  <th className="px-3 py-2 text-left font-medium">Lot · location</th>
                  <th className="px-3 py-2 text-left font-medium">Deliver to</th>
                </tr>
              </thead>
              <tbody>
                {pickRows.map((r) => {
                  const done = r.remaining === 0;
                  const optional = r.owed === 0;
                  const expected = r.expectedOptional != null
                    ? Math.round((r.owed + r.expectedOptional) * 100) / 100 : null;
                  return (
                    <tr key={r.material}
                        className={`border-t align-top ${done ? "bg-muted/30" : ""}`}>
                      <td className="px-3 py-2">
                        <span className={done ? "text-muted-foreground line-through" : ""}>
                          {r.material}
                        </span>
                        {optional && (
                          <span className="ml-2 text-xs text-muted-foreground">optional</span>
                        )}
                        {r.short > 0 && (
                          <span className="ml-2 text-xs text-warning">
                            short {r.short}
                          </span>
                        )}
                      </td>
                      <td className="px-3 py-2 text-right font-medium tabular-nums">
                        {done ? (
                          <span className="text-xs font-normal text-muted-foreground">
                            all staged
                          </span>
                        ) : (
                          <>
                            {/* An optional row: the most it can take, and what's
                                expected — the Pick Sheet's wording. */}
                            {optional && (
                              <span className="text-xs font-normal text-muted-foreground">up to </span>
                            )}
                            {r.remaining === r.total ? r.total : (
                              // Remaining vs total, so the handler sees both what's
                              // left to fetch and what the job actually needs.
                              <>
                                {r.remaining}
                                <span className="text-xs font-normal text-muted-foreground">
                                  {" "}of {r.total}
                                </span>
                              </>
                            )}
                            {expected != null && (
                              <span className="block text-[11px] font-normal text-muted-foreground">
                                expected {expected}
                              </span>
                            )}
                          </>
                        )}
                      </td>
                      <td className="px-3 py-2 text-xs text-muted-foreground">
                        {/* Each lot carries its own location now; the row's single
                            location is only the walk's sort key. */}
                        {done ? "—" : (r.lots.join(", ") || "—")}
                      </td>
                      <td className="px-3 py-2 text-xs text-muted-foreground">
                        {r.drops.map((d, i) => (
                          <div key={i} className={d.staged ? "text-muted-foreground/60" : ""}>
                            <span className="inline-block w-3">{d.staged ? "✓" : ""}</span>
                            <span className={`tabular-nums ${d.staged ? "line-through" : ""}`}>
                              {d.optional ? "up to " : ""}{d.qty}
                            </span>{" "}
                            → {d.station}{" "}
                            <span className="font-mono">{d.erp}</span>
                            {/* Each kit's share as the Pick Sheet prints it. */}
                            {d.expected != null && <span> · expected {d.expected}</span>}
                            {d.optional && <span> · optional</span>}
                          </div>
                        ))}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Columns, not a grid: a short station no longer leaves a hole beside a long one. */}
      <div className={`gap-5 lg:columns-2 ${lens === "pick" ? "hidden" : ""}`}>
        {(data?.stations ?? []).map((s) => {
          // Jobs with nothing to pick or fit stay off the cards (a card per job said
          // "No material consumed at this step"); one line names them instead.
          const bare = s.jobs.filter((j) => j.materials.length === 0 && j.fixtures.length === 0);
          const cards = s.jobs.filter((j) => j.materials.length > 0 || j.fixtures.length > 0);
          return (
          <section key={s.work_center_id} className="mb-5 space-y-2 break-inside-avoid">
            <h2 className="flex items-center gap-2 text-sm font-semibold">
              {s.name}
              {/* Counted over the jobs that have something to stage: a station of
                  nothing-to-pick jobs read "0/6 staged", as if no work had been done. */}
              {cards.length > 0 ? (
                <>
                  <Badge variant="secondary" className="h-5 px-1.5 text-[10px]">
                    {plural(cards.length, "job")}
                  </Badge>
                  <span className="text-xs font-normal text-muted-foreground">
                    {cards.filter((j) => j.staged_at).length}/{cards.length} staged
                  </span>
                </>
              ) : (
                <span className="text-xs font-normal text-muted-foreground">Nothing to stage</span>
              )}
              {s.short_count > 0 && (
                <Badge
                  variant="outline"
                  className="h-5 border-warning/50 px-1.5 text-[10px] text-warning"
                >
                  {s.short_count} short
                </Badge>
              )}
            </h2>
            <div className="space-y-2">
              {cards.map((j) => (
                <JobCard
                  key={`${j.work_order_id}-${j.step_id}`}
                  job={j}
                  onToggle={toggleStaged}
                  busy={markStaged.isPending}
                />
              ))}
              {/* One chip per work order (a WO has a row per op here), wrapping: as one
                  nowrap run it pushed the whole page sideways (walk 2026-12-03). */}
              {bare.length > 0 && (() => {
                const ops = new Map<string, number>();
                for (const j of bare) ops.set(j.erp_id, (ops.get(j.erp_id) ?? 0) + 1);
                return (
                  <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                    <span>
                      {plural(ops.size, "work order")} here need{ops.size === 1 ? "s" : ""} nothing staged:
                    </span>
                    {[...ops].map(([erp, n]) => (
                      <span key={erp} className="whitespace-nowrap rounded border px-1.5 py-0.5 font-mono">
                        {erp}{n > 1 ? ` ×${n}` : ""}
                      </span>
                    ))}
                  </div>
                );
              })()}
            </div>
          </section>
          );
        })}
      </div>
    </div>
  );
}
