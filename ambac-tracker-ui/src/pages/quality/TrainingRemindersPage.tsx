/**
 * Training → Reminders: the tenant's "Training due" notification schedules — who gets
 * nudged about missing, overdue or expiring training, and when. The same schedule API
 * as Settings → Notifications → Schedules, narrowed to the training_due report; editing
 * opens the shared schedule editor fixed to that report.
 */
import { Link, useNavigate } from "@tanstack/react-router";
import { ArrowLeft, Plus } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { useTenantSchedules, useUpdateTenantSchedule, type TenantSchedule } from "@/hooks/notificationSchedules";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { useTrainingTypes } from "@/hooks/useTrainingTypes";

const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

function when(s: TenantSchedule): string {
    const at = (s.time_of_day ?? "").slice(0, 5);
    return s.cadence === "monthly"
        ? `Monthly on day ${s.day_of_month} at ${at}`
        : `${DAYS[s.day_of_week ?? 0]}s at ${at}`;
}

function what(s: TenantSchedule, typeNames: Map<string, string>): string {
    const p = (s.provider_params ?? {}) as Record<string, unknown>;
    const parts = [];
    if (p.include_missing !== false) parts.push("missing");
    if (p.include_overdue !== false) parts.push("overdue");
    if (p.expiring_within_days !== null) parts.push(`expiring in ${p.expiring_within_days ?? 30} days`);
    const who = p.audience === "everyone" ? "Everyone's" : "Each person's own";
    const ids = Array.isArray(p.training_type_ids) ? (p.training_type_ids as string[]) : [];
    const which = ids.length
        ? ids.map((id) => typeNames.get(String(id)) ?? "a removed training").join(", ")
        : "every required training";
    return `${who} ${parts.join(", ") || "nothing"} — ${which}`;
}

export function TrainingRemindersPage() {
    const navigate = useNavigate();
    const canManage = usePermissionSet().has("change_notificationschedule");
    const { data, isLoading } = useTenantSchedules({ provider_kind: "training_due", limit: 100 });
    const update = useUpdateTenantSchedule();
    const rows = data?.results ?? [];
    const { data: typesData } = useTrainingTypes({ limit: 200 });
    const typeNames = new Map((typesData?.results ?? []).map((t) => [String(t.id), t.name]));

    return (
        <div className="container mx-auto max-w-5xl space-y-4 p-6">
            <Link to="/quality/training" className="inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                <ArrowLeft className="mr-1 h-4 w-4" /> Training
            </Link>
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                    <h1 className="text-2xl font-bold">Training reminders</h1>
                    <p className="text-sm text-muted-foreground">
                        Scheduled nudges about required training that is missing, overdue or about to expire —
                        the same list as <Link to="/quality/training/due" className="underline underline-offset-2">Training due</Link>.
                    </p>
                </div>
                {canManage && (
                    <Button onClick={() => navigate({ to: "/quality/training/reminders/new" })}>
                        <Plus className="mr-1 h-4 w-4" /> New reminder
                    </Button>
                )}
            </div>

            <Card>
                <CardContent className="pt-6">
                    {isLoading ? (
                        <p className="text-sm text-muted-foreground">Loading…</p>
                    ) : rows.length === 0 ? (
                        <p className="text-sm text-muted-foreground">No reminders yet.</p>
                    ) : (
                        <Table>
                            <TableHeader>
                                <TableRow>
                                    <TableHead>Name</TableHead>
                                    <TableHead>When</TableHead>
                                    <TableHead>What</TableHead>
                                    <TableHead>Channels</TableHead>
                                    <TableHead>Active</TableHead>
                                </TableRow>
                            </TableHeader>
                            <TableBody>
                                {rows.map((s) => (
                                    <TableRow key={s.id}>
                                        <TableCell>
                                            {canManage ? (
                                                <Link to="/quality/training/reminders/$scheduleId/edit" params={{ scheduleId: s.id }}
                                                      className="font-medium text-primary hover:underline">
                                                    {s.name}
                                                </Link>
                                            ) : s.name}
                                        </TableCell>
                                        <TableCell className="text-sm">{when(s)}</TableCell>
                                        <TableCell className="text-sm">{what(s, typeNames)}</TableCell>
                                        <TableCell className="space-x-1">
                                            {(Array.isArray(s.channels) ? s.channels as string[] : []).map((c) => (
                                                <Badge key={c} variant="secondary">{c === "in_app" ? "In-app" : "Email"}</Badge>
                                            ))}
                                        </TableCell>
                                        <TableCell>
                                            <Switch
                                                checked={s.enabled ?? true}
                                                disabled={!canManage || update.isPending}
                                                onCheckedChange={(v) => update.mutate({ id: s.id, data: { enabled: v } })}
                                            />
                                        </TableCell>
                                    </TableRow>
                                ))}
                            </TableBody>
                        </Table>
                    )}
                </CardContent>
            </Card>
        </div>
    );
}

export default TrainingRemindersPage;
