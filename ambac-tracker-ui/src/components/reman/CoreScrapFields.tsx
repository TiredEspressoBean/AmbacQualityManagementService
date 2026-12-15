/** What a generic scrap (parts Scrap…, short-close, a disposition's Scrap, a stranded part)
 *  asks when a core is among what it scraps — the same as the core's own Scrap (user
 *  ruling 2026-12-15): why (the category), and on an order that requires units not
 *  returned to be destroyed, how it was destroyed. The server holds the rule
 *  (services/reman/core.scrap_core); these are its inputs, named as the API names them. */
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { DESTRUCTION_METHODS, SCRAP_NOTE_REQUIRED, SCRAP_REASON_CHOICES } from "@/lib/reman/core-stages";

export type CoreScrapValue = { category: string; method: string; on: string; witness: string };

export const emptyCoreScrap = (): CoreScrapValue => ({
    category: "", method: "", on: new Date().toLocaleDateString("en-CA"), witness: "",
});

/** The request fields for a scrap that may include cores. */
export function coreScrapBody(v: CoreScrapValue, { category = true, destruction = false } = {}) {
    return {
        ...(category && v.category ? { scrap_reason_category: v.category as never } : {}),
        ...(destruction && v.method ? {
            destruction_method: v.method as never,
            destroyed_on: v.on || undefined,
            destruction_witness: v.witness.trim(),
        } : {}),
    };
}

/** Whether the fields shown are filled as the server will require. */
export function coreScrapReady(v: CoreScrapValue, { category = true, destruction = false, note = "" } = {}) {
    if (category && (!v.category || (SCRAP_NOTE_REQUIRED.has(v.category) && !note.trim()))) return false;
    if (destruction && (!v.method || !v.on)) return false;
    return true;
}

export function CoreScrapFields({ value, onChange, category = true, destruction = false, idPrefix = "core-scrap" }: {
    value: CoreScrapValue;
    onChange: (v: CoreScrapValue) => void;
    /** Ask why (a direct scrap). A disposition's scrap is a nonconformance: no picker. */
    category?: boolean;
    /** The order requires units not returned to be destroyed: record how. */
    destruction?: boolean;
    idPrefix?: string;
}) {
    const set = (patch: Partial<CoreScrapValue>) => onChange({ ...value, ...patch });
    return (
        <div className="space-y-3 rounded-md border p-3">
            {category && (
                <div className="space-y-1.5">
                    <Label>Why the core is scrapped</Label>
                    <Select value={value.category} onValueChange={(category) => set({ category })}>
                        <SelectTrigger aria-label="Core scrap reason"><SelectValue placeholder="Choose a reason" /></SelectTrigger>
                        <SelectContent>
                            {SCRAP_REASON_CHOICES.map((c) => <SelectItem key={c.value} value={c.value}>{c.label}</SelectItem>)}
                        </SelectContent>
                    </Select>
                    {SCRAP_NOTE_REQUIRED.has(value.category) && (
                        <p className="text-xs text-muted-foreground">Say what in the reason.</p>
                    )}
                </div>
            )}
            {destruction && (
                <div className="grid gap-3 sm:grid-cols-2">
                    <p className="text-sm text-muted-foreground sm:col-span-2">
                        Its order requires units not returned to the customer to be destroyed. Record how.
                    </p>
                    <div className="space-y-1.5">
                        <Label>Destruction method</Label>
                        <Select value={value.method} onValueChange={(method) => set({ method })}>
                            <SelectTrigger aria-label="Destruction method"><SelectValue placeholder="How it was destroyed" /></SelectTrigger>
                            <SelectContent>
                                {DESTRUCTION_METHODS.map((m) => <SelectItem key={m.value} value={m.value}>{m.label}</SelectItem>)}
                            </SelectContent>
                        </Select>
                    </div>
                    <div className="space-y-1.5">
                        <Label htmlFor={`${idPrefix}-on`}>Destroyed on</Label>
                        <Input id={`${idPrefix}-on`} type="date" value={value.on} onChange={(e) => set({ on: e.target.value })} />
                    </div>
                    <div className="space-y-1.5 sm:col-span-2">
                        <Label htmlFor={`${idPrefix}-witness`}>Witness (optional)</Label>
                        <Input id={`${idPrefix}-witness`} value={value.witness} onChange={(e) => set({ witness: e.target.value })} />
                    </div>
                </div>
            )}
        </div>
    );
}
