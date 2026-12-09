import { useParams, useNavigate } from "@tanstack/react-router";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { Button } from "@/components/ui/button";
import { useProcessChangeRequest } from "@/hooks/useProcessChangeRequest";
import { PcrDiffViewer, type ProcessDiff } from "@/components/change-control/PcrDiffViewer";
import { PcrActions } from "@/components/change-control/PcrActions";
import { PcrOutOfDateDialog } from "@/components/change-control/PcrConflictDialog";
import { ApprovalSignaturePanel } from "@/components/approval/ApprovalSignaturePanel";
import { AlertTriangle, FileEdit, RefreshCw, Send } from "lucide-react";
import { useState } from "react";
import { SubmitPcrDialog } from "@/components/change-control/SubmitPcrDialog";
import { TemporaryChangeCard, type TemporaryInfo } from "@/components/change-control/TemporaryChangeCard";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import { formatDate, formatDateTime } from "@/lib/date-only";

type PcrRow = {
    id: string;
    artifact_number?: string;
    status?: string;
    priority?: string;
    title?: string;
    proposed_change?: string;
    justification?: string;
    risk_analysis?: string;
    target_process?: string;
    target_process_name?: string;
    draft_process_version?: string | null;
    proposed_change_diff?: ProcessDiff | null;
    /** What it proposed before it was brought up to date onto a newer routing. */
    previous_change_diff?: ProcessDiff | Record<string, never> | null;
    /** The routing moved on since this was proposed: it can't be approved or carried out
     *  until it is brought up to date. */
    out_of_date?: boolean;
    created_at?: string;
    created_by_username?: string | null;
    submitted_at?: string | null;
    submitted_by_username?: string | null;
    customer_notification_required?: boolean;
    rejected_reason?: string;
    affected_workorders_count?: number;
    is_temporary?: boolean;
    temporary_until?: string | null;
    extends_request?: string | null;
    extends_request_number?: string | null;
    customer_agreement?: string;
    temporary_info?: TemporaryInfo | null;
    diff_refreshes?: { at: string; by: string | null; reason: string }[];
};

const STATUS_VARIANTS: Record<string, "default" | "outline" | "secondary" | "destructive"> = {
    DRAFT: "outline",
    SUBMITTED: "secondary",
    UNDER_REVIEW: "secondary",
    APPROVED: "default",
    REJECTED: "destructive",
    CANCELLED: "outline",
};

export function PcrDetailPage() {
    const { id } = useParams({ strict: false }) as { id: string };
    const navigate = useNavigate();
    const { data, isLoading, error } = useProcessChangeRequest(id);
    const { has } = usePermissionSet();
    const [submitOpen, setSubmitOpen] = useState(false);
    const [bringOpen, setBringOpen] = useState(false);

    if (isLoading) {
        return (
            <div className="p-6 space-y-3">
                <Skeleton className="h-8 w-64" />
                <Skeleton className="h-4 w-96" />
                <Skeleton className="h-48 w-full" />
            </div>
        );
    }

    if (error || !data) {
        return (
            <div className="p-6">
                <p className="text-destructive">Could not load PCR.</p>
            </div>
        );
    }

    const pcr = data as PcrRow;
    const statusVariant = STATUS_VARIANTS[pcr.status ?? ""] ?? "outline";

    return (
        <div className="p-6 space-y-4">
            <Card>
                <CardHeader>
                    <div className="flex items-start justify-between gap-4">
                        <div>
                            <div className="flex items-center gap-2 mb-1">
                                <CardTitle className="font-mono">{pcr.artifact_number}</CardTitle>
                                {pcr.status && <Badge variant={statusVariant}>{pcr.status}</Badge>}
                                {pcr.priority && pcr.priority !== "NORMAL" && (
                                    <Badge variant="outline">{pcr.priority}</Badge>
                                )}
                                {pcr.is_temporary && <Badge variant="warning">Temporary</Badge>}
                                {pcr.extends_request_number && <Badge variant="outline">Extension</Badge>}
                            </div>
                            <CardDescription>
                                {pcr.title || <span className="italic">No title</span>}
                            </CardDescription>
                        </div>
                        <div className="flex flex-wrap items-center gap-2">
                            {pcr.draft_process_version && (
                                <Button
                                    variant="outline"
                                    size="sm"
                                    onClick={() => { navigate({ to: '/process-flow', search: { id: pcr.draft_process_version! } }); }}
                                >
                                    <FileEdit className="h-4 w-4 mr-2" />
                                    Open draft
                                </Button>
                            )}
                            {pcr.status === "DRAFT" && has("change_processchangerequest") && (
                                <Button aria-haspopup="dialog" size="sm" onClick={() => setSubmitOpen(true)}>
                                    <Send className="h-4 w-4 mr-2" />
                                    Submit for approval
                                </Button>
                            )}
                            <PcrActions pcrId={pcr.id} status={pcr.status ?? ""} />
                        </div>
                    </div>
                </CardHeader>
                <CardContent className="space-y-3 text-sm">
                    {pcr.out_of_date && (
                        <div className="flex flex-wrap items-center gap-3 rounded-md border border-warning/40 bg-warning/10 p-3">
                            <AlertTriangle className="h-4 w-4 text-warning" />
                            <span className="flex-1">
                                The routing changed since this was proposed. It can't be approved or carried
                                out until it is brought up to date.
                            </span>
                            {has("change_processchangerequest") && (
                                <Button aria-haspopup="dialog" size="sm" variant="outline" onClick={() => setBringOpen(true)}>
                                    <RefreshCw className="h-4 w-4 mr-2" />
                                    Bring up to date…
                                </Button>
                            )}
                        </div>
                    )}
                    <PcrOutOfDateDialog open={bringOpen} onOpenChange={setBringOpen} pcrId={pcr.id}
                                        status={pcr.status ?? undefined} />
                    <div className="grid grid-cols-2 gap-x-6 gap-y-2">
                        <div>
                            <div className="text-xs text-muted-foreground">Target process</div>
                            <div>{pcr.target_process_name ?? pcr.target_process ?? "—"}</div>
                        </div>
                        <div>
                            <div className="text-xs text-muted-foreground">Created</div>
                            <div>
                                {formatDateTime(pcr.created_at)}
                                {pcr.created_by_username && <span className="text-muted-foreground"> by {pcr.created_by_username}</span>}
                            </div>
                        </div>
                        {pcr.submitted_at && (
                            <div>
                                <div className="text-xs text-muted-foreground">Submitted</div>
                                <div>
                                    {formatDateTime(pcr.submitted_at)}
                                    {pcr.submitted_by_username && <span className="text-muted-foreground"> by {pcr.submitted_by_username}</span>}
                                </div>
                            </div>
                        )}
                        {(pcr.is_temporary || pcr.extends_request_number) && pcr.temporary_until && (
                            <div>
                                <div className="text-xs text-muted-foreground">
                                    {pcr.extends_request_number ? "Extends to" : "Temporary until"}
                                </div>
                                <div>{formatDate(pcr.temporary_until)}</div>
                            </div>
                        )}
                        {pcr.extends_request && pcr.extends_request_number && (
                            <div>
                                <div className="text-xs text-muted-foreground">Extends</div>
                                <Button
                                    variant="link"
                                    className="h-auto p-0 font-mono"
                                    onClick={() => navigate({ to: "/quality/change-control/pcrs/$id", params: { id: pcr.extends_request! } })}
                                >
                                    {pcr.extends_request_number}
                                </Button>
                            </div>
                        )}
                        {typeof pcr.affected_workorders_count === "number" && (
                            <div>
                                {/* A temporary change applies only to the work orders chosen when it
                                    is implemented, so here the count is what it could apply to. */}
                                <div className="text-xs text-muted-foreground">
                                    {pcr.is_temporary ? "In-flight WOs it could apply to" : "Affected in-flight WOs"}
                                </div>
                                <div>{pcr.affected_workorders_count}</div>
                                {pcr.is_temporary && (
                                    <div className="text-xs text-muted-foreground">Only those chosen at implementation run on it.</div>
                                )}
                            </div>
                        )}
                    </div>

                    {pcr.proposed_change && (
                        <div>
                            <div className="text-xs text-muted-foreground mb-1">Proposed change</div>
                            <div className="whitespace-pre-wrap rounded-md bg-muted/30 p-3">{pcr.proposed_change}</div>
                        </div>
                    )}
                    {pcr.justification && (
                        <div>
                            <div className="text-xs text-muted-foreground mb-1">Justification</div>
                            <div className="whitespace-pre-wrap rounded-md bg-muted/30 p-3">{pcr.justification}</div>
                        </div>
                    )}
                    {pcr.risk_analysis && (
                        <div>
                            <div className="text-xs text-muted-foreground mb-1">Risk analysis</div>
                            <div className="whitespace-pre-wrap rounded-md bg-muted/30 p-3">{pcr.risk_analysis}</div>
                        </div>
                    )}
                    {pcr.customer_agreement && (
                        <div>
                            <div className="text-xs text-muted-foreground mb-1">Customer agreement</div>
                            <div className="whitespace-pre-wrap rounded-md bg-muted/30 p-3">{pcr.customer_agreement}</div>
                        </div>
                    )}
                    {pcr.rejected_reason && (
                        <div>
                            <div className="text-xs text-muted-foreground mb-1">Rejection reason</div>
                            <div className="whitespace-pre-wrap rounded-md bg-destructive/10 p-3">{pcr.rejected_reason}</div>
                        </div>
                    )}
                </CardContent>
            </Card>

            {pcr.temporary_info && (
                <TemporaryChangeCard
                    pcrId={pcr.id}
                    artifactNumber={pcr.artifact_number ?? ""}
                    info={pcr.temporary_info}
                />
            )}

            {submitOpen && (
                <SubmitPcrDialog
                    open={submitOpen}
                    onOpenChange={setSubmitOpen}
                    pcr={pcr as Parameters<typeof SubmitPcrDialog>[0]["pcr"]}
                />
            )}

            {/* Signature collection — renders only when an ApprovalRequest
                exists for this PCR (i.e. it has been submitted). Drives the
                REGULATED-mode workflow; harmless in SIMPLIFIED where the AR
                is resolved by the single-click approve. */}
            <ApprovalSignaturePanel
                contentTypeModel="processchangerequest"
                objectId={pcr.id}
                contentTitle={pcr.artifact_number ?? pcr.id}
                contentKind="Process Change Request"
            />

            {/* Brought up to date onto a newer routing (user ruling 2026-12-09): nothing was
                carried over automatically — the earlier proposal, to make again in the new
                draft. */}
            {pcr.previous_change_diff && Object.keys(pcr.previous_change_diff).length > 0 && (
                <Card>
                    <CardHeader>
                        <CardTitle className="text-base">Proposed before it was brought up to date</CardTitle>
                        <CardDescription>
                            The routing changed after this was first proposed. These are the edits it
                            made then, against the older routing — make them again in the new draft.
                        </CardDescription>
                    </CardHeader>
                    <CardContent>
                        <PcrDiffViewer diff={pcr.previous_change_diff as ProcessDiff} />
                    </CardContent>
                </Card>
            )}

            <Card>
                <CardHeader>
                    <CardTitle className="text-base">Proposed changes</CardTitle>
                    <CardDescription>Structured diff between the approved baseline and the draft.</CardDescription>
                </CardHeader>
                <CardContent>
                    <PcrDiffViewer diff={pcr.proposed_change_diff ?? null}
                                   notSubmittedYet={pcr.status === "DRAFT"} />
                    {/* The draft edited under review: each refresh of these changes, and
                        the approvals it withdrew (user ruling 2026-11-16). */}
                    {(pcr.diff_refreshes?.length ?? 0) > 0 && (
                        <div className="mt-4 border-t pt-3">
                            <p className="text-sm font-medium">History</p>
                            <ul className="mt-1 space-y-1 text-xs text-muted-foreground">
                                {pcr.diff_refreshes!.map((r, i) => (
                                    <li key={i}>
                                        <span className="tabular-nums">{formatDateTime(r.at)}</span>
                                        {" — "}Proposed changes refreshed — {r.reason}
                                    </li>
                                ))}
                            </ul>
                        </div>
                    )}
                </CardContent>
            </Card>
        </div>
    );
}
