/** A part's open (not closed) disposition, or null when it has none.
 *
 * The quarantine list asked once per row: 15 rows, 15 requests of 1–2 s each, the last
 * finishing well after the page looked loaded (b7 timing 2026-12-02). Rows rendered in
 * the same tick are gathered into one `part__in` request; each row still has its own
 * cached answer. The first open disposition per part, in the list's order, as the
 * per-row lookup took.
 */
import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";

// A row as the list endpoint returns it.
type DispositionRow = NonNullable<Awaited<ReturnType<typeof api.api_QuarantineDispositions_list>>["results"]>[number];
type Answer = DispositionRow | null;
type Waiter = { resolve: (a: Answer) => void; reject: (e: unknown) => void };
type Batch = Map<string, Waiter[]>;

// Ids per request: keeps the URL well under any proxy's limit.
const CHUNK = 100;
let pending: Batch | null = null;

function load(partId: string): Promise<Answer> {
    return new Promise((resolve, reject) => {
        if (pending === null) {
            const batch: Batch = new Map();
            pending = batch;
            setTimeout(() => {
                pending = null;
                void flush(batch);
            }, 0);
        }
        const waiters = pending.get(partId) ?? [];
        waiters.push({ resolve, reject });
        pending.set(partId, waiters);
    });
}

async function flush(batch: Batch) {
    const ids = [...batch.keys()];
    for (let i = 0; i < ids.length; i += CHUNK) {
        const chunk = ids.slice(i, i + CHUNK);
        try {
            const resp = await api.api_QuarantineDispositions_list({
                queries: { part__in: chunk, current_state__in: ["OPEN", "IN_PROGRESS"], limit: 1000 },
            });
            const byPart = new Map<string, DispositionRow>();
            for (const d of resp.results ?? []) {
                const pid = d.part == null ? "" : String(d.part);
                if (pid && !byPart.has(pid)) byPart.set(pid, d);
            }
            for (const id of chunk) batch.get(id)?.forEach((w) => w.resolve(byPart.get(id) ?? null));
        } catch (e) {
            for (const id of chunk) batch.get(id)?.forEach((w) => w.reject(e));
        }
    }
}

export function usePartOpenDisposition(partId: string) {
    return useQuery({
        queryKey: ["quarantine-disposition", "open-for-part", partId] as const,
        queryFn: () => load(partId),
    });
}
