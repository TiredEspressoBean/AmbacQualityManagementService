import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";

import { useScheduledContentProviders } from "@/hooks/notificationSchedules";
import { useTrainingTypes } from "@/hooks/useTrainingTypes";
import type { ScheduleDraft } from "@/lib/notifications/scheduleDraft";

export function ContentCard({
    draft,
    patch,
    lockedProvider = false,
}: {
    draft: ScheduleDraft;
    patch: (u: Partial<ScheduleDraft>) => void;
    /** The report is fixed by where the editor was opened from (Training → Reminders). */
    lockedProvider?: boolean;
}) {
    const { data: providers } = useScheduledContentProviders();
    const current = providers?.find((p) => p.name === draft.providerKind);

    return (
        <Card>
            <CardHeader>
                <CardTitle className="text-base">Content</CardTitle>
            </CardHeader>
            <CardContent className="space-y-4">
                {!lockedProvider && (
                    <div className="space-y-2">
                        <Label>Report</Label>
                        <Select
                            value={draft.providerKind}
                            onValueChange={(v) => patch({ providerKind: v, providerParams: {} })}
                        >
                            <SelectTrigger>
                                <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                                {(providers ?? []).filter((p) => (p.allowed_scopes ?? []).includes(draft.scope)).map((p) => (
                                    <SelectItem key={p.name} value={p.name}>
                                        {p.title}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    </div>
                )}
                {current && (
                    <p className="text-xs text-muted-foreground">{current.description}</p>
                )}

                {draft.providerKind === "training_due" && (
                    <TrainingDueParams draft={draft} patch={patch} />
                )}

                {draft.scope === "customer" && (
                    <p className="text-xs text-muted-foreground rounded-md border bg-muted/30 px-3 py-2">
                        The customer is auto-passed to the report from this schedule's scope. No extra parameters needed.
                    </p>
                )}
            </CardContent>
        </Card>
    );
}

/** The "Training due" report's settings (server: scheduled_content/training_due.py). */
function TrainingDueParams({
    draft,
    patch,
}: {
    draft: ScheduleDraft;
    patch: (u: Partial<ScheduleDraft>) => void;
}) {
    const params = draft.providerParams;
    const set = (k: string, v: unknown) => patch({ providerParams: { ...params, [k]: v } });
    const { data: typesData } = useTrainingTypes({ limit: 200 });
    const types = typesData?.results ?? [];
    const chosen = Array.isArray(params.training_type_ids) ? (params.training_type_ids as string[]) : [];
    const expiring = params.expiring_within_days === undefined ? 30 : (params.expiring_within_days as number | null);

    return (
        <div className="space-y-4 rounded-md border p-3">
            <div className="space-y-2">
                <Label>Who gets what</Label>
                <Select
                    value={(params.audience as string) ?? "own"}
                    onValueChange={(v) => set("audience", v)}
                >
                    <SelectTrigger>
                        <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                        <SelectItem value="own">Each person gets their own list (people with nothing due get nothing)</SelectItem>
                        <SelectItem value="everyone">Everyone's, listed by person</SelectItem>
                    </SelectContent>
                </Select>
                {params.audience === "everyone" && (
                    <p className="text-xs text-muted-foreground">
                        Only people who record training get everyone's list; others get their own.
                    </p>
                )}
            </div>

            <div className="space-y-2">
                <Label>List</Label>
                <label className="flex items-center gap-2 text-sm">
                    <Switch checked={params.include_missing !== false} onCheckedChange={(v) => set("include_missing", v)} />
                    Missing — required but never done (after any new-hire grace period)
                </label>
                <label className="flex items-center gap-2 text-sm">
                    <Switch checked={params.include_overdue !== false} onCheckedChange={(v) => set("include_overdue", v)} />
                    Overdue — done, but it has expired
                </label>
                <div className="flex items-center gap-2 text-sm">
                    <Switch
                        checked={expiring !== null}
                        onCheckedChange={(v) => set("expiring_within_days", v ? 30 : null)}
                    />
                    Expiring within
                    <Input
                        type="number"
                        min={0}
                        className="h-8 w-20"
                        disabled={expiring === null}
                        value={expiring ?? ""}
                        onChange={(e) => set("expiring_within_days", e.target.value === "" ? 0 : Number(e.target.value))}
                    />
                    days
                </div>
            </div>

            <div className="space-y-2">
                <Label>Trainings</Label>
                <p className="text-xs text-muted-foreground">None ticked = every required training.</p>
                <div className="grid max-h-48 grid-cols-1 gap-1 overflow-y-auto sm:grid-cols-2">
                    {types.map((t) => {
                        const id = String(t.id);
                        return (
                            <label key={id} className="flex items-center gap-2 text-sm">
                                <Checkbox
                                    checked={chosen.includes(id)}
                                    onCheckedChange={(v) =>
                                        set("training_type_ids", v
                                            ? [...chosen, id]
                                            : chosen.filter((x) => x !== id))}
                                />
                                {t.name}
                            </label>
                        );
                    })}
                </div>
            </div>
        </div>
    );
}
