// Production schedule Gantt — reads the active CP-SAT schedule and renders it,
// grouped by machine / operator / work order, with solve / dispatch actions, search,
// and a per-task detail dialog (opened from the bar) that pins/unpins.
import { api } from "@/lib/api/generated";
import { ReasonActionButton } from "@/components/common/ReasonActionButton";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { differenceInMinutes, startOfDay } from "date-fns";
import { formatDate, formatDateTime } from "@/lib/date-only";
import { plural } from "@/lib/utils";
import { toast } from "sonner";
import { AlarmClock, AlertTriangle, ArrowLeftRight, ChevronRight, Combine, HelpCircle, Inbox, Pin, PinOff, Plus, RotateCw, Search, Settings, Split, Truck, Undo2, ZoomIn, ZoomOut, type LucideIcon } from "lucide-react";
import {
  GanttProvider,
  GanttSidebar,
  GanttSidebarItem,
  GanttTimeline,
  GanttHeader,
  GanttFeatureList,
  GanttFeatureListGroup,
  GanttFeatureItem,
  GanttShiftBands,
  GanttPegLines,
  GanttToday,
  type GanttFeature,
} from "@/components/kibo-ui/gantt";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from "@/components/ui/dialog";
import {
  useCurrentSchedule,
  useScheduledTasks,
  useSolveSchedule,
  useSolveDraft,
  useDraftSchedule,
  useCompareDraft,
  useCommitDraft,
  useDiscardDraft,
  useDispatchSchedule,
  type DispatchResult,
  usePinTask,
  useMoveTask,
  useUndoScheduleEdit,
  useScheduleViolations,
  useMoveBatch,
  usePinBatch,
  useBatchMembership,
  useWorkingWindows,
  useUnscheduled,
  useOptimizationConfig,
  useReleaseQueue,
  useReassignMachine,
  useReassignOperator,
  useBulkReassignMachine,
  useBulkReassignOperator,
} from "@/hooks/useScheduling";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { SchedulingSettingsDialog } from "@/components/scheduling/SchedulingSettingsDialog";
import { NewWorkOrderDialog } from "@/components/scheduling/NewWorkOrderDialog";
import { TaskReassignControls } from "@/components/scheduling/TaskReassignControls";
import { EditWorkOrderDialog } from "@/components/scheduling/EditWorkOrderDialog";
import { BulkReassignDialog } from "@/components/scheduling/BulkReassignDialog";
import { UnscheduledPanel } from "@/components/scheduling/UnscheduledPanel";
import { PullInWorkDialog } from "@/components/scheduling/PullInWorkDialog";
import { ActiveRunBanner } from "@/components/scheduling/ActiveRunBanner";
import { PlanVsActualView } from "@/components/scheduling/PlanVsActualView";
import { apiErrorMessage } from "@/lib/api/describeApiError";

const FENCE = {
  frozen: { name: "Frozen", color: "var(--destructive)" },
  slushy: { name: "Slushy", color: "var(--warning)" },
  liquid: { name: "Liquid", color: "var(--success)" },
} as const;

const ZOOM_MIN = 30;
const ZOOM_MAX = 1500;
const ZOOM_DEFAULT = 220;
const clampZoom = (z: number) => Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Math.round(z)));
// The buttons step along a fixed ladder, so in and out retrace each other and the
// default is always one of the stops (multiplying a rounded value drifted: 30% → 5 in
// → 5 more landed on 230%, never back on 220%). Wheel/pinch zoom stays continuous.
const ZOOM_STEPS = [30, 40, 55, 75, 100, 130, 170, 220, 300, 400, 550, 750, 1000, 1500];

/** Stable key for the unit (part or core) a task belongs to — one job's route. */
const unitKey = (t: { part_erp: string | null; core_number: string | null }) =>
  t.part_erp ? `p:${t.part_erp}` : t.core_number ? `c:${t.core_number}` : null;

/** A merged work-order batch on a lane (many parts of one WO at one operation). */
type BatchMeta = {
  work_order: string | null;
  work_order_id: string | null;
  step_name: string | null;
  machine_name: string | null;
  work_center: string | null;
  count: number;
  taskIds: string[];
  startAt: Date;
  endAt: Date;
  anyLate: boolean;
  allPinned: boolean;
};

const isBatchId = (id: string) => id.startsWith("batch:");

/** The People-view lane for subcontracted work. Named, not "—"-prefixed, because it
 *  is not a gap: the work is progressing, just not here. */
const OSP_LANE = "At an outside vendor";


/** Minutes a lane is occupied: the union of its tasks' intervals. */
function occupiedMinutes(tasks: { start_time: string; end_time: string }[]): number {
  const spans = tasks
    .map((t) => [new Date(t.start_time).getTime(), new Date(t.end_time).getTime()] as const)
    .sort((x, y) => x[0] - y[0]);
  let total = 0;
  let curStart = -Infinity;
  let curEnd = -Infinity;
  for (const [st, en] of spans) {
    if (st > curEnd) {
      if (curEnd > curStart) total += curEnd - curStart;
      curStart = st;
      curEnd = en;
    } else if (en > curEnd) {
      curEnd = en;
    }
  }
  if (curEnd > curStart) total += curEnd - curStart;
  return total / 60000;
}

type Task = {
  id: string;
  part_erp: string | null;
  core_number: string | null;
  step_name: string | null;
  machine: string | null;
  machine_name: string | null;
  // An integer — `User` is a BigAutoField, unlike the UUID-keyed models around it.
  assigned_operator: number | string | null;
  operator_name: string | null;
  /** The assigned operator, or a running op's visit holder — who's on it now. */
  operator_id?: number | null;
  work_order: string | null;
  work_order_id: string | null;
  work_center: string | null;
  requires_operator: boolean;
  // Subcontracted op: its span is vendor turnaround (elapsed), not shop capacity.
  is_outside_process: boolean;
  outside_supplier: string | null;
  due_date: string | null;
  is_late: boolean;
  material_shortage: boolean;
  material_detail: string;
  late_cause: string;
  in_progress: boolean;
  start_time: string;
  end_time: string;
  actual_start: string | null;
  actual_end: string | null;
  is_makeup: boolean;
  is_pinned: boolean;
  fence_zone: keyof typeof FENCE;
};

type CompareSummary = {
  schedule_id: string;
  solver_status: string;
  /** Proven optimality gap of that solve (0 = optimal); null when unknown. */
  relative_gap: number | null;
  weighted_lateness: number;
  makespan_minutes: number;
  task_count: number;
  uncovered: number;
};
type CompareResult = { live: CompareSummary | null; draft: CompareSummary | null; moved: number };

/** Banner comparing the pending what-if draft to the live schedule, with commit/discard. */
function DraftCompareBar({
  compare,
  committing,
  discarding,
  onCommit,
  onDiscard,
  canDecide,
}: {
  compare?: CompareResult;
  committing: boolean;
  discarding: boolean;
  onCommit: () => void;
  onDiscard: () => void;
  /** add_scheduleresult — whether commit/discard controls render at all. */
  canDecide: boolean;
}) {
  const l = compare?.live;
  const d = compare?.draft;
  const hrs = (m?: number) => (m == null ? "—" : (m / 60).toFixed(1));
  const deltaCls = (delta: number | null) =>
    delta == null || delta === 0
      ? "text-muted-foreground"
      : delta < 0
        ? "text-success" // lower makespan/lateness is better
        : "text-destructive";
  const dMakespan = l && d ? d.makespan_minutes - l.makespan_minutes : null;
  const dLateness = l && d ? d.weighted_lateness - l.weighted_lateness : null;
  // Neither solve is proven optimal — they stop within a gap of the best possible. A
  // difference smaller than that gap may be the solver, not the change, so say so.
  const gapPct = (g?: number | null) => (g == null ? "?" : `${(g * 100).toFixed(g < 0.1 ? 1 : 0)}%`);
  const worstGap = Math.max(l?.relative_gap ?? 0, d?.relative_gap ?? 0);
  const withinGap = (delta: number | null, a?: number, b?: number) =>
    delta != null && delta !== 0 && worstGap > 0
    && Math.abs(delta) <= worstGap * Math.max(Math.abs(a ?? 0), Math.abs(b ?? 0));
  const noisy = withinGap(dMakespan, l?.makespan_minutes, d?.makespan_minutes)
    || withinGap(dLateness, l?.weighted_lateness, d?.weighted_lateness);
  // A what-if that found no plan has nothing to commit (the server refuses it), and its
  // zero makespan and lateness would otherwise read as an improvement.
  const noPlan = d != null && d.task_count === 0;
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-sm">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
        <span className="font-medium text-warning">
          What-if draft — review vs live
        </span>
        {noPlan && (
          <span className="text-destructive">
            This what-if found no plan, so there is nothing to commit. Discard it, or solve again.
          </span>
        )}
        {!noPlan && (<>
        <span>
          makespan <span className="text-muted-foreground">{hrs(l?.makespan_minutes)} → </span>
          <span className="font-medium">{hrs(d?.makespan_minutes)} h</span>
          {dMakespan != null && dMakespan !== 0 && (
            <span className={"ml-1 " + deltaCls(dMakespan)}>
              ({dMakespan > 0 ? "+" : ""}
              {(dMakespan / 60).toFixed(1)} h)
            </span>
          )}
        </span>
        <span>
          lateness{" "}
          <span className="text-muted-foreground">
            {(l?.weighted_lateness ?? 0).toLocaleString()} →{" "}
          </span>
          <span className="font-medium">{(d?.weighted_lateness ?? 0).toLocaleString()}</span>
          {dLateness != null && dLateness !== 0 && (
            <span className={"ml-1 " + deltaCls(dLateness)}>
              ({dLateness > 0 ? "+" : ""}
              {dLateness.toLocaleString()})
            </span>
          )}
        </span>
        {compare?.moved != null && (
          <span className="text-muted-foreground">moves {compare.moved.toLocaleString()} tasks</span>
        )}
        {(l || d) && (
          <span
            className="text-muted-foreground"
            title="How far each solve could still be from the best possible schedule when it stopped (0% = proven optimal)."
          >
            solver gap {gapPct(l?.relative_gap)} live · {gapPct(d?.relative_gap)} draft
          </span>
        )}
        {noisy && (
          <span className="text-warning">
            Differences this small are within the solvers' gap — they may not be real.
          </span>
        )}
        </>)}
      </div>
      {canDecide && (
        <div className="flex items-center gap-2">
          <Button size="sm" onClick={onCommit} disabled={committing || noPlan}>
            {committing ? "Committing…" : "Commit draft"}
          </Button>
          <Button size="sm" variant="outline" onClick={onDiscard} disabled={discarding}>
            {discarding ? "Discarding…" : "Discard"}
          </Button>
        </div>
      )}
    </div>
  );
}

/** Centered board-status panel: loading / empty / error+retry. Fills the Gantt
 * area so a failed request reads as a real state, not a silently blank board.
 * (Reset/500 from the dev server surfaces here as "couldn't load" + Retry,
 * distinct from the legitimate "no schedule yet" empty.) */
function BoardStatus({
  icon: Icon, title, message, onRetry, retrying, actionLabel, onAction,
}: {
  icon?: LucideIcon;
  title: string;
  message?: string;
  onRetry?: () => void;
  retrying?: boolean;
  actionLabel?: string;
  onAction?: () => void;
}) {
  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-3 rounded-lg border border-dashed p-10 text-center">
      {Icon && <Icon className="h-8 w-8 text-muted-foreground" />}
      <div className="space-y-1">
        <p className="font-medium">{title}</p>
        {message && <p className="max-w-sm text-sm text-muted-foreground">{message}</p>}
      </div>
      {onRetry && (
        <Button variant="outline" size="sm" onClick={onRetry} disabled={retrying}>
          <RotateCw className={`mr-1.5 h-3.5 w-3.5 ${retrying ? "animate-spin" : ""}`} />
          {retrying ? "Retrying…" : "Retry"}
        </Button>
      )}
      {onAction && actionLabel && (
        <Button size="sm" onClick={onAction}>{actionLabel}</Button>
      )}
    </div>
  );
}

export function SchedulingGanttPage() {
  const current = useCurrentSchedule();
  const live = current.data ?? null;
  const draftQuery = useDraftSchedule();
  const draft = draftQuery.data ?? null;

  // Which schedule the board shows: live (committed) or the pending what-if draft.
  const [viewMode, setViewMode] = useState<"live" | "draft">("live");
  const viewingDraft = viewMode === "draft" && draft != null;
  const schedule = viewingDraft ? draft : live;
  // Set by the backend only when a solve produced no plan; blank on a healthy one.
  const infeasibleReason =
    (schedule as { infeasible_reason?: string } | null)?.infeasible_reason ?? "";
  // Stable Date objects for the horizon — a fresh `new Date()` each render was making
  // the Gantt's scroll-reset effect re-fire on every re-render (snapping scroll back
  // to the start). Memoize so the identity only changes when the schedule does.
  // Read the ISO strings out first so each memo closes over a primitive. Keying
  // on `schedule?.horizon_start` while reading `schedule` inside left the hook
  // depending on something it didn't list; depending on `schedule` itself would
  // have widened it to the whole object and defeated the point above.
  const horizonStartIso = schedule?.horizon_start;
  const horizonEndIso = schedule?.horizon_end;
  const horizonStart = useMemo(
    () => (horizonStartIso ? new Date(horizonStartIso) : null),
    [horizonStartIso]
  );
  const horizonEnd = useMemo(
    () => (horizonEndIso ? new Date(horizonEndIso) : null),
    [horizonEndIso]
  );

  const tasksQuery = useScheduledTasks(schedule?.id);
  const windowsQuery = useWorkingWindows(schedule?.id);
  const compareQuery = useCompareDraft(draft != null);
  const solve = useSolveSchedule();
  // Auto-switch the board to the draft the moment a what-if finishes — otherwise it
  // silently stays on live and the what-if looks like it did nothing.
  const solveDraft = useSolveDraft(() => setViewMode("draft"));
  const commitDraft = useCommitDraft();
  const discardDraft = useDiscardDraft();
  const [dispatchResult, setDispatchResult] = useState<DispatchResult | null>(null);
  const dispatch = useDispatchSchedule(setDispatchResult);
  const pin = usePinTask();
  const move = useMoveTask();
  const undoEdit = useUndoScheduleEdit(viewingDraft ? draft?.id : undefined);
  // Overlaps a manual move created. Rippling follows the ROUTE and leaves machine
  // contention to CP-SAT, so the board has to show what that left behind — otherwise a
  // planner double-books a machine invisibly and the next solve silently undoes a
  // decision they thought they'd made.
  const violations = useScheduleViolations(viewingDraft ? draft?.id : undefined);
  const overlappingIds = useMemo(
    () => new Set(violations.data?.task_ids ?? []),
    [violations.data],
  );
  const moveBatch = useMoveBatch();
  const pinBatch = usePinBatch();
  const batchMembership = useBatchMembership();

  // Permission-derived capability flags. The backend enforces all of these —
  // the point here is to not render controls that would only 403:
  //   canTouch  — pin/move/merge/break/reassign/dispatch (shift lead & up)
  //   canSolve  — solve / what-if / commit / discard (planner: PM + admin)
  //   canConfig — solver settings (planner)
  //   canPlanWo — create/edit work orders from the board
  const { has } = usePermissionSet();
  const canTouch = has("change_scheduledtask");
  // No dragging while a solve runs: its go-live replaces the board's rows, and the edit
  // would vanish (the server refuses it too).
  const canDrag = canTouch && !solve.isRunning && !solveDraft.isRunning && !dispatch.isRunning;
  const canSolve = has("add_scheduleresult");
  const canConfig = has("change_optimizationconfig");
  const canPlanWo = has("add_workorder");

  // Zoom = fidelity. Ctrl/⌘ + wheel (what a trackpad pinch emits) zooms; so do the
  // toolbar buttons. Higher zoom widens the day columns so hourly detail is legible.
  const [zoom, setZoom] = useState(220);
  const [groupBy, setGroupBy] = useState<"machine" | "operator" | "workorder">("machine");
  // Plan vs actual: what happened against the plan (live schedule only).
  const [planVsActual, setPlanVsActual] = useState(false);
  const showPlanVsActual = planVsActual && !viewingDraft;
  const [search, setSearch] = useState("");
  const [detailId, setDetailId] = useState<string | null>(null);
  const [detailBatchId, setDetailBatchId] = useState<string | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [newWoOpen, setNewWoOpen] = useState(false);
  const [editWoId, setEditWoId] = useState<string | null>(null);
  const [unscheduledOpen, setUnscheduledOpen] = useState(false);
  const [pullInOpen, setPullInOpen] = useState(false);
  // Always-on so the toolbar can carry a live count — the board is otherwise silent
  // about work the solver never placed.
  const unscheduled = useUnscheduled();
  const unscheduledCount = unscheduled.data?.unscheduled_work_orders ?? 0;
  const { data: schedConfig } = useOptimizationConfig();
  const manualRelease = schedConfig?.release_mode === "manual";
  const releaseQueue = useReleaseQueue(manualRelease);
  const releaseQueueCount = releaseQueue.data?.count ?? 0;
  // Multi-select: ⌘/Ctrl-click bars to select several, then merge/break them in one go.
  // Holds bar ids (a batch bar's id or a single task id) — expanded to task ids on action.
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const clearSelection = useCallback(() => setSelectedIds(new Set()), []);
  const [bulkReassignOpen, setBulkReassignOpen] = useState(false);
  // The "focused" job whose route chain draws peg lines. Set on bar click and kept
  // after the detail dialog closes, so the chain stays visible until cleared.
  const [focusId, setFocusId] = useState<string | null>(null);
  // Resource lanes are collapsed by default (all of a machine's tasks on ONE packed
  // row — they never overlap, so they fit). Expand a lane for one-task-per-row detail.
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const toggleExpand = (key: string) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  const pageRef = useRef<HTMLDivElement>(null);
  // Smooth zoom: wheel/pinch and the toolbar buttons set a *target* zoom; a single rAF
  // tween eases the applied zoom toward it (~exponential approach). The applied value
  // drives the --gantt-column-width variable with NO CSS transition, so the column
  // width and the zoom-to-centre scroll adjustment move together on the same frame —
  // no easing lag, no anchor drift. Cheap now that the bars are decoupled from zoom:
  // a tween frame re-renders only this page, the provider, and the two px-based
  // overlays (shift bands, peg lines), never the ~200 bars.
  const targetZoom = useRef(220);
  const appliedZoom = useRef(220);
  const zoomRaf = useRef<number | null>(null);
  const tweenZoom = useCallback(() => {
    if (zoomRaf.current != null) return;
    const tick = () => {
      const target = targetZoom.current;
      const diff = target - appliedZoom.current;
      if (Math.abs(diff) <= 0.75) {
        appliedZoom.current = target;
        setZoom(target);
        zoomRaf.current = null;
        return;
      }
      appliedZoom.current += diff * 0.3; // ~exponential ease toward target
      setZoom(clampZoom(appliedZoom.current));
      zoomRaf.current = requestAnimationFrame(tick);
    };
    zoomRaf.current = requestAnimationFrame(tick);
  }, []);
  // Plan vs actual opens at the hours scale; leaving it puts the board's zoom back.
  const boardZoom = useRef<number | null>(null);
  const jumpZoom = (z: number) => {
    targetZoom.current = appliedZoom.current = z;
    setZoom(z);
  };
  const enterPlanVsActual = () => {
    if (planVsActual) return;
    boardZoom.current = targetZoom.current;
    jumpZoom(400);
    setPlanVsActual(true);
  };
  const leavePlanVsActual = () => {
    if (!planVsActual) return;
    if (boardZoom.current != null) jumpZoom(boardZoom.current);
    setPlanVsActual(false);
  };
  const nudgeZoom = useCallback(
    (direction: 1 | -1) => {
      const cur = targetZoom.current;
      const next = direction > 0
        ? ZOOM_STEPS.find((s) => s > cur + 0.5) ?? ZOOM_MAX
        : [...ZOOM_STEPS].reverse().find((s) => s < cur - 0.5) ?? ZOOM_MIN;
      targetZoom.current = clampZoom(next);
      tweenZoom();
    },
    [tweenZoom]
  );
  const resetZoom = useCallback(() => {
    targetZoom.current = ZOOM_DEFAULT;
    tweenZoom();
  }, [tweenZoom]);
  useEffect(() => {
    const el = pageRef.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      if (!(e.ctrlKey || e.metaKey)) return; // plain wheel scrolls; pinch/ctrl zooms
      e.preventDefault();
      const d = Math.max(-120, Math.min(120, e.deltaY));
      targetZoom.current = clampZoom(targetZoom.current * Math.exp(-d * 0.003));
      tweenZoom();
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => {
      el.removeEventListener("wheel", onWheel);
      if (zoomRaf.current != null) cancelAnimationFrame(zoomRaf.current);
    };
  }, [tweenZoom]);

  // Virtualization: only render bars whose time-range intersects the visible scroll
  // window (+ a buffer), so a 30-day, ~500-task board keeps only a few dozen bars in
  // the DOM. Track the timeline scroll container's scrollLeft/width, throttled to rAF.
  const [viewport, setViewport] = useState({ scrollLeft: 0, clientWidth: 4000 });
  useEffect(() => {
    const el = pageRef.current?.querySelector(".gantt") as HTMLElement | null;
    if (!el) return;
    // Read scroll/width from EVENTS (scroll + resize), never a per-frame rAF poll: the
    // poll read scrollLeft on every animation frame, and during a zoom (which dirties
    // layout each frame) that forced a synchronous reflow of the whole timeline per
    // frame — the jank the trace flagged. Scroll/resize handlers fire after layout has
    // settled, so their reads are clean. Programmatic scrolls (zoom-to-centre) still
    // emit scroll events, so the window keeps tracking.
    const read = () =>
      setViewport((v) => {
        const scrollLeft = el.scrollLeft;
        // clientWidth is 0 when the timeline is measured before layout settles
        // (the seed read / a ResizeObserver tick firing pre-layout). Storing 0
        // collapses vizWindow to [0,0], and inWindow then filters out EVERY bar
        // → a blank board even though the tasks loaded. Keep the last good width
        // until a real measurement arrives.
        const clientWidth = el.clientWidth || v.clientWidth;
        return v.scrollLeft === scrollLeft && v.clientWidth === clientWidth
          ? v
          : { scrollLeft, clientWidth };
      });
    read(); // seed
    el.addEventListener("scroll", read, { passive: true });
    const ro = new ResizeObserver(read);
    ro.observe(el);
    return () => {
      el.removeEventListener("scroll", read);
      ro.disconnect();
    };
    // Re-bind when the timeline (re)mounts — once tasks finish loading (dataUpdatedAt),
    // not just when the schedule id changes.
  }, [current.data?.id, draft?.id, viewingDraft, tasksQuery.dataUpdatedAt]);

  // Memoized because `?? []` mints a new array every render, and three memos
  // below take allRows as a dependency -- so each of them recomputed on every
  // render regardless of whether the task list had actually changed.
  const allRows = useMemo(
    () => (tasksQuery.data as { results?: Task[] } | undefined)?.results ?? [],
    [tasksQuery.data]
  );
  const detailTask = allRows.find((r) => r.id === detailId) ?? null;
  // Running or finished work stays where it is: no merge, break or reassign (edits.task_refusal).
  const isFixed = (r: { in_progress: boolean; actual_start: string | null }) => r.in_progress || r.actual_start != null;
  const detailFixed = detailTask != null && isFixed(detailTask);
  const focusTask = allRows.find((r) => r.id === focusId) ?? null;

  // Visible day-fraction window for bar virtualization. Bars are positioned as a
  // fraction of a day-column from the horizon start, so we can filter by fraction
  // without touching the DOM. One-viewport buffer each side hides the recycling.
  const vizWindow = useMemo(() => {
    if (!schedule) return null;
    const dayPx = (720 * zoom) / 100; // hourly column width × zoom
    // Belt-and-suspenders: a 0 width (unmeasured timeline) would collapse the
    // window and hide every bar. Treat it as a wide default so bars still show.
    const width = viewport.clientWidth > 0 ? viewport.clientWidth : 4000;
    const buffer = width;
    return {
      origin: startOfDay(horizonStart!),
      startFrac: (viewport.scrollLeft - buffer) / dayPx,
      endFrac: (viewport.scrollLeft + width + buffer) / dayPx,
    };
  }, [schedule, zoom, viewport, horizonStart]);
  const inWindow = (f: { startAt: Date; endAt: Date | null }) => {
    if (!vizWindow) return true;
    const lf = differenceInMinutes(f.startAt, vizWindow.origin) / 1440;
    const rf = f.endAt ? differenceInMinutes(f.endAt, vizWindow.origin) / 1440 : lf + 0.02;
    return rf >= vizWindow.startFrac && lf <= vizWindow.endFrac;
  };

  // The focused job's steps, in time order — peg lines connect them.
  const pegChain = useMemo(() => {
    if (!focusTask) return [] as Task[];
    const k = unitKey(focusTask);
    if (!k) return [] as Task[];
    return allRows
      .filter((t) => unitKey(t) === k)
      .sort((a, b) => new Date(a.start_time).getTime() - new Date(b.start_time).getTime());
  }, [focusTask, allRows]);
  const pegIds = useMemo(() => pegChain.map((t) => t.id), [pegChain]);

  const handleSelect = useCallback((id: string, event?: { ctrlKey: boolean; metaKey: boolean }) => {
    // ⌘/Ctrl-click adds the bar to a multi-selection (for batch merge/break) instead of
    // opening its detail dialog.
    if (event && (event.ctrlKey || event.metaKey)) {
      setSelectedIds((prev) => {
        const next = new Set(prev);
        if (next.has(id)) next.delete(id);
        else next.add(id);
        return next;
      });
      return;
    }
    // A plain click clears any multi-selection and opens the detail dialog.
    setSelectedIds((prev) => (prev.size ? new Set() : prev));
    if (isBatchId(id)) {
      setDetailBatchId(id); // a merged WO batch → batch dialog
      return;
    }
    setDetailId(id);
    setFocusId(id);
  }, []);

  // The per-lane load bar (busy-hours), shown in each resource header.
  const loadBar = (loadMinutes: number) =>
    loadMinutes > 0 ? (
      <span
        className="flex items-center gap-1.5"
        title={`${(loadMinutes / 60).toFixed(1)} h scheduled on this lane`}
      >
        <span className="h-1.5 w-12 overflow-hidden rounded-full bg-muted">
          <span
            className="block h-full rounded-full bg-info"
            style={{ width: `${maxLoad ? (loadMinutes / maxLoad) * 100 : 0}%` }}
          />
        </span>
        <span className="tabular-nums">{(loadMinutes / 60).toFixed(1)}h</span>
      </span>
    ) : null;

  // Props shared by every rendered bar (drag, select, late-highlight, multi-select ring).
  // Drag is wired only for users who can actually reschedule (change_scheduledtask) —
  // without onMove the bar renders statically, so viewers can't "move" a bar that
  // would never persist.
  const barProps = (f: { id: string; is_late: boolean; in_progress?: boolean }) => ({
    // A running op is fixed at now: not draggable (the server refuses it too).
    onMove: canDrag && !f.in_progress ? onMoveTask : undefined,
    onSelect: handleSelect,
    cardClassName: selectedIds.has(f.id)
      ? "ring-2 ring-inset ring-info ring-offset-1"
      // Double-booked before late: an overlap is something the planner just did and can
      // still take back, where lateness is an outcome of the whole plan.
      : overlappingIds.has(f.id)
        ? "ring-2 ring-inset ring-warning ring-offset-1"
        : f.is_late
          ? "ring-2 ring-inset ring-destructive text-destructive"
          : undefined,
  });

  // Collapsed-lane bars: a merged WO batch drags as a whole (re-anchor all its
  // parts); a single-task bar drags per-task.
  const laneBarProps = (f: { id: string; is_late: boolean; in_progress?: boolean }) => ({
    ...barProps(f),
    onMove: canDrag && !f.in_progress ? (isBatchId(f.id) ? onMoveBatch : onMoveTask) : undefined,
  });

  // Working windows → Date pairs; the Gantt shades the non-working complement.
  const shiftWindows = useMemo(
    () =>
      (
        (windowsQuery.data as { windows?: { start: string; end: string }[] } | undefined)
          ?.windows ?? []
      ).map((w) => ({ start: new Date(w.start), end: new Date(w.end) })),
    [windowsQuery.data]
  );

  // KPIs across the whole schedule (before any search filter).
  const kpis = useMemo(() => {
    let minStart = Infinity;
    let maxEnd = -Infinity;
    // Uncovered LOT-operations, counted as dispatch counts them: a work order's parts
    // at one step on one machine in one slot need one operator, not one each. Counting
    // part rows read 38 beside dispatch's "17 have no qualified operator".
    const uncoveredLots = new Set<string>();
    let materialShort = 0;
    const lateWos = new Set<string>();
    const causeCounts: Record<string, number> = {};
    for (const t of allRows) {
      minStart = Math.min(minStart, new Date(t.start_time).getTime());
      maxEnd = Math.max(maxEnd, new Date(t.end_time).getTime());
      if (t.requires_operator && !t.operator_name) {
        uncoveredLots.add([t.work_order_id, t.step_name, t.machine, t.start_time, t.end_time].join("|"));
      }
      if (t.material_shortage) materialShort += 1;
      if (t.is_late) {
        lateWos.add(t.work_order ?? t.id);
        if (t.late_cause) causeCounts[t.late_cause] = (causeCounts[t.late_cause] ?? 0) + 1;
      }
    }
    const makespanH =
      allRows.length && isFinite(minStart) ? (maxEnd - minStart) / 3_600_000 : 0;
    // Dominant late-causes, for the late-orders badge tooltip.
    const lateCauseSummary = Object.entries(causeCounts)
      .sort((a, b) => b[1] - a[1])
      .map(([cause, n]) => `${cause}: ${n}`)
      .join("\n");
    return { makespanH, uncovered: uncoveredLots.size, materialShort, lateOrders: lateWos.size, lateCauseSummary };
  }, [allRows]);

  // Text search filters which tasks show (across WO / unit / step / machine / operator).
  const rows = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return allRows;
    return allRows.filter((t) =>
      [t.work_order, t.part_erp, t.core_number, t.step_name, t.machine_name, t.operator_name, t.work_center]
        .some((v) => v?.toLowerCase().includes(q))
    );
  }, [allRows, search]);

  // Group the schedule by machine, by operator (people), or by product (part/core).
  const groupData = useMemo(() => {
    const key = (t: Task): string | null =>
      groupBy === "operator"
        // The People view is about who's doing what. Show a person's name when
        // assigned, "— Unassigned —" for work that NEEDS an operator but has none
        // (the real gap a planner acts on), and DROP work that needs no person at
        // all (lights-out machine time) — else the view fills with work-center rows
        // and reads like an equipment list, not people.
        //
        // Outside processing gets its OWN lane rather than either of those. It is
        // work in progress that no one here is doing: counting it as uncovered
        // implies a staffing gap that hiring couldn't close, and dropping it hides
        // days of elapsed time the schedule genuinely depends on. Its own row says
        // the true thing — it's out at a vendor.
        ? (t.is_outside_process
            ? OSP_LANE
            : (t.operator_name ?? (t.requires_operator ? "— Unassigned —" : null)))
        : groupBy === "workorder"
          ? t.work_order ?? t.part_erp ?? t.core_number ?? "— No WO —"
          // Machine view: steps with no machine (shipping / outside-process) aren't
          // "unassigned machines" — they don't use one. Lane them under their work
          // center (e.g. "OSP Dispatch") so they read as what they are.
          : t.machine_name ?? t.work_center ?? "— No machine —";
    // Bars are labelled for the lane: a machine row shows the WORK ORDER it's
    // running, an operator row shows the WORK CENTER they're at, and a work-order row
    // (the WO IS the lane) shows the step (+ the part / machine).
    const featureName = (t: Task) => {
      const pin = `${t.in_progress ? "▶ " : ""}${t.is_pinned ? "📌 " : ""}${t.is_late ? "⏰ " : ""}${t.material_shortage ? "▲ " : ""}${t.is_makeup ? "⟳ " : ""}`;
      const step = t.step_name ?? "";
      if (groupBy === "machine") {
        const wo = t.work_order ?? t.part_erp ?? t.core_number ?? "job";
        return `${pin}${wo} · ${step}`;
      }
      if (groupBy === "operator") {
        const wc = t.work_center ?? t.machine_name ?? "—";
        return `${pin}${wc} · ${step}`;
      }
      const unit = t.part_erp ?? t.core_number ?? "";
      return `${pin}${step}${unit ? " · " + unit : ""}`;
    };

    type Feat = GanttFeature & { is_pinned: boolean; is_late: boolean; in_progress?: boolean };
    const toFeature = (t: Task): Feat => {
      const zone = FENCE[t.fence_zone] ?? FENCE.liquid;
      return {
        id: t.id,
        name: featureName(t),
        startAt: new Date(t.start_time),
        endAt: new Date(t.end_time),
        status: { id: t.fence_zone, name: zone.name, color: zone.color },
        is_pinned: t.is_pinned,
        is_late: t.is_late,
        // Running or finished: what happened on the floor, so it never drags (edits.task_refusal).
        in_progress: t.in_progress || t.actual_start != null,
      };
    };
    // A work order's batch key on a lane (parts of the same WO run contiguously).
    const woOf = (t: Task) => t.work_order ?? t.part_erp ?? t.core_number ?? "job";
    // Contiguous-run merge key per lane. A cell = parts ACTUALLY co-scheduled: same
    // lane grouping (WO on a machine/people lane, step on a WO lane) AND the same start +
    // machine (i.e. one lot / one shared interval). So a merge (aligned onto one slot)
    // collapses to one ×N cell, and a break (staggered onto separate slots) shows as
    // separate bars — immediately, and consistent with what the solver produces.
    const batchKey = (t: Task) => {
      // Outside processing is a SHIPMENT, not a machine slot: a shop this size ships
      // out once a day, so everything going to the same vendor for the same operation
      // on the same day is one truck — collapse it to one bar regardless of the
      // per-part start times the solver assigned.
      if (t.is_outside_process) {
        const day = (t.start_time ?? "").slice(0, 10);
        return `osp::${t.step_name ?? "—"}::${t.outside_supplier ?? "vendor"}::${day}`;
      }
      const lane = groupBy === "workorder" ? t.step_name ?? "—" : woOf(t);
      return `${lane}::${t.start_time}::${t.machine_name ?? "—"}`;
    };

    const meta = new Map<string, BatchMeta>();
    // Merge each lane's contiguous same-key tasks into one batch bar. A run of 1 stays
    // a normal task bar.
    const mergeBatches = (tasks: Task[]): Feat[] => {
      const sorted = [...tasks].sort(
        (a, b) => new Date(a.start_time).getTime() - new Date(b.start_time).getTime()
      );
      const out: Feat[] = [];
      let run: Task[] = [];
      const flush = () => {
        if (!run.length) return;
        if (run.length === 1) {
          out.push(toFeature(run[0]));
        } else {
          const first = run[0];
          const id = `batch:${first.id}`;
          const startAt = new Date(first.start_time);
          const endAt = new Date(
            run.reduce((m, t) => Math.max(m, new Date(t.end_time).getTime()), 0)
          );
          const anyLate = run.some((t) => t.is_late);
          const allPinned = run.every((t) => t.is_pinned);
          const zone = FENCE[first.fence_zone] ?? FENCE.liquid;
          // An OSP bar is one shipment to one vendor — name it that way (the parts
          // may span several WOs, so the WO prefix would be wrong/misleading).
          const name = first.is_outside_process
            ? `${allPinned ? "📌 " : ""}${anyLate ? "⏰ " : ""}🚚 ${first.outside_supplier ?? "vendor"} · ${first.step_name ?? ""} ×${run.length}`
            : `${allPinned ? "📌 " : ""}${anyLate ? "⏰ " : ""}${
                groupBy === "workorder" ? "" : woOf(first) + " · "
              }${first.step_name ?? ""} ×${run.length}`;
          out.push({
            id,
            name,
            startAt,
            endAt,
            status: { id: first.fence_zone, name: zone.name, color: zone.color },
            is_pinned: allPinned,
            is_late: anyLate,
          });
          meta.set(id, {
            work_order: first.work_order,
            work_order_id: first.work_order_id,
            step_name: first.step_name,
            machine_name: first.machine_name,
            work_center: first.work_center,
            count: run.length,
            taskIds: run.map((t) => t.id),
            startAt,
            endAt,
            anyLate,
            allPinned,
          });
        }
        run = [];
      };
      for (const t of sorted) {
        if (run.length && batchKey(t) !== batchKey(run[run.length - 1])) flush();
        run.push(t);
      }
      flush();
      return out;
    };

    const byKey = new Map<string, Task[]>();
    for (const t of rows) {
      const k = key(t);
      if (k === null) continue;  // dropped from this view (e.g. no-operator work in People)
      (byKey.get(k) ?? byKey.set(k, []).get(k)!).push(t);
    }
    const list = [...byKey.entries()]
      // People and machines first; the rows that aren't a person or a machine — the
      // unassigned pool and the vendor lane — sit at the bottom where they read as
      // context rather than as resources.
      .sort(([a], [b]) => {
        const rank = (n: string) => (n === OSP_LANE ? 2 : n.startsWith("—") ? 1 : 0);
        return rank(a) - rank(b) || a.localeCompare(b);
      })
      .map(([name, tasks]) => ({
        machine: name,
        features: tasks.map(toFeature),  // expanded: one bar per task (part-op)
        batches: mergeBatches(tasks),    // collapsed: WO batches (machine/people) or step batches (WO lane)
        // Lane load = work this shop performs. Outside-process spans are VENDOR
        // turnaround (elapsed calendar days at a subcontractor), so summing them here
        // reported OSP as by far the biggest "load" on the board — 3,120 h of other
        // people's time. Excluded; the OSP bars still render, they just don't count
        // as our capacity.
        //
        // Occupied time, not a sum of part rows: a lot's parts share one interval (one
        // occupancy, one operator), so summing rows counted a 15-part lot fifteen times
        // and put a person at more hours than the whole plan spans. Overlapping
        // intervals are merged, so a lane can never exceed the schedule's span.
        loadMinutes: occupiedMinutes(tasks.filter((t) => !t.is_outside_process)),
        ospTasks: tasks.filter((t) => t.is_outside_process).length,
      }));
    return { list, batchMeta: meta };
  }, [rows, groupBy]);
  const reassignMachine = useReassignMachine();
  const reassignOperator = useReassignOperator();
  const bulkReassignMachine = useBulkReassignMachine();
  const bulkReassignOperator = useBulkReassignOperator();
  const groups = groupData.list;

  // Lane name -> the resource id behind it, for drag-to-reassign. Sourced from the
  // tasks already in the lane rather than from a resource list: only lanes that carry
  // work are rendered as rows, so every drop target necessarily has one. (The flip
  // side — an idle machine has no row and so can't be dropped onto — is a real limit
  // of the board, not of this map.)
  const laneTargets = useMemo(() => {
    const m = new Map<string, { machineId: string | null; operatorId: number | null }>();
    for (const g of groups) {
      const src = g.features.length ? rows.find((t) => g.features.some((f) => f.id === t.id)) : null;
      m.set(g.machine, {
        machineId: src?.machine ?? null,
        // Machines are UUID-keyed SecureModels; operators are integer-keyed Users.
        operatorId: src?.assigned_operator == null ? null : Number(src.assigned_operator),
      });
    }
    return m;
  }, [groups, rows]);
  const batchMeta = groupData.batchMeta;
  const detailBatch = detailBatchId ? batchMeta.get(detailBatchId) ?? null : null;
  const batchFixed = detailBatch != null && detailBatch.taskIds.some((id) => { const r = allRows.find((x) => x.id === id); return r != null && isFixed(r); });

  // Merge/break the given tasks (from a bar's detail dialog) into / out of one lot.
  const runBatch = useCallback(
    (taskIds: string[], merge: boolean, onDone?: () => void) => {
      if (!taskIds.length) return;
      batchMembership.mutate({ task_ids: taskIds, merge }, { onSuccess: onDone });
    },
    [batchMembership]
  );

  // Expand the multi-selection (bar ids — batch or single-task) to the underlying task
  // ids, then merge / break them in one call. The backend groups by cohort, so a
  // selection spanning several WOs stays coherent (each merges into its own lot).
  const selectedTaskIds = useMemo(() => {
    const ids: string[] = [];
    for (const id of selectedIds) {
      const meta = batchMeta.get(id);
      if (meta) ids.push(...meta.taskIds);
      else if (!isBatchId(id)) ids.push(id);
    }
    return [...new Set(ids)];
  }, [selectedIds, batchMeta]);

  const runSelected = useCallback(
    (merge: boolean) => {
      const ids = selectedTaskIds;
      if (!ids.length) return;
      batchMembership.mutate(
        { task_ids: ids, merge },
        {
          onSuccess: () => {
            toast.success(`${merge ? "Merged" : "Broke apart"} ${ids.length} parts`);
            clearSelection();
          },
          onError: () => toast.error(`Couldn't ${merge ? "merge" : "break"} the selection`),
        }
      );
    },
    [selectedTaskIds, batchMembership, clearSelection]
  );

  // Pin / unpin every selected part in one call (reuses the batch-pin endpoint).
  const runSelectedPin = useCallback(
    (isPinned: boolean) => {
      const ids = selectedTaskIds;
      if (!ids.length) return;
      pinBatch.mutate(
        { task_ids: ids, is_pinned: isPinned },
        {
          onSuccess: () => {
            toast.success(`${isPinned ? "Pinned" : "Unpinned"} ${ids.length} parts`);
            clearSelection();
          },
          onError: () => toast.error(`Couldn't ${isPinned ? "pin" : "unpin"} the selection`),
        }
      );
    },
    [selectedTaskIds, pinBatch, clearSelection]
  );

  // Busiest lane, for scaling the per-lane load bars (relative utilization).
  const maxLoad = useMemo(
    () => groups.reduce((m, g) => Math.max(m, g.loadMinutes), 0),
    [groups]
  );

  // Drag-to-reschedule: pin the task at the dropped start. The server keeps its
  // duration and 422s (with a reason) if the drop breaks a local constraint; the
  // bar snaps back on refetch.
  // Drop onto a different lane row = reassign the resource. Only the Machines and
  // People lenses have reassignable lanes; in the Work-orders lens a lane IS a work
  // order, and dragging a task between work orders isn't a scheduling act.
  //
  // AWAITED, not fired alongside the move. A diagonal drag changes both the resource
  // and the time, and dispatching the two as concurrent requests put two transactions
  // on the same ScheduledTask rows in opposite lock order — Postgres killed one with
  // `deadlock detected` and the reassign 500'd. They touch the same rows, so they have
  // to be sequential.
  const laneReassign = useCallback(async (
    laneId: string | null | undefined, taskIds: string[],
  ): Promise<boolean> => {
    if (!laneId || taskIds.length === 0) return false;
    const target = laneTargets.get(laneId);
    if (!target) return false;
    try {
      if (groupBy === "machine") {
        if (!target.machineId) return false;   // e.g. the "no machine" lane
        if (taskIds.length === 1) {
          await reassignMachine.mutateAsync({ id: taskIds[0], machine_id: target.machineId });
        } else {
          await bulkReassignMachine.mutateAsync({ task_ids: taskIds, machine_id: target.machineId });
        }
        return true;
      }
      if (groupBy === "operator") {
        // The "— Unassigned —" lane has no operator id, and dropping there is a real
        // intent: hand the task back to the pool.
        //
        // An integer (or null). `User` is a BigAutoField while the models around it are
        // UUID-keyed, and the endpoint's serializer declared this a UUIDField — so it
        // rejected every operator id that exists, from the dropdown as well as a drag.
        const operatorId = target.operatorId;
        if (taskIds.length === 1) {
          await reassignOperator.mutateAsync({ id: taskIds[0], operator_id: operatorId });
        } else {
          await bulkReassignOperator.mutateAsync({ task_ids: taskIds, operator_id: operatorId });
        }
        return true;
      }
      // Work-orders lens: a lane IS a work order, and dragging a task between work
      // orders isn't a scheduling act. Say so — silently ignoring the drop is
      // indistinguishable from a bug, and the bar visibly lands on the other row.
      if (groupBy === "workorder") {
        toast.info("Lane changes only apply in the Machines and People views.");
      }
    } catch {
      // The hook already toasted. Fall through to the time move: the drop's horizontal
      // component is a separate intent and shouldn't be lost with the reassign.
      return false;
    }
    return false;
  }, [laneTargets, groupBy, reassignMachine, reassignOperator,
      bulkReassignMachine, bulkReassignOperator]);

  /** Did this drag actually change the time, or only the lane?
   *
   *  A drag straight down is a pure RESOURCE change, but the bar still reports a
   *  start — a pixel or two of horizontal drift becomes a move request the planner
   *  never asked for. Those requests can legitimately fail (precedence, release,
   *  horizon), so the user gets an error about a time change they didn't make while
   *  the reassign they DID make succeeds. One drag, two outcomes, and the visible
   *  result looks fine. Anything under a minute is drift, not intent. */
  const timeChanged = useCallback((taskId: string, start: Date) => {
    const t = rows.find((r) => r.id === taskId);
    if (!t) return true;   // unknown: send it and let the server decide
    return Math.abs(start.getTime() - new Date(t.start_time).getTime()) >= 60_000;
  }, [rows]);

  const onMoveTask = useCallback(async (id: string, start: Date, _end: Date | null, laneId?: string | null) => {
    const reassigned = await laneReassign(laneId, [id]);
    if (!timeChanged(id, start)) return;   // lane-only drag; the reassign already spoke
    // mutateAsync + rethrow: the bar rolls itself back when this rejects. Swallowing
    // the error left it parked at a time the server had refused.
    try {
      const res = await move.mutateAsync({ id, start_time: start.toISOString() });
      // One toast per drag: the reassign mutation reports the resource change
      // (including its eligibility warning), so the move only speaks when it's
      // the whole story.
      //
      // The rippled count matters more than the move itself. A drag can now shift a
      // dozen downstream operations, and a planner who isn't told that has to spot it
      // by eye — or worse, doesn't, and believes they moved one bar.
      const rippled = res?.rippled_count ?? 0;
      if (!reassigned) {
        toast.success(
          rippled > 0
            ? `Task moved & pinned — ${rippled} downstream operation${rippled === 1 ? "" : "s"} shifted`
            : "Task moved & pinned",
        );
      }
    } catch (e: any) {
      const why = apiErrorMessage(e) ?? "the new time wasn't allowed";
      // Say the outcome is PARTIAL. The resource change stuck and is visible on the
      // board, so an error alone reads as "nothing happened" and a success alone
      // reads as "it all worked" — neither is true.
      toast.error(reassigned
        ? `Reassigned, but kept its original time — ${why}`
        : (apiErrorMessage(e) ?? "Couldn't move the task there"));
      throw e;
    }
  }, [move, laneReassign, timeChanged]);

  // Drag a merged WO-batch bar: re-anchor all its parts to the drop time.
  const onMoveBatch = useCallback(async (id: string, start: Date, _end: Date | null, laneId?: string | null) => {
    const meta = batchMeta.get(id);
    if (!meta) return;
    const reassigned = await laneReassign(laneId, meta.taskIds);
    if (!timeChanged(meta.taskIds[0], start)) return;   // lane-only drag
    try {
      const r: any = await moveBatch.mutateAsync(
        { task_ids: meta.taskIds, start_time: start.toISOString() });
      if (!reassigned) toast.success(`Moved ${r?.moved ?? meta.count} parts & pinned`);
    } catch (e: any) {
      const why = apiErrorMessage(e) ?? "the new time wasn't allowed";
      toast.error(reassigned
        ? `Reassigned, but kept the original time — ${why}`
        : (apiErrorMessage(e) ?? "Couldn't move the batch there"));
      throw e;   // rolls the bar back
    }
  }, [moveBatch, batchMeta, laneReassign, timeChanged]);

  const toggleBatchPin = () => {
    if (!detailBatch) return;
    pinBatch.mutate(
      { task_ids: detailBatch.taskIds, is_pinned: !detailBatch.allPinned },
      {
        onSuccess: () =>
          toast.success(detailBatch.allPinned ? "Batch unpinned" : "Batch pinned"),
        onError: () => toast.error("Couldn't change the batch pin"),
      }
    );
  };

  const togglePin = (id: string) => {
    const t = rows.find((r) => r.id === id);
    if (!t) return;
    pin.mutate(
      { id, is_pinned: !t.is_pinned },
      {
        onSuccess: () => toast.success(t.is_pinned ? "Task unpinned" : "Task pinned"),
        onError: () => toast.error("Couldn't change the pin"),
      }
    );
  };

  return (
    <div ref={pageRef} className="flex h-full flex-col gap-4 p-6">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold">Production Schedule</h1>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
            {schedule ? (
              <>
                {viewingDraft && (
                  <Badge className="border-transparent bg-warning text-warning-foreground hover:bg-warning">
                    DRAFT (what-if)
                  </Badge>
                )}
                {/* Plan quality first: late orders and lateness are what a planner acts
                    on; the solver's proof of optimality follows. */}
                {kpis.lateOrders > 0 ? (
                  <Badge
                    variant="destructive"
                    title={kpis.lateCauseSummary || "Late orders — re-solve for causes"}
                  >
                    <AlarmClock className="mr-1 h-3 w-3" />
                    {plural(kpis.lateOrders, "late order")}
                  </Badge>
                ) : (
                  <Badge variant="outline" className="border-success/50 text-success">
                    No late orders
                  </Badge>
                )}
                <span>{plural(schedule.task_count, "task")}</span>
                <span>· finishes in {kpis.makespanH.toFixed(1)} h</span>
                {kpis.uncovered > 0 && (
                  <Badge variant="destructive" title="Operations (a work order's parts at one step, in one slot) that need an operator and have none">
                    {plural(kpis.uncovered, "operation")} without an operator
                  </Badge>
                )}
                {kpis.materialShort > 0 && (
                  <Badge variant="destructive">▲ {kpis.materialShort} material-short</Badge>
                )}
                {schedule.is_stale && <Badge variant="outline">stale — re-solve</Badge>}
                {/* The solver's own figures, for whoever tunes it: a planner reads the
                    line above (walk 2026-12-02: raw objective values led the header). */}
                <details className="text-xs">
                  <summary className="cursor-pointer select-none hover:text-foreground">Solver details</summary>
                  <div className="mt-1 flex flex-wrap items-center gap-2">
                <span
                  title="Priority-weighted lateness (Σ part late-minutes × the WO's priority penalty). Not a monetary value — the solver has no fiscal data."
                >
                  lateness{" "}
                  {schedule.weighted_lateness > 0
                    ? `${schedule.weighted_lateness.toLocaleString()} (priority-wtd)`
                    : "none"}
                  {schedule.stickiness_cost > 0 && (
                    <span title="What moving slushy work off the live plan cost, on the same scale — kept separate so the gap reads as plan quality.">
                      {" "}+ {schedule.stickiness_cost.toLocaleString()} for moving slushy work
                    </span>
                  )}
                </span>
                <Badge
                  variant="secondary"
                  title={
                    schedule.solver_status === "OPTIMAL"
                      ? "The solver proved this is the best possible schedule for the objective."
                      : schedule.solver_status === "QUICK"
                        ? "The optimizer ran out of time before finding a plan, so this is a quick rule-based one: machine times only — crew limits and changeovers weren't checked, and no operators are assigned. Re-solve with more time."
                      : schedule.relative_gap != null
                        ? `Time-limited: proven within ${(schedule.relative_gap * 100).toFixed(1)}% of the best possible objective.`
                        : "A feasible schedule (optimality not proven)."
                  }
                >
                  {schedule.solver_status === "QUICK" ? "Quick plan" : schedule.solver_status}
                  {schedule.solver_status === "OPTIMAL"
                    ? " · proven best"
                    : schedule.solver_status === "QUICK"
                      ? " · re-solve with more time"
                    : schedule.relative_gap != null && schedule.relative_gap > 0.0001
                      ? ` · within ${(schedule.relative_gap * 100).toFixed(schedule.relative_gap < 0.01 ? 1 : 0)}%`
                      : ""}
                </Badge>
                <span
                  title={
                    schedule.operator_solve_ms > 0
                      ? `Machine (Layer-1) phase: ${schedule.machine_solve_ms} ms · Named-operator (Layer-2) phase: ${schedule.operator_solve_ms} ms`
                      : "Single-phase machine solve — operators assigned separately via Dispatch."
                  }
                >
                  · solved in {schedule.solve_time_ms} ms
                  {schedule.operator_solve_ms > 0 && (
                    <span className="text-muted-foreground">
                      {" "}
                      (machine {schedule.machine_solve_ms} · people {schedule.operator_solve_ms} ms)
                    </span>
                  )}
                </span>
                  </div>
                </details>
              </>
            ) : (
              <span>No active schedule yet — run Solve.</span>
            )}
          </div>
        </div>
        {/* Wraps rather than clips. This row grows with the board's state — a focus
            chip, a selection counter, the draft toggle — and without wrapping the
            right-hand actions (Solve / What-if / Dispatch) simply run off the page
            on a narrower window. The search field shrinks first. */}
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <div className="relative mr-1 min-w-0 flex-1 basis-48">
            <Search className="pointer-events-none absolute left-2 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              // Short enough to show whole when the row squeezes; the full list on hover.
              placeholder="Search the board…"
              title="Search by work order, part, step, machine or operator"
              className="h-8 w-full min-w-0 pl-8"
            />
          </div>
          {focusTask && (
            <button
              type="button"
              onClick={() => setFocusId(null)}
              // Fixed height + a part number long enough to wrap = content taller than
              // the box. Keep it on one line and let the identifier truncate; the ✕
              // must not be what gets pushed out.
              className="mr-1 flex h-8 min-w-0 max-w-[10rem] items-center gap-1 whitespace-nowrap rounded-md border border-info/40 bg-info/10 px-2 text-xs text-info hover:bg-info/20"
              title={`Clear the focused job (peg lines): ${focusTask.part_erp ?? focusTask.core_number ?? "job"}`}
            >
              <span className="truncate">
                ◉ {focusTask.part_erp ?? focusTask.core_number ?? "job"}
              </span>
              <span className="shrink-0 text-muted-foreground">✕</span>
            </button>
          )}
          {selectedIds.size > 0 && (
            <div className="mr-1 flex items-center gap-1 rounded-md border border-info/40 bg-info/10 px-1.5 py-0.5">
              <span className="px-1 text-xs font-medium text-info tabular-nums">
                {selectedTaskIds.length} selected
              </span>
              {canTouch && (
                <>
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2 text-xs"
                    onClick={() => runSelected(true)}
                    disabled={batchMembership.isPending || selectedTaskIds.length < 2}
                    title="Merge the selected parts into their work-order lot(s)"
                  >
                    <Combine className="mr-1 h-3.5 w-3.5" /> Merge
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2 text-xs"
                    onClick={() => runSelected(false)}
                    disabled={batchMembership.isPending || selectedTaskIds.length < 1}
                    title="Break the selected parts into individually-scheduled bars"
                  >
                    <Split className="mr-1 h-3.5 w-3.5" /> Break
                  </Button>
                  <span className="mx-0.5 h-4 w-px bg-info/30" />
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2 text-xs"
                    onClick={() => runSelectedPin(true)}
                    disabled={pinBatch.isPending || selectedTaskIds.length < 1}
                    title="Pin the selected parts so the solver keeps them in place"
                  >
                    <Pin className="mr-1 h-3.5 w-3.5" /> Pin
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2 text-xs"
                    onClick={() => runSelectedPin(false)}
                    disabled={pinBatch.isPending || selectedTaskIds.length < 1}
                    title="Unpin the selected parts so the solver can reschedule them"
                  >
                    <PinOff className="mr-1 h-3.5 w-3.5" /> Unpin
                  </Button>
                  <span className="mx-0.5 h-4 w-px bg-info/30" />
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2 text-xs"
                    onClick={() => setBulkReassignOpen(true)}
                    disabled={selectedTaskIds.length < 1}
                    title="Set a machine and/or operator for all selected tasks"
                  >
                    <ArrowLeftRight className="mr-1 h-3.5 w-3.5" /> Reassign…
                  </Button>
                </>
              )}
              <Button
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs text-muted-foreground"
                onClick={clearSelection}
              >
                ✕
              </Button>
            </div>
          )}
          <div className="mr-1 flex items-center rounded-md border p-0.5">
            {([
              ["machine", "Machines"],
              ["operator", "People"],
              ["workorder", "Work orders"],
            ] as const).map(([mode, label]) => (
              <Button
                key={mode}
                variant={groupBy === mode && !showPlanVsActual ? "secondary" : "ghost"}
                size="sm"
                className="h-7 px-2 text-xs"
                onClick={() => { setGroupBy(mode); leavePlanVsActual(); }}
              >
                {label}
              </Button>
            ))}
            <Button
              variant={showPlanVsActual ? "secondary" : "ghost"}
              size="sm"
              className="h-7 px-2 text-xs"
              disabled={viewingDraft}
              title={viewingDraft
                ? "Plan vs actual compares the live schedule with what happened — switch to Live."
                : "What happened against the plan, the last 7 days"}
              onClick={() => {
                enterPlanVsActual();
                if (groupBy === "workorder") setGroupBy("machine");
              }}
            >
              Plan vs actual
            </Button>
          </div>
          {showPlanVsActual && (
            <div className="mr-1 flex items-center rounded-md border p-0.5">
              {([["machine", "By machine"], ["operator", "By person"]] as const).map(([mode, label]) => (
                <Button
                  key={mode}
                  variant={groupBy === mode ? "secondary" : "ghost"}
                  size="sm"
                  className="h-7 px-2 text-xs"
                  onClick={() => setGroupBy(mode)}
                >
                  {label}
                </Button>
              ))}
            </div>
          )}
          <div className="mr-1 flex items-center gap-1 rounded-md border px-1" title="Ctrl/⌘ + scroll, or pinch, to zoom">
            <Button variant="ghost" size="icon" className="h-7 w-7" aria-label="Zoom out" onClick={() => nudgeZoom(-1)}>
              <ZoomOut className="h-4 w-4" />
            </Button>
            {/* The level doubles as the reset: click it to return to the default. */}
            <button type="button" className="w-12 rounded text-center text-xs tabular-nums text-muted-foreground hover:bg-accent hover:text-foreground"
              aria-label={`Zoom ${zoom}%. Reset to ${ZOOM_DEFAULT}%`} title={`Reset zoom to ${ZOOM_DEFAULT}%`}
              onClick={resetZoom}>
              {zoom}%
            </button>
            <Button variant="ghost" size="icon" className="h-7 w-7" aria-label="Zoom in" onClick={() => nudgeZoom(1)}>
              <ZoomIn className="h-4 w-4" />
            </Button>
          </div>
          {draft && (
            <div className="mr-1 flex items-center rounded-md border p-0.5">
              {(["live", "draft"] as const).map((m) => (
                <Button
                  key={m}
                  variant={viewMode === m ? "secondary" : "ghost"}
                  size="sm"
                  className="h-7 px-2 text-xs capitalize"
                  onClick={() => setViewMode(m)}
                >
                  {m}
                </Button>
              ))}
            </div>
          )}
          <Button
            variant={unscheduledCount > 0 ? "outline" : "ghost"}
            size="sm"
            className="h-9"
            title="Open work the board isn't showing, and why"
            onClick={() => setUnscheduledOpen(true)}
          >
            <HelpCircle className="mr-1 h-4 w-4" />
            Not scheduled
            {unscheduledCount > 0 && (
              <Badge variant="secondary" className="ml-1.5 h-5 px-1.5 tabular-nums">
                {unscheduledCount}
              </Badge>
            )}
          </Button>
          {/* Under manual release the planner's primary act is choosing which existing
              work goes on the board, not raising new orders — so the queue takes the
              slot and "New work order" moves inside it. Under auto there is no queue
              (everything open is already schedulable), so the create button stands. */}
          {canPlanWo && (manualRelease ? (
            // Outline: Solve is the board's one primary action (walk 2026-12-02); the
            // queue count badge carries the "something waiting" signal.
            <Button
              variant="outline"
              size="sm"
              className="h-9"
              title="Release work orders onto the schedule"
              onClick={() => setPullInOpen(true)}
            >
              <Inbox className="mr-1 h-4 w-4" />
              Pull in work
              {releaseQueueCount > 0 && (
                <Badge variant="secondary" className="ml-1.5 h-5 px-1.5 tabular-nums">
                  {releaseQueueCount}
                </Badge>
              )}
            </Button>
          ) : (
            <Button
              variant="outline"
              size="sm"
              className="h-9"
              title="Create a new work order"
              onClick={() => setNewWoOpen(true)}
            >
              <Plus className="mr-1 h-4 w-4" /> New WO
            </Button>
          ))}
          {canConfig && (
            <Button
              variant="ghost"
              size="icon"
              className="h-9 w-9"
              title="Scheduling settings"
              onClick={() => setSettingsOpen(true)}
            >
              <Settings className="h-4 w-4" />
            </Button>
          )}
          {/* Undo sits with the edit actions, not the solve actions: it reverses what a
              planner did by hand, not what the solver decided. Shown whenever they can
              touch the board — a cascade with no way back is the thing that makes
              direct manipulation frightening. */}
          {canTouch && (
            <Button
              variant="outline"
              onClick={() => undoEdit.mutate()}
              disabled={undoEdit.isPending}
              title="Undo the last change made on the board — a move (with everything it pushed), pin, machine or operator change, merge or split"
            >
              <Undo2 className="mr-1 h-4 w-4" />
              Undo
            </Button>
          )}
          {canSolve && (
            <>
              <Button onClick={solve.run} disabled={solve.isRunning || solveDraft.isRunning || dispatch.isRunning}>
                {solve.isRunning ? "Solving…" : "Solve"}
              </Button>
              <Button
                variant="outline"
                onClick={solveDraft.run}
                disabled={solveDraft.isRunning || solve.isRunning || dispatch.isRunning}
                title="Explore a what-if without touching the live schedule"
              >
                {solveDraft.isRunning ? "Solving…" : "What-if"}
              </Button>
            </>
          )}
          {canTouch && (
            <Button
              variant="secondary"
              // Dispatch hands work to named operators on the floor — it goes out to their
              // queues, so it confirms first (Scheduler walk: it ran on a stray click).
              onClick={async () => {
                if (await confirmAction({
                  title: "Dispatch now?",
                  description: "Dispatch assigns operators to the live plan's operations and puts the work in their queues. Dispatch now?",
                  confirmLabel: "Dispatch",
                })) {
                  dispatch.run();
                }
              }}
              disabled={dispatch.isRunning || solve.isRunning || solveDraft.isRunning || !live}
            >
              {dispatch.isRunning ? "Dispatching…" : "Dispatch"}
            </Button>
          )}
        </div>
      </header>

      {dispatchResult && (
        <div className="flex flex-wrap items-center gap-2 rounded-md border bg-muted/40 px-3 py-2 text-sm" role="status">
          <span>
            Dispatch assigned <b>{dispatchResult.covered}</b> of {dispatchResult.attended} operations.
          </span>
          {dispatchResult.uncovered > 0 && (
            <>
              <span className="text-destructive">
                {dispatchResult.uncovered} have no qualified operator free.
              </span>
              <Button size="sm" variant="link" className="h-auto p-0"
                      onClick={() => setGroupBy("operator")}>
                Show them in People (— Unassigned —)
              </Button>
            </>
          )}
          <Button size="sm" variant="ghost" className="ml-auto h-6 px-2" onClick={() => setDispatchResult(null)}
                  aria-label="Dismiss dispatch summary">
            ✕
          </Button>
        </div>
      )}

      {/* A what-if committed by mistake: one step back to the plan it replaced. */}
      {!draft && canSolve && live?.superseded && (
        <div className="flex flex-wrap items-center gap-2 rounded-md border px-3 py-2 text-sm text-muted-foreground">
          This plan was committed from a what-if.
          <ReasonActionButton
            label="Restore the previous plan" variant="ghost"
            title="Restore the plan this one replaced"
            description={<>The previous live plan goes live again, and this one goes back to being a draft you can
              review, commit or discard. One step back only. Your reason is kept on the schedule.</>}
            placeholder="Why — e.g. committed the wrong scenario"
            done="Previous plan restored — the committed one is a draft again."
            run={(reason) => api.api_Schedules_restore_previous_create({ reason })}
          />
        </div>
      )}

      {draft && (
        <DraftCompareBar
          compare={compareQuery.data as CompareResult | undefined}
          canDecide={canSolve}
          committing={commitDraft.isPending}
          discarding={discardDraft.isPending}
          onCommit={() =>
            commitDraft.mutate(undefined, {
              onSuccess: () => {
                setViewMode("live");
                toast.success("Draft committed — now the live schedule");
              },
              onError: () => toast.error("Couldn't commit the draft"),
            })
          }
          onDiscard={() =>
            discardDraft.mutate(undefined, {
              onSuccess: () => {
                setViewMode("live");
                toast.success("Draft discarded");
              },
              onError: () => toast.error("Couldn't discard the draft"),
            })
          }
        />
      )}

      {/* Above the plan-quality warnings on purpose: "this board is mid-refresh" changes
          how you read everything below it, including those warnings. */}
      <ActiveRunBanner />

      {/* A later solve found no plan. It didn't replace this one — the floor keeps
          working to the last good plan — so say what failed beside it. */}
      {schedule?.last_failed_solve && (
        <div className="flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-destructive" />
          <div>
            <p className="font-medium">
              The solve at {formatDateTime(schedule.last_failed_solve.solved_at)} found no plan,
              so this earlier plan is still the one in use.
            </p>
            <p className="text-xs text-muted-foreground">{schedule.last_failed_solve.reason}</p>
          </div>
        </div>
      )}

      {schedule && (schedule.frozen_freed ?? []).length > 0 && (
        // Frozen work is held exactly; these couldn't happen where they were, so they
        // were re-planned. A released pin is no longer pinned — say so.
        <details className="rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-sm text-foreground">
          <summary className="cursor-pointer">
            {(() => {
              // An operator change keeps the slot; only the rest were re-planned.
              const changed = schedule.frozen_freed.filter((f) => f.reason_code === "operator_changed").length;
              const replanned = schedule.frozen_freed.length - changed;
              return [
                replanned > 0 ? `${replanned} frozen task(s) re-planned` : null,
                changed > 0 ? `${changed} held task(s) changed operator` : null,
                schedule.frozen_kept > 0 ? `${schedule.frozen_kept} held` : null,
              ].filter(Boolean).join(" · ");
            })()}
          </summary>
          <ul className="mt-1.5 space-y-0.5 text-xs">
            {schedule.frozen_freed.map((f, i) => (
              <li key={`${f.part}-${f.step}-${i}`}>
                {f.was_pinned ? "📌 pin released: " : ""}
                <span className="font-medium">{f.part}</span> {f.step} — {f.reason}
              </li>
            ))}
          </ul>
        </details>
      )}

      {schedule && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 px-1 text-xs text-muted-foreground">
          <span
            className="flex items-center gap-1.5"
            title="Solver time-fence. Frozen work is locked — it moves only when it can no longer happen where it is, and the board lists those. Slushy work stays put unless moving it saves lateness. Liquid is fully re-plannable."
          >
            <span className="font-medium text-foreground">Fence:</span>
            {Object.values(FENCE).map((z) => (
              <span key={z.name} className="flex items-center gap-1">
                <span
                  className="inline-block h-2.5 w-2.5 rounded-sm"
                  style={{ backgroundColor: z.color }}
                />
                {z.name === "Frozen" && schedConfig
                  ? `Frozen: next ${schedConfig.frozen_zone_days} day${schedConfig.frozen_zone_days === 1 ? "" : "s"} (locked)`
                  : z.name === "Slushy" && schedConfig
                    ? `Slushy: to day ${(schedConfig.frozen_zone_days ?? 0) + (schedConfig.slushy_zone_days ?? 0)}`
                    : z.name === "Liquid" && schedConfig
                      ? `Liquid: plans ${schedConfig.horizon_days} days out`
                      : z.name}
              </span>
            ))}
            {canConfig && (
              <button type="button" className="underline underline-offset-2" onClick={() => setSettingsOpen(true)}>
                change
              </button>
            )}
          </span>
          <span className="text-border">|</span>
          <span className="flex items-center gap-1" title="Planner lock: a task the planner pinned so the solver must keep it fixed. Independent of the fence zone.">
            <span className="font-medium text-foreground">📌 Pinned</span>
            <span>= planner lock</span>
          </span>
          <span className="flex items-center gap-1" title="The task is scheduled to finish after its due date.">
            <span className="inline-flex items-center gap-1 font-medium text-foreground"><AlarmClock className="h-3 w-3" /> Late</span>
          </span>
          <span className="flex items-center gap-1" title="A purchased component this op consumes is short on hand with no known incoming receipt date.">
            <span className="font-medium text-foreground">▲ Material short</span>
          </span>
          <span className="flex items-center gap-1" title="This operation was running when the schedule was solved — pinned at 'now' with only its remaining time.">
            <span className="font-medium text-foreground">▶ Running</span>
          </span>
          <span className="flex items-center gap-1" title="A make-up / replacement part, spawned to cover scrap and keep the work order on track for its ordered good count.">
            <span className="font-medium text-foreground">⟳ Make-up</span>
          </span>
          <span className="text-border">|</span>
          <span title="Hold ⌘ (or Ctrl) and click bars to select several, then Merge or Break them together.">
            <kbd className="rounded border bg-muted px-1 font-sans text-[10px]">⌘</kbd>/
            <kbd className="rounded border bg-muted px-1 font-sans text-[10px]">Ctrl</kbd>-click to
            multi-select
          </span>
        </div>
      )}

      {/* Board state machine. A failed request (dev-server reset / 500) must read
          as "couldn't load — retry", NOT as an empty board — the old `!schedule
          ? null` silently blanked the Gantt on every transient failure. Order:
          draft errors (when viewing draft) → schedule errors → no schedule →
          task errors → loading → empty → the board. */}
      {viewMode === "draft" && draftQuery.isError ? (
        <BoardStatus
          icon={AlertTriangle}
          title="Couldn't load the draft"
          message="The request failed — the backend may have reset the connection. Retry, or switch back to the live schedule."
          onRetry={() => draftQuery.refetch()}
          retrying={draftQuery.isFetching}
        />
      ) : current.isError ? (
        <BoardStatus
          icon={AlertTriangle}
          title="Couldn't load the schedule"
          message="The request failed — check the backend is running, then retry."
          onRetry={() => current.refetch()}
          retrying={current.isFetching}
        />
      ) : current.isLoading ? (
        <BoardStatus title="Loading schedule…" />
      ) : !schedule ? (
        <BoardStatus
          title="No schedule yet"
          message={canSolve
            ? "Run the solver to generate a production schedule."
            : "No schedule has been solved yet."}
          actionLabel={canSolve ? "Solve" : undefined}
          onAction={canSolve ? () => solve.run() : undefined}
        />
      ) : tasksQuery.isError ? (
        <BoardStatus
          icon={AlertTriangle}
          title="Couldn't load the tasks"
          message="The schedule loaded but its tasks didn't — the connection may have reset. Retry."
          onRetry={() => tasksQuery.refetch()}
          retrying={tasksQuery.isFetching}
        />
      ) : tasksQuery.isLoading ? (
        <BoardStatus title="Loading tasks…" />
      ) : showPlanVsActual ? (
        <PlanVsActualView
          liveTasks={allRows}
          groupBy={groupBy === "operator" ? "operator" : "machine"}
          zoom={zoom}
        />
      ) : rows.length === 0 ? (
        // An empty board with no reason is the worst thing the scheduler can show.
        // When the solve came back infeasible the backend explains why (usually more
        // work than the window holds, naming the short resource) — lead with that.
        <BoardStatus
          icon={AlertTriangle}
          title={
            infeasibleReason
              ? "No plan could be produced"
              : "This schedule has no tasks."
          }
          message={infeasibleReason || undefined}
          actionLabel={infeasibleReason && canConfig ? "Scheduling settings" : undefined}
          onAction={
            infeasibleReason && canConfig ? () => setSettingsOpen(true) : undefined
          }
        />
      ) : (
        <GanttProvider
          range="hourly"
          zoom={zoom}
          boundStart={horizonStart!}
          boundEnd={horizonEnd!}
          className="min-h-0 flex-1 rounded-lg border"
        >
          <GanttSidebar title="Machine" aside="Load">
            {groups.map((g) => {
              const isExpanded = expanded.has(g.machine);
              return (
                <div key={g.machine}>
                  {/* Resource header row — click to expand into one-task-per-row detail. */}
                  <button
                    type="button"
                    onClick={() => toggleExpand(g.machine)}
                    className="flex w-full items-center gap-2 p-2.5 text-left font-medium text-muted-foreground text-xs hover:bg-secondary/50"
                    style={{ height: "var(--gantt-row-height)" }}
                    title={isExpanded ? "Collapse lane" : "Expand lane"}
                  >
                    <ChevronRight
                      className={`h-3.5 w-3.5 shrink-0 transition-transform ${isExpanded ? "rotate-90" : ""}`}
                    />
                    <span className="flex-1 truncate">{g.machine}</span>
                    {/* A lane that's purely outside processing has no shop load to show —
                        label it as vendor time so an empty load bar doesn't read as idle. */}
                    {g.loadMinutes === 0 && g.ospTasks > 0 ? (
                      <span
                        className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-[10px] font-normal"
                        title={`${g.ospTasks} part-op(s) at an outside vendor — elapsed turnaround, not shop capacity`}
                      >
                        <Truck className="mr-1 inline h-3 w-3" />at vendor
                      </span>
                    ) : (
                      loadBar(g.loadMinutes)
                    )}
                  </button>
                  {isExpanded && (
                    <div className="divide-y divide-border/50">
                      {g.features.map((f) => (
                        // Row click scrolls to the task (built-in); it does NOT pin or
                        // open the detail — click the bar for that.
                        <GanttSidebarItem key={f.id} feature={f} />
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
          </GanttSidebar>
          <GanttTimeline>
            <GanttHeader />
            {shiftWindows.length > 0 && (
              <GanttShiftBands
                windows={shiftWindows}
                rangeStart={horizonStart!}
                rangeEnd={horizonEnd!}
              />
            )}
            <GanttFeatureList>
              {groups.map((g) =>
                expanded.has(g.machine) ? (
                  // data-gantt-lane: the drop target for drag-to-reassign. The bar
                  // primitive hit-tests the pointer against these, so a lane is only
                  // a reassignment target while it is on screen as a row.
                  <div key={g.machine} data-gantt-lane={g.machine}>
                    <GanttFeatureListGroup>
                      {g.features.map((f) => (
                        <GanttFeatureItem key={f.id} {...f} {...barProps(f)} />
                      ))}
                    </GanttFeatureListGroup>
                  </div>
                ) : (
                  // Collapsed: all of this resource's bars on ONE packed lane row.
                  // They never overlap (machine/operator/part runs one thing at a time).
                  <div
                    key={g.machine}
                    data-gantt-lane={g.machine}
                    className="relative w-max min-w-full py-0.5"
                    style={{ height: "var(--gantt-row-height)" }}
                  >
                    {g.batches.filter(inWindow).map((f) => (
                      <GanttFeatureItem key={f.id} {...f} {...laneBarProps(f)} bare />
                    ))}
                  </div>
                )
              )}
            </GanttFeatureList>
            <GanttPegLines ids={pegIds} revision={tasksQuery.dataUpdatedAt} />
            <GanttToday />
          </GanttTimeline>
        </GanttProvider>
      )}

      <Dialog open={detailTask != null} onOpenChange={(o) => !o && setDetailId(null)}>
        <DialogContent className="sm:max-w-md">
          {detailTask && (
            <>
              <DialogHeader>
                <DialogTitle className="flex items-center gap-2">
                  <span>
                    {detailTask.part_erp ?? detailTask.core_number ?? "Task"} ·{" "}
                    {detailTask.step_name}
                  </span>
                  {detailTask.is_late && <Badge variant="destructive"><AlarmClock className="h-3 w-3" /> Late</Badge>}
                </DialogTitle>
              </DialogHeader>
              <dl className="grid grid-cols-[7rem_1fr] gap-y-1.5 text-sm">
                <dt className="text-muted-foreground">Work order</dt>
                <dd>{detailTask.work_order ?? "—"}</dd>
                <dt className="text-muted-foreground">Due date</dt>
                <dd className={detailTask.is_late ? "text-destructive" : undefined}>
                  {formatDate(detailTask.due_date, "— none —")}
                </dd>
                {detailTask.is_late && detailTask.late_cause && (
                  <>
                    <dt className="text-muted-foreground" title="Heuristic binding constraint that makes this operation late.">Why late</dt>
                    <dd className="text-destructive">{detailTask.late_cause}</dd>
                  </>
                )}
                <dt className="text-muted-foreground">Machine</dt>
                <dd>{detailTask.machine_name ?? "— none —"}</dd>
                <dt className="text-muted-foreground">Work center</dt>
                <dd>{detailTask.work_center ?? "—"}</dd>
                <dt className="text-muted-foreground">Operator</dt>
                <dd>
                  {detailTask.operator_name ??
                    (detailTask.requires_operator ? "⚠ uncovered" : "— unattended —")}
                </dd>
                <dt className="text-muted-foreground">Start</dt>
                <dd>{formatDateTime(detailTask.start_time)}</dd>
                <dt className="text-muted-foreground">End</dt>
                <dd>{formatDateTime(detailTask.end_time)}</dd>
                {(detailTask.actual_start || detailTask.actual_end) && (
                  <>
                    <dt className="text-muted-foreground" title="Real start/finish captured from the shop floor (planned vs actual).">Actual</dt>
                    <dd>
                      {formatDateTime(detailTask.actual_start)}
                      {" → "}
                      {formatDateTime(detailTask.actual_end, "in progress")}
                      {detailTask.actual_end && (() => {
                        const deltaMin = Math.round(
                          (new Date(detailTask.actual_end).getTime() - new Date(detailTask.end_time).getTime()) / 60000);
                        if (deltaMin === 0) return <span className="text-muted-foreground"> (on plan)</span>;
                        const late = deltaMin > 0;
                        return (
                          <span className={late ? "text-destructive" : "text-success"}>
                            {" "}({Math.abs(deltaMin)} min {late ? "late" : "early"} vs plan)
                          </span>
                        );
                      })()}
                    </dd>
                  </>
                )}
                <dt className="text-muted-foreground" title="Solver time-fence: how free the solver is to reschedule this task.">Fence zone</dt>
                <dd className="flex items-center gap-1.5">
                  <span
                    className="inline-block h-2.5 w-2.5 rounded-sm"
                    style={{ backgroundColor: (FENCE[detailTask.fence_zone] ?? FENCE.liquid).color }}
                  />
                  <span className="capitalize">{detailTask.fence_zone}</span>
                </dd>
                {detailTask.in_progress && (
                  <>
                    <dt className="text-muted-foreground" title="This operation was running when the schedule was solved — locked at 'now' with only its remaining time.">Status</dt>
                    <dd className="text-info">
                      ▶ Running (~{Math.max(0, Math.round((new Date(detailTask.end_time).getTime() - Date.now()) / 60000))} min left)
                    </dd>
                  </>
                )}
                <dt className="text-muted-foreground" title="Planner lock — independent of the solver fence zone.">Planner pin</dt>
                <dd>{detailTask.is_pinned ? "📌 Pinned" : "Not pinned"}</dd>
                <dt className="text-muted-foreground" title="Purchased-component availability for this operation (buy-side).">Material</dt>
                <dd className={detailTask.material_shortage ? "text-destructive" : undefined}>
                  {detailTask.material_detail
                    ? `${detailTask.material_shortage ? "▲ " : "⏳ "}${detailTask.material_detail}`
                    : "OK"}
                </dd>
              </dl>
              {canTouch && detailTask.part_erp && !detailFixed && (
                <TaskReassignControls
                  taskId={detailTask.id}
                  machineId={detailTask.machine}
                  operatorId={(detailTask.operator_id ?? detailTask.assigned_operator) == null
                    ? null : String(detailTask.operator_id ?? detailTask.assigned_operator)}
                  operatorName={detailTask.operator_name}
                />
              )}
              <DialogFooter className="flex-wrap gap-2 sm:justify-between">
                <div className="flex min-w-0 flex-wrap gap-2">
                  {canTouch && !detailFixed && (
                    <Button
                      variant="outline"
                      onClick={() => runBatch([detailTask.id], true, () => setDetailId(null))}
                      disabled={batchMembership.isPending}
                      title="Fold this part back into its work-order lot so it batches with its siblings"
                    >
                      <Combine className="mr-1 h-4 w-4" /> Merge into batch
                    </Button>
                  )}
                  {canPlanWo && detailTask.work_order_id && (
                    <Button
                      variant="outline"
                      onClick={() => { setEditWoId(detailTask.work_order_id); setDetailId(null); }}
                      title="Edit this work order's priority, dates, and quantity"
                    >
                      Edit WO
                    </Button>
                  )}
                </div>
                {canTouch && (
                  <Button
                    variant={detailTask.is_pinned ? "secondary" : "default"}
                    onClick={() => togglePin(detailTask.id)}
                    disabled={pin.isPending}
                  >
                    {detailTask.is_pinned ? (
                      <>
                        <PinOff className="mr-1 h-4 w-4" /> Unpin
                      </>
                    ) : (
                      <>
                        <Pin className="mr-1 h-4 w-4" /> Pin
                      </>
                    )}
                  </Button>
                )}
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>

      {/* Merged work-order batch (a WO's parts at one operation on this lane). */}
      <Dialog open={detailBatch != null} onOpenChange={(o) => !o && setDetailBatchId(null)}>
        <DialogContent className="sm:max-w-md">
          {detailBatch && (
            <>
              <DialogHeader>
                <DialogTitle className="flex items-center gap-2">
                  <span>
                    {detailBatch.work_order ?? "Work order"} · {detailBatch.step_name}
                  </span>
                  <Badge variant="secondary">{detailBatch.count} parts</Badge>
                  {detailBatch.anyLate && <Badge variant="destructive"><AlarmClock className="h-3 w-3" /> Late</Badge>}
                </DialogTitle>
              </DialogHeader>
              <dl className="grid grid-cols-[7rem_1fr] gap-y-1.5 text-sm">
                <dt className="text-muted-foreground">Operation</dt>
                <dd>{detailBatch.step_name ?? "—"}</dd>
                <dt className="text-muted-foreground">Machine</dt>
                <dd>{detailBatch.machine_name ?? "— none —"}</dd>
                <dt className="text-muted-foreground">Work center</dt>
                <dd>{detailBatch.work_center ?? "—"}</dd>
                <dt className="text-muted-foreground">Parts</dt>
                <dd>{detailBatch.count} (pinned: {detailBatch.allPinned ? "all" : "some/none"})</dd>
                <dt className="text-muted-foreground">Batch start</dt>
                <dd>{formatDateTime(detailBatch.startAt)}</dd>
                <dt className="text-muted-foreground">Batch end</dt>
                <dd>{formatDateTime(detailBatch.endAt)}</dd>
              </dl>
              <p className="text-xs text-muted-foreground">
                Drag the batch bar to re-anchor all {detailBatch.count} parts; expand the
                lane (▸) to move or pin individual parts.
              </p>
              <DialogFooter className="flex-wrap gap-2 sm:justify-between">
                <div className="flex min-w-0 flex-wrap gap-2">
                  {canTouch && !batchFixed && (
                    <>
                      <Button
                        variant="outline"
                        onClick={() => runBatch(detailBatch.taskIds, false, () => setDetailBatchId(null))}
                        disabled={batchMembership.isPending}
                        title="Break this batch into individually-schedulable parts"
                      >
                        <Split className="mr-1 h-4 w-4" /> Break apart
                      </Button>
                      <Button
                        variant="outline"
                        onClick={() => runBatch(detailBatch.taskIds, true, () => setDetailBatchId(null))}
                        disabled={batchMembership.isPending}
                        title="Fold these parts back into their work-order lot, combining with the rest of the batch"
                      >
                        <Combine className="mr-1 h-4 w-4" /> Merge into batch
                      </Button>
                    </>
                  )}
                  {canPlanWo && detailBatch.work_order_id && (
                    <Button
                      variant="outline"
                      onClick={() => { setEditWoId(detailBatch.work_order_id); setDetailBatchId(null); }}
                      title="Edit this work order's priority, dates, and quantity"
                    >
                      Edit WO
                    </Button>
                  )}
                </div>
                {canTouch && (<Button
                  variant={detailBatch.allPinned ? "secondary" : "default"}
                  onClick={toggleBatchPin}
                  disabled={pinBatch.isPending}
                >
                  {detailBatch.allPinned ? (
                    <>
                      <PinOff className="mr-1 h-4 w-4" /> Unpin all
                    </>
                  ) : (
                    <>
                      <Pin className="mr-1 h-4 w-4" /> Pin all
                    </>
                  )}
                </Button>)}
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>

      <SchedulingSettingsDialog open={settingsOpen} onOpenChange={setSettingsOpen} />
      <NewWorkOrderDialog open={newWoOpen} onOpenChange={setNewWoOpen} />
      <PullInWorkDialog
        open={pullInOpen}
        onOpenChange={setPullInOpen}
        onNewWorkOrder={() => { setPullInOpen(false); setNewWoOpen(true); }}
      />

      <UnscheduledPanel
        open={unscheduledOpen}
        onOpenChange={setUnscheduledOpen}
        onOpenWorkOrder={(id) => { setUnscheduledOpen(false); setEditWoId(id); }}
      />

      <EditWorkOrderDialog workOrderId={editWoId} onOpenChange={(o) => !o && setEditWoId(null)} />
      <BulkReassignDialog
        open={bulkReassignOpen}
        onOpenChange={setBulkReassignOpen}
        taskIds={selectedTaskIds}
        repTaskId={selectedTaskIds[0] ?? null}
        onDone={clearSelection}
      />
    </div>
  );
}

export default SchedulingGanttPage;
