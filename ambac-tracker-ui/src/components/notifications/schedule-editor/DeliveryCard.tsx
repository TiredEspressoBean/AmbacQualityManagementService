import { useQuery } from "@tanstack/react-query";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { api } from "@/lib/api/generated";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";

import type { ScheduleDraft } from "@/lib/notifications/scheduleDraft";

const KNOWN_CHANNELS = ["in_app", "email"] as const;

export function DeliveryCard({
    draft,
    patch,
}: {
    draft: ScheduleDraft;
    patch: (u: Partial<ScheduleDraft>) => void;
}) {
    // Whether this deployment sends email (the same public notice sign-in reads).
    const { data: signIn } = useQuery({
        queryKey: ["sign-in-notice"],
        queryFn: () => api.auth_sign_in_notice_retrieve(),
        staleTime: 5 * 60_000,
    });
    const isChannelOn = (code: string) => draft.channels.includes(code);
    const setChannel = (code: string, on: boolean) => {
        const next = on
            ? [...new Set([...draft.channels, code])]
            : draft.channels.filter((c) => c !== code);
        patch({ channels: next });
    };

    return (
        <Card>
            <CardHeader>
                <CardTitle className="text-base">Delivery</CardTitle>
            </CardHeader>
            <CardContent className="space-y-4">
                <div className="space-y-2">
                    <Label>Channels</Label>
                    <div className="flex items-center gap-6">
                        {KNOWN_CHANNELS.map((code) => (
                            <label key={code} className="flex items-center gap-2 cursor-pointer">
                                <Switch checked={isChannelOn(code)} onCheckedChange={(v) => setChannel(code, v)} />
                                <span className="text-sm">{code === "in_app" ? "In-app" : "Email"}</span>
                            </label>
                        ))}
                    </div>
                    <p className="text-xs text-muted-foreground">
                        In-app lands in each recipient's notifications. Customer contacts get email only.
                    </p>
                    {draft.channels.includes("email") && signIn && !signIn.email_enabled && (
                        <p className="text-xs text-amber-700 dark:text-amber-400">
                            Email is off for this deployment; it will be skipped.
                        </p>
                    )}
                    {draft.channels.length === 0 && (
                        <p className="text-xs text-destructive">Pick at least one channel.</p>
                    )}
                </div>

                <div className="flex items-center justify-between rounded-md border px-3 py-2">
                    <div>
                        <Label>Active</Label>
                        <p className="text-xs text-muted-foreground">
                            Disabled schedules don't fire, but history is kept.
                        </p>
                    </div>
                    <Switch
                        checked={draft.enabled}
                        onCheckedChange={(v) => patch({ enabled: v })}
                    />
                </div>
            </CardContent>
        </Card>
    );
}
