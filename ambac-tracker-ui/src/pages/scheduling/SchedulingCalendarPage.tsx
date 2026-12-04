/** Scheduling calendar (/production/calendar).
 *
 * Authors the non-working time the solver honors:
 *  - Plant closures (PlantCalendarException) — dated, plant-wide (blocks machines
 *    AND operators): holidays, shutdowns, inventory days.
 *  - Labor blocks (LaborCalendarBlock) — operators only: PTO / sick / training /
 *    meetings / breaks, one-off or weekly, company-wide or per person.
 *
 * One-off items render on the kibo-ui month grid; click a day (or several) to seed
 * the Add dialog with that date range. Weekly blocks live in the side list. The
 * side lists manage/delete everything.
 */
import { useMemo, useState } from "react";
import { eachDayOfInterval, endOfDay, format, isSameDay, startOfDay } from "date-fns";
import { Trash2 } from "lucide-react";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle, AlertDialogTrigger,
} from "@/components/ui/alert-dialog";

import {
  CalendarBody,
  CalendarDate,
  CalendarDatePagination,
  CalendarDatePicker,
  CalendarHeader,
  CalendarItem,
  CalendarMonthPicker,
  CalendarProvider,
  CalendarYearPicker,
  useCalendarMonth,
  useCalendarYear,
  type Feature,
} from "@/components/kibo-ui/calendar";
import { CrewWallChart, type WallBand, type WallRow } from "@/components/scheduling/CrewWallChart";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from "@/components/ui/select";
import {
  usePlantClosures, useLaborBlocks, useCreatePlantClosure, useDeletePlantClosure,
  useCreateLaborBlock, useDeleteLaborBlock, useOvertimeWindows, useCreateOvertime,
  useDeleteOvertime, type PlantClosure, type LaborBlock, type Overtime,
} from "@/hooks/useCalendar";
import { useRetrieveUsers } from "@/hooks/useRetrieveUsers";
import { scheduleCrewOptions, useShifts } from "@/hooks/useScheduling";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { useAuthUser } from "@/hooks/useAuthUser";
import { queryOptions, useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { DataIOButtons } from "@/components/data-io-buttons";
import { enumLabel, formatDate, formatDateRange } from "@/lib/date-only";

// Work centers + memberships back the WC filter (station membership → people).
const calendarWorkCentersOptions = () =>
  queryOptions({
    queryKey: ["work-centers", "calendar-filter"] as const,
    queryFn: () => api.api_WorkCenters_list({ queries: { limit: 100 } }) as Promise<{
      results?: Array<{ id: string; code: string; name: string }>
    }>,
  });

const calendarMembershipsOptions = (enabled: boolean) =>
  queryOptions({
    queryKey: ["userwc-memberships", "calendar-filter"] as const,
    enabled,
    queryFn: () => api.api_UserWorkCenterMemberships_list({
      queries: { limit: 500 },
    }) as Promise<{ results?: Array<{ user: number; work_center: string }> }>,
  });

const KIND_COLOR: Record<string, string> = {
  // Named theme tokens (index.css --cal-*): a categorical set, kept as distinct hues.
  // closures
  HOLIDAY: "var(--cal-holiday)", SHUTDOWN: "var(--cal-shutdown)", INVENTORY: "var(--cal-inventory)",
  // labor blocks. PTO and sick are one leave colour: both are "person out", the label
  // says which, and two oranges didn't tell apart at dot size.
  PTO: "var(--cal-pto)", SICK: "var(--cal-pto)", TRAINING: "var(--cal-training)",
  MEETING: "var(--cal-meeting)", BREAK: "var(--cal-break)", OTHER: "var(--cal-other)",
  // additive
  OVERTIME: "var(--cal-overtime)",
  // company-lens net-headcount corner badge ("13/15") — variance coloring:
  // muted when fully staffed, amber when short, red when badly short (<80%).
  // The drill-down (crew/person lens or day click) carries the names.
  // Theme tokens (index.css): the badge is text on the cell, and one hex was dim on
  // the dark theme. Fuchsia, light then deep: amber/red read as PTO/Closure.
  HEADCOUNT_OK: "var(--cal-headcount-ok)",
  HEADCOUNT_LOW: "var(--cal-headcount-low)",
  HEADCOUNT_CRIT: "var(--cal-headcount-crit)",
};
const CLOSURE_KINDS = new Set(["HOLIDAY", "SHUTDOWN", "INVENTORY"]);
// The headcount chip: a 12% tint with coloured text, and "very short" a solid chip,
// so the two fuchsias differ by weight as well as shade. One function for the cell
// and its legend swatch.
const headcountChipStyle = (status: string) => status === "HEADCOUNT_CRIT"
  ? { color: "var(--background)", backgroundColor: KIND_COLOR[status] }
  // color-mix, not a hex alpha suffix: the colour is a theme var.
  : { color: KIND_COLOR[status], backgroundColor: `color-mix(in oklch, ${KIND_COLOR[status]} 12%, transparent)` };
// The legend's names, one per KIND_COLOR key: the legend is built from KIND_COLOR, so
// every colour drawn has a key (shutdown and inventory had none).
const KIND_LABEL: Record<keyof typeof KIND_COLOR, string> = {
  HOLIDAY: "Holiday", SHUTDOWN: "Shutdown", INVENTORY: "Inventory",
  PTO: "Leave (PTO, sick)", SICK: "Sick", TRAINING: "Training", MEETING: "Meeting", BREAK: "Break", OTHER: "Other",
  OVERTIME: "Overtime",
  HEADCOUNT_OK: "Headcount (in/rostered)", HEADCOUNT_LOW: "Short (1 out, or 80%+ in)",
  HEADCOUNT_CRIT: "Very short (under 80% in)",
};
// Day numbering follows the MODEL/solver convention: 0=Monday .. 6=Sunday
// (Python `date.weekday()`), matching Shift.days_of_week and the shifts tab.
// NOT JavaScript's getDay() (0=Sunday) — using that here once shifted every
// FE-authored weekly block a day off in the solver.
const DOW = [
  { n: "0", label: "Mon" }, { n: "1", label: "Tue" }, { n: "2", label: "Wed" },
  { n: "3", label: "Thu" }, { n: "4", label: "Fri" }, { n: "5", label: "Sat" },
  { n: "6", label: "Sun" },
];
const dayKey = (d: Date) => format(d, "yyyy-MM-dd");

// Expand a dated [start, end] span into one Feature per covered calendar day, so a
// multi-day closure/absence shows on every day it spans (kibo-ui places a feature on
// its end day only).
function spanFeatures(id: string, name: string, kind: string, startISO: string, endISO: string): Feature[] {
  const start = new Date(startISO);
  const end = new Date(endISO);
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime()) || end < start) return [];
  const color = KIND_COLOR[kind] ?? KIND_COLOR.OTHER;
  return eachDayOfInterval({ start: startOfDay(start), end: startOfDay(end) }).map((d, i) => ({
    id: `${id}-${i}`,
    name,
    startAt: d,
    endAt: d,
    status: { id: kind, name: enumLabel(kind), color },
  }));
}

type AddState = {
  open: boolean;
  type: "closure" | "labor" | "overtime";
  // closure
  closureName: string;
  // The contract's enum, not a bare string: as a string an invalid kind
  // compiled and was rejected by the client at runtime.
  closureKind: NonNullable<Parameters<typeof api.api_PlantCalendarExceptions_create>[0]["kind"]>;
  closureRecurrence: "ONCE" | "YEARLY";
  // labor
  who: string; // "" = whole company, else user id
  laborKind: string;
  recurrence: "ONCE" | "WEEKLY";
  days: Set<string>;
  windowStart: string;
  windowEnd: string;
  overtimeShift: string; // shift id the overtime runs
  reason: string;
};

const initialAdd = (): AddState => ({
  open: false, type: "closure", closureName: "", closureKind: "HOLIDAY",
  closureRecurrence: "ONCE",
  who: "", laborKind: "PTO", recurrence: "ONCE", days: new Set(),
  windowStart: "09:00", windowEnd: "09:30", overtimeShift: "", reason: "",
});

export function SchedulingCalendarPage() {
  const { data: closures = [] } = usePlantClosures();
  const { data: blocks = [] } = useLaborBlocks();
  const { data: overtimes = [] } = useOvertimeWindows();
  const { data: usersPage } = useRetrieveUsers({ limit: 200, user_type: "INTERNAL" });
  // Memoized: `?? []` mints a new array every render, and both feed a memo below, so
  // that memo recomputed on every render whether or not the data had changed.
  const users = useMemo(() => usersPage?.results ?? [], [usersPage]);
  // The headcount counts the crew — who the solver schedules and Capacity calls "N crew" —
  // not every rostered employee: office staff on a shift aren't floor capacity.
  const { data: crewData } = useQuery(scheduleCrewOptions());
  const crewIds = useMemo(() => new Set(crewData?.user_ids ?? []), [crewData]);
  const { data: shiftsPage } = useShifts();
  const shifts = useMemo(
    () => (shiftsPage as { results?: { id: string; name: string }[] } | undefined)?.results ?? [],
    [shiftsPage]
  );

  const createClosure = useCreatePlantClosure();
  const delClosure = useDeletePlantClosure();
  const createBlock = useCreateLaborBlock();
  const delBlock = useDeleteLaborBlock();
  const createOvertime = useCreateOvertime();
  const delOvertime = useDeleteOvertime();

  // Calendar inputs (closures / labor blocks / overtime) are solver working-window
  // data — planner tier. Everyone can view the calendar; only planners author it.
  const { hasAny } = usePermissionSet();
  const canPlan = hasAny(
    "add_plantcalendarexception", "add_laborcalendarblock", "add_overtimewindow");

  // ── Scope: presets + composable filters ─────────────────────────────────────
  // Visibility matches blast radius: the COMPANY lens shows closures/overtime
  // plus a per-day "N out" density chip (no names — a day cell is tiny and a
  // person's PTO isn't plant-wide news); narrowing by crew (shift — the default
  // crew notion, since rosters/overtime/windows all hang off Shift), work
  // center, or person switches to named absences. Presets are one-click filter
  // combos; the filters still compose freely underneath.
  const { data: me } = useAuthUser();
  const [shiftFilter, setShiftFilter] = useState<string>("");   // shift id | ""
  const [wcFilter, setWcFilter] = useState<string>("");         // work-center id | ""
  const [personFilter, setPersonFilter] = useState<string>(""); // user id | ""
  const narrowed = Boolean(shiftFilter || wcFilter || personFilter);
  const myShiftId = me?.default_shift ?? null;
  const preset: "company" | "crew" | "me" | "custom" =
    !narrowed ? "company"
      : personFilter && String(personFilter) === String(me?.pk ?? "") && !shiftFilter && !wcFilter ? "me"
        : shiftFilter && String(shiftFilter) === String(myShiftId ?? "") && !wcFilter && !personFilter ? "crew"
          : "custom";
  const applyPreset = (p: "company" | "crew" | "me") => {
    setShiftFilter(p === "crew" && myShiftId ? String(myShiftId) : "");
    setWcFilter("");
    setPersonFilter(p === "me" && me?.pk != null ? String(me.pk) : "");
  };

  // Work centers + memberships back the WC filter (station membership → people).
  const { data: wcPage } = useQuery(calendarWorkCentersOptions());
  const workCenters = wcPage?.results ?? [];
  const { data: membershipsPage } = useQuery(calendarMembershipsOptions(Boolean(wcFilter)));
  const wcMemberIds = useMemo(() => {
    if (!wcFilter) return null;
    const rows = membershipsPage?.results ?? [];
    return new Set(rows.filter((m) => String(m.work_center) === wcFilter).map((m) => m.user));
  }, [wcFilter, membershipsPage]);

  /** Whether a personal block's owner is inside the current scope. */
  const inScope = (userId: number | null | undefined) => {
    if (userId == null) return true; // company-wide blocks are always in scope
    if (personFilter) return String(userId) === personFilter;
    if (wcFilter) return wcMemberIds?.has(userId) ?? false;
    if (shiftFilter) {
      const u = users.find((x) => x.id === userId) as { default_shift?: string | null } | undefined;
      return String(u?.default_shift ?? "") === shiftFilter;
    }
    return true;
  };

  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [add, setAdd] = useState<AddState>(initialAdd);
  const [viewedYear] = useCalendarYear();
  const [viewedMonth] = useCalendarMonth();

  // Crew/station scope renders the WALL CHART (people-rows × day-columns) —
  // the industry-standard "who's out, when" artifact — instead of the month
  // grid, whose day cells can't carry named absences. Person scope stays on
  // the month grid (sparse enough for named chips).
  const crewScope = Boolean((shiftFilter || wcFilter) && !personFilter);

  const selectedDates = useMemo(
    () => [...selected].map((k) => new Date(`${k}T00:00:00`)),
    [selected]
  );

  const userName = (id: number | null | undefined) => {
    if (id == null) return "Everyone";
    const u = users.find((x) => x.id === id);
    if (!u) return `User ${id}`;
    return u.full_name || u.username || `User ${id}`;
  };

  // One-off items → calendar features (closures + ONCE labor blocks).
  const features = useMemo<Feature[]>(() => {
    const out: Feature[] = [];
    for (const c of closures) {
      if (!c.is_active) continue;
      const name = c.name || "Closure";
      const kind = c.kind || "HOLIDAY";
      if (c.recurrence === "YEARLY") {
        // Recur the stored month/day span onto the viewed year (± 1 to cover month
        // views that spill across a year boundary), preserving duration.
        const dur = new Date(c.end_time as string).getTime() - new Date(c.start_time as string).getTime();
        for (const y of [viewedYear - 1, viewedYear, viewedYear + 1]) {
          const os = new Date(c.start_time as string);
          os.setFullYear(y);
          out.push(...spanFeatures(`${c.id}-${y}`, name, kind, os.toISOString(),
            new Date(os.getTime() + dur).toISOString()));
        }
      } else {
        out.push(...spanFeatures(String(c.id), name, kind, c.start_time as string, c.end_time as string));
      }
    }
    // Personal absences: named features only under a narrowed scope (crew /
    // station / person). The company lens carries them via the per-day net
    // headcount corner badge instead (see `headcount` below) — a specific
    // person's PTO isn't plant-wide news and the cell has no room for a roster.
    for (const b of blocks) {
      if (!b.is_active || b.recurrence !== "ONCE" || !b.start_time || !b.end_time) continue;
      if (b.user == null || narrowed) {
        if (!inScope(b.user)) continue;
        // Kinds as words ("Shutdown", not SHUTDOWN; walk 2026-12-02).
        const label = b.user == null ? `Everyone: ${enumLabel(b.kind)}` : `${userName(b.user)}: ${enumLabel(b.kind)}`;
        out.push(...spanFeatures(String(b.id), label, b.kind || "OTHER",
          b.start_time as string, b.end_time as string));
      }
    }
    for (const o of overtimes) {
      if (!o.is_active || o.recurrence !== "ONCE" || !o.start_date || !o.end_date) continue;
      // Date-only strings must parse as LOCAL dates (bare "YYYY-MM-DD" is UTC
      // midnight → the bar lands a day early west of Greenwich).
      out.push(...spanFeatures(String(o.id), `Overtime: ${o.shift_name ?? ""}`.trim(),
        "OVERTIME", `${o.start_date}T00:00:00`, `${o.end_date}T00:00:00`));
    }
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [closures, blocks, overtimes, users, shifts, viewedYear, viewedMonth,
      narrowed, shiftFilter, wcFilter, personFilter, wcMemberIds]);

  // Plant-closure days tint their whole cell in the closure kind's colour: a closure
  // is a state of the day, and hue alone (a lone dot) didn't carry it (walk b39-3).
  const closureTint = useMemo(() => {
    const map = new Map<string, string>();
    for (const f of features) {
      if (CLOSURE_KINDS.has(f.status.id)) map.set(dayKey(new Date(f.endAt)), f.status.color);
    }
    return map;
  }, [features]);

  // ── Net headcount per day (company lens corner badge) ─────────────────────
  // "avail/rostered" for every WORKING day of the viewed month — the question
  // the company calendar answers is "is Thursday thin?". A day works when any
  // rostered shift covers its weekday (model 0=Mon) or overtime runs a shift
  // on it; closure days get no badge (the closure bar carries the message).
  // (Business Central's capacity matrix + Snap Schedule's Req/Asg/Var
  // variance coloring, fused onto a month grid.)
  const headcount = useMemo(() => {
    if (narrowed) return null;
    const map = new Map<string, { avail: number; total: number; out: number; status: string }>();
    const rostered = users.filter(
      (u) => (u as { default_shift?: string | null }).default_shift != null
        && crewIds.has(u.id as number));
    const byShift = new Map<string, number>(); // shift id -> rostered heads
    const shiftOfUser = new Map<number, string>(); // user id -> shift id
    for (const u of rostered) {
      const sid = String((u as { default_shift?: string | null }).default_shift);
      byShift.set(sid, (byShift.get(sid) ?? 0) + 1);
      shiftOfUser.set(u.id as number, sid);
    }
    // Who's out per day (one-off personal absences), keyed user → shift so the
    // per-day count only dents shifts actually WORKING that day: a night-shift
    // PTO must not shrink the day crew's badge, and an un-rostered person
    // isn't in `total` so they can't be "out" of it either. Map dedupes a
    // person with overlapping blocks.
    const outByDay = new Map<string, Map<number, string>>();
    for (const b of blocks) {
      if (!b.is_active || b.recurrence !== "ONCE" || b.user == null
        || !b.start_time || !b.end_time) continue;
      const sid = shiftOfUser.get(b.user);
      if (sid == null) continue; // not rostered — not counted in any total
      const s = startOfDay(new Date(b.start_time as string));
      const e = startOfDay(new Date(b.end_time as string));
      if (Number.isNaN(s.getTime()) || Number.isNaN(e.getTime()) || e < s) continue;
      for (const d of eachDayOfInterval({ start: s, end: e })) {
        const k = dayKey(d);
        const perDay = outByDay.get(k) ?? new Map<number, string>();
        perDay.set(b.user, sid);
        outByDay.set(k, perDay);
      }
    }
    // Days the plant is closed (closures incl. YEARLY, company-wide blocks).
    const closedDays = new Set<string>();
    const closeSpan = (s: Date, e: Date) => {
      if (Number.isNaN(s.getTime()) || Number.isNaN(e.getTime()) || e < s) return;
      for (const d of eachDayOfInterval({ start: startOfDay(s), end: startOfDay(e) })) {
        closedDays.add(dayKey(d));
      }
    };
    for (const c of closures) {
      if (!c.is_active) continue;
      const s = new Date(c.start_time as string);
      const e = new Date(c.end_time as string);
      if (c.recurrence === "YEARLY") {
        // Year ± 1, matching `features`: a Dec–Jan shutdown must also close
        // the January days when viewing the following year.
        const dur = e.getTime() - s.getTime();
        for (const y of [viewedYear - 1, viewedYear, viewedYear + 1]) {
          const os = new Date(s); os.setFullYear(y);
          closeSpan(os, new Date(os.getTime() + dur));
        }
      } else closeSpan(s, e);
    }
    for (const b of blocks) {
      if (!b.is_active || b.user != null || b.recurrence !== "ONCE"
        || !b.start_time || !b.end_time) continue;
      closeSpan(new Date(b.start_time as string), new Date(b.end_time as string));
    }
    const shiftDays = new Map<string, Set<number>>(); // shift id -> model weekdays
    for (const s of shifts as Array<{ id: string; days_of_week?: string }>) {
      const days = new Set(
        (s.days_of_week ?? "").split(",").map((x) => Number(x.trim())).filter((n) => n >= 0 && n <= 6));
      // Empty = every day, matching the solver (`_parse_days`: an empty
      // days_of_week means the shift is active daily, not never).
      shiftDays.set(String(s.id), days.size ? days : new Set([0, 1, 2, 3, 4, 5, 6]));
    }
    const daysInViewed = new Date(viewedYear, viewedMonth + 1, 0).getDate();
    for (let d = 1; d <= daysInViewed; d++) {
      const date = new Date(viewedYear, viewedMonth, d);
      const k = dayKey(date);
      if (closedDays.has(k)) continue;
      const modelDow = (date.getDay() + 6) % 7; // JS 0=Sun → model 0=Mon
      const working = new Set<string>();
      for (const [sid, days] of shiftDays) {
        if (days.has(modelDow)) working.add(sid);
      }
      for (const o of overtimes) {
        if (!o.is_active) continue;
        const sid = String(o.shift);
        if (o.recurrence === "WEEKLY") {
          const otDays = (o.days_of_week ?? "").split(",").map((x) => Number(x.trim()));
          if (otDays.includes(modelDow)) working.add(sid);
        } else if (o.start_date && o.end_date && o.start_date <= k && k <= o.end_date) {
          working.add(sid);
        }
      }
      if (working.size === 0) continue; // non-working day — no badge
      let total = 0;
      for (const sid of working) total += byShift.get(sid) ?? 0;
      if (total === 0) continue;
      let outN = 0;
      for (const sid of (outByDay.get(k) ?? new Map<number, string>()).values()) {
        if (working.has(sid)) outN++;
      }
      outN = Math.min(outN, total);
      const avail = total - outN;
      const ratio = avail / total;
      map.set(k, {
        avail, total, out: outN,
        // Short: one person out, or still at 80%+ on a big crew. A flat 80% cut made
        // one out of a crew under 5 read "Very short" — Short was unreachable for
        // small crews (walk 2026-12-03).
        status: ratio >= 1 ? "HEADCOUNT_OK"
          : (outN <= 1 || ratio >= 0.8) ? "HEADCOUNT_LOW" : "HEADCOUNT_CRIT",
      });
    }
    return map;
  }, [narrowed, users, crewIds, blocks, closures, overtimes, shifts, viewedYear, viewedMonth]);

  // ── Wall-chart data (crew/station scope) ──────────────────────────────────
  const wall = useMemo(() => {
    if (!crewScope) return null;
    const daysInMonth = new Date(viewedYear, viewedMonth + 1, 0).getDate();
    const monthStart = new Date(viewedYear, viewedMonth, 1);
    const monthEnd = new Date(viewedYear, viewedMonth, daysInMonth, 23, 59, 59);
    const weekendDays = new Set<number>();
    for (let d = 1; d <= daysInMonth; d++) {
      const dow = new Date(viewedYear, viewedMonth, d).getDay();
      if (dow === 0 || dow === 6) weekendDays.add(d);
    }
    const now = new Date();
    const today =
      now.getFullYear() === viewedYear && now.getMonth() === viewedMonth ? now.getDate() : null;

    const clip = (s: Date, e: Date): [number, number] | null => {
      if (Number.isNaN(s.getTime()) || Number.isNaN(e.getTime())) return null;
      if (e < monthStart || s > monthEnd) return null;
      const startDay = s < monthStart ? 1 : s.getDate();
      const endDay = e > monthEnd ? daysInMonth : e.getDate();
      return startDay <= endDay ? [startDay, endDay] : null;
    };

    // People in scope, one row each; bars = their one-off absences this month.
    const scopedUsers = users
      .filter((u) => inScope(u.id))
      .sort((a, b) => (a.full_name || a.username || "").localeCompare(b.full_name || b.username || ""));
    const rows: WallRow[] = scopedUsers.map((u) => ({
      id: String(u.id),
      name: u.full_name || u.username || `User ${u.id}`,
      bars: blocks
        .filter((b) => b.is_active && b.recurrence === "ONCE" && b.user === u.id
          && b.start_time && b.end_time)
        .flatMap((b) => {
          const span = clip(new Date(b.start_time as string), new Date(b.end_time as string));
          if (!span) return [];
          return [{
            key: String(b.id),
            startDay: span[0], endDay: span[1],
            color: KIND_COLOR[b.kind || "OTHER"],
            label: b.kind || "OUT",
            title: `${enumLabel(b.kind)} · ${fmtRange(b.start_time, b.end_time)}${b.reason ? ` · ${b.reason}` : ""}`,
          }];
        }),
    }));

    // Plant-wide column bands: closures (incl. YEARLY mapped onto this year),
    // company-wide one-off blocks, and overtime days.
    const bands: WallBand[] = [];
    const pushBand = (s: Date, e: Date, kind: WallBand["kind"], title: string) => {
      const span = clip(s, e);
      if (!span) return;
      for (let d = span[0]; d <= span[1]; d++) bands.push({ day: d, kind, title });
    };
    for (const c of closures) {
      if (!c.is_active) continue;
      const s = new Date(c.start_time as string);
      const e = new Date(c.end_time as string);
      if (c.recurrence === "YEARLY") {
        // Year ± 1, matching `features`/`headcount`: a Dec–Jan shutdown must
        // band the January days when viewing the following year.
        const dur = e.getTime() - s.getTime();
        for (const y of [viewedYear - 1, viewedYear, viewedYear + 1]) {
          const os = new Date(s); os.setFullYear(y);
          pushBand(os, new Date(os.getTime() + dur), "closure", c.name || "Closure");
        }
      } else {
        pushBand(s, e, "closure", c.name || "Closure");
      }
    }
    for (const b of blocks) {
      if (!b.is_active || b.user != null || b.recurrence !== "ONCE" || !b.start_time || !b.end_time) continue;
      pushBand(new Date(b.start_time as string), new Date(b.end_time as string),
        "closure", `Everyone: ${enumLabel(b.kind)}`);
    }
    for (const o of overtimes) {
      if (!o.is_active || o.recurrence !== "ONCE" || !o.start_date || !o.end_date) continue;
      pushBand(new Date(`${o.start_date}T00:00:00`), new Date(`${o.end_date}T00:00:00`),
        "overtime", `Overtime: ${o.shift_name ?? "shift"}`);
    }

    return { rows, bands, daysInMonth, weekendDays, today };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [crewScope, viewedYear, viewedMonth, users, blocks, closures, overtimes,
      shiftFilter, wcFilter, personFilter, wcMemberIds]);

  const recurring = useMemo(
    () => blocks.filter((b) => b.recurrence === "WEEKLY"),
    [blocks]
  );

  const toggleDay = (d: Date) => {
    const k = dayKey(d);
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(k)) next.delete(k); else next.add(k);
      return next;
    });
  };

  const openAdd = (type: AddState["type"]) => {
    setAdd({ ...initialAdd(), open: true, type });
  };

  const selectedRange = () => {
    const ds = [...selected].sort();
    if (!ds.length) return null;
    return {
      start_time: startOfDay(new Date(`${ds[0]}T00:00:00`)).toISOString(),
      end_time: endOfDay(new Date(`${ds[ds.length - 1]}T00:00:00`)).toISOString(),
    };
  };

  // Overtime stores plain dates (the shift supplies the hours).
  const selectedDateRange = () => {
    const ds = [...selected].sort();
    if (!ds.length) return null;
    return { start_date: ds[0], end_date: ds[ds.length - 1] };
  };

  const submit = () => {
    if (add.type === "closure") {
      const range = selectedRange();
      if (!range) return;
      createClosure.mutate(
        { name: add.closureName || "Closure", kind: add.closureKind,
          recurrence: add.closureRecurrence, ...range, is_active: true },
        { onSuccess: () => { setAdd(initialAdd()); setSelected(new Set()); } }
      );
      return;
    }
    const reset = () => { setAdd(initialAdd()); setSelected(new Set()); };

    if (add.type === "overtime") {
      if (!add.overtimeShift) return;
      // Built in one expression rather than mutated after the fact: the
      // client's param type is deep-readonly, and the assignment form needed a
      // Record<string, unknown> annotation that hid the shape from the type.
      const dr = add.recurrence === "ONCE" ? selectedDateRange() : null;
      if (add.recurrence === "ONCE" && !dr) return;
      const ot: Parameters<typeof api.api_OvertimeWindows_create>[0] = {
        shift: add.overtimeShift, // Shift PKs are UUID strings — Number() here made every OT create 400
        recurrence: add.recurrence,
        reason: add.reason,
        is_active: true,
        ...(dr ?? { days_of_week: [...add.days].join(",") }),
      };
      createOvertime.mutate(ot, { onSuccess: reset });
      return;
    }

    // labor block
    const base: Record<string, unknown> = {
      user: add.who ? Number(add.who) : null,
      kind: add.laborKind,
      recurrence: add.recurrence,
      reason: add.reason,
      is_active: true,
    };
    if (add.recurrence === "ONCE") {
      const range = selectedRange();
      if (!range) return;
      Object.assign(base, range);
    } else {
      Object.assign(base, {
        days_of_week: [...add.days].join(","),
        window_start: add.windowStart,
        window_end: add.windowEnd,
      });
    }
    createBlock.mutate(base, { onSuccess: reset });
  };

  const recurrenceOk = add.recurrence === "ONCE" ? selected.size > 0 : add.days.size > 0;
  const canSubmit =
    add.type === "closure"
      ? selected.size > 0
      : add.type === "overtime"
        ? Boolean(add.overtimeShift) && recurrenceOk
        : recurrenceOk;

  return (
    // Wide cap: the crew wall chart needs ~29px/day × 31 + a name column; the
    // old max-w-6xl (1152px) pinned day columns at their 22px floor and forced
    // a horizontal scroll. Measured at 1707px viewport: 6xl left ~350px unused.
    <div className="mx-auto max-w-screen-2xl space-y-4 p-6">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <h1 className="text-2xl font-semibold tracking-tight">Scheduling calendar</h1>
          <p className="text-sm text-muted-foreground">
            Plant closures and who's out — the non-working time the scheduler plans around.
            Click one or more days, then add a closure or absence.
          </p>
        </div>
      </div>

      {/* Scope: presets + composable filters. Company aggregates personal
          absences to a per-day "N out" chip; narrowing shows names. */}
      <div className="flex flex-wrap items-center gap-2 rounded-md border px-3 py-2">
        <div className="flex items-center rounded-md border p-0.5">
          {([["company", "Company"], ["crew", "My crew"], ["me", "Me"]] as const).map(([p, label]) => (
            <Button
              key={p}
              variant={preset === p ? "secondary" : "ghost"}
              size="sm"
              className="h-7 px-2 text-xs"
              disabled={p === "crew" && !myShiftId}
              title={p === "crew" && !myShiftId ? "You aren't rostered to a shift" : undefined}
              onClick={() => applyPreset(p)}
            >
              {label}
            </Button>
          ))}
        </div>
        <Select value={shiftFilter || "__all__"} onValueChange={(v) => setShiftFilter(v === "__all__" ? "" : v)}>
          <SelectTrigger className="h-8 w-40 text-xs"><SelectValue placeholder="Shift" /></SelectTrigger>
          <SelectContent>
            <SelectItem value="__all__">All shifts</SelectItem>
            {shifts.map((s) => <SelectItem key={s.id} value={String(s.id)}>{s.name}</SelectItem>)}
          </SelectContent>
        </Select>
        <Select value={wcFilter || "__all__"} onValueChange={(v) => setWcFilter(v === "__all__" ? "" : v)}>
          <SelectTrigger className="h-8 w-44 text-xs"><SelectValue placeholder="Work center" /></SelectTrigger>
          <SelectContent>
            <SelectItem value="__all__">All work centers</SelectItem>
            {workCenters.map((w) => <SelectItem key={w.id} value={String(w.id)}>{w.code} — {w.name}</SelectItem>)}
          </SelectContent>
        </Select>
        <Select value={personFilter || "__all__"} onValueChange={(v) => setPersonFilter(v === "__all__" ? "" : v)}>
          <SelectTrigger className="h-8 w-44 text-xs"><SelectValue placeholder="Person" /></SelectTrigger>
          <SelectContent>
            <SelectItem value="__all__">Everyone</SelectItem>
            {users.map((u) => (
              <SelectItem key={u.id} value={String(u.id)}>{u.full_name || u.username}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        {!narrowed && (
          <span className="text-[11px] text-muted-foreground">
            Company view — working days show net headcount (in/rostered); pick a crew, station, or person for names.
          </span>
        )}
      </div>

      {/* Legend: the kinds on one row, the headcount chips on their own (they wrapped
          one entry onto a second line). SICK shares PTO's colour and entry. */}
      <div className="space-y-1.5 text-xs text-muted-foreground">
      {[false, true].map((headcountRow) => (
      <div key={String(headcountRow)} className="flex flex-wrap items-center gap-3">
        {Object.keys(KIND_COLOR)
          .filter((k) => k !== "SICK" && k.startsWith("HEADCOUNT_") === headcountRow)
          .filter((k) => !(narrowed && k.startsWith("HEADCOUNT_")))
          .map((k) => (
          <span key={k} className="flex items-center gap-1.5">
            {/* Each swatch drawn the way the grid draws its kind: closures a tinted
                cell, headcount a chip, everything else a dot. */}
            {k.startsWith("HEADCOUNT_") ? (
              <span className="rounded px-1 text-[10px] font-medium tabular-nums" style={headcountChipStyle(k)}>n/n</span>
            ) : CLOSURE_KINDS.has(k) ? (
              <span className="h-3 w-4 rounded-sm border" style={{
                backgroundColor: `color-mix(in oklch, ${KIND_COLOR[k]} 16%, transparent)`, borderColor: KIND_COLOR[k] }} />
            ) : (
              <span className="h-2.5 w-2.5 rounded-full" style={{ backgroundColor: KIND_COLOR[k] }} />
            )}
            {KIND_LABEL[k] ?? k}
          </span>
        ))}
      </div>
      ))}
      </div>

      {/* Selection action bar */}
      <div className="flex flex-wrap items-center gap-2 rounded-md border bg-muted/30 px-3 py-2">
        <span className="text-sm">
          {selected.size === 0
            ? "No days selected"
            : `${selected.size} day${selected.size === 1 ? "" : "s"} selected`}
        </span>
        <div className="ml-auto flex gap-2">
          {canPlan && (
            <>
              <Button size="sm" variant="outline" disabled={selected.size === 0}
                onClick={() => openAdd("closure")}>Add closure</Button>
              <Button size="sm" variant="outline" disabled={selected.size === 0}
                onClick={() => openAdd("labor")}>Add absence / meeting</Button>
              <Button size="sm" variant="outline" disabled={selected.size === 0}
                onClick={() => openAdd("overtime")}>Add overtime</Button>
              <Button size="sm" variant="ghost" onClick={() => openAdd("labor")}
                title="Add a recurring block without picking days">Add recurring…</Button>
            </>
          )}
          {selected.size > 0 && (
            <Button size="sm" variant="ghost" onClick={() => setSelected(new Set())}>Clear</Button>
          )}
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        {/* Calendar */}
        <div className="lg:col-span-2 rounded-lg border">
          <CalendarProvider startDay={1}>
            <CalendarDate>
              <CalendarDatePicker>
                <CalendarMonthPicker />
                <CalendarYearPicker end={new Date().getFullYear() + 2} start={new Date().getFullYear() - 1} />
              </CalendarDatePicker>
              <CalendarDatePagination />
            </CalendarDate>
            {crewScope && wall ? (
              <CrewWallChart
                rows={wall.rows}
                daysInMonth={wall.daysInMonth}
                weekendDays={wall.weekendDays}
                bands={wall.bands}
                today={wall.today}
                selectedDays={new Set(
                  [...selected]
                    .map((k) => new Date(`${k}T00:00:00`))
                    .filter((d) => d.getFullYear() === viewedYear && d.getMonth() === viewedMonth)
                    .map((d) => d.getDate())
                )}
                onDayClick={(d) => toggleDay(new Date(viewedYear, viewedMonth, d))}
              />
            ) : (
              <>
                <CalendarHeader />
                <CalendarBody
                  features={features}
                  onDayClick={toggleDay}
                  selectedDates={selectedDates}
                  dayTint={(date) => closureTint.get(dayKey(date))}
                  dayBadge={headcount ? (date) => {
                    const hc = headcount.get(dayKey(date));
                    if (!hc) return null;
                    return (
                      <span
                        className="rounded px-1 text-[10px] font-medium tabular-nums"
                        style={headcountChipStyle(hc.status)}
                        title={`${hc.avail} of ${hc.total} rostered available${hc.out ? ` · ${hc.out} out` : ""}`}
                      >
                        {hc.avail}/{hc.total}
                      </span>
                    );
                  } : undefined}
                >
                  {({ feature }) => <CalendarItem feature={feature} key={feature.id} />}
                </CalendarBody>
              </>
            )}
          </CalendarProvider>
        </div>

        {/* Management lists */}
        <div className="space-y-4">
          {/* Personal lens: agenda + week shape — for an individual, a list
              beats grid tweaks (and it's the natural mobile form). */}
          {preset === "me" && (
            <>
              <ListCard title="Your upcoming" empty="Nothing coming up in the next 45 days.">
                {(() => {
                  const now = new Date();
                  const horizon = new Date(now.getTime() + 45 * 24 * 3600 * 1000);
                  const items: { key: string; when: Date; label: string; sub: string; color: string }[] = [];
                  for (const b of blocks) {
                    if (!b.is_active || b.recurrence !== "ONCE" || b.user !== me?.pk || !b.start_time) continue;
                    const s = new Date(b.start_time as string);
                    if (s < now || s > horizon) continue;
                    items.push({
                      key: `b-${b.id}`, when: s, label: enumLabel(b.kind), color: KIND_COLOR[b.kind || "OTHER"],
                      sub: `${fmtRange(b.start_time, b.end_time)}${b.reason ? ` · ${b.reason}` : ""}`,
                    });
                  }
                  for (const o of overtimes) {
                    if (!o.is_active || o.recurrence !== "ONCE" || !o.start_date) continue;
                    if (String(o.shift) !== String(myShiftId ?? "")) continue;
                    const s = new Date(`${o.start_date}T00:00:00`);
                    if (s < now || s > horizon) continue;
                    items.push({
                      key: `o-${o.id}`, when: s, label: "Overtime", color: KIND_COLOR.OVERTIME,
                      sub: `${fmtDate(o.start_date)}${o.reason ? ` · ${o.reason}` : ""}`,
                    });
                  }
                  for (const c of closures) {
                    if (!c.is_active || !c.start_time) continue;
                    // YEARLY: check this year AND next — from December, a
                    // Jan 1 holiday is inside the 45-day horizon.
                    const years = c.recurrence === "YEARLY"
                      ? [now.getFullYear(), now.getFullYear() + 1] : [null];
                    for (const y of years) {
                      const s = new Date(c.start_time as string);
                      if (y != null) s.setFullYear(y);
                      if (s < now || s > horizon) continue;
                      items.push({
                        key: `c-${c.id}-${y ?? "once"}`, when: s, label: c.name || "Closure",
                        color: KIND_COLOR[c.kind || "HOLIDAY"], sub: fmtDate(s.toISOString()),
                      });
                    }
                  }
                  return items
                    .sort((a, b2) => a.when.getTime() - b2.when.getTime())
                    .map((it) => (
                      <Row key={it.key} label={it.label} sub={it.sub} color={it.color}
                        onDelete={() => {}} canDelete={false} />
                    ));
                })()}
              </ListCard>
              {(() => {
                const myShift = (shifts as Array<{ id: string; name: string; start_time?: string;
                  end_time?: string; days_of_week?: string;
                  break_windows?: Array<{ start: string; end: string }> }>)
                  .find((s) => String(s.id) === String(myShiftId ?? ""));
                if (!myShift) return null;
                return (
                  <ListCard title="Your week" empty="">
                    <div className="space-y-1 text-sm">
                      <div>{myShift.name} · {myShift.start_time?.slice(0, 5)}–{myShift.end_time?.slice(0, 5)}</div>
                      <div className="text-xs text-muted-foreground">
                        {weeklyDays(myShift.days_of_week)}
                      </div>
                      {(myShift.break_windows ?? []).length > 0 && (
                        <div className="text-xs text-muted-foreground">
                          Breaks: {(myShift.break_windows ?? [])
                            .map((b) => `${b.start.slice(0, 5)}–${b.end.slice(0, 5)}`).join(", ")}
                        </div>
                      )}
                    </div>
                  </ListCard>
                );
              })()}
            </>
          )}

          <ListCard title="Plant closures" empty="No closures."
            actions={<DataIOButtons endpoint="PlantCalendarExceptions" displayName="Plant Closures"
              invalidateKeys={[["plant-closures"]]} allowImport={canPlan} />}>
            {closures.filter((c) => c.is_active).map((c: PlantClosure) => (
              <Row key={c.id}
                label={c.name || "Closure"}
                sub={`${enumLabel(c.kind)} · ${fmtRange(c.start_time, c.end_time)}${c.recurrence === "YEARLY" ? " · yearly" : ""}`}
                color={KIND_COLOR[c.kind || "HOLIDAY"]}
                onDelete={() => delClosure.mutate(String(c.id))} canDelete={canPlan} />
            ))}
          </ListCard>

          {/* Drill-down: clicking day(s) is explicit intent — names show even
              in the company lens (scope filters still apply when narrowed). */}
          {selected.size > 0 && (
            <ListCard title="Out on selected days" empty="Nobody out on the selected days.">
              {blocks
                .filter((b) => b.recurrence === "ONCE" && b.is_active && b.user != null
                  && b.start_time && b.end_time && inScope(b.user)
                  && [...selected].some((k) => {
                    const d = new Date(`${k}T00:00:00`);
                    return startOfDay(new Date(b.start_time as string)) <= d
                      && d <= startOfDay(new Date(b.end_time as string));
                  }))
                .map((b: LaborBlock) => (
                  <Row key={`sel-${b.id}`}
                    label={`${userName(b.user)}: ${enumLabel(b.kind)}`}
                    sub={`${fmtRange(b.start_time, b.end_time)}`}
                    color={KIND_COLOR[b.kind || "OTHER"]}
                    onDelete={() => delBlock.mutate(String(b.id))} canDelete={canPlan} />
                ))}
            </ListCard>
          )}

          {/* Labor blocks' import/export sits here: one file holds every labor
              block, recurring and one-off alike. */}
          <ListCard title="Recurring blocks" empty="No recurring blocks."
            actions={<DataIOButtons endpoint="LaborCalendarBlocks" displayName="Labor Blocks"
              invalidateKeys={[["labor-blocks"]]} allowImport={canPlan} />}>
            {recurring.filter((b) => inScope(b.user)).map((b: LaborBlock) => (
              <Row key={b.id}
                label={`${userName(b.user)}: ${enumLabel(b.kind)}`}
                // Times to the minute, like the shift card: "07:00–07:30", not "07:00:00".
                sub={`Weekly ${weeklyDays(b.days_of_week)} · ${(b.window_start ?? "").slice(0, 5)}–${(b.window_end ?? "").slice(0, 5)}`}
                color={KIND_COLOR[b.kind || "OTHER"]}
                onDelete={() => delBlock.mutate(String(b.id))} canDelete={canPlan} />
            ))}
          </ListCard>

          <ListCard
            title="One-off absences"
            empty={narrowed ? "No one-off absences in this scope."
              : "Company view — narrow to a crew, station, or person (or click days) to see who's out."}
          >
            {(narrowed
              ? blocks.filter((b) => b.recurrence === "ONCE" && b.is_active && inScope(b.user))
              : blocks.filter((b) => b.recurrence === "ONCE" && b.is_active && b.user == null)
            ).map((b: LaborBlock) => (
              <Row key={b.id}
                label={`${userName(b.user)}: ${enumLabel(b.kind)}`}
                sub={`${fmtRange(b.start_time, b.end_time)}`}
                color={KIND_COLOR[b.kind || "OTHER"]}
                onDelete={() => delBlock.mutate(String(b.id))} canDelete={canPlan} />
            ))}
          </ListCard>

          <ListCard title="Overtime / extra shifts" empty="No overtime."
            actions={<DataIOButtons endpoint="OvertimeWindows" displayName="Overtime Windows"
              invalidateKeys={[["overtime-windows"]]} allowImport={canPlan} />}>
            {overtimes.filter((o) => o.is_active).map((o: Overtime) => (
              <Row key={o.id}
                label={`Overtime: ${o.shift_name ?? "shift"}`}
                sub={o.recurrence === "WEEKLY"
                  ? `Weekly ${weeklyDays(o.days_of_week)}`
                  : `${formatDateRange(o.start_date, o.end_date, "")}`}
                color={KIND_COLOR.OVERTIME}
                onDelete={() => delOvertime.mutate(String(o.id))} canDelete={canPlan} />
            ))}
          </ListCard>
        </div>
      </div>

      {/* Add dialog */}
      <Dialog open={add.open} onOpenChange={(o) => setAdd((a) => ({ ...a, open: o }))}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>
              {add.type === "closure" ? "Add plant closure"
                : add.type === "overtime" ? "Add overtime / extra shift"
                  : "Add absence / meeting"}
            </DialogTitle>
            <DialogDescription>
              {add.type === "closure"
                ? "Closes the whole plant (machines and operators) for the selected day(s)."
                : add.type === "overtime"
                  ? "Adds working time for the whole shop — operators and attended machines. Lights-out machines already run 24/7; plant closures still win."
                  : "Operators only — machines keep running. One-off (selected days) or weekly."}
            </DialogDescription>
          </DialogHeader>

          {add.type === "closure" ? (
            <div className="grid gap-3">
              <Field label="Name">
                <Input value={add.closureName} placeholder="e.g. Christmas / Summer shutdown"
                  onChange={(e) => setAdd((a) => ({ ...a, closureName: e.target.value }))} />
              </Field>
              <Field label="Kind">
                <KindSelect value={add.closureKind} onChange={(v) => setAdd((a) => ({ ...a, closureKind: v }))}
                  options={[["HOLIDAY", "Holiday"], ["SHUTDOWN", "Plant shutdown"], ["INVENTORY", "Inventory / stock-take"], ["OTHER", "Other"]]} />
              </Field>
              <Field label="Repeats">
                <KindSelect value={add.closureRecurrence}
                  onChange={(v) => setAdd((a) => ({ ...a, closureRecurrence: v as "ONCE" | "YEARLY" }))}
                  options={[["ONCE", "One-off (this date only)"], ["YEARLY", "Every year (fixed-date holiday)"]]} />
              </Field>
              <SelectedDaysHint count={selected.size} />
            </div>
          ) : add.type === "overtime" ? (
            <div className="grid gap-3">
              <Field label="Which shift">
                {shifts.length === 0 ? (
                  <p className="text-[11px] text-muted-foreground">
                    No shifts defined yet — add one under Scheduling settings → Work hours first.
                  </p>
                ) : (
                  <KindSelect value={add.overtimeShift}
                    onChange={(v) => setAdd((a) => ({ ...a, overtimeShift: v }))}
                    options={shifts.map((s) => [String(s.id), s.name] as [string, string])} />
                )}
              </Field>
              <Field label="Repeats">
                <KindSelect value={add.recurrence}
                  onChange={(v) => setAdd((a) => ({ ...a, recurrence: v as "ONCE" | "WEEKLY" }))}
                  options={[["ONCE", "One-off (selected days)"], ["WEEKLY", "Weekly"]]} />
              </Field>
              {add.recurrence === "ONCE" ? (
                <SelectedDaysHint count={selected.size} />
              ) : (
                <Field label="Days">
                  <div className="flex flex-wrap gap-1">
                    {DOW.map((d) => {
                      const on = add.days.has(d.n);
                      return (
                        <Button key={d.n} type="button" size="sm" variant={on ? "default" : "outline"}
                          className="h-8 w-11 px-0"
                          onClick={() => setAdd((a) => {
                            const days = new Set(a.days);
                            if (on) days.delete(d.n); else days.add(d.n);
                            return { ...a, days };
                          })}>{d.label}</Button>
                      );
                    })}
                  </div>
                </Field>
              )}
              <p className="text-[11px] text-muted-foreground">
                Runs the selected shift's hours and crew on those days. Attended machines
                open too; lights-out machines already run 24/7; plant closures still win.
              </p>
              <Field label="Note (optional)">
                <Input value={add.reason} onChange={(e) => setAdd((a) => ({ ...a, reason: e.target.value }))} />
              </Field>
            </div>
          ) : (
            <div className="grid gap-3">
              <Field label="Who's out">
                <Select value={add.who || "ALL"} onValueChange={(v) => setAdd((a) => ({ ...a, who: v === "ALL" ? "" : v }))}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="ALL">Whole company</SelectItem>
                    {users.map((u) => (
                      <SelectItem key={u.id} value={String(u.id)}>
                        {u.full_name || u.username}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </Field>
              <Field label="Kind">
                <KindSelect value={add.laborKind} onChange={(v) => setAdd((a) => ({ ...a, laborKind: v }))}
                  options={[["PTO", "PTO / vacation"], ["SICK", "Sick"], ["TRAINING", "Training"], ["MEETING", "Meeting"], ["BREAK", "Break"], ["OTHER", "Other"]]} />
              </Field>
              <Field label="Repeats">
                <KindSelect value={add.recurrence} onChange={(v) => setAdd((a) => ({ ...a, recurrence: v as "ONCE" | "WEEKLY" }))}
                  options={[["ONCE", "One-off (selected days)"], ["WEEKLY", "Weekly"]]} />
              </Field>
              {add.recurrence === "ONCE" ? (
                <SelectedDaysHint count={selected.size} />
              ) : (
                <>
                  <Field label="Days">
                    <div className="flex flex-wrap gap-1">
                      {DOW.map((d) => {
                        const on = add.days.has(d.n);
                        return (
                          <Button key={d.n} type="button" size="sm" variant={on ? "default" : "outline"}
                            className="h-8 w-11 px-0"
                            onClick={() => setAdd((a) => {
                              const days = new Set(a.days);
                              if (on) days.delete(d.n); else days.add(d.n);
                              return { ...a, days };
                            })}>{d.label}</Button>
                        );
                      })}
                    </div>
                  </Field>
                  <div className="grid grid-cols-2 gap-3">
                    <Field label="From">
                      <Input type="time" value={add.windowStart}
                        onChange={(e) => setAdd((a) => ({ ...a, windowStart: e.target.value }))} />
                    </Field>
                    <Field label="To">
                      <Input type="time" value={add.windowEnd}
                        onChange={(e) => setAdd((a) => ({ ...a, windowEnd: e.target.value }))} />
                    </Field>
                  </div>
                </>
              )}
              <Field label="Note (optional)">
                <Input value={add.reason} onChange={(e) => setAdd((a) => ({ ...a, reason: e.target.value }))} />
              </Field>
            </div>
          )}

          <DialogFooter>
            <Button variant="outline" onClick={() => setAdd(initialAdd())}>Cancel</Button>
            <Button onClick={submit}
              disabled={!canSubmit || createClosure.isPending || createBlock.isPending
                || createOvertime.isPending}>
              Save
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid gap-1">
      <Label className="text-xs">{label}</Label>
      {children}
    </div>
  );
}

function KindSelect<T extends string>({ value, onChange, options }: {
  // Generic so an enum-typed caller keeps its enum instead of widening to
  // string and needing a cast at the call site.
  value: T; onChange: (v: T) => void; options: [T, string][];
}) {
  return (
    <Select value={value} onValueChange={(v) => onChange(v as T)}>
      <SelectTrigger><SelectValue /></SelectTrigger>
      <SelectContent>
        {options.map(([v, label]) => <SelectItem key={v} value={v}>{label}</SelectItem>)}
      </SelectContent>
    </Select>
  );
}

function SelectedDaysHint({ count }: { count: number }) {
  return (
    <p className="text-[11px] text-muted-foreground">
      {count === 0
        ? "Pick one or more days on the calendar first."
        : `Applies to the ${count} selected day${count === 1 ? "" : "s"} (earliest → latest).`}
    </p>
  );
}

function ListCard({ title, empty, actions, children }: {
  title: string; empty: string; actions?: React.ReactNode; children: React.ReactNode;
}) {
  const arr = Array.isArray(children) ? children.filter(Boolean) : (children ? [children] : []);
  const hasItems = arr.length > 0;
  return (
    <div className="rounded-lg border p-3">
      {/* Title on its own line, buttons under it: beside Import/Export a long title
          ("Overtime / extra shifts") wrapped. */}
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <h4 className="w-full text-sm font-medium">{title}</h4>
        {actions && <div className="flex items-center gap-1.5">{actions}</div>}
      </div>
      {hasItems ? <div className="space-y-1.5">{children}</div>
        : <p className="text-xs text-muted-foreground">{empty}</p>}
    </div>
  );
}

function Row({ label, sub, color, onDelete, canDelete = true }: {
  label: string; sub: string; color: string; onDelete: () => void; canDelete?: boolean;
}) {
  return (
    <div className="flex items-center gap-2 text-sm">
      <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ backgroundColor: color }} />
      <div className="min-w-0 flex-1">
        <div className="truncate">{label}</div>
        <div className="truncate text-[11px] text-muted-foreground">{sub}</div>
      </div>
      {/* Removing changes what the plant can schedule: labelled, and asked first
          (walk 2026-10-22: one click on an unlabelled icon deleted a closure). */}
      {canDelete && (
        <AlertDialog>
          <AlertDialogTrigger asChild>
            <Button size="icon" variant="ghost" className="h-7 w-7 shrink-0"
                    aria-label={`Remove ${label}`} title={`Remove ${label}`}>
              <Trash2 className="h-3.5 w-3.5" />
            </Button>
          </AlertDialogTrigger>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>Remove {label}?</AlertDialogTitle>
              <AlertDialogDescription>
                {sub ? `${sub}. ` : ""}The schedule no longer accounts for it; re-solve to plan around the change.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <AlertDialogAction onClick={onDelete}>Remove</AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      )}
    </div>
  );
}

// formatDate reads date-only strings (OvertimeWindow.start_date "2026-09-05") as
// LOCAL dates, so they don't render a day early west of Greenwich.
function fmtDate(iso?: string | null) {
  return formatDate(iso, "");
}
function fmtRange(start?: string | null, end?: string | null) {
  return sameDay(start, end) ? fmtDate(start) : formatDateRange(start, end, "");
}
function sameDay(a?: string | null, b?: string | null) {
  if (!a || !b) return true;
  const da = new Date(a), db = new Date(b);
  return isSameDay(da, db) || isSameDay(da, new Date(db.getTime() - 1000));
}
function weeklyDays(csv?: string | null) {
  if (!csv) return "";
  // Model convention: 0=Monday .. 6=Sunday (see DOW above).
  const map: Record<string, string> = { "0": "Mon", "1": "Tue", "2": "Wed", "3": "Thu", "4": "Fri", "5": "Sat", "6": "Sun" };
  return csv.split(",").map((n) => map[n.trim()] ?? n).join(", ");
}

export default SchedulingCalendarPage;
