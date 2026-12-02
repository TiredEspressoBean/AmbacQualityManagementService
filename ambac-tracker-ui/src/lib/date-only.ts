import { parseISO } from "date-fns";

/**
 * Parse a **date-only** value — `"2026-10-06"`, what DRF's `DateField` serialises —
 * as local midnight.
 *
 * `new Date("2026-10-06")` reads a bare date as UTC midnight, which in any zone
 * behind UTC is the previous evening: in America/New_York it becomes Oct 5 20:00,
 * and every format call then renders the 5th. The value is stored correctly; only
 * the reading is wrong, so no backend test can see it and it shows up for exactly
 * the users who are behind UTC. `parseISO` reads the same string as local midnight.
 *
 * **Only for date-only fields.** A full datetime (`DateTimeField`, the `_at`
 * convention) already round-trips correctly through `new Date`, and routing one
 * through here would be a regression, not a fix. The serialiser's field type is the
 * authority — `format: date` in `schema.yaml` means date-only and belongs here,
 * `format: date-time` does not.
 */
export function parseDateOnly(value: string): Date {
    return parseISO(value);
}

/** Today as a local `YYYY-MM-DD`, for comparing against date-only inputs. Not
 *  `toISOString().slice(0, 10)`, which is the UTC date and is tomorrow by evening. */
export function todayLocal(): string {
    const d = new Date();
    const pad = (n: number) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

// ---------------------------------------------------------------------------
// Display: one format for the app (visual sweep 2026-12-02 — pages mixed
// 12/7/2026, 2026-12-10, "Dec 7, 2026" and "Due Dec 7"). A date reads
// "Dec 7, 2026", a month "May 2027", a date and time "Dec 7, 2026, 2:30 PM".
// ---------------------------------------------------------------------------

type DateInput = string | Date | null | undefined;

/** A date-only string ("2026-12-07") as local midnight; a datetime string or a Date
 *  as given. */
function toDate(value: DateInput): Date | null {
    if (value == null || value === "") return null;
    if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value;
    const d = /^\d{4}-\d{2}-\d{2}$/.test(value) ? parseDateOnly(value)
        : /^\d{4}-\d{2}$/.test(value) ? parseDateOnly(`${value}-01`)
            : new Date(value);
    return Number.isNaN(d.getTime()) ? null : d;
}

/** "Dec 7, 2026" — every date shown to a person. `fallback` when there's none. */
export function formatDate(value: DateInput, fallback = "—"): string {
    const d = toDate(value);
    return d ? d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" }) : fallback;
}

/** "Dec 7 – 9, 2026", "Dec 30, 2026 – Jan 2, 2027", or one date when both ends fall on
 *  the same day. A missing end reads as the start alone. */
export function formatDateRange(start: DateInput, end: DateInput, fallback = "—"): string {
    const a = toDate(start);
    const b = toDate(end);
    if (!a) return fallback;
    if (!b || b < a) return formatDate(a, fallback);
    // formatRange is ES2021; the tsconfig lib predates it, every supported browser has it.
    const fmt = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" }) as
        Intl.DateTimeFormat & { formatRange(a: Date, b: Date): string };
    return fmt.formatRange(a, b);
}

/** "May 2027" — a month bucket ("2027-05", "2027-05-01"). */
export function formatMonth(value: DateInput, fallback = "—"): string {
    const d = toDate(value);
    return d ? d.toLocaleDateString(undefined, { month: "short", year: "numeric" }) : fallback;
}

/** "Dec 7, 2026, 2:30 PM" — a moment. */
export function formatDateTime(value: DateInput, fallback = "—"): string {
    const d = toDate(value);
    return d ? d.toLocaleString(undefined, { month: "short", day: "numeric", year: "numeric",
                                            hour: "numeric", minute: "2-digit" }) : fallback;
}

/** A duration in minutes as people say it: "45 min", "3 h 20 min", "2 d", "2 d 4 h". */
export function formatMinutes(minutes: number | null | undefined, fallback = "—"): string {
    if (minutes == null || Number.isNaN(minutes)) return fallback;
    const m = Math.round(minutes);
    if (m < 60) return `${m} min`;
    if (m < 24 * 60) {
        const h = Math.floor(m / 60), r = m % 60;
        return r ? `${h} h ${r} min` : `${h} h`;
    }
    const d = Math.floor(m / (24 * 60)), h = Math.round((m % (24 * 60)) / 60);
    return h ? `${d} d ${h} h` : `${d} d`;
}

/** An enum value as a label when the API gave no `_display`: "IN_PROGRESS" →
 *  "In progress", "is_disassembly" → "Is disassembly". Sentence case, the app's. */
export function enumLabel(value: string | null | undefined, fallback = "—"): string {
    if (!value) return fallback;
    const words = value.replace(/[_-]+/g, " ").trim().toLowerCase();
    return words.charAt(0).toUpperCase() + words.slice(1);
}
