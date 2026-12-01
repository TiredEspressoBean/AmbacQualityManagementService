import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { Eye } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { useRetrieveUsers } from "@/hooks/useRetrieveUsers";
import { api } from "@/lib/api/generated";
import { apiErrorMessage } from "@/lib/api/describeApiError";
import type { ScheduleDraft } from "@/lib/notifications/scheduleDraft";
import { getCookie } from "@/lib/utils";

/**
 * What this schedule would send one person, now — from the unsaved settings, and
 * nothing is written or sent (POST …/schedules/tenant/preview/). For trusting a setup
 * before it fires (walk 2026-11-30).
 */
export function PreviewCard({ draft }: { draft: ScheduleDraft }) {
    const [recipient, setRecipient] = useState("");
    const { data: usersResp } = useRetrieveUsers({ limit: 200 });
    // Tenant schedules go to staff: customer and supplier contacts aren't recipients.
    const users = (usersResp?.results ?? []).filter((u) => u.user_type === "INTERNAL");
    const preview = useMutation({
        mutationFn: () =>
            api.api_notifications_schedules_tenant_preview_create(
                { provider_kind: draft.providerKind, provider_params: draft.providerParams,
                  recipient: Number(recipient) },
                { headers: { "X-CSRFToken": getCookie("csrftoken") } },
            ),
    });
    const result = preview.data;

    return (
        <Card>
            <CardHeader>
                <CardTitle className="text-base">Preview</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
                <p className="text-xs text-muted-foreground">
                    See exactly what one person would get if it fired now. Nothing is sent.
                </p>
                <div className="flex flex-wrap items-end gap-2">
                    <div className="min-w-60 flex-1 space-y-1">
                        <Label htmlFor="preview-recipient">Recipient</Label>
                        <Select value={recipient} onValueChange={(v) => { if (v !== "") setRecipient(v); }}>
                            <SelectTrigger id="preview-recipient"><SelectValue placeholder="Pick a person" /></SelectTrigger>
                            <SelectContent>
                                {users.map((u) => (
                                    <SelectItem key={u.id} value={String(u.id)}>
                                        {`${u.first_name ?? ""} ${u.last_name ?? ""}`.trim() || u.username}
                                    </SelectItem>
                                ))}
                            </SelectContent>
                        </Select>
                    </div>
                    <Button type="button" variant="outline" disabled={!recipient || preview.isPending}
                            onClick={() => preview.mutate()}>
                        <Eye className="mr-1 h-4 w-4" /> Preview
                    </Button>
                </div>
                {preview.isError && (
                    <p className="text-sm text-destructive">{apiErrorMessage(preview.error) ?? "Couldn't preview it."}</p>
                )}
                {result && (result.nothing_due ? (
                    <p className="rounded-md border bg-muted/30 px-3 py-2 text-sm">Nothing due: no message.</p>
                ) : (
                    <div className="space-y-2 rounded-md border p-3 text-sm">
                        <div className="font-medium">{result.subject}</div>
                        <pre className="whitespace-pre-wrap font-sans text-muted-foreground">{result.text}</pre>
                    </div>
                ))}
            </CardContent>
        </Card>
    );
}
