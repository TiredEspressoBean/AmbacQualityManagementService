import { formatDate, formatDateTime } from "@/lib/date-only";

/** A list's created/updated cell: the date, the full time on hover. One shape for every
 *  list (Processes showed date+time, Part types the date alone). */
export function DateCell({ value }: { value: string | Date | null | undefined }) {
    if (!value) return <span className="text-muted-foreground">—</span>;
    return <span className="whitespace-nowrap" title={formatDateTime(value)}>{formatDate(value)}</span>;
}
