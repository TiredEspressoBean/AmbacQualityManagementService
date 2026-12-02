/**
 * "Needs you" — the top of the home page: what's waiting on you from every area,
 * overdue first (user's backlog doc, stories 1–2; 2026-12-01). The same list as the
 * Inbox (GET /api/NeedsYou/), cut to the first few; "See all in Inbox" for the rest.
 */
import { Link } from "@tanstack/react-router";
import { ArrowRight, CheckCircle2, Loader2 } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type { PendingApproval } from "@/hooks/useMyPendingApprovals";
import { ATTENTION_BUCKETS, useNeedsYou, type AttentionBucket, type AttentionItem } from "@/hooks/useNeedsYou";
import { getApprovalReferenceUrl } from "@/lib/inbox/approvalLink";
import { useAuthUser } from "@/hooks/useAuthUser";
import { parseDateOnly } from "@/lib/date-only";
import { cn } from "@/lib/utils";

const BUCKET_LABEL: Record<AttentionBucket, string> = {
    overdue: "Overdue", due_today: "Today", this_week: "This week", upcoming: "Upcoming",
};

const BUCKET_TONE: Record<AttentionBucket, string> = {
    overdue: "text-destructive", due_today: "text-amber-600 dark:text-amber-400",
    this_week: "text-muted-foreground", upcoming: "text-muted-foreground",
};

/** Where to act on it: an approval routes as the Inbox routes it. */
function linkFor(item: AttentionItem): string {
    if (item.kind === "approval" && item.record) {
        const url = getApprovalReferenceUrl(item.record as unknown as PendingApproval);
        return url === "#" ? "/inbox" : url;
    }
    return item.link;
}

export function NeedsYouCard({ limit = 8 }: { limit?: number }) {
    // Staff work: a customer's portal account has none of it.
    const { data: me } = useAuthUser();
    const { data, isLoading, isError } = useNeedsYou(limit);
    const rows = ATTENTION_BUCKETS.flatMap((b) => (data?.[b] ?? []).map((item) => ({ item, bucket: b })));
    const total = data?.total ?? 0;
    if (me && me.user_type !== "INTERNAL") return null;

    return (
        <Card>
            <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-3">
                <CardTitle className="text-base">Needs you</CardTitle>
                {total > 0 && <Badge variant="secondary">{total}</Badge>}
            </CardHeader>
            <CardContent className="space-y-1">
                {isLoading ? (
                    <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
                ) : isError ? (
                    <p className="text-sm text-muted-foreground">Couldn't load what's waiting on you.</p>
                ) : rows.length === 0 ? (
                    <p className="flex items-center gap-2 text-sm text-muted-foreground">
                        <CheckCircle2 className="h-4 w-4 text-green-600" /> Nothing is waiting on you.
                    </p>
                ) : (
                    <>
                        <ul className="divide-y">
                            {rows.map(({ item, bucket }) => (
                                <li key={`${item.kind}-${item.object_id}`}>
                                    <Link to={linkFor(item)}
                                          className="flex items-start gap-3 rounded-md px-2 py-2 hover:bg-muted/50">
                                        <span className={cn("w-20 shrink-0 pt-0.5 text-xs font-medium", BUCKET_TONE[bucket])}>
                                            {BUCKET_LABEL[bucket]}
                                        </span>
                                        <span className="min-w-0 flex-1">
                                            <span className="block truncate text-sm font-medium">{item.title}</span>
                                            {item.detail && (
                                                <span className="block truncate text-xs text-muted-foreground">{item.detail}</span>
                                            )}
                                        </span>
                                        {/* Every row has the column, so dates line up and a
                                            missing one says so rather than leaving a gap. */}
                                        <span className="w-20 shrink-0 pt-0.5 text-right text-xs text-muted-foreground">
                                            {item.due ? parseDateOnly(item.due)?.toLocaleDateString() : "No date"}
                                        </span>
                                    </Link>
                                </li>
                            ))}
                        </ul>
                        <Link to="/inbox" className="inline-flex items-center gap-1 px-2 pt-2 text-sm text-primary hover:underline">
                            See all in Inbox{total > rows.length ? ` (${total})` : ""} <ArrowRight className="h-3 w-3" />
                        </Link>
                    </>
                )}
            </CardContent>
        </Card>
    );
}
