/**
 * Training → Due: everyone's required training that is missing, overdue or about to
 * expire, by person. Required = the person's job role's requirements plus the all-staff
 * ones. The same calculation the "Training due" reminder schedule sends
 * (services/training.training_due), so what this page lists is what the nudges say.
 */
import { useMemo, useState } from "react";
import { Link } from "@tanstack/react-router";
import { AlertTriangle, ArrowLeft, Loader2 } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { useTrainingDue, type TrainingDueItem } from "@/hooks/useTrainingDue";
import { parseDateOnly } from "@/lib/date-only";
import { usePermissionSet } from "@/hooks/useMyPermissions";

const STATUS_BADGE: Record<string, "destructive" | "secondary" | "outline"> = {
    OVERDUE: "destructive",
    MISSING: "secondary",
    BELOW_LEVEL: "secondary",
    EXPIRING: "outline",
};

export function TrainingDuePage() {
    const [within, setWithin] = useState(30);
    const [status, setStatus] = useState<string>("ALL");
    // The whole register is for whoever records training; everyone else sees their own
    // (the server narrows it too: TrainingDueView).
    const everyone = usePermissionSet().has("change_trainingrecord");
    const { data, isLoading, error } = useTrainingDue(within);

    const rows = useMemo(
        () => (data ?? []).filter((i) => status === "ALL" || i.status === status),
        [data, status],
    );
    const people = new Set(rows.map((r) => r.user_id)).size;

    return (
        <div className="container mx-auto max-w-5xl space-y-4 p-6">
            <Link to="/quality/training" className="inline-flex items-center text-sm text-muted-foreground hover:text-foreground">
                <ArrowLeft className="mr-1 h-4 w-4" /> Training
            </Link>
            <div>
                <h1 className="text-2xl font-bold">{everyone ? "Training due" : "Your training due"}</h1>
                <p className="text-sm text-muted-foreground">
                    {everyone ? "Required training" : "Training you're required to hold"} — by job role, or of all
                    staff — that is missing, overdue or about to expire.
                    A new person isn't missing a training until its days-to-complete from joining have passed.
                </p>
            </div>

            <Card>
                <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-3 pb-3">
                    <CardTitle className="text-base">
                        {isLoading ? "Loading…" : `${rows.length} item${rows.length === 1 ? "" : "s"} for ${people} ${people === 1 ? "person" : "people"}`}
                    </CardTitle>
                    <div className="flex flex-wrap items-center gap-3 text-sm">
                        <Select value={status} onValueChange={setStatus}>
                            <SelectTrigger className="h-8 w-40"><SelectValue /></SelectTrigger>
                            <SelectContent>
                                <SelectItem value="ALL">Everything due</SelectItem>
                                <SelectItem value="OVERDUE">Overdue</SelectItem>
                                <SelectItem value="MISSING">Missing</SelectItem>
                                <SelectItem value="BELOW_LEVEL">Below required level</SelectItem>
                                <SelectItem value="EXPIRING">Expiring</SelectItem>
                            </SelectContent>
                        </Select>
                        <span className="flex items-center gap-2">
                            Expiring within
                            <Input type="number" min={0} className="h-8 w-20" value={within}
                                   onChange={(e) => setWithin(Math.max(0, Number(e.target.value) || 0))} />
                            days
                        </span>
                    </div>
                </CardHeader>
                <CardContent>
                    {error ? (
                        <p className="flex items-center gap-2 text-sm text-muted-foreground">
                            <AlertTriangle className="h-4 w-4" /> Couldn't load training due.
                        </p>
                    ) : isLoading ? (
                        <Loader2 className="h-5 w-5 animate-spin" />
                    ) : rows.length === 0 ? (
                        <p className="text-sm text-muted-foreground">
                            {everyone
                                ? "Nothing due. Everyone holds what their role and the all-staff requirements ask for."
                                : "Nothing due. You hold everything your role and the all-staff requirements ask for."}
                        </p>
                    ) : (
                        <Table>
                            <TableHeader>
                                <TableRow>
                                    <TableHead>Person</TableHead>
                                    <TableHead>Training</TableHead>
                                    <TableHead>Status</TableHead>
                                    <TableHead>Date</TableHead>
                                </TableRow>
                            </TableHeader>
                            <TableBody>
                                {rows.map((r, i) => (
                                    <DueRow key={`${r.user_id}-${r.training_type_id}`} item={r}
                                            firstOfPerson={i === 0 || rows[i - 1].user_id !== r.user_id} />
                                ))}
                            </TableBody>
                        </Table>
                    )}
                </CardContent>
            </Card>
        </div>
    );
}

function DueRow({ item, firstOfPerson }: { item: TrainingDueItem; firstOfPerson: boolean }) {
    const date = item.due_date ? parseDateOnly(item.due_date)?.toLocaleDateString() : null;
    const verb = item.status === "OVERDUE" ? "Expired" : item.status === "EXPIRING" ? "Expires" : "Due";
    return (
        <TableRow className={firstOfPerson ? "" : "border-t-0"}>
            <TableCell className="font-medium">{firstOfPerson ? item.user_name : ""}</TableCell>
            <TableCell>{item.training_name}</TableCell>
            <TableCell><Badge variant={STATUS_BADGE[item.status] ?? "outline"}>{item.status_text}</Badge></TableCell>
            <TableCell className="text-muted-foreground">
                {date ? `${verb} ${date}` : "—"}
            </TableCell>
        </TableRow>
    );
}

export default TrainingDuePage;
