import { formatDate, formatDateTime } from "@/lib/date-only";

/** A date-only value ("2026-12-02"): it has no time to show. */
const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/;

/** A list's created/updated cell: the date, the full time on hover. One shape for every
 *  list (Processes showed date+time, Part types the date alone). A date-only field gets
 *  no hover: a time there would be invented (every document read "12:00 AM"). */
export function DateCell({ value }: { value: string | Date | null | undefined }) {
    if (!value) return <span className="text-muted-foreground">—</span>;
    const dateOnly = typeof value === "string" && DATE_ONLY.test(value);
    return (
        <span className="whitespace-nowrap" title={dateOnly ? undefined : formatDateTime(value)}>
            {formatDate(value)}
        </span>
    );
}
